"""Shell commands as edits: the daemon side of `pre_shell` / `post_shell`.

An agent's edit tools name the file they change. A shell command does not,
so the adapters send two events around one (see docs/conflict-detection.md):

- `pre_shell`, before it runs, with the command and its likely write targets
  (`files`, from hivelane.shell_parse). Each target inside the repo gets the
  same edit check as a `pre_edit`, all at once, and the strictest answer
  decides. Shell checks warn rather than block by default (`shell_edits` in
  .hivelane.toml: "warn", "block", "observe" or "off"), because the parser
  guesses. At the same time a cheap snapshot of the work tree is taken: `git
  status` (porcelain v2, bounded in time and size) plus size and mtime of
  every dirty file and every target, and the text of the small ones.
- `post_shell`, after it ran. The daemon answers at once and then, off the
  hook's path, takes a second snapshot, compares the two and reports every
  file that changed as a `post_edit` from that agent, so the room sees it
  like any other edit. Files an edit tool reported in the meantime are left
  out (they are someone's, or already reported).

Everything is bounded: snapshots are kept for a limited time and number, git
runs with a timeout and an output cap, at most MAX_REPORTED files are
reported per command, and nothing here can fail an event: any problem means
"allow, report nothing".
"""

from __future__ import annotations

import asyncio
import os
import stat as stat_mod
import subprocess
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional, Protocol

from hivelane.adapters import base
from hivelane.events import EventAck, NormalizedEvent


class _Ignore(Protocol):
    def matches(self, rel: str) -> bool:
        """True when rel is kept out of coordination."""


class RepoBinding(Protocol):
    """What this module needs of hivelane.room_connection.RepoBinding (not
    imported: the daemon imports this module)."""

    @property
    def ignore(self) -> _Ignore: ...


# The before-snapshot is on the agent's blocking hook path: it must finish
# well inside the hook's own budget (hook_fast.HOOK_POST_TIMEOUT).
SNAPSHOT_TIMEOUT = 0.8
# The after-snapshot is off the hook path, so it can take longer.
AFTER_SNAPSHOT_TIMEOUT = 3.0
MAX_STATUS_BYTES = 2 * 1024 * 1024
MAX_STATUS_ENTRIES = 5000
# Files stat()ed per snapshot, and how much text is kept for diffs.
MAX_STATS = 2000
MAX_CONTENT_FILES = 100
CONTENT_BUDGET = 2 * 1024 * 1024
# A file newly dirty after the command counts as changed by it when its
# mtime is at most this much older than the before-snapshot (coarse
# filesystem clocks).
MTIME_SLACK = 2.0
# Targets edit-checked per command, and files reported per command.
MAX_CHECKS = 20
MAX_REPORTED = 50
# Old content looked up in git (files clean before the command).
MAX_GIT_OLD = 50
# Snapshots waiting for their post_shell.
MAX_SNAPSHOTS = 64
SNAPSHOT_TTL = 30 * 60.0
# Edit-tool post_edits remembered, to keep them out of a shell report.
MAX_NOTED_EDITS = 2048

WARN_NOTE = 'Hivelane only warns before shell commands (`shell_edits = "block"` in .hivelane.toml makes this a block)'

# (size, mtime_ns), or None when the path does not exist.
Stat = Optional[tuple[int, int]]


@dataclass
class Snapshot:
    root: Path
    taken_at: float
    # rel -> (porcelain XY, stat) for every dirty or untracked file.
    entries: dict[str, tuple[str, Stat]] = field(default_factory=dict)
    # rel -> stat for each likely target (whether dirty or not).
    targets: dict[str, Stat] = field(default_factory=dict)
    # rel -> text before the command, for small text files.
    contents: dict[str, str] = field(default_factory=dict)
    head: str = ""
    # False when git status failed, timed out or was cut short: entries
    # missing from it then mean nothing.
    complete: bool = False


