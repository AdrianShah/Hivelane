"""Ghost merge: rehearse merging teammates' in-flight work before anyone
opens a pull request.

The relay's edit checks catch two people in the same code at the same time.
They miss the merge itself: ada's unpushed edit and raj's uncommitted one
that touch neighbouring lines, or ada changing `connect()`'s parameters while
raj's agent writes a new caller in another file. Both surface only at the
next pull. This module rebuilds each teammate's in-flight changes next to the
local working tree, off the hook path, and says what merging them would do.

What the daemon actually knows about a teammate's work (and uses):

* Their **activity diffs**: one unified diff per agent edit (old -> new
  content, 2 lines of context, at most 60 KB, secrets redacted). Clear text
  in a plain room; inside the AES-GCM blob in an e2e room, which the daemon
  opens with the room key (the relay never sees them). Edits made outside an
  agent hook (a person in their editor), diffs the sender withheld
  (`share_diffs = false`, a sensitive file) or cut short are not there.
* Their branch and HEAD commit (`base_commit`) with each activity.
* Their **pending report** names unpushed files and symbols, never content,
  so it cannot rebuild anything; it is not used here.
* **Remote-tracking branches** already in the local repo. The daemon never
  runs `git fetch` (network and credentials are the user's business), so a
  teammate's pushed branch counts only once something else fetched it.

From that, a round (at most one at a time, every `interval_seconds` at most,
and only when something changed) does, per teammate:

1. **Textual**: for each file their diffs name (at most `max_files`), find a
   base their diffs apply to in order (their HEAD commit if this repo has it,
   the local merge-base with the default remote branch, the local HEAD), and
   three-way merge the result with the local file (`git merge-file`, on
   temporary files). Conflicting hunks are a finding. When their diffs only
   apply on top of the local file, the merge is clean by construction; when
   they apply to nothing (an edit we never saw), the file is "unverified".
2. **Pushed branch**: if their branch exists as a remote-tracking ref, `git
   merge-tree --write-tree` with the local HEAD (objects written to a scratch
   object directory, never the repo's own).
3. **Check** (opt-in): copy the working tree to a scratch directory, overlay
   their rebuilt files, and run the configured command with a timeout. A
   failure counts only if it is caused by the combination: their changes
   alone (on the merge-base) must pass, or fail only the way the local tree
   does; then either output lines naming a project file appear with the
   merge and with neither side alone, or the local tree alone passes.

The user's working tree, index and refs are never written. Results become
warn-level notes on the next edit check of an affected file, a `ghost_merge`
section of `hivelane status`, and the desktop bee's alert.

Everything is bounded: files and bytes copied, diffs kept per teammate,
check timeout (the whole process group is killed), output kept. Any failure
degrades to fewer findings, never an exception on the daemon.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from hivelane import pending as pending_work
from hivelane.config import PROJECT_FILE, ConfigFileError, _read_toml, hivelane_home

ENV_SWITCH = "HIVELANE_GHOST_MERGE"
TABLE = "ghost_merge"
TRUST_FILE = "ghost_merge_trust.json"

GIT_TIMEOUT = 5.0
# How long peers' diffs are kept after their last edit of a file.
KEEP_SECONDS = 8 * 3600.0
MAX_DIFFS_PER_FILE = 200
MAX_TRACKED_FILES = 2000
MAX_STORE_BYTES = 16 * 1024 * 1024
# Teammates whose changes a check is run with, per round (most recent first).
MAX_CHECK_PEERS = 3
# Output of one check kept (its tail), and shown in a note.
MAX_OUTPUT_BYTES = 64 * 1024
# Line comparisons one replay of a teammate's diffs may spend finding where
# their hunks fit, and the largest file a replay may rebuild (as
# _read_local). Teammates' diffs are untrusted: without these a crafted
# chain (many identical lines) makes the search quadratic.
MAX_HUNK_COMPARISONS = 1_000_000
MAX_REBUILT_BYTES = 2 * 1024 * 1024
# Wall-clock time a round spends rebuilding teammates' files; files left
# over are reported unverified.
MAX_ROUND_REBUILD_SECONDS = 10.0
NOTE_OUTPUT_LINES = 3
# The same finding is repeated on a file's edit checks at most this often.
NOTE_REPEAT_SECONDS = 600.0
# Findings older than this are dropped even without a new round.
FINDING_TTL = 4 * 3600.0
SCRATCH_PREFIX = "hivelane-ghost-"
# Without a new diff or local edit, the tree is still re-read this often (an
# edit outside any agent, a commit, a pull).
SIGNATURE_REFRESH = 300.0
# Environment variables never passed to a check (it runs teammates' code).
_SECRET_ENV = re.compile(r"(KEY|TOKEN|SECRET|PASSWORD|PASSPHRASE)", re.I)

_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_PATHISH = re.compile(r"(?:[A-Za-z0-9_.@-]+/)*[A-Za-z0-9_.@-]+\.[A-Za-z0-9]+")
_REF_SAFE = re.compile(r"^[A-Za-z0-9._/-]{1,200}$")


def enabled_by_env() -> bool:
    return os.environ.get(ENV_SWITCH, "1").strip().lower() not in ("0", "false", "no", "off")


# --- settings ---------------------------------------------------------------------


@dataclass(frozen=True)
class GhostSettings:
    """`[ghost_merge]` of a repo's .hivelane.toml."""

    enabled: bool = False
    check: tuple[str, ...] = ()
    timeout_seconds: float = 60.0
    max_files: int = 50
    max_tree_files: int = 5000
    max_tree_mb: float = 256.0
    interval_seconds: float = 60.0
    link: tuple[str, ...] = ()
    check_in_cleartext_rooms: bool = False


def _safe_rel(path: str) -> bool:
    """A repo-relative path that stays inside the repo."""
    if not path or "\0" in path or "\n" in path or path.startswith(("/", "\\")) or ":" in path[:3]:
        return False
    parts = path.replace("\\", "/").split("/")
    return all(part not in ("", ".", "..") for part in parts) and not parts[0].startswith("-")


