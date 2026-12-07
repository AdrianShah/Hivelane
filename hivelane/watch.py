"""`hivelane watch`: observe-only fallback for agents with no hooks (e.g. Aider).

Polls file mtimes with the stdlib and posts a post_edit for every created,
modified or deleted text file. It cannot stop an edit, only warn after it.
"""

from __future__ import annotations

import os
import stat as stat_mod
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from hivelane.mcp_server import MAX_CONTENT, DaemonClient, DaemonDown

SKIP_DIRS = frozenset(
    {
        ".git",
        "node_modules",
        ".venv",
        "venv",
        "dist",
        "build",
        "__pycache__",
        ".hivelane",
        # Common build and tool output that is never anyone's edit.
        "target",
        ".next",
        ".nuxt",
        "coverage",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".tox",
        ".gradle",
        ".idea",
    }
)
# Total characters of file text the watcher keeps to diff against; files past
# it are still reported, without a "before" (path-level overlap only).
CACHE_BUDGET = 64 * 1024 * 1024
# Files git rewrites when the tree changes under a checkout, pull, merge or
# rebase. A poll that sees one of them change re-reads the tree silently:
# files git wrote are teammates' (or the branch's) changes, not this agent's.
GIT_MARKERS = ("HEAD", "ORIG_HEAD", "FETCH_HEAD", "MERGE_HEAD", "index.lock")
GIT_BUSY = ("rebase-merge", "rebase-apply", "MERGE_HEAD", "CHERRY_PICK_HEAD", "index.lock")

_UNREADABLE = object()

Poster = Callable[[dict[str, Any]], Optional[dict[str, Any]]]


class Snapshot:
    """mtime/size + cached text of every watched file."""

    def __init__(self) -> None:
        self.stats: dict[str, tuple[float, int]] = {}
        self.texts: dict[str, Optional[str]] = {}
        self.chars = 0
        self.git: tuple[float, ...] = ()

    def put(self, path: str, text: Optional[str]) -> None:
        old = self.texts.pop(path, None)
        if old is not None:
            self.chars -= len(old)
        if text is not None and self.chars + len(text) > CACHE_BUDGET:
            text = None
        self.texts[path] = text
        if text is not None:
            self.chars += len(text)

    def drop(self, path: str) -> Optional[str]:
        old = self.texts.pop(path, None)
        if old is not None:
            self.chars -= len(old)
        return old


class Watcher:
    def __init__(
        self,
        root: Path,
        post: Poster,
        *,
        agent: str = "unknown",
        ignore: Iterable[str] = (),
        cap: int = MAX_CONTENT,
    ) -> None:
        from hivelane.daemon import IgnoreRules
        from hivelane.protocol import AGENT_KINDS

        self.root = Path(root).resolve()
        self.post = post
        self.agent = agent if agent in AGENT_KINDS else "unknown"
        self.tool = f"watch:{agent}"
        self.rules = IgnoreRules(ignore)
        self.cap = cap
        self.session_id = f"watch-{uuid.uuid4().hex[:12]}"
        self.snap = Snapshot()

    def _scan(self) -> dict[str, tuple[float, int]]:
        found: dict[str, tuple[float, int]] = {}
        for dirpath, dirnames, filenames in os.walk(self.root):
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
            for name in filenames:
                full = os.path.join(dirpath, name)
                rel = os.path.relpath(full, self.root).replace(os.sep, "/")
                if self.rules and self.rules.matches(rel):
                    continue
                try:
                    st = os.lstat(full)
                except OSError:
                    continue
                if not stat_mod.S_ISREG(st.st_mode):
                    continue  # a symlink (maybe out of the repo): never followed
                found[full] = (st.st_mtime, st.st_size)
        return found

    def _read(self, path: str) -> Any:
        """The file's text; None for binary or oversized; _UNREADABLE when it
        could not be read right now (a Windows sharing violation mid-write)."""
        # O_NOFOLLOW: a file swapped for a symlink since the scan is not
        # read through; the realpath check covers a swapped parent directory.
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        try:
            if not Path(os.path.realpath(path)).is_relative_to(self.root):
                return None
            with os.fdopen(os.open(path, flags), "rb") as handle:
                raw = handle.read(self.cap + 1)
        except FileNotFoundError:
            return None
        except OSError:
            return _UNREADABLE
        if len(raw) > self.cap or bytes(1) in raw[:8192]:
            return None
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            return None

    def _git_state(self) -> tuple[float, ...]:
        git = self.root / ".git"
        out: list[float] = []
        for name in GIT_MARKERS:
            try:
                out.append((git / name).stat().st_mtime)
            except OSError:
                out.append(0.0)
        return tuple(out)

    def _git_busy(self) -> bool:
        git = self.root / ".git"
        return any((git / name).exists() for name in GIT_BUSY)

    def _resync(self, current: dict[str, tuple[float, int]]) -> None:
        """Take the tree as it is now without reporting anything."""
        for path in set(self.snap.texts) - set(current):
            self.snap.drop(path)
        for path, stat in current.items():
            if self.snap.stats.get(path) != stat:
                text = self._read(path)
                self.snap.put(path, None if text is _UNREADABLE else text)
        self.snap.stats = current

    def prime(self) -> None:
        current = self._scan()
        self.snap.git = self._git_state()
        self.snap.stats = {}
        self.snap.texts = {}
        self.snap.chars = 0
        self._resync(current)

    def poll(self) -> list[dict[str, Any]]:
        """One scan; posts and returns the events for what changed."""
        current = self._scan()
        git = self._git_state()
        if git != self.snap.git or self._git_busy():
            # git rewrote the tree (checkout, pull, merge, rebase): what
            # changed is not this agent's work. Re-read, report nothing.
            self.snap.git = git
            self._resync(current)
            return []
        events: list[dict[str, Any]] = []
        for path, stat in current.items():
            if self.snap.stats.get(path) == stat:
                continue
            new = self._read(path)
            if new is _UNREADABLE:
                # Not now: keep the old text and stat, so the next poll
                # retries and reports the edit against the right "before".
                current[path] = self.snap.stats.get(path, (-1.0, -1))
                continue
            known = path in self.snap.texts and self.snap.texts[path] is not None
            old = self.snap.texts.get(path)
            self.snap.put(path, new)
            if new is None or new == old:
                continue  # binary, oversized, or touched without a change
            if not known and path in self.snap.stats:
                # Seen before but not cached (over the budget): no "before".
                events.append(self._event(path, None, new))
            else:
                events.append(self._event(path, "" if old is None else old, new))
        for path in set(self.snap.stats) - set(current):
            old = self.snap.drop(path)
            if old is not None:
                events.append(self._event(path, old, ""))
        self.snap.stats = current
        for event in events:
            self.post(event)
        return events

    def _event(self, path: str, old: Optional[str], new: str) -> dict[str, Any]:
        return {
            "kind": "post_edit",
            "agent": self.agent,
            "session_id": self.session_id,
            "cwd": str(self.root),
            "file_path": path,
            "old_content": old,
            "new_content": new,
            "tool": self.tool,
        }

    def run(self, interval: float = 1.0) -> None:
        self.prime()
        while True:
            time.sleep(interval)
            self.poll()