def _stat(path: str) -> Stat:
    try:
        st = os.lstat(path)
    except (OSError, ValueError):
        return None
    if not stat_mod.S_ISREG(st.st_mode):
        return None  # a symlink, directory, socket...: never followed
    return st.st_size, st.st_mtime_ns


def _read_inside(root: Path, rel: str) -> Optional[str]:
    """A work-tree file's text, but only for a regular file (not a symlink)
    whose real path stays inside the repo, as pre_shell requires of its
    targets: a link the command made to ~/.netrc must not reach the room."""
    path = os.path.join(root, rel)
    if _stat(path) is None:
        return None
    real = _relative(path, root)
    if real is None or not _is_inside(real):
        return None
    return base.read_text(path)


def _bounded_output(args: list[str], timeout: float, limit: int, stdin: Optional[bytes] = None) -> tuple[bytes, bool]:
    """(stdout, complete) of a command, killed at `timeout` or past `limit`
    bytes. complete is False when it was cut short or failed."""
    try:
        proc = subprocess.Popen(
            args,
            stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, ValueError):
        return b"", False
    timer = threading.Timer(timeout, proc.kill)
    timer.daemon = True
    timer.start()
    chunks: list[bytes] = []
    size = 0
    complete = True
    try:
        if stdin is not None and proc.stdin is not None:
            # Small (a list of paths): written whole before reading.
            try:
                proc.stdin.write(stdin)
                proc.stdin.close()
            except OSError:
                pass  # git exited early; its own status (read below) says why
        assert proc.stdout is not None
        while True:
            chunk = proc.stdout.read1(65536) if hasattr(proc.stdout, "read1") else proc.stdout.read(65536)
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
            if size > limit:
                complete = False
                proc.kill()
                break
        if proc.wait() != 0:
            complete = False  # failed, or killed by the timer
    except (OSError, ValueError):
        complete = False
        proc.kill()
    finally:
        timer.cancel()
        if proc.stdout is not None:
            proc.stdout.close()
    return b"".join(chunks), complete


def parse_status(raw: bytes) -> tuple[str, dict[str, str], bool]:
    """(HEAD commit, rel -> XY, complete) from `git status --porcelain=v2
    --branch -z --untracked-files=all --no-renames`."""
    head = ""
    entries: dict[str, str] = {}
    complete = True
    for record in raw.split(b"\0"):
        if not record:
            continue
        text = record.decode("utf-8", "surrogateescape")
        if text.startswith("# branch.oid "):
            oid = text[len("# branch.oid ") :].strip()
            head = "" if oid == "(initial)" else oid
            continue
        if text.startswith("#"):
            continue
        kind = text[:1]
        if kind == "1":
            parts = text.split(" ", 8)
            if len(parts) == 9:
                entries[parts[8]] = parts[1]
        elif kind == "u":
            parts = text.split(" ", 10)
            if len(parts) == 11:
                entries[parts[10]] = parts[1]
        elif kind == "?":
            entries[text[2:]] = "??"
        elif kind == "2":
            # A rename despite --no-renames (an old git): path is field 9.
            parts = text.split(" ", 9)
            if len(parts) == 10:
                entries[parts[9]] = parts[1]
        if len(entries) >= MAX_STATUS_ENTRIES:
            complete = False
            break
    return head, entries, complete


def git_status(root: Path, timeout: float) -> tuple[str, dict[str, str], bool]:
    raw, ok = _bounded_output(
        [
            "git",
            "-C",
            str(root),
            "--no-optional-locks",
            "-c",
            "core.quotePath=false",
            "status",
            "--porcelain=v2",
            "--branch",
            "-z",
            "--untracked-files=all",
            "--no-renames",
            "--ignore-submodules=dirty",
        ],
        timeout,
        MAX_STATUS_BYTES,
    )
    if not raw and not ok:
        return "", {}, False
    head, entries, complete = parse_status(raw)
    return head, entries, complete and ok