def parse_settings(data: dict[str, Any], source: str = PROJECT_FILE) -> GhostSettings:
    """GhostSettings from a parsed `[ghost_merge]` table; ConfigFileError
    for a value out of bounds."""
    if not isinstance(data, dict):
        raise ConfigFileError(f"{source}: [{TABLE}] must be a table")

    def number(key: str, low: float, high: float, default: float) -> float:
        value = data.get(key, default)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
            raise ConfigFileError(f"{source}: {TABLE}.{key} must be a number from {low:g} to {high:g}")
        return float(value)

    enabled = data.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ConfigFileError(f"{source}: {TABLE}.enabled must be true or false")
    cleartext = data.get("check_in_cleartext_rooms", False)
    if not isinstance(cleartext, bool):
        raise ConfigFileError(f"{source}: {TABLE}.check_in_cleartext_rooms must be true or false")
    raw = data.get("check", "")
    if isinstance(raw, str):
        try:
            check = tuple(shlex.split(raw, posix=True))
        except ValueError as exc:
            raise ConfigFileError(f"{source}: {TABLE}.check: {exc}") from None
    elif isinstance(raw, list) and all(isinstance(a, str) and a for a in raw):
        check = tuple(raw)
    else:
        raise ConfigFileError(f"{source}: {TABLE}.check must be a command string or a list of arguments")
    link = data.get("link", [])
    if not isinstance(link, list) or not all(isinstance(p, str) and _safe_rel(p.rstrip("/")) for p in link):
        raise ConfigFileError(f"{source}: {TABLE}.link must be a list of repo-relative paths")
    return GhostSettings(
        enabled=enabled,
        check=check,
        timeout_seconds=number("timeout_seconds", 1, 600, 60),
        max_files=int(number("max_files", 1, 500, 50)),
        max_tree_files=int(number("max_tree_files", 1, 200_000, 5000)),
        max_tree_mb=number("max_tree_mb", 1, 4096, 256),
        interval_seconds=number("interval_seconds", 10, 86_400, 60),
        link=tuple(p.rstrip("/") for p in link),
        check_in_cleartext_rooms=cleartext,
    )


def load_settings(root: Path) -> tuple[GhostSettings, Optional[str]]:
    """(settings, problem) for the repo at root; disabled when the file or
    the table is missing, or broken (problem then says why)."""
    path = Path(root) / PROJECT_FILE
    if not path.is_file():
        return GhostSettings(), None
    try:
        table = _read_toml(path).get(TABLE)
        if table is None:
            return GhostSettings(), None
        return parse_settings(table, str(path)), None
    except ConfigFileError as exc:
        return GhostSettings(), str(exc)


# --- trust: a committed command never runs on its own -------------------------------


def _trust_path() -> Path:
    return hivelane_home() / TRUST_FILE


def command_digest(root: Path, argv: Iterable[str]) -> str:
    payload = json.dumps([str(Path(root).resolve()), list(argv)])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _read_trust() -> dict[str, str]:
    try:
        data = json.loads(_trust_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}


def is_trusted(root: Path, argv: Iterable[str]) -> bool:
    argv = list(argv)
    return bool(argv) and _read_trust().get(str(Path(root).resolve())) == command_digest(root, argv)


def set_trust(root: Path, argv: Optional[Iterable[str]]) -> Path:
    """Trust argv as root's check command (None: forget root's). Written
    owner-only, in the personal Hivelane home, never in the repo."""
    trust = _read_trust()
    key = str(Path(root).resolve())
    if argv:
        trust[key] = command_digest(root, argv)
    else:
        trust.pop(key, None)
    path = _trust_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(trust, handle, indent=2, sort_keys=True)
    os.replace(tmp, path)
    return path


# --- unified diffs ------------------------------------------------------------------


@dataclass(frozen=True)
class Hunk:
    old_start: int
    # (" " | "-" | "+", text) in diff order.
    ops: tuple[tuple[str, str], ...]

    @property
    def old(self) -> list[str]:
        return [text for tag, text in self.ops if tag != "+"]


def parse_hunks(diff: str) -> Optional[list[Hunk]]:
    """The hunks of a one-file unified diff, or None when it is cut short,
    malformed or empty. The daemon's diffs are `.strip()`ped, so missing
    trailing context lines are taken to be blank ones."""
    lines = diff.split("\n")
    hunks: list[Hunk] = []
    index = 0
    while index < len(lines) and not lines[index].startswith("@@"):
        index += 1
    while index < len(lines):
        match = _HUNK.match(lines[index])
        if not match:
            if lines[index].strip():
                return None
            index += 1
            continue
        old_count = int(match.group(2)) if match.group(2) is not None else 1
        new_count = int(match.group(4)) if match.group(4) is not None else 1
        index += 1
        ops: list[tuple[str, str]] = []
        old = new = 0
        while index < len(lines) and (old < old_count or new < new_count):
            line = lines[index]
            if line.startswith("@@"):
                break
            index += 1
            tag, text = (line[:1], line[1:]) if line else (" ", "")
            if tag == "\\":
                continue  # "\ No newline at end of file"
            if tag not in (" ", "-", "+"):
                return None
            ops.append((tag, text))
            old += tag != "+"
            new += tag != "-"
        if index >= len(lines):
            # Trailing blank context lines lost to strip().
            while old < old_count and new < new_count:
                ops.append((" ", ""))
                old += 1
                new += 1
        if old != old_count or new != new_count:
            return None
        hunks.append(Hunk(int(match.group(1)), tuple(ops)))
    return hunks or None


def _norm(line: str) -> str:
    return line.rstrip()


