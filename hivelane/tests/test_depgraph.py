"""hivelane.depgraph: signature changes (local and from a peer's diff) turn
into "you're editing a caller" notes for files that import and call them."""

from __future__ import annotations

import difflib
import time

import pytest

from hivelane import symbols
from hivelane.depgraph import DepTracker, _imports_module, changed_signatures, diff_signature_changes, subclasses


def unified_diff(file_path: str, old: str, new: str) -> str:
    """hivelane.daemon.unified_diff's format, without importing the daemon."""
    lines = difflib.unified_diff(
        old.splitlines(keepends=True),
        new.splitlines(keepends=True),
        fromfile=f"a/{file_path}",
        tofile=f"b/{file_path}",
        n=2,
    )
    return "".join(lines).strip()


def test_from_import_of_a_same_named_module_elsewhere_is_not_an_import() -> None:
    """Finding 29: `from other import util` matched pkg/util.py by bare word."""
    assert _imports_module("from pkg import util\n", "pkg/util.py", "foo")
    assert _imports_module("from . import util\n", "pkg/util.py", "foo")
    assert _imports_module("from app.pkg import util, other\n", "app/pkg/util.py", "foo")
    assert not _imports_module("from other import util\n", "pkg/util.py", "foo")
    assert _imports_module("from pkg import thing\n", "pkg/thing/__init__.py", "foo")


OLD = "def foo(a):\n    return a\n\n\ndef bar():\n    return 1\n"
NEW = "def foo(a, b=2):\n    return a + b\n\n\ndef bar():\n    return 1\n"
CALLER = "from pkg.util import foo\n\n\ndef run():\n    return foo(1)\n"
NOT_A_CALLER = "from pkg.util import foo\n\n\ndef run():\n    return 1\n"
UNRELATED = "from other import foo\n\nfoo(1)\n"


def test_changed_signatures() -> None:
    assert changed_signatures("pkg/util.py", OLD, NEW) == ["foo"]
    assert changed_signatures("pkg/util.py", OLD, OLD.replace("return 1", "return 2")) == []
    assert diff_signature_changes(unified_diff("pkg/util.py", OLD, NEW)) == ["foo"]
    js_old = "export function load(path) {\n}\n"
    js_new = "export function load(path, opts) {\n}\n"
    assert changed_signatures("web/api.ts", js_old, js_new) == ["load"]
    assert diff_signature_changes(unified_diff("web/api.ts", js_old, js_new)) == ["load"]


def test_local_change_warns_callers_only() -> None:
    deps = DepTracker()
    deps.record_local("pkg/util.py", OLD, NEW)
    note = deps.note_for("app/main.py", CALLER)
    assert note is not None
    assert "caller of `foo`" in note and "you changed just now" in note
    assert deps.note_for("app/main.py", NOT_A_CALLER) is None
    assert deps.note_for("app/main.py", UNRELATED) is None
    assert deps.note_for("pkg/util.py", CALLER) is None  # the defining file itself


def test_peer_diff_warns_with_their_name_and_age() -> None:
    deps = DepTracker()
    deps.record_peer_diff("sam", "pkg/util.py", unified_diff("pkg/util.py", OLD, NEW), at=1000.0)
    note = deps.note_for("app/main.py", CALLER, now=1000.0 + 5 * 60)
    assert note is not None and "sam changed 5 min ago" in note
    # Old news expires.
    assert deps.note_for("app/main.py", CALLER, now=1000.0 + 2 * 3600) is None


def test_js_importer() -> None:
    deps = DepTracker()
    deps.record_peer_diff(
        "kai",
        "web/api.ts",
        unified_diff("web/api.ts", "export function load(p) {}\n", "export function load(p, o) {}\n"),
    )
    caller = "import { load } from './api';\n\nload('x');\n"
    assert "caller of `load`" in (deps.note_for("web/page.ts", caller) or "")


# --- Java, C# and inheritance ---------------------------------------------------------

ZOO = """package zoo;

public class Animal {
    public int eat(int x) {
        return feed(x);
    }

    protected abstract void sleep(
        int hours,
        @Max(9) String where);
}

class Dog extends Animal implements Pet<Food> {
    void bark(int n) {
        return;
    }
}

class Car {
    void drive() {
    }
}
"""
MORE = ZOO.replace("eat(int x)", "eat(int x, int y)")


def _peer(
    old: str = ZOO, new: str = MORE, path: str = "src/zoo/Animal.java", edited: tuple[str, ...] = ("Animal.eat",)
) -> DepTracker:
    deps = DepTracker()
    deps.record_peer_diff("sam", path, unified_diff(path, old, new), edited=edited)
    return deps