def take_snapshot(
    root: Path, targets: list[str], timeout: float = SNAPSHOT_TIMEOUT, keep_contents: bool = True
) -> Snapshot:
    """Blocking (run it in a thread). Targets are repo-relative."""
    started = time.monotonic()
    snap = Snapshot(root=root, taken_at=time.time())
    head, status, complete = git_status(root, timeout)
    snap.head = head
    snap.complete = complete
    budget = CONTENT_BUDGET
    files_read = 0
    deadline = started + timeout

    def remember(rel: str, stat: Stat) -> None:
        nonlocal budget, files_read
        if not keep_contents or stat is None or files_read >= MAX_CONTENT_FILES:
            return
        if stat[0] > base.MAX_CONTENT_BYTES or stat[0] > budget:
            return
        text = _read_inside(root, rel)
        if text is not None:
            snap.contents[rel] = text
            budget -= len(text)
            files_read += 1

    for rel in targets:
        stat = _stat(os.path.join(root, rel))
        snap.targets[rel] = stat
        remember(rel, stat)
    for count, (rel, xy) in enumerate(status.items()):
        if count >= MAX_STATS or time.monotonic() > deadline:
            snap.complete = False
            break
        stat = _stat(os.path.join(root, rel))
        snap.entries[rel] = (xy, stat)
        if rel not in snap.contents:
            remember(rel, stat)
    return snap


def changed_files(before: Snapshot, after: Snapshot) -> list[str]:
    """Repo-relative paths the command changed, comparing two snapshots.

    Every file the before-snapshot knew (a target, or dirty / untracked) is
    stat()ed again in the after-snapshot (take its keys with known_paths),
    and changed when its size or mtime differs, or it appeared or vanished.
    A file git newly calls dirty was clean before: it changed when its mtime
    is not older than the before-snapshot (so `git reset`, which only moves
    the index, reports nothing), or when it is gone and the before status
    was complete. A status cut short (time or size) therefore never reads
    as "everything changed"."""
    known = known_paths(before)
    out: set[str] = set()
    for rel, b_stat in known.items():
        if rel in after.targets and after.targets[rel] != b_stat:
            out.add(rel)
    since_ns = int((before.taken_at - MTIME_SLACK) * 1e9)
    for rel, (_xy, a_stat) in after.entries.items():
        if rel in known:
            continue
        if a_stat is None:
            if before.complete:
                out.add(rel)  # deleted by the command
        elif a_stat[1] >= since_ns:
            out.add(rel)
    return sorted(out)


def known_paths(snapshot: Snapshot) -> dict[str, Stat]:
    """rel -> stat of every file a snapshot looked at (bounded)."""
    known: dict[str, Stat] = dict(snapshot.targets)
    for rel, (_xy, stat) in snapshot.entries.items():
        if len(known) >= MAX_STATS:
            break
        known.setdefault(rel, stat)
    return known


def _is_inside(rel: str) -> bool:
    return (
        bool(rel)
        and not rel.startswith("../")
        and rel != ".."
        and not os.path.isabs(rel)
        and not (rel == ".git" or rel.startswith(".git/"))
    )


def _decode(raw: bytes) -> Optional[str]:
    if len(raw) > base.MAX_CONTENT_BYTES or b"\0" in raw[: base.BINARY_SNIFF_BYTES]:
        return None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if "\r" in text:
        text = text.replace("\r\n", "\n").replace("\r", "\n")
    return text