def apply_hunks(text: str, hunks: list[Hunk], *, budget: Optional[list[int]] = None) -> Optional[str]:
    """text with hunks applied (each where its old lines match, nearest the
    position it names), or None when one does not fit. Trailing whitespace
    is ignored when matching; context lines keep the target's own text.
    budget ([remaining line comparisons], shared across calls) bounds the
    search: None once it runs out."""
    remaining = budget if budget is not None else [MAX_HUNK_COMPARISONS]
    newline = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines()
    norm = [_norm(line) for line in lines]
    ends_with_newline = text.endswith(("\n", "\r")) or not text
    offset = 0
    floor = 0
    for hunk in hunks:
        want = [_norm(line) for line in hunk.old]
        size = len(want)
        expected = max(0, (hunk.old_start - 1 if size else hunk.old_start) + offset)
        position = None
        if size == 0:
            position = min(max(expected, floor), len(lines))
        else:
            for distance in range(0, len(lines) + 1):
                for candidate in (expected - distance, expected + distance) if distance else (expected,):
                    if candidate < floor or candidate + size > len(lines):
                        continue
                    matched = 0
                    while matched < size and norm[candidate + matched] == want[matched]:
                        matched += 1
                    remaining[0] -= matched + 1
                    if matched == size:
                        position = candidate
                        break
                    if remaining[0] < 0:
                        return None
                if position is not None:
                    break
        if position is None:
            return None
        replacement: list[str] = []
        cursor = position
        for tag, line in hunk.ops:
            if tag == " ":
                replacement.append(lines[cursor])
                cursor += 1
            elif tag == "-":
                cursor += 1
            else:
                replacement.append(line)
        lines[position : position + size] = replacement
        norm[position : position + size] = [_norm(line) for line in replacement]
        offset += len(replacement) - size
        floor = position + len(replacement)
    if not lines:
        return ""
    return newline.join(lines) + (newline if ends_with_newline else "")


def apply_diffs(text: str, diffs: Iterable[str], *, deadline: Optional[float] = None) -> Optional[str]:
    """text with each diff applied in turn, or None when one does not fit,
    the replay exceeds its work budget or the rebuilt file grows past
    MAX_REBUILT_BYTES, or time.monotonic() passes deadline."""
    budget = [MAX_HUNK_COMPARISONS]
    for diff in diffs:
        if deadline is not None and time.monotonic() > deadline:
            return None
        hunks = parse_hunks(diff)
        if hunks is None:
            return None
        result = apply_hunks(text, hunks, budget=budget)
        if result is None or len(result.encode("utf-8")) > MAX_REBUILT_BYTES:
            return None
        text = result
    return text


# --- teammates' diffs ------------------------------------------------------------------


@dataclass
class _Chain:
    """One teammate's diffs of one file, oldest first."""

    diffs: list[str] = field(default_factory=list)
    # Their HEAD commit when the first kept diff was made.
    base_commit: str = ""
    last_at: float = 0.0
    # A diff was withheld or cut: what came before is unknown.
    opaque: bool = False
    seen: set[str] = field(default_factory=set)

    def size(self) -> int:
        return sum(len(d) for d in self.diffs)


@dataclass
class _Peer:
    branch: str = ""
    base_commit: str = ""
    last_at: float = 0.0
    files: dict[str, _Chain] = field(default_factory=dict)


def person_of(user_id: str, known: Iterable[str]) -> str:
    """The relay name of whoever's working tree user_id edits: an agent lane
    `ada-codex` belongs to `ada` when `ada` is in the room too."""
    best = user_id
    for name in known:
        if name and len(name) < len(best) and user_id.startswith(name + "-"):
            best = name
    return best


class PeerStore:
    """Teammates' recent diffs, per local repo id and person. Thread-safe;
    bounded per file, in tracked files and in bytes."""

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._repos: dict[str, dict[str, _Peer]] = {}
        self._names: dict[str, set[str]] = {}
        self._version: dict[str, int] = {}

    def version(self, repo_id: str) -> int:
        return self._version.get(repo_id, 0)

    def record(
        self,
        repo_id: str,
        user_id: str,
        changes: Iterable[dict[str, Any]],
        *,
        at: Optional[float] = None,
        branch: str = "",
        base_commit: str = "",
    ) -> bool:
        """Remember an activity's diffs. True when anything was new."""
        at = self._clock() if at is None else float(at)
        changed = False
        with self._lock:
            names = self._names.setdefault(repo_id, set())
            names.add(user_id)
            person = person_of(user_id, names)
            peers = self._repos.setdefault(repo_id, {})
            peer = peers.setdefault(person, _Peer())
            peer.last_at = max(peer.last_at, at)
            if branch and not branch.startswith("h:"):
                peer.branch = branch
            if base_commit and re.fullmatch(r"[0-9a-f]{7,64}", base_commit):
                peer.base_commit = base_commit
            for change in changes:
                path = str(change.get("file_path") or "")
                if not _safe_rel(path):
                    continue
                diff = str(change.get("diff") or "")
                chain = peer.files.setdefault(path, _Chain(base_commit=peer.base_commit))
                key = hashlib.blake2b(f"{at}\0{user_id}\0{diff}".encode("utf-8", "replace"), digest_size=16).hexdigest()
                if key in chain.seen:
                    continue  # the same activity, heard on another lane
                chain.seen.add(key)
                chain.last_at = max(chain.last_at, at)
                changed = True
                if not diff or parse_hunks(diff) is None:
                    # Withheld or cut short: start over from the unknown.
                    chain.diffs.clear()
                    chain.opaque = True
                    chain.base_commit = peer.base_commit
                    continue
                if not chain.diffs:
                    chain.base_commit = peer.base_commit
                chain.diffs.append(diff)
                if len(chain.diffs) > MAX_DIFFS_PER_FILE:
                    del chain.diffs[0]
                    chain.opaque = True
            if changed:
                self._version[repo_id] = self._version.get(repo_id, 0) + 1
            self._prune_locked()
        return changed

    def _prune_locked(self) -> None:
        now = self._clock()
        entries: list[tuple[float, str, str, str]] = []
        for repo_id, peers in self._repos.items():
            for person, peer in list(peers.items()):
                for path, chain in list(peer.files.items()):
                    if now - chain.last_at > KEEP_SECONDS:
                        del peer.files[path]
                    else:
                        entries.append((chain.last_at, repo_id, person, path))
                if not peer.files:
                    del peers[person]
        entries.sort()
        total = sum(self._repos[r][p].files[f].size() for _, r, p, f in entries)
        while entries and (len(entries) > MAX_TRACKED_FILES or total > MAX_STORE_BYTES):
            _, repo_id, person, path = entries.pop(0)
            chain = self._repos[repo_id][person].files.pop(path)
            total -= chain.size()

    def snapshot(self, repo_id: str, exclude: Iterable[str] = ()) -> list[tuple[str, _Peer]]:
        """(person, copy) per teammate in repo_id, most recent first; names
        in exclude (this machine's own lanes) and their lanes left out."""
        skip = set(exclude)
        with self._lock:
            self._prune_locked()
            out = []
            for person, peer in self._repos.get(repo_id, {}).items():
                if person in skip or any(person.startswith(name + "-") for name in skip if name):
                    continue
                copy = _Peer(
                    peer.branch,
                    peer.base_commit,
                    peer.last_at,
                    {path: _Chain(list(c.diffs), c.base_commit, c.last_at, c.opaque) for path, c in peer.files.items()},
                )
                out.append((person, copy))
        out.sort(key=lambda item: -item[1].last_at)
        return out


