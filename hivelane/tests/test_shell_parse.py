"""hivelane.shell_parse: likely write targets of a shell command, and which
commands are certainly read-only."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from hivelane import shell_parse
from hivelane.shell_parse import analyze, write_targets

# Targets come back as native absolute paths (C:\repo\b.txt on Windows).
CWD = os.path.abspath(os.sep + "repo")


def native(path: str) -> str:
    """A POSIX-style absolute test path as this platform writes it."""
    return os.path.abspath(os.path.normpath(path))


def targets(command: str, cwd: str = CWD) -> list[str]:
    """Targets inside cwd as POSIX relative paths, others unchanged."""
    return [
        os.path.relpath(p, cwd).replace(os.sep, "/") if p.startswith(cwd + os.sep) else p
        for p in write_targets(command, cwd)
    ]


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        # redirects
        ("cat a > b.txt", ["b.txt"]),
        ("echo hi >> logs/x.log 2>&1", ["logs/x.log"]),
        ("cmd 2>err.log", ["err.log"]),
        ("make &> build.log", ["build.log"]),
        ("ls >& out", ["out"]),
        ("cat a >| forced", ["forced"]),
        ("exec 3<> fd.txt", ["fd.txt"]),
        ("echo x>/dev/null 2>/dev/stderr", []),
        ("cmd 2>&1 | tee -a a.log b.log", ["a.log", "b.log"]),
        ("cat <<EOF > gen.py\nimport os > nope.py\nEOF\necho done", ["gen.py"]),
        ("cat <<-'X' >out\n\tbody > nope\n\tX", ["out"]),
        ("python gen.py < in.txt", []),
        # sed / perl
        ("sed -i 's/a/b/' x.py y.py", ["x.py", "y.py"]),
        ("sed -i '' 's/a/b/' x.py", ["x.py"]),
        ("sed -i.bak -e s/a/b/ -e s/c/d/ x.py", ["x.py"]),
        ("sed --in-place=.orig -f script.sed x.py", ["x.py"]),
        ("sed -Ei 's/a/b/' x.py", ["x.py"]),
        ("sed -n 's/a/b/p' x.py", []),
        ("perl -pi -e 's/a/b/' a.pl", ["a.pl"]),
        ("perl -pi.bak -e s/x/y/ f g", ["f", "g"]),
        ("perl -i -pe 's/a/b/' -- h", ["h"]),
        ("perl -ne 'print' f", []),
        # mv / cp / rm / touch
        ("mv a.py b.py", ["a.py", "b.py"]),
        ("mv a.py b.py src/", ["a.py", "b.py", "src/a.py", "src/b.py"]),
        ("mv -t dest one.py", ["one.py", "dest/one.py"]),
        ("cp -r a b", ["b"]),
        ("cp a.py lib/", ["lib/a.py"]),
        ("cp --target-directory=lib a.py", ["lib/a.py"]),
        ("rm -rf build dist", ["build", "dist"]),
        ("rm -- -weird", ["-weird"]),
        ("touch -d now x", ["x"]),
        ("unlink y", ["y"]),
        # git
        ("git checkout -- a.py b.py", ["a.py", "b.py"]),
        ("git checkout HEAD~1 -- a.py", ["a.py"]),
        ("git checkout main", []),
        ("git restore src/x.py", ["src/x.py"]),
        ("git restore --source HEAD~2 src/x.py", ["src/x.py"]),
        ("git restore --staged a.py", []),
        ("git restore --staged --worktree a.py", ["a.py"]),
        ("git -C sub rm a", ["sub/a"]),
        ("git rm --cached a", []),
        ("git mv old.py new.py", ["old.py", "new.py"]),
        # formatters and fixers
        ("prettier --write src/a.ts", ["src/a.ts"]),
        ("npx prettier --write --config .prettierrc src/a.ts 'src/**/*.ts'", ["src/a.ts"]),
        ("prettier --check src/a.ts", []),
        ("black -l 100 pkg/m.py", ["pkg/m.py"]),
        ("black --check pkg/m.py", []),
        ("ruff check --fix --select E a.py", ["a.py"]),
        ("ruff check a.py", []),
        ("ruff --fix a.py", ["a.py"]),
        ("ruff format b.py", ["b.py"]),
        ("ruff format --check b.py", []),
        ("uv run ruff format c.py", ["c.py"]),
        ("python -m black z.py", ["z.py"]),
        (".venv/bin/black z.py", ["z.py"]),
        ("eslint --fix -c cfg.json x.js", ["x.js"]),
        ("eslint x.js", []),
        ("pnpm exec eslint --fix x.js", ["x.js"]),
        ("gofmt -w main.go", ["main.go"]),
        ("gofmt -l main.go", []),
        ("cargo fmt", []),
        # sequencing, cd and wrappers
        ("cd sub && sed -i s/a/b/ f.py", ["sub/f.py"]),
        ("(cd sub && rm x); rm y", ["sub/x", "y"]),
        ("cd /elsewhere; rm z", ["/elsewhere/z"]),
        ("cd $DIR && rm z", []),
        ("FOO=1 sudo -u me rm q", ["q"]),
        ("env -u HOME X=1 rm q", ["q"]),
        ("timeout 5 sed -i s/x/y/ t", ["t"]),
        ("bash -c 'echo x > out.txt'", ["out.txt"]),
        ('sh -lc "rm a && touch b"', ["a", "b"]),
        ("sort -o s.txt s.txt", ["s.txt"]),
        ("a && b || rm c; d & rm e", ["c", "e"]),
        # never guessed: expansions and globs
        ("echo $X > $Y", []),
        ('rm "$(pwd)/x"', []),
        ("rm `ls`", []),
        ("rm *.pyc", []),
        ("cat file | xargs rm", []),
    ],
)
def test_write_targets(command: str, expected: list[str]) -> None:
    # A rooted path keeps the command's drive on Windows (D:\elsewhere\z).
    assert targets(command) == [os.path.normpath(os.path.join(CWD, e)) if e.startswith("/") else e for e in expected]


def test_targets_are_absolute_and_normalised() -> None:
    abs_c = native("/abs/c.py")
    assert write_targets(f"rm ./a/../b.py '{abs_c}'", CWD) == [os.path.join(CWD, "b.py"), abs_c]


def test_relative_targets_need_a_known_directory() -> None:
    assert write_targets("rm a.py") == []
    abs_a = native("/abs/a.py")
    assert write_targets(f"rm '{abs_a}'") == [abs_a]


def test_home_expansion(monkeypatch: pytest.MonkeyPatch) -> None:
    home = native("/home/ada")
    monkeypatch.setenv("HOME", home)
    assert write_targets("rm ~/notes.md", CWD) == [os.path.join(home, "notes.md")]
    assert write_targets("rm ~bob/x", CWD) == []  # another user's home: unknown


def test_mv_into_an_existing_directory(tmp_path: Path) -> None:
    (tmp_path / "lib").mkdir()
    assert write_targets("mv a.py lib", str(tmp_path)) == [str(tmp_path / "a.py"), str(tmp_path / "lib" / "a.py")]
    assert write_targets("mv -T a.py lib", str(tmp_path)) == [str(tmp_path / "a.py"), str(tmp_path / "lib")]


def test_git_apply_reads_the_patch(tmp_path: Path) -> None:
    (tmp_path / "fix.patch").write_text(
        "diff --git a/src/a.py b/src/a.py\n--- a/src/a.py\n+++ b/src/a.py\n@@ -1 +1 @@\n-x\n+y\n"
        "diff --git a/old.py b/old.py\ndeleted file mode 100644\n--- a/old.py\n+++ /dev/null\n"
        "diff --git a/new.py b/new.py\nnew file mode 100644\n--- /dev/null\n+++ b/new.py\n",
        encoding="utf-8",
    )
    cwd = str(tmp_path)
    assert targets("git apply fix.patch", cwd) == ["src/a.py", "old.py", "new.py"]
    assert targets("git apply --check fix.patch", cwd) == []
    assert targets("git apply --cached fix.patch", cwd) == []
    assert targets("git apply missing.patch", cwd) == []
    assert analyze("git apply --stat fix.patch", cwd) == ([], False)


@pytest.mark.parametrize(
    "command",
    [
        "ls -la",
        "git status && git diff --stat",
        "grep -rn foo src | head -20",
        "rg x 2>/dev/null | wc -l",
        "cat a.py",
        "sed -n 1,20p a.py",
        "find . -name '*.py'",
        "cd sub && ls",
        "echo done",
        "black --check .",
        "ruff check .",
        "env",
    ],
)
def test_read_only(command: str) -> None:
    assert analyze(command, CWD) == ([], True)


@pytest.mark.parametrize(
    "command",
    [
        "npm test",
        "pytest -q",
        "make",
        "python gen.py",
        "find . -name '*.pyc' -delete",
        "git checkout main",
        "git pull",
        "cargo fmt",
        'eval "$CMD"',
        "source env.sh",
        "./script.sh",
        "bash build.sh",
        "$EDITOR a.py",
        "ls > listing.txt",
        "cat file | xargs rm",
    ],
)
def test_not_read_only(command: str) -> None:
    assert analyze(command, CWD)[1] is False


@pytest.mark.parametrize(
    "command",
    [
        None,
        1,
        "",
        "   ",
        "'unterminated",
        '"also',
        "$(",
        "`",
        "\\",
        "<<",
        "> ",
        "((((",
        "))))",
        "a ;; b",
        "|||&&&",
        "cat <<EOF",
        "echo ${",
        "x" * 200_000,
        "rm " + "a " * 10_000,
        "\x00\x01",
        "cd .. && " * 500 + "rm x",
    ],
)
def test_never_raises_and_stays_bounded(command: object) -> None:
    found, read_only = analyze(command, CWD)
    assert isinstance(found, list) and isinstance(read_only, bool)
    assert len(found) <= shell_parse.MAX_TARGETS


def test_internal_error_reads_as_not_read_only(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_: object) -> None:
        raise RuntimeError("bug")

    monkeypatch.setattr(shell_parse, "_analyze_into", boom)
    assert analyze("ls", CWD) == ([], False)


def test_import_is_cheap() -> None:
    """Imported on the hook path: only os and sys, nothing slow."""
    code = (
        "import sys; before = set(sys.modules); import hivelane.shell_parse; "
        "new = set(sys.modules) - before; "
        "print(sorted(m for m in new if not m.startswith(('hivelane', '__future__'))))"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout
    assert out.strip() == "[]"