def head_contents(root: Path, head: str, rels: list[str], timeout: float = 2.0) -> dict[str, str]:
    """The text of each rel at commit `head` (files that were clean before
    the command, so HEAD is what they held; "" for one HEAD does not have,
    which the command created). Blocking; bounded."""
    if not head or not rels:
        return {}
    rels = rels[:MAX_GIT_OLD]
    request = "".join(f"{head}:{rel}\n" for rel in rels).encode("utf-8", "surrogateescape")
    sizes, ok = _bounded_output(
        ["git", "-C", str(root), "cat-file", "--batch-check=%(objecttype) %(objectsize)"], timeout, 64 * 1024, request
    )
    if not ok:
        return {}
    wanted = []
    out: dict[str, str] = {}
    for rel, line in zip(rels, sizes.decode("utf-8", "replace").splitlines()):
        parts = line.split()
        if len(parts) == 2 and parts[0] == "blob" and parts[1].isdigit() and int(parts[1]) <= base.MAX_CONTENT_BYTES:
            wanted.append(rel)
        elif line.endswith(" missing"):
            out[rel] = ""  # not in HEAD: a file the command created
    if not wanted:
        return out
    request = "".join(f"{head}:{rel}\n" for rel in wanted).encode("utf-8", "surrogateescape")
    raw, ok = _bounded_output(
        ["git", "-C", str(root), "cat-file", "--batch"],
        timeout,
        len(wanted) * (base.MAX_CONTENT_BYTES + 128),
        request,
    )
    if not ok:
        return out
    pos = 0
    for rel in wanted:
        end = raw.find(b"\n", pos)
        if end < 0:
            break
        header = raw[pos:end].split()
        pos = end + 1
        if len(header) != 3 or header[1] != b"blob" or not header[2].isdigit():
            break
        size = int(header[2])
        text = _decode(raw[pos : pos + size])
        pos += size + 1
        if text is not None:
            out[rel] = text
    return out


# --- the daemon side ------------------------------------------------------------


@dataclass
class _Pending:
    snapshot: Snapshot
    binding: Any
    created: float