# --- git helpers -----------------------------------------------------------------------


def _git(
    root: Path, *args: str, timeout: float = GIT_TIMEOUT, env: Optional[dict[str, str]] = None
) -> subprocess.CompletedProcess[bytes] | None:
    try:
        return subprocess.run(
            ["git", "-C", str(root), "-c", "core.quotePath=false", *args],
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
            env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _out(root: Path, *args: str) -> str:
    result = _git(root, *args)
    if result is None or result.returncode != 0:
        return ""
    return result.stdout.decode("utf-8", "replace").strip()


def read_blobs(root: Path, rev: str, paths: Iterable[str]) -> dict[str, Optional[bytes]]:
    """path -> its content at rev (None when it does not exist there), in one
    `git cat-file --batch` call."""
    wanted = [p for p in dict.fromkeys(paths) if "\n" not in p]
    if not rev or not wanted:
        return {}
    request = "".join(f"{rev}:{p}\n" for p in wanted).encode("utf-8")
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "cat-file", "--batch"],
            input=request,
            capture_output=True,
            timeout=GIT_TIMEOUT * 2,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    if result.returncode != 0:
        return {}
    data = result.stdout
    out: dict[str, Optional[bytes]] = {}
    pos = 0
    for path in wanted:
        end = data.find(b"\n", pos)
        if end < 0:
            break
        header = data[pos:end].split(b" ")
        pos = end + 1
        if len(header) == 3 and header[1] == b"blob":
            size = int(header[2])
            out[path] = data[pos : pos + size]
            pos += size + 1
        else:
            out[path] = None
    return out


def _decode(data: Optional[bytes]) -> Optional[str]:
    if data is None or b"\0" in data[:8192]:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _read_local(root: Path, rel: str) -> Optional[str]:
    """The working-tree file as text; "" when absent; None when binary."""
    path = root / rel
    try:
        if path.is_symlink() or not path.is_file():
            return "" if not path.exists() else None
        if path.stat().st_size > 2 * 1024 * 1024:
            return None
        return _decode(path.read_bytes())
    except OSError:
        return None


def merge_file(ours: str, base: str, theirs: str, peer: str) -> tuple[str, int]:
    """(merged text, conflict count) of a three-way merge, `git merge-file`
    on temporary files (no repo involved). Count -1 when git failed.

    All three sides are merged with LF line endings and the result gets
    ours' endings back. With core.autocrlf the working tree has CRLF while
    git's blobs, and so base and theirs, have LF: merged as they are, every
    line would differ by its \r and the whole file would conflict."""
    crlf = "\r\n" in ours
    sides = tuple(text.replace("\r\n", "\n") for text in (ours, base, theirs))
    with tempfile.TemporaryDirectory(prefix=SCRATCH_PREFIX) as tmp:
        files = []
        for name, text in zip(("ours", "base", "theirs"), sides):
            path = Path(tmp) / name
            path.write_bytes(text.encode("utf-8"))
            files.append(str(path))
        try:
            result = subprocess.run(
                ["git", "merge-file", "-p", "-q", "-L", "yours", "-L", "base", "-L", peer, *files],
                capture_output=True,
                stdin=subprocess.DEVNULL,
                timeout=GIT_TIMEOUT,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, subprocess.SubprocessError):
            return ours, -1
    if result.returncode < 0 or result.returncode > 127:
        return ours, -1
    merged = result.stdout.decode("utf-8", "replace")
    if crlf:
        merged = merged.replace("\n", "\r\n")
    return merged, result.returncode


def remote_branch_conflicts(root: Path, branch: str, scratch: Path) -> Optional[list[str]]:
    """Files that conflict when the remote-tracking copy of a teammate's
    branch is merged into HEAD (`git merge-tree`), [] when it merges
    cleanly, None when it cannot tell (no such ref, already merged, git too
    old). New objects go to a scratch object directory."""
    if not branch or not _REF_SAFE.match(branch) or branch.startswith("-") or ".." in branch:
        return None
    refs = _out(root, "for-each-ref", "--format=%(refname)", "refs/remotes/")
    ref = next((r for r in refs.splitlines() if r.endswith("/" + branch) and r.count("/") == 3 + branch.count("/")), "")
    if not ref:
        return None
    ancestor = _git(root, "merge-base", "--is-ancestor", ref, "HEAD")
    if ancestor is None or ancestor.returncode == 0:
        return None  # already in HEAD
    objects = _out(root, "rev-parse", "--path-format=absolute", "--git-path", "objects")
    if not objects:
        return None
    store = scratch / "objects"
    store.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "GIT_OBJECT_DIRECTORY": str(store), "GIT_ALTERNATE_OBJECT_DIRECTORIES": objects}
    result = _git(root, "merge-tree", "--write-tree", "--name-only", "--no-messages", "HEAD", ref, env=env)
    if result is None or result.returncode not in (0, 1):
        return None
    if result.returncode == 0:
        return []
    lines = result.stdout.decode("utf-8", "replace").splitlines()[1:]
    return [line for line in lines if line]


# --- the check ----------------------------------------------------------------------------


