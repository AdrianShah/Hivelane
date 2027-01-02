"""What every `hivelane` command does the same way: report a problem, print and
ask on a terminal, find the project, reach the local daemon.

Its own module so the command modules (up_cli, status_cli, ...) can share it
without importing hivelane.cli back.

Commands call confirm, find_git_root, load_service and daemon_call as
`cli_common.NAME`: a test that replaces one here replaces it for all of them.
"""

from __future__ import annotations

# hivelane.cli imports this module, so every hook pays for what is imported up
# here: only what the hook itself needs (see the note at the top of cli.py).
import os
import sys

from hivelane.hook_fast import DEFAULT_PORT

# Type checkers treat any name TYPE_CHECKING as True.
TYPE_CHECKING = False
if TYPE_CHECKING:
    from pathlib import Path
    from types import ModuleType
    from typing import Any, Optional


class ConfigError(Exception):
    """Bad local configuration: report it, never guess around it."""


class CommandFailed(Exception):
    """A command ran but could not do its job (exit 1, not a usage error)."""


# --- console output ----------------------------------------------------------

MARKS = {"ok": "✔", "fail": "✖", "skip": "-", "info": "•", "warn": "!"}
ASCII_MARKS = {"ok": "[ok]", "fail": "[x]", "skip": "[-]", "info": "*", "warn": "[!]"}
# Applied only when the console cannot encode the original.
ASCII_FALLBACKS = {
    "\u2014": "-",
    "–": "-",
    "…": "...",
    "→": "->",
    "✔": "[ok]",
    "✖": "[x]",
    "•": "*",
}


def _stream(err: bool) -> Any:
    return sys.stderr if err else sys.stdout


def can_encode(text: str, stream: Any = None) -> bool:
    encoding = getattr(stream if stream is not None else sys.stdout, "encoding", None) or "ascii"
    try:
        text.encode(encoding)
    except (UnicodeError, LookupError):
        return False
    return True


def mark(kind: str, *, err: bool = False) -> str:
    glyph = MARKS[kind]
    return glyph if can_encode(glyph, _stream(err)) else ASCII_MARKS[kind]


def say(text: str = "", *, err: bool = False) -> None:
    """print() that never dies on a console that cannot encode the text
    (cp1252 Windows consoles, pipes with an ASCII locale)."""
    stream = _stream(err)
    if stream is None:
        return
    try:
        print(text, file=stream)
        return
    except UnicodeEncodeError:
        pass
    encoding = getattr(stream, "encoding", None) or "ascii"
    for char, ascii_text in ASCII_FALLBACKS.items():
        text = text.replace(char, ascii_text)
    try:
        print(text.encode(encoding, "replace").decode(encoding, "replace"), file=stream)
    except (UnicodeError, LookupError):
        print(text.encode("ascii", "replace").decode("ascii"), file=stream)


def confirm(question: str, *, assume_yes: bool, default: bool = True) -> bool:
    """Ask on a terminal; anywhere else (CI, pipes) take the default."""
    if assume_yes:
        return True
    stdin = sys.stdin
    if stdin is None or not stdin.isatty():
        return default
    suffix = " [Y/n] " if default else " [y/N] "
    try:
        answer = input(question + suffix).strip().lower()
    except EOFError:
        return default
    if not answer:
        return default
    return answer in ("y", "yes")


# --- the port and the project --------------------------------------------------


def resolve_port(explicit: Optional[int] = None) -> int:
    if explicit is not None:
        port = explicit
    else:
        raw = os.environ.get("HIVELANE_PORT")
        if not raw:
            return DEFAULT_PORT
        try:
            port = int(raw)
        except ValueError:
            raise ConfigError(f"HIVELANE_PORT is not a number: {raw!r}") from None
    if not 1 <= port <= 65535:
        raise ConfigError(f"port out of range: {port}")
    return port


def resolve_root(raw: Optional[str]) -> Optional[str]:
    """Check --root up front: a typo would otherwise key every path against a
    directory that does not exist, and no overlap would ever be detected."""
    if raw is None:
        return None
    if not raw.strip():
        raise ConfigError("--root is empty")
    expanded = os.path.expanduser(raw)
    if not os.path.exists(expanded):
        raise ConfigError(f"--root {raw!r} does not exist")
    if not os.path.isdir(expanded):
        raise ConfigError(f"--root {raw!r} is not a directory")
    return raw


def find_git_root(start: Optional[Path] = None) -> Optional[Path]:
    """Nearest ancestor holding `.git` (a file in worktrees, so test existence)."""
    from pathlib import Path

    try:
        current = Path(start).resolve() if start is not None else Path.cwd().resolve()
    except OSError:
        return None
    for candidate in (current, *current.parents):
        if (candidate / ".git").exists():
            return candidate
    return None


def project_root(raw: Optional[str]) -> Path:
    """`--root`, else the git repo around the cwd. Outside git there is no
    root every teammate agrees on, so refuse rather than guess."""
    from pathlib import Path

    if raw is not None:
        return Path(os.path.expanduser(str(resolve_root(raw)))).resolve()
    root = find_git_root()
    if root is None:
        raise ConfigError(
            "not inside a git repository. Run this from your project's checkout "
            "(`git init` first for a brand-new project), or pass --root PATH to use a plain directory (then every teammate "
            "must point --root at the same project)."
        )
    return root


def display_path(path: Path, root: Path) -> str:
    try:
        relative = os.path.relpath(path, root)
    except ValueError:  # different drives on Windows
        return str(path)
    return str(path) if relative.startswith("..") else relative


# --- the background service and its daemon --------------------------------------


def load_service() -> ModuleType:
    import importlib

    return importlib.import_module("hivelane.service")


class service_errors:
    """`with service_errors(svc, "doing X"):` turns svc.ServiceError into a
    CommandFailed with context, so every command reports it the same way."""

    def __init__(self, svc: Any, doing: str) -> None:
        self.svc = svc
        self.doing = doing

    def __enter__(self) -> service_errors:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        # Typed None, not bool: this never swallows an exception, and saying
        # so lets mypy see that code after a `with service_errors(...)` runs.
        error_type = getattr(self.svc, "ServiceError", None)
        if exc is not None and error_type is not None and isinstance(exc, error_type):
            raise CommandFailed(f"{self.doing}: {exc}") from exc


def daemon_call(port: int, path: str, body: dict[str, Any], timeout: Optional[float] = None) -> dict[str, Any]:
    import urllib.error

    svc = load_service()
    if not svc.is_running(port):
        raise CommandFailed(f"no daemon running on port {port}; run `hivelane up` first")
    with service_errors(svc, "the daemon refused"):
        try:
            reply = svc._request(port, "POST", path, body, timeout=timeout or svc.REGISTER_TIMEOUT)
        except urllib.error.HTTPError as exc:
            raise CommandFailed(svc._error_detail(exc)) from None
        except OSError as exc:
            raise CommandFailed(f"could not reach the daemon on port {port} ({exc})") from None
    return reply if isinstance(reply, dict) else {}
