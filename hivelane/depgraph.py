"""Best-effort dependency-aware warnings: "you're editing a caller of `foo`,
whose signature changed N min ago".

Deliberately simple and local (no relay change):

* A signature change is recorded when a post_edit changes the parameter list
  of a top-level function or a method (hivelane.symbols.signatures, Python via
  `ast`, JS/TS, Java and C# via a declaration regex), or when a peer's activity diff
  removes `def foo(...)` / `function foo(...)` and adds it back with other
  parameters.
* On pre_edit, the target file's current content is checked for each recent
  change: it must import the changed file's module (an import line naming its
  stem), or be the changed module's sibling importing the name, and call
  `foo(`. Or it must define a class that extends or implements the one whose
  method changed; in the changed file itself, the edit must be inside that
  class. Matches become a warn-level note on the ack, once per session.

No whole-repo graph is built: the importer test runs on the one file being
edited, which is all a pre_edit needs, and costs a couple of regex scans.
False positives (a same-named function elsewhere) are possible; it only ever
warns.
"""

from __future__ import annotations

import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Callable, Iterable, Optional

from hivelane import symbols

WINDOW_SECONDS = 3600.0
MAX_CHANGES = 200
MAX_TOLD = 2000

_DIFF_DEF = re.compile(
    r"^(?P<sign>[+-])\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?(?:def|function)\s+(?P<name>[A-Za-z_$][\w$]*)\s*\((?P<params>[^)]*)\)?"
)


# Compared by identity: two changes to one function within a clock tick have
# equal fields, and the second is still news to a session told of the first.
@dataclass(frozen=True, eq=False)
class SignatureChange:
    name: str  # bare function/method name
    file_path: str  # repo-relative path of the defining file
    who: str  # "you" or a peer's user id
    at: float  # unix seconds
    repo_id: str = ""
    owner: str = ""  # the class whose method it is, "" for a function


def _owner(name: str) -> str:
    """`Animal` of `Zoo.Animal.eat`."""
    return name.rsplit(".", 2)[-2] if "." in name else ""


def _bare(name: str) -> str:
    return name.rsplit(".", 1)[-1]


def _stem(path: str) -> str:
    base = path.replace("\\", "/").rsplit("/", 1)[-1]
    stem = base.split(".", 1)[0]
    if stem in ("__init__", "index"):
        parts = path.replace("\\", "/").split("/")
        stem = parts[-2] if len(parts) > 1 else stem
    return stem


def changed_signatures(path: str, old: str, new: str) -> list[str]:
    """Names whose parameter text differs between old and new (both defined)."""
    if not old or not new:
        return []
    before = symbols.signatures(path, old)
    after = symbols.signatures(path, new)
    # A list of parameters that is gone breaks callers; one more overload does not.
    return [
        name
        for name, params in after.items()
        if name in before and not set(before[name].split(symbols.OVERLOAD)) <= set(params.split(symbols.OVERLOAD))
    ]


def diff_signature_changes(diff: str, path: str = "") -> list[str]:
    """Function names a unified diff of `path` removes and re-adds with other params."""
    java = symbols.language_for(path) in ("java", "csharp")
    removed: dict[str, str] = {}
    added: dict[str, str] = {}
    for line in diff.splitlines():
        if line.startswith(("+++", "---")):
            continue
        if java:
            declaration = symbols.JAVA_SIG.match(line[1:])
            found = symbols.java_signature(declaration) if declaration and line[:1] in ("+", "-") else None
            if found is not None:
                (removed if line[0] == "-" else added)[found[0]] = found[1]
            continue
        match = _DIFF_DEF.match(line)
        if not match:
            continue
        params = " ".join(match.group("params").split())
        (removed if match.group("sign") == "-" else added)[match.group("name")] = params
    return [name for name, params in added.items() if name in removed and removed[name] != params]