@dataclass(frozen=True)
class CheckRun:
    returncode: Optional[int]  # None: timed out (or could not start)
    output: str
    seconds: float

    @property
    def passed(self) -> bool:
        return self.returncode == 0


def _check_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not _SECRET_ENV.search(k)}
    env[ENV_SWITCH + "_RUN"] = "1"
    return env


def run_check(argv: tuple[str, ...], cwd: Path, timeout: float) -> CheckRun:
    """Run argv in cwd (no shell) with a hard timeout: the whole process
    group is killed when it runs over. Output (stdout and stderr together)
    goes to a file, its tail kept."""
    started = time.monotonic()
    with tempfile.TemporaryFile() as sink:
        try:
            proc = subprocess.Popen(
                list(argv),
                cwd=str(cwd),
                stdin=subprocess.DEVNULL,
                stdout=sink,
                stderr=subprocess.STDOUT,
                env=_check_env(),
                start_new_session=sys.platform != "win32",
                creationflags=(
                    getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                ),
            )
        except (OSError, ValueError) as exc:
            return CheckRun(None, f"could not start {argv[0]}: {exc}", 0.0)
        if sys.platform != "win32":
            try:
                os.setpriority(os.PRIO_PROCESS, proc.pid, 10)
            except (OSError, AttributeError):
                # Lowering the check's priority is a courtesy; it still runs,
                # bounded by its timeout, if the OS refuses.
                pass
        try:
            code: Optional[int] = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            code = None
            _kill(proc)
        if sys.platform != "win32":
            # Anything it left behind in its group goes too.
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (OSError, AttributeError):
                # Usually ESRCH: the group already exited, nothing left to kill.
                pass
        sink.seek(0, os.SEEK_END)
        size = sink.tell()
        sink.seek(max(0, size - MAX_OUTPUT_BYTES))
        output = sink.read().decode("utf-8", "replace")
    return CheckRun(code, output, time.monotonic() - started)


def _kill(proc: subprocess.Popen[bytes]) -> None:
    try:
        if sys.platform != "win32":
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except (OSError, AttributeError):
        # The process (or its group) is already gone.
        pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        # SIGKILL was sent; a process stuck in the kernel is reaped later. The
        # round must not hang on it.
        pass


def tree_files(root: Path) -> list[str]:
    """Tracked plus untracked, not ignored, files of the working tree."""
    result = _git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard", timeout=GIT_TIMEOUT * 2)
    if result is None or result.returncode != 0:
        return []
    return list(dict.fromkeys(p for p in result.stdout.decode("utf-8", "replace").split("\0") if p))


class ScratchTree:
    """A copy of the working tree in a temporary directory, to overlay
    teammates' files on and run the check in; removed on close."""

    def __init__(self, root: Path, files: list[str], links: Iterable[str], parent: Optional[Path] = None) -> None:
        self.root = root
        self.path = Path(tempfile.mkdtemp(prefix=SCRATCH_PREFIX, dir=str(parent) if parent else None))
        self.files = set()
        self._saved: dict[str, Optional[bytes]] = {}
        try:
            for rel in files:
                source = root / rel
                target = self.path / rel
                if source.is_symlink():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    os.symlink(os.readlink(source), target)
                elif source.is_file():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source, target)
                else:
                    continue
                self.files.add(rel)
            for rel in links:
                source = root / rel
                target = self.path / rel
                if source.exists() and not target.exists():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    os.symlink(source, target, target_is_directory=source.is_dir())
        except Exception:
            self.close()
            raise

    def _target(self, rel: str) -> Optional[Path]:
        if not _safe_rel(rel):
            return None
        target = (self.path / rel).resolve()
        try:
            target.relative_to(self.path.resolve())
        except ValueError:
            return None
        return target

    def put(self, rel: str, content: Optional[str]) -> None:
        """Write (None: delete) rel, remembering what was there."""
        target = self._target(rel)
        if target is None:
            return
        if rel not in self._saved:
            try:
                self._saved[rel] = target.read_bytes() if target.is_file() else None
            except OSError:
                self._saved[rel] = None
        if content is None:
            try:
                target.unlink()
            except OSError:
                # Already absent, which is the state we wanted.
                pass
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.is_symlink():
            target.unlink()
        target.write_bytes(content.encode("utf-8"))

    def restore(self) -> None:
        for rel, data in self._saved.items():
            target = self._target(rel)
            if target is None:
                continue
            try:
                if data is None:
                    if target.exists():
                        target.unlink()
                else:
                    target.write_bytes(data)
            except OSError:
                # Best effort: this is the throwaway scratch copy, never the
                # user's tree, and the next round rebuilds it.
                pass
        self._saved.clear()

    def clean_output(self, text: str) -> str:
        prefixes = {
            str(self.path) + os.sep,
            str(self.path.resolve()) + os.sep,
            str(self.path),
            str(self.path.resolve()),
        }
        for prefix in sorted(prefixes, key=len, reverse=True):
            text = text.replace(prefix, "")
        return text

    def close(self) -> None:
        shutil.rmtree(self.path, ignore_errors=True)


def sweep_stale_scratch(max_age: float = 3600.0) -> None:
    """Remove scratch directories a crashed daemon left behind."""
    now = time.time()
    try:
        entries = list(Path(tempfile.gettempdir()).glob(SCRATCH_PREFIX + "*"))
    except OSError:
        return
    for entry in entries:
        try:
            if entry.is_dir() and now - entry.stat().st_mtime > max_age:
                shutil.rmtree(entry, ignore_errors=True)
        except OSError:
            continue


def _output_paths(output: str, known: set[str]) -> set[str]:
    return {token.removeprefix("./") for token in _PATHISH.findall(output) if token.removeprefix("./") in known}


def _path_lines(output: str, known: set[str]) -> set[str]:
    """Output lines that name a project file (timings and summaries vary from
    run to run; lines about a file are what a merge can add)."""
    return {line.strip() for line in output.splitlines() if _output_paths(line, known)}


# --- findings and rounds ----------------------------------------------------------------