class ShellWatch:
    """Snapshots waiting for their command to finish, and the files edit
    tools reported recently. One per daemon; all bounded."""

    def __init__(self) -> None:
        self._pending: OrderedDict[tuple[str, ...], _Pending] = OrderedDict()
        self._edits: OrderedDict[tuple[str, str], float] = OrderedDict()
        self._tasks: set[asyncio.Task[None]] = set()
        self.snapshot_timeout = SNAPSHOT_TIMEOUT
        self.after_timeout = AFTER_SNAPSHOT_TIMEOUT

    @staticmethod
    def key(event: NormalizedEvent) -> tuple[str, ...]:
        """Pairs a post_shell with its pre_shell: the tool call id when the
        agent sends one, else the command itself."""
        call = event.call_id or ""
        return (event.agent, event.session_id, event.subagent_id or "", call or "cmd:" + (event.command or ""))

    def note_edit(self, root: Optional[Path], path: str) -> None:
        """A post_edit for `path` (absolute) landed: keep it out of shell
        reports that started before it."""
        if root is None:
            return
        rel = _relative(path, root)
        if rel is None:
            return
        key = (str(root), rel)
        self._edits.pop(key, None)
        self._edits[key] = time.time()
        while len(self._edits) > MAX_NOTED_EDITS:
            self._edits.popitem(last=False)

    def _edited_since(self, root: Path, rel: str, since: float) -> bool:
        at = self._edits.get((str(root), rel))
        return at is not None and at >= since

    def _store(self, key: tuple[str, ...], pending: _Pending) -> None:
        now = time.monotonic()
        for stale in [k for k, p in self._pending.items() if now - p.created > SNAPSHOT_TTL]:
            del self._pending[stale]
        self._pending.pop(key, None)
        self._pending[key] = pending
        while len(self._pending) > MAX_SNAPSHOTS:
            self._pending.popitem(last=False)

    def _take(self, key: tuple[str, ...]) -> Optional[_Pending]:
        pending = self._pending.pop(key, None)
        if pending is None or time.monotonic() - pending.created > SNAPSHOT_TTL:
            return None
        return pending

    @property
    def waiting(self) -> int:
        return len(self._pending)

    async def drain(self) -> None:
        """Wait for reports in flight (tests, shutdown)."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def pre_shell(
        self,
        event: NormalizedEvent,
        binding: RepoBinding,
        root: Path,
        handle: Callable[[NormalizedEvent], Awaitable[EventAck]],
        mode: str,
    ) -> EventAck:
        """Check the likely targets and snapshot the tree, concurrently."""
        rels: list[str] = []
        paths: list[str] = []
        for path in event.files or []:
            if not isinstance(path, str) or not os.path.isabs(path):
                continue
            rel = _relative(path, root)
            if rel is None or not _is_inside(rel) or binding.ignore.matches(rel) or os.path.isdir(path):
                continue
            if rel not in rels:
                rels.append(rel)
                paths.append(path)
        snapshot_task = asyncio.create_task(
            asyncio.to_thread(take_snapshot, root, rels[:MAX_STATS], self.snapshot_timeout)
        )
        acks: list[tuple[dict[str, Any], Any]] = []
        if mode in ("warn", "block") and paths:
            olds = await asyncio.to_thread(lambda: [base.read_text(p) for p in paths[:MAX_CHECKS]])
            checks = [
                handle(
                    event.model_copy(
                        update={
                            "kind": "pre_edit",
                            "file_path": path,
                            "old_content": old,
                            "files": None,
                            "command": None,
                        }
                    )
                )
                for path, old in zip(paths[:MAX_CHECKS], olds)
            ]
            for result in await asyncio.gather(*checks, return_exceptions=True):
                if isinstance(result, EventAck):
                    acks.append(({}, result.model_dump()))
        try:
            snapshot: Optional[Snapshot] = await snapshot_task
        except Exception:  # noqa: BLE001 - a failed snapshot only means no report
            snapshot = None
        if snapshot is not None:
            self._store(self.key(event), _Pending(snapshot, binding, time.monotonic()))
        chosen = base.strictest(acks)
        if chosen is None:
            return EventAck()
        ack = EventAck(**chosen[1])
        if ack.decision == "block" and mode == "warn":
            reason = f"{ack.reason}; {WARN_NOTE}" if ack.reason else WARN_NOTE
            ack = ack.model_copy(update={"decision": "warn", "reason": reason})
        return ack

    def post_shell(
        self,
        event: NormalizedEvent,
        handle: Callable[[NormalizedEvent], Awaitable[EventAck]],
    ) -> EventAck:
        """Answer now; compare and report in the background."""
        pending = self._take(self.key(event))
        if pending is None:
            return EventAck()
        task = asyncio.create_task(self._report(event, pending, handle))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return EventAck()

    async def _report(
        self,
        event: NormalizedEvent,
        pending: _Pending,
        handle: Callable[[NormalizedEvent], Awaitable[EventAck]],
    ) -> None:
        try:
            before = pending.snapshot
            root = before.root
            after = await asyncio.to_thread(take_snapshot, root, list(known_paths(before)), self.after_timeout, False)
            rels = [
                rel
                for rel in changed_files(before, after)
                if _is_inside(rel)
                and not pending.binding.ignore.matches(rel)
                and not self._edited_since(root, rel, before.taken_at)
            ][:MAX_REPORTED]
            if not rels:
                return
            from_git = [r for r in rels if r not in before.contents and r not in before.entries]
            olds = await asyncio.to_thread(head_contents, root, before.head, from_git) if before.complete else {}
            for rel in rels:
                path = os.path.join(root, rel)
                new = await asyncio.to_thread(_read_inside, root, rel)
                old = before.contents.get(rel, olds.get(rel))
                if new is None and os.path.lexists(path):
                    continue  # binary, too big, a symlink or outside the repo: nothing to diff
                await handle(
                    event.model_copy(
                        update={
                            "kind": "post_edit",
                            "file_path": os.path.normpath(path),
                            "old_content": old,
                            "new_content": new if new is not None else "",
                            "files": None,
                            "command": None,
                        }
                    )
                )
        except Exception:  # noqa: BLE001 - reporting is best effort
            return


def _relative(path: str, root: Path) -> Optional[str]:
    # Resolved like daemon.repo_relative_path: /tmp vs /private/tmp on macOS.
    try:
        rel = os.path.relpath(os.path.realpath(path), os.path.realpath(str(root)))
    except (OSError, ValueError):  # another drive
        return None
    return rel.replace(os.sep, "/")