class DepTracker:
    def __init__(self) -> None:
        self._changes: list[SignatureChange] = []
        self._lock = threading.Lock()
        # (session, change) -> already on an ack of that session.
        self._told: "OrderedDict[tuple[str, SignatureChange], bool]" = OrderedDict()

    def record(self, change: SignatureChange) -> None:
        with self._lock:
            self._changes = [
                c
                for c in self._changes
                if not (c.name == change.name and c.file_path == change.file_path and c.who == change.who)
            ]
            self._changes.append(change)
            if len(self._changes) > MAX_CHANGES:
                del self._changes[: len(self._changes) - MAX_CHANGES]

    def record_local(self, rel: str, old: str, new: str, repo_id: str = "") -> list[str]:
        names = changed_signatures(rel, old, new)
        now = time.time()
        for name in names:
            self.record(SignatureChange(_bare(name), rel, "you", now, repo_id, _owner(name)))
        return names

    def record_peer_diff(
        self,
        user_id: str,
        rel: str,
        diff: str,
        at: Optional[float] = None,
        repo_id: str = "",
        edited: Iterable[str] = (),
    ) -> list[str]:
        """edited: the qualified symbols the peer says it changed, which name
        the class a diff line leaves out."""
        owners = {_bare(symbol): _owner(symbol) for symbol in edited}
        names = diff_signature_changes(diff, rel)
        for name in names:
            self.record(SignatureChange(name, rel, user_id, at or time.time(), repo_id, owners.get(name, "")))
        return names

    def note_for(
        self,
        rel: str,
        content: Optional[str],
        repo_id: str = "",
        now: Optional[float] = None,
        *,
        session: str = "",
        editing: Callable[[], Iterable[str]] = tuple,
    ) -> Optional[str]:
        """Warn text if `content` (the file at rel) calls a recently changed
        function from a module it imports, or extends the class it belongs to;
        None otherwise. editing: the symbols the edit is about to touch, asked
        for only when the change is in this very file. session: told once."""
        if not content or len(content) > symbols.MAX_SOURCE_BYTES:
            return None
        now = time.time() if now is None else now
        with self._lock:
            recent = [c for c in self._changes if now - c.at <= WINDOW_SECONDS]
            self._changes = recent
        notes: list[str] = []
        for change in reversed(recent):
            if repo_id and change.repo_id and change.repo_id != repo_id:
                continue
            if session and (session, change) in self._told:
                continue
            what = self._relation(change, rel, content, editing)
            if what is None:
                continue
            minutes = max(0, int((now - change.at) // 60))
            ago = "just now" if minutes == 0 else f"{minutes} min ago"
            notes.append(f"{what}, whose signature {change.who} changed {ago}")
            if session:
                self._told[(session, change)] = True
                while len(self._told) > MAX_TOLD:
                    self._told.popitem(last=False)
            if len(notes) >= 3:
                break
        return "; ".join(notes) if notes else None

    @staticmethod
    def _relation(
        change: SignatureChange, rel: str, content: str, editing: Callable[[], Iterable[str]]
    ) -> Optional[str]:
        """How the file being edited depends on the changed function."""
        children = subclasses(rel, content, change.owner) if change.owner else []
        method = f"`{change.owner}.{change.name}` ({change.file_path})"
        if change.file_path == rel:
            # Whoever changed it has the whole file in view.
            if not children or change.who == "you":
                return None
            parts = {part for symbol in editing() for part in symbol.split(".")}
            child = next((c for c in children if c in parts), None)
            return f"you're editing `{child}`, which inherits {method}" if child else None
        if not _sees(rel, content, change):
            return None
        if children:
            return f"you're editing `{children[0]}`, which inherits {method}"
        if re.search(rf"(?<![\w$]){re.escape(change.name)}\s*\(", content):
            return f"you're editing a caller of `{change.name}` ({change.file_path})"
        return None


# Class headers. Bounded lengths: a file is an agent's (or a teammate's) to
# write, and an open-ended gap here took seconds on "class A class A ...".
_BASES = {
    "python": re.compile(r"^[ \t]*class\s+(?P<name>\w+)\s*\((?P<bases>[^)]{0,1000})\)", re.M),
    "csharp": re.compile(r"\b(?:class|interface|record|struct)\s+(?P<name>\w+)\s*(?::(?P<bases>[^{;]{0,1000}))", re.M),
    "": re.compile(
        r"\b(?:class|interface|record|enum)\s+(?P<name>[\w$]+)\b[^{;]{0,200}?\b(?:extends|implements)\b(?P<bases>[^{;]{0,1000})",
        re.M,
    ),
}
_TYPE_ARGUMENTS = re.compile(r"<[^<>]*>")


def subclasses(path: str, content: str, parent: str) -> list[str]:
    """Classes in `content` that directly extend or implement `parent`."""
    if parent not in content:
        return []
    language = symbols.language_for(path) or ""
    if language != "python":
        # `class Dog extends Box<Animal>` is not an Animal.
        for _ in range(5):  # nested ones, from the inside out
            content = _TYPE_ARGUMENTS.sub("", content)
    pattern = _BASES.get(language, _BASES[""])
    return [m["name"] for m in pattern.finditer(content) if parent in re.findall(r"[\w$]+", m["bases"] or "")]


def _sees(rel: str, content: str, change: SignatureChange) -> bool:
    """Whether the file can mean the changed function by its name."""
    languages = {symbols.language_for(rel), symbols.language_for(change.file_path)}
    if not languages & {"java", "csharp"}:
        return _imports_module(content, change.file_path, change.name)
    if len(languages) > 1:
        return False
    owner = re.escape(change.owner or _stem(change.file_path))
    if not re.search(rf"\b{owner}\b", content):
        return False
    if languages == {"csharp"}:
        return True  # `using` names a namespace, which no path tells
    folder, other = (path.replace("\\", "/").rpartition("/")[0] for path in (rel, change.file_path))
    package = re.escape(other.rsplit("/", 1)[-1])
    return folder == other or bool(
        re.search(rf"^\s*import\s+(?:static\s+)?[\w.]*(?:\b{owner}\b|\b{package}\.\*)", content, re.M)
    )


def _imports_module(content: str, defining_path: str, name: str) -> bool:
    stem = re.escape(_stem(defining_path))
    # `from pkg import utils` imports pkg/utils.py only when pkg is the
    # defining file's own package (or the import is relative); a bare-word
    # match on any `from x import ...` line flagged unrelated `utils`.
    parts = defining_path.replace("\\", "/").split("/")
    if parts[-1].split(".", 1)[0] in ("__init__", "index"):
        parts = parts[:-1]
    parent = re.escape(parts[-2]) if len(parts) > 1 else None
    from_package = rf"(?:\.+|[\w.]*\b{parent})" if parent else r"\.+"
    pattern = re.compile(
        rf"^\s*(?:from\s+[\w.]*\b{stem}\b[\w.]*\s+import\b|import\s+[\w.]*\b{stem}\b"
        rf"|from\s+{from_package}\s+import\s+.*\b{stem}\b"
        rf"|import\b.*from\s+['\"][^'\"]*\b{stem}(?:\.\w+)?['\"]"
        rf"|.*require\(\s*['\"][^'\"]*\b{stem}(?:\.\w+)?['\"]\s*\))",
        re.M,
    )
    return bool(pattern.search(content))