@dataclass(frozen=True)
class Finding:
    kind: str  # "textual", "branch" or "check"
    peer: str
    files: tuple[str, ...]
    detail: str
    at: float

    def key(self) -> str:
        return hashlib.sha1(f"{self.kind}\0{self.peer}\0{self.files}\0{self.detail}".encode()).hexdigest()[:16]

    def describe(self) -> dict[str, Any]:
        return {"kind": self.kind, "peer": self.peer, "files": list(self.files), "detail": self.detail, "at": self.at}


def _plural(count: int, word: str) -> str:
    return f"{count} {word}{'' if count == 1 else 's'}"


def note_text(finding: Finding, rel: str) -> str:
    if finding.kind == "textual":
        return (
            f"ghost merge: your {rel} and {finding.peer}'s in-flight edits to it conflict "
            f"({finding.detail}); coordinate before you go further"
        )
    if finding.kind == "branch":
        return (
            f"ghost merge: {finding.peer}'s pushed branch {finding.detail} conflicts with your "
            f"HEAD in {rel}; coordinate before you go further"
        )
    return (
        f"ghost merge: with {finding.peer}'s in-flight changes merged in, the check fails "
        f"({finding.detail}), though it passes for each side alone"
    )


@dataclass
class RepoState:
    findings: list[Finding] = field(default_factory=list)
    unverified: list[tuple[str, str]] = field(default_factory=list)
    last_round: float = 0.0
    last_monotonic: float = -1e18
    signature: str = ""
    check: str = ""
    problem: Optional[str] = None
    baseline: Optional[tuple[str, CheckRun]] = None
    inputs: tuple[int, int] = (-1, -1)
    last_signature: float = -1e18