def daemon_poster(port: int, say: Callable[[str], None]) -> Poster:
    client = DaemonClient(port)
    warned = {"down": False}

    def post(event: dict[str, Any]) -> Optional[dict[str, Any]]:
        rel = event["file_path"]
        try:
            ack = client.post_event(event)
        except DaemonDown as exc:
            if not warned["down"]:
                say(f"hivelane watch: {exc}; edits are not being shared")
                warned["down"] = True
            return None
        warned["down"] = False
        if ack.get("decision", "allow") != "allow" or ack.get("others"):
            who = ", ".join(str(o.get("user_id", "?")) for o in ack.get("others") or [])
            say(f"! {rel}: {ack.get('reason') or 'teammate active here'}" + (f" ({who})" if who else ""))
        else:
            say(f"  shared edit: {rel}")
        return ack

    return post


# --- `hivelane run`: wrap a hookless agent's process with the watcher ----------------

MESSAGE_FLAGS = ("-m", "--message")


def message_arg(argv: list[str]) -> Optional[str]:
    """The value of `-m/--message` in an aider-style argv, if any."""
    for i, arg in enumerate(argv):
        if arg in MESSAGE_FLAGS and i + 1 < len(argv):
            return argv[i + 1]
        for flag in MESSAGE_FLAGS:
            if arg.startswith(flag + "=") and len(arg) > len(flag) + 1:
                return arg[len(flag) + 1 :]
    return None


def run_wrapped(
    argv: list[str],
    watcher: Watcher,
    *,
    interval: float = 1.0,
    say: Callable[[str], None] = print,
) -> int:
    """Run `argv` as a child inheriting the terminal while `watcher` polls in a
    thread; posts an intent first when argv carries `-m/--message`. Returns the
    child's exit code (127 when it cannot be started)."""
    import shutil
    import subprocess
    import threading

    prompt = message_arg(argv[1:])
    if prompt and prompt.strip():
        intent = {
            "kind": "intent",
            "agent": watcher.agent,
            "session_id": watcher.session_id,
            "cwd": str(watcher.root),
            "prompt": prompt,
            "file_path": None,
            "old_content": None,
            "new_content": None,
            "tool": watcher.tool,
        }
        watcher.post(intent)

    executable = shutil.which(argv[0]) or argv[0]
    watcher.prime()
    stop = threading.Event()

    def loop() -> None:
        while not stop.wait(interval):
            try:
                watcher.poll()
            except Exception as exc:  # noqa: BLE001 - never kill the wrapped agent
                say(f"hivelane run: watcher error: {exc}")

    thread = threading.Thread(target=loop, name="hivelane-watch", daemon=True)
    thread.start()
    try:
        try:
            proc = subprocess.Popen([executable, *argv[1:]], cwd=str(watcher.root))
        except OSError as exc:
            say(f"hivelane run: cannot start {argv[0]}: {exc}")
            return 127
        while True:
            try:
                return proc.wait()
            except KeyboardInterrupt:
                continue  # the child got the Ctrl+C too; wait for it to exit
    finally:
        stop.set()
        thread.join(timeout=max(interval * 2, 2.0))
        try:
            watcher.poll()  # catch edits made in the last interval
        except Exception:  # noqa: BLE001
            pass