def test_java_signature_changes() -> None:
    path = "src/zoo/Animal.java"
    assert changed_signatures(path, ZOO, MORE) == ["Animal.eat"]
    assert diff_signature_changes(unified_diff(path, ZOO, MORE), path) == ["eat"]
    # A method without a body, its parameters over several lines.
    assert changed_signatures(path, ZOO, ZOO.replace("int hours", "long hours")) == ["Animal.sleep"]
    for harmless in (
        ZOO.replace("int x", "int amount").replace("feed(x)", "feed(amount)"),  # a renamed parameter
        ZOO.replace("return feed(x);", "return feed(x, 1);"),  # a call, not a declaration
        ZOO.replace("    protected", "    public int eat(long x) { return 1; }\n\n    protected"),  # one more overload
    ):
        assert changed_signatures(path, ZOO, harmless) == []
        assert diff_signature_changes(unified_diff(path, ZOO, harmless), path) == []


def test_csharp_signature_change_reaches_subclasses() -> None:
    old = "public class Animal {\n    public virtual int Eat(int x) {\n        return x;\n    }\n}\n"
    deps = _peer(old, old.replace("int x", "long x"), "Zoo/Animal.cs", ("Animal.Eat",))
    assert "`Dog`, which inherits `Animal.Eat`" in (
        deps.note_for("App/Dog.cs", "public class Dog : Animal, IPet {\n}\n") or ""
    )
    assert deps.note_for("App/Box.cs", "public class Box : List<Animal> {\n}\n") is None


def test_a_child_class_hears_about_its_parents_method() -> None:
    child = "class Dog extends Animal {\n    void bark() {}\n}\n"
    note = _peer().note_for("src/zoo/Dog.java", "package zoo;\n" + child)
    assert (
        note is not None
        and "`Dog`, which inherits `Animal.eat` (src/zoo/Animal.java), whose signature sam changed" in note
    )
    # Another package needs the import; another class of that name is not it.
    assert _peer().note_for("src/app/Dog.java", "import zoo.Animal;\n" + child)
    assert _peer().note_for("src/app/Dog.java", "import zoo.*;\n" + child)
    assert _peer().note_for("src/app/Dog.java", "import farm.Cow;\n" + child) is None
    assert _peer().note_for("src/zoo/Cage.java", "class Cage extends Box<Animal> {}\n") is None


def test_a_java_caller_in_the_same_package_is_told() -> None:
    caller = "class Keeper {\n    void feed(Animal a) { a.eat(1); }\n}\n"
    assert "caller of `eat`" in (_peer().note_for("src/zoo/Keeper.java", caller) or "")
    assert _peer().note_for("src/zoo/Diner.java", "class Diner { void go() { guest.eat(1); } }\n") is None


def test_in_the_same_file_only_an_edit_inside_the_child_class() -> None:
    path = "src/zoo/Animal.java"
    assert "`Dog`, which inherits" in (_peer().note_for(path, ZOO, editing=lambda: ["Dog.bark"]) or "")
    assert _peer().note_for(path, ZOO, editing=lambda: ["Car.drive"]) is None
    mine = DepTracker()
    mine.record_local(path, ZOO, MORE)
    assert mine.note_for(path, ZOO, editing=lambda: ["Dog.bark"]) is None


def test_python_and_typescript_children() -> None:
    old = "class Animal:\n    def eat(self, x):\n        return x\n"
    deps = _peer(old, old.replace("x)", "x, y)"), "zoo/animal.py")
    assert "`Dog`, which inherits" in (
        deps.note_for("app/dog.py", "from zoo.animal import Animal\n\nclass Dog(Animal):\n    pass\n") or ""
    )
    assert deps.note_for("app/dog.py", "from farm.cow import Animal\n\nclass Dog(Animal):\n    pass\n") is None


def test_told_once_per_session(monkeypatch: pytest.MonkeyPatch) -> None:
    # Windows' clock ticks every ~16 ms (Python 3.12): both changes below can
    # carry the same time.
    monkeypatch.setattr(time, "time", lambda: 1000.0)
    deps = DepTracker()
    deps.record_local("pkg/util.py", OLD, NEW)
    assert deps.note_for("app/main.py", CALLER, session="one")
    assert deps.note_for("app/main.py", CALLER, session="one") is None
    assert deps.note_for("app/main.py", CALLER, session="two")
    # A further change is news.
    deps.record_local("pkg/util.py", NEW, NEW.replace("b=2", "b=2, c=3"))
    assert deps.note_for("app/main.py", CALLER, session="one")


@pytest.mark.parametrize(
    "piece",
    [
        "class A ",
        "class A extends ",
        "class A : ",
        "class A(",
        "<",
        "a<b ",
        "int f(\n",
        "public ",
        "@a ",
        "int f((a",
    ],
)
def test_hostile_files_cost_no_time_on_the_edit_path(piece: str) -> None:
    source = piece * (150_000 // len(piece)) + " Animal " + ">" * 1000
    started = time.perf_counter()
    for path in ("a.java", "a.cs", "a.py", "a.ts"):
        subclasses(path, source, "Animal")
    list(symbols.JAVA_SIG.finditer(source))
    assert time.perf_counter() - started < 2.0