class GhostMerge:
    """The daemon's ghost-merge engine: one per daemon, every repo."""

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self.clock = clock
        self.store = PeerStore(clock)
        self._states: dict[str, RepoState] = {}
        self._settings: dict[Path, tuple[tuple[int, int], GhostSettings, Optional[str]]] = {}
        self._enabled: set[str] = set()
        self._notes_shown: OrderedDict[tuple[str, str, str], float] = OrderedDict()
        self._round_lock = threading.Lock()
        self._lock = threading.Lock()
        self.local_changes = 0

    # --- inputs ---

    def settings_for(self, root: Path) -> tuple[GhostSettings, Optional[str]]:
        path = Path(root) / PROJECT_FILE
        try:
            stat = path.stat()
            stamp = (stat.st_mtime_ns, stat.st_size)
        except OSError:
            stamp = (0, 0)
        cached = self._settings.get(Path(root))
        if cached is not None and cached[0] == stamp:
            return cached[1], cached[2]
        settings, problem = load_settings(root)
        self._settings[Path(root)] = (stamp, settings, problem)
        return settings, problem

    def set_enabled(self, repo_id: str, enabled: bool) -> None:
        if enabled:
            self._enabled.add(repo_id)
        else:
            self._enabled.discard(repo_id)

    def record(self, repo_id: str, event: dict[str, Any]) -> None:
        """A teammate's activity_update (opened, in an e2e room)."""
        if repo_id not in self._enabled:
            return
        user_id = event.get("user_id")
        changes = event.get("changes")
        if not isinstance(user_id, str) or not isinstance(changes, list):
            return
        at = event.get("timestamp")
        self.store.record(
            repo_id,
            user_id,
            [c for c in changes if isinstance(c, dict)],
            at=float(at) if isinstance(at, (int, float)) else None,
            branch=str(event.get("branch") or ""),
            base_commit=str(event.get("base_commit") or ""),
        )

    def local_edit(self) -> None:
        self.local_changes += 1

    # --- outputs ---

    def note_for(self, repo_id: str, rel: str) -> Optional[str]:
        """Warn text for an edit check of rel, each finding at most once per
        NOTE_REPEAT_SECONDS per file."""
        state = self._states.get(repo_id)
        if state is None or not state.findings:
            return None
        now = self.clock()
        notes = []
        with self._lock:
            for finding in state.findings:
                if rel not in finding.files or now - finding.at > FINDING_TTL:
                    continue
                key = (repo_id, rel, finding.key())
                shown = self._notes_shown.get(key)
                if shown is not None and now - shown < NOTE_REPEAT_SECONDS:
                    continue
                self._notes_shown[key] = now
                while len(self._notes_shown) > 2048:
                    self._notes_shown.popitem(last=False)
                notes.append(note_text(finding, rel))
                if len(notes) >= 2:
                    break
        return "; ".join(notes) if notes else None

    def status_for(self, repo_id: str, root: Optional[Path]) -> Optional[dict[str, Any]]:
        if root is None:
            return None
        settings, problem = self.settings_for(root)
        if not settings.enabled and not problem:
            return None
        state = self._states.get(repo_id) or RepoState()
        if not settings.check:
            check = "none"
        elif not is_trusted(root, settings.check):
            check = "untrusted"
        else:
            check = "trusted"
        now = self.clock()
        return {
            "enabled": settings.enabled and enabled_by_env(),
            "problem": problem or state.problem,
            "check": check,
            "check_command": shlex.join(settings.check) if settings.check else "",
            "check_state": state.check,
            "last_round": state.last_round or None,
            "findings": [f.describe() for f in state.findings if now - f.at <= FINDING_TTL],
            "unverified": [{"peer": p, "file": f} for p, f in state.unverified[:20]],
        }

    def findings(self, repo_id: str) -> list[Finding]:
        state = self._states.get(repo_id)
        return list(state.findings) if state else []

    # --- rounds ---

    def _signature(self, root: Path, repo_id: str, peers: list[tuple[str, _Peer]]) -> str:
        digest = hashlib.sha256()
        digest.update(str(self.store.version(repo_id)).encode())
        digest.update(_out(root, "rev-parse", "HEAD").encode())
        status = _git(root, "status", "--porcelain=v1", "-z", "--untracked-files=normal")
        raw = status.stdout if status is not None and status.returncode == 0 else b""
        digest.update(raw)
        for path in pending_work.parse_status(raw.decode("utf-8", "replace"))[:5000]:
            try:
                stat = (root / path).stat()
                digest.update(f"{path}\0{stat.st_mtime_ns}\0{stat.st_size}".encode())
            except OSError:
                digest.update(path.encode())
        digest.update(str(sorted(p for p, _ in peers)).encode())
        return digest.hexdigest()

    def run_if_due(
        self,
        root: Path,
        repo_id: str,
        *,
        exclude: Iterable[str] = (),
        e2e: bool = False,
        force: bool = False,
    ) -> Optional[list[Finding]]:
        """Run a round for the repo when it is enabled, due and something
        changed; the new findings (not seen in the previous round), or None
        when no round ran. Blocking: call it from a worker thread."""
        settings, problem = self.settings_for(root)
        enabled = settings.enabled and enabled_by_env()
        self.set_enabled(repo_id, enabled)
        state = self._states.setdefault(repo_id, RepoState())
        state.problem = problem
        if not enabled:
            state.findings = []
            return None
        now_mono = time.monotonic()
        if not force and now_mono - state.last_monotonic < settings.interval_seconds:
            return None
        if not self._round_lock.acquire(blocking=False):
            return None
        try:
            peers = self.store.snapshot(repo_id, exclude)
            if not peers:
                state.findings, state.unverified = [], []
                return None
            inputs = (self.store.version(repo_id), self.local_changes)
            if not force and inputs == state.inputs and now_mono - state.last_signature < SIGNATURE_REFRESH:
                return None  # nothing heard or edited here: skip even the git status
            state.inputs, state.last_signature = inputs, now_mono
            signature = self._signature(root, repo_id, peers)
            if not force and signature == state.signature:
                return None
            state.last_monotonic = now_mono
            state.signature = signature
            before = {f.key() for f in state.findings}
            findings = self._round(root, state, settings, peers, e2e)
            state.findings = findings
            state.last_round = self.clock()
            return [f for f in findings if f.key() not in before]
        finally:
            self._round_lock.release()

    def _round(
        self,
        root: Path,
        state: RepoState,
        settings: GhostSettings,
        peers: list[tuple[str, _Peer]],
        e2e: bool,
    ) -> list[Finding]:
        now = self.clock()
        base_ref, _ = pending_work.find_base(root)
        merge_base = _out(root, "merge-base", "HEAD", base_ref) if base_ref else ""
        head = _out(root, "rev-parse", "HEAD")
        findings: list[Finding] = []
        unverified: list[tuple[str, str]] = []
        rebuilt: dict[str, dict[str, str]] = {}
        budget = settings.max_files
        rebuild_deadline = time.monotonic() + MAX_ROUND_REBUILD_SECONDS
        blob_cache: dict[tuple[str, str], Optional[str]] = {}

        def blob(rev: str, path: str) -> Optional[str]:
            key = (rev, path)
            if key not in blob_cache:
                blob_cache[key] = _decode(read_blobs(root, rev, [path]).get(path))
            return blob_cache[key]

        for person, peer in peers:
            files = sorted(peer.files.items(), key=lambda item: -item[1].last_at)
            theirs_files: dict[str, str] = {}
            for path, chain in files:
                if budget <= 0:
                    break
                if not chain.diffs:
                    unverified.append((person, path))
                    continue
                budget -= 1
                if time.monotonic() > rebuild_deadline:
                    unverified.append((person, path))
                    continue
                ours = _read_local(root, path)
                if ours is None:
                    continue  # binary or too big
                result = self._rebuild(root, path, chain, ours, merge_base, head, blob, rebuild_deadline)
                if result is None:
                    unverified.append((person, path))
                    continue
                base_text, theirs = result
                theirs_files[path] = theirs
                if base_text is None or ours == base_text or ours == theirs:
                    continue  # applies on top of yours, or you never changed it
                merged, conflicts = merge_file(ours, base_text, theirs, person)
                if conflicts > 0:
                    findings.append(Finding("textual", person, (path,), _plural(conflicts, "conflicting hunk"), now))
                    theirs_files.pop(path, None)  # markers would break the check
                elif conflicts == 0:
                    theirs_files[path] = merged
            rebuilt[person] = theirs_files

        scratch_parent = Path(tempfile.mkdtemp(prefix=SCRATCH_PREFIX))
        try:
            for person, peer in peers:
                conflicted = remote_branch_conflicts(root, peer.branch, scratch_parent) if peer.branch else None
                if conflicted:
                    findings.append(Finding("branch", person, tuple(conflicted[:50]), peer.branch, now))
            state.check = ""
            if settings.check:
                findings.extend(self._checks(root, state, settings, peers, rebuilt, merge_base or head, e2e, now))
        finally:
            shutil.rmtree(scratch_parent, ignore_errors=True)
        state.unverified = unverified
        return findings

    @staticmethod
    def _rebuild(
        root: Path,
        path: str,
        chain: _Chain,
        ours: str,
        merge_base: str,
        head: str,
        blob: Callable[[str, str], Optional[str]],
        deadline: Optional[float] = None,
    ) -> Optional[tuple[Optional[str], str]]:
        """(base, their file) for a chain: the first base their diffs apply
        to in order. Base None: they applied on top of the local file."""
        candidates: list[str] = []
        if chain.base_commit and not chain.opaque:
            ok = _git(root, "cat-file", "-e", f"{chain.base_commit}^{{commit}}")
            if ok is not None and ok.returncode == 0:
                candidates.append(chain.base_commit)
        for rev in (merge_base, head):
            if rev and rev not in candidates:
                candidates.append(rev)
        for rev in candidates:
            base = blob(rev, path)
            if base is None:
                base = ""  # a file their chain may have created
            theirs = apply_diffs(base, chain.diffs, deadline=deadline)
            if theirs is not None:
                return base, theirs
        theirs = apply_diffs(ours, chain.diffs, deadline=deadline)
        if theirs is not None:
            return None, theirs
        return None

    def _checks(
        self,
        root: Path,
        state: RepoState,
        settings: GhostSettings,
        peers: list[tuple[str, _Peer]],
        rebuilt: dict[str, dict[str, str]],
        base_rev: str,
        e2e: bool,
        now: float,
    ) -> list[Finding]:
        if not is_trusted(root, settings.check):
            state.check = "skipped: the check command is not trusted yet (`hivelane ghost-merge trust`)"
            return []
        if not e2e and not settings.check_in_cleartext_rooms:
            state.check = (
                "skipped: a plain-text room's relay could alter teammates' diffs "
                "(set check_in_cleartext_rooms = true to run it anyway)"
            )
            return []
        candidates = [(person, rebuilt[person]) for person, _ in peers if rebuilt.get(person)][:MAX_CHECK_PEERS]
        if not candidates:
            state.check = "nothing to check"
            return []
        files = tree_files(root)
        if len(files) > settings.max_tree_files:
            state.check = f"skipped: {len(files)} files is over max_tree_files ({settings.max_tree_files})"
            return []
        total = 0
        for rel in files:
            try:
                total += (root / rel).lstat().st_size
            except OSError:
                continue
        if total > settings.max_tree_mb * 1024 * 1024:
            state.check = f"skipped: the tree is over max_tree_mb ({settings.max_tree_mb:g} MB)"
            return []
        try:
            tree = ScratchTree(root, files, settings.link)
        except OSError as exc:
            state.check = f"skipped: could not copy the tree ({exc})"
            return []
        findings: list[Finding] = []
        states: list[str] = []
        try:
            known = set(tree.files)
            for _, theirs in candidates:
                known.update(theirs)

            def run() -> CheckRun:
                result = run_check(settings.check, tree.path, settings.timeout_seconds)
                return CheckRun(result.returncode, tree.clean_output(result.output), result.seconds)

            ours_signature = state.signature + "|" + "".join(sorted(settings.check))
            for person, theirs in candidates:
                for rel, content in theirs.items():
                    tree.put(rel, content)
                merged = run()
                tree.restore()
                if merged.returncode is None:
                    states.append(f"{person}: timed out after {settings.timeout_seconds:g}s")
                    continue
                if merged.passed:
                    states.append(f"{person}: passed")
                    continue
                if state.baseline is not None and state.baseline[0] == ours_signature:
                    ours_run = state.baseline[1]
                else:
                    ours_run = run()
                    state.baseline = (ours_signature, ours_run)
                if ours_run.returncode is None:
                    states.append(f"{person}: your tree alone timed out")
                    continue
                new_lines = _path_lines(merged.output, known) - _path_lines(ours_run.output, known)
                if new_lines or ours_run.passed:
                    theirs_run = self._theirs_alone(root, tree, theirs, base_rev, run)
                    tree.restore()
                    if theirs_run.returncode is None:
                        states.append(f"{person}: their changes alone timed out")
                        continue
                    theirs_lines = _path_lines(theirs_run.output, known)
                    # Their work failing on its own (a half-written edit) says
                    # nothing reliable about the merge, unless all it reports
                    # also fails in your tree (pre-existing errors).
                    theirs_sound = theirs_run.passed or (
                        not ours_run.passed and theirs_lines <= _path_lines(ours_run.output, known)
                    )
                    new_lines -= theirs_lines
                    caused = theirs_sound and (bool(new_lines) or ours_run.passed)
                    if caused:
                        shown = (
                            sorted(new_lines)[:NOTE_OUTPUT_LINES]
                            or merged.output.strip().splitlines()[-NOTE_OUTPUT_LINES:]
                        )
                        named = _output_paths("\n".join(new_lines), known) if new_lines else set()
                        affected = tuple(sorted(named or (set(theirs) | _local_changed(root, base_rev))))[:50]
                        detail = " | ".join(line[:200] for line in shown)
                        findings.append(Finding("check", person, affected, detail, now))
                        states.append(f"{person}: fails only when merged")
                        continue
                states.append(f"{person}: fails, but not because of the merge")
        finally:
            tree.close()
        state.check = "; ".join(states)
        return findings

    @staticmethod
    def _theirs_alone(
        root: Path, tree: ScratchTree, theirs: dict[str, str], base_rev: str, run: Callable[[], CheckRun]
    ) -> CheckRun:
        """The check with the local changes taken back to base_rev and the
        teammate's files laid over it."""
        local = sorted(_local_changed(root, base_rev))
        blobs = read_blobs(root, base_rev, local) if base_rev else {}
        for rel in local:
            if rel in theirs:
                continue
            data = blobs.get(rel)
            text = _decode(data) if data is not None else None
            if data is not None and text is None:
                continue  # binary: leave the local copy
            tree.put(rel, text)
        for rel, content in theirs.items():
            tree.put(rel, content)
        return run()


def _local_changed(root: Path, base_rev: str) -> set[str]:
    """Files the local tree changed since base_rev, untracked ones included."""
    changed: set[str] = set()
    if base_rev:
        changed.update(p for p in _out(root, "diff", "--name-only", "--no-renames", base_rev).splitlines() if p)
    changed.update(p for p in _out(root, "ls-files", "--others", "--exclude-standard").splitlines() if p)
    return changed


def log(message: str) -> None:
    print(f"hivelane: ghost merge: {message}", file=sys.stderr)


def trust_command(root: Path, revoke: bool = False) -> str:
    """`hivelane ghost-merge trust`: approve (or forget) the repo's check
    command, exactly as its .hivelane.toml now says it. Raises ValueError
    when there is nothing to approve."""
    root = Path(root)
    if revoke:
        set_trust(root, None)
        return f"ghost merge: {root} has no trusted check command now"
    settings, problem = load_settings(root)
    if problem:
        raise ValueError(problem)
    if not settings.check:
        raise ValueError(f"{root / PROJECT_FILE} sets no [{TABLE}] check command")
    path = set_trust(root, settings.check)
    note = "" if settings.enabled else f" (ghost merge is still off: set enabled = true in [{TABLE}])"
    return (
        f"ghost merge: trusted `{shlex.join(settings.check)}` for {root}{note}.\n"
        f"It will run on a scratch copy of your tree with teammates' in-flight changes laid over it, "
        f"so it runs their unreviewed code; a changed command needs trusting again. Recorded in {path}."
    )
