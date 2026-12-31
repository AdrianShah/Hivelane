"""The Hivelane daemon: one asyncio process per machine that is both a relay
room member for every repo it coordinates and a loopback HTTP endpoint for the
agent hooks running in those repos.

Each repo, keyed by its root path, is bound to a RoomConnection: one WebSocket
to one relay room under one display name. Hooks only report their cwd, so the
HTTP side routes every event to the repo containing that cwd, registering a
repo on first sight when it carries a `.hivelane.toml`.

`Daemon(room, name)` is the single-room form behind `hivelane join`: one
connection that every event falls through to whatever its cwd, as before
there was more than one repo to serve. `Daemon()` is the per-machine form
behind `hivelane serve` / the background service.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import difflib
import functools
import getpass
import hashlib
import hmac
import json
import os
import random
import re
import signal
import subprocess
import sys
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Literal, Optional, Sequence
from urllib.parse import urlsplit

import uvicorn
import websockets
from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, Field, ValidationError
from websockets.asyncio.client import connect as ws_connect

from hivelane import __version__, areas, auth, crypto, desktop, gitinfo, redact, symbols
from hivelane import ghost_merge
from hivelane import pending as pending_work
from hivelane import provenance
from hivelane.adapters import base as adapter_base
from hivelane.depgraph import DepTracker
from hivelane.config import (
    DEFAULT_SHELL_EDITS,
    PROJECT_FILE,
    SHELL_EDIT_MODES,
    ConfigFileError,
    HivelaneConfig,
    load_config,
    room_of_checkout,
    room_key_env_name,
    transport_problem,
    unconfirmed_project_optouts,
)
from hivelane.events import EventAck, NormalizedEvent
from hivelane import merge_order as merge_order_view
from hivelane.outcome_book import OutcomeBook
from hivelane.hook_wait import while_connected
from hivelane.plan_memory import PlanMemory
from hivelane.plan_tasks import PlanTasks
from hivelane.shell_watch import ShellWatch
from hivelane import exploration as explore_mod
from hivelane.text_budget import TextBudget
from hivelane.negotiate import NegotiationInbox
from hivelane.protocol import (
    AGENT_KINDS,
    E2E_MAX_CHARS,
    PROTOCOL_VERSION,
    ActivityMessage,
    AgentKind,
    EditCheckRequest,
    EditCheckResponse,
    FileChange,
    FileRequest,
    IntentMessage,
    JoinDecision,
    JoinMessage,
    MemberUpdate,
    MergeOrder,
    MergeOrderRequest,
    PeerTouch,
    PendingChanges,
    PendingFile,
    PlanConflicts,
    PlanMessage,
    RoomPolicy,
    RoomSettings,
    Task,
    Brief,
    BriefReply,
    BriefRequest,
    BriefUpdate,
    PlanTask,
    TaskReply,
    TaskRequest,
    NegotiateRequest,
)

from hivelane.constants import DEFAULT_SERVER

LOOPBACK = "127.0.0.1"
DEFAULT_PORT = 4600

BATCH_SECONDS = 1.5
EDIT_CHECK_TIMEOUT = 1.5
# How long `hivelane task ...` waits for the relay's task_reply.
TASK_REPLY_TIMEOUT = 5.0
# How long `hivelane order` waits for the relay's merge_order.
ORDER_REPLY_TIMEOUT = 5.0
# The relay takes one task change per member every 0.2 s: a burst (a script
# adding several tasks) is paced here instead of refused.
TASK_RATE_RETRIES = 8
TASK_RATE_RETRY_SECONDS = 0.25
MAX_BACKOFF = 30.0
# The relay's close code for a room it does not have (server/main.py).
CLOSE_ROOM_NOT_FOUND = 4404
SHUTDOWN_GRACE = 5.0
# How long a stopping connection waits for its outbox to reach the relay
# before closing the socket anyway.
FLUSH_GRACE = 1.0
OLD_CONTENT_CACHE_SIZE = 512
# Total characters of whole-file contents the pre_edit cache may hold; files
# larger than symbols.MAX_SOURCE_BYTES are not cached at all (they would get
# neither symbols nor a diff anyway).
OLD_CONTENT_BUDGET = 32 * 1024 * 1024

# Size caps, kept under the relay's (server/config.py) so it never has to cut
# or refuse what we send. A frame over the relay's 512 KB closes the socket
# (1009), so frames are kept well under it.
MAX_FRAME_BYTES = 400 * 1024
# One file's diff (the relay keeps 64 KB); longer ones are truncated, with
# TRUNCATED_MARKER appended.
MAX_DIFF_BYTES = 60 * 1024
# A prompt or plan summary (the relay keeps 4 KB).
MAX_TEXT_BYTES = 4 * 1024
# Files per activity message (the relay keeps 50).
MAX_FILES_PER_MESSAGE = 50
# Above this, old+new content is not diffed at all (difflib is roughly
# quadratic): the change goes out path-only, still detected as an overlap.
MAX_DIFF_INPUT_BYTES = 512 * 1024
TRUNCATED_MARKER = chr(10) + "[... truncated by hivelane]"
# The relay drops a member's activity, intent or plan sent less than 0.5 s
# after the previous one of the same kind (server/main.py
# ACTIVITY_MIN_INTERVAL_SECONDS); sends of those kinds are spaced by this.
PACED_KINDS = ("activity", "intent", "plan", "pending_changes", "exploration")
SEND_SPACING = 0.6
# A connection only counts as stable (and the reconnect backoff resets) after
# being admitted for this long; a relay that accepts then drops is backed off.
STABLE_SECONDS = 30.0
BACKOFF_JITTER = 0.2
# A join an owner must approve: the relay holds it for 5 minutes, then answers
# "approval timed out" (server/main.py REASON_APPROVAL_*, short and stable).
# That is not a refusal, so the daemon asks again after APPROVAL_RETRY_SECONDS,
# up to APPROVAL_ATTEMPTS asks in all (about half an hour), and stays "waiting"
# meanwhile. A full approval queue is retried the same way. Only an owner's
# decline, or no answer at all after the last ask, ends the join.
APPROVAL_TIMED_OUT = "approval timed out"
APPROVAL_DECLINED = "an owner declined your request"
APPROVAL_QUEUE_FULL_PREFIX = "too many join requests are waiting"
# An owner revoked the grant this connection was admitted under
# (server/main.py REASON_MEMBER_REVOKED).
MEMBER_REVOKED = "an owner removed you from this room"
APPROVAL_RETRY_SECONDS = 60.0
APPROVAL_ATTEMPTS = 6
REPO_ROOT_CACHE_SIZE = 64
ROUTE_CACHE_SIZE = 256
# Ordinary (non-priority) messages kept for the relay while it is unreachable,
# per room connection; the oldest is dropped beyond it. HIVELANE_OUTBOX_LIMIT
# overrides it, 0 meaning unlimited (a long outage then grows memory).
DEFAULT_OUTBOX_LIMIT = 500


def _outbox_limit(raw: Optional[str]) -> int:
    try:
        value = int((raw or "").strip())
    except ValueError:
        return DEFAULT_OUTBOX_LIMIT
    return value if value >= 0 else DEFAULT_OUTBOX_LIMIT


OUTBOX_LIMIT = _outbox_limit(os.environ.get("HIVELANE_OUTBOX_LIMIT"))
# Hex characters of repo identity sent on the wire: 64 bits is ample to keep
# the handful of repos in one room apart, and short enough to read in logs.
REPO_ID_LENGTH = 16
GIT_TIMEOUT = 3.0
# A cwd with no project config is re-checked at most this often, so repos that
# never opted in do not pay a filesystem walk (and a TOML parse) on every edit,
# while one that just ran `hivelane init` is picked up within half a minute.
NEGATIVE_CACHE_SECONDS = 30.0
# An auto-registered repo whose room turned it away (room not created yet,
# name taken by a session that has since left) is retried after this long.
FATAL_RETRY_SECONDS = 300.0
# Auto-derived display names are capped at the relay's own limit (it strips
# spaces and lowercases, then rejects anything over 20 characters), so a long
# git user.name degrades to a truncated name rather than a rejected one.
NAME_MAX_LENGTH = 20
# Symbol extraction on content larger than this runs in a worker thread.
INLINE_SYMBOLS_BYTES = 40_000
# `git ls-files` (plan candidate resolution) is re-run at most this often.
LS_FILES_SECONDS = 60.0
MAX_PLAN_FILES = 50
# h:-token -> real name memory for an e2e room (own sends, teammates' blobs).
E2E_NAME_CACHE_SIZE = 4096
# Headroom under the relay's blob limit for JSON and base64 overhead.
# v2 seal pads the plaintext (powers of two to 16 KiB, then 16 KiB steps),
# adding up to 16 KiB before base64 (~21.8 K characters).
E2E_BLOB_BUDGET = E2E_MAX_CHARS - 24 * 1024
# Diffs inside an envelope that would not fit are cut to this many characters.
E2E_DIFF_FALLBACK_CHARS = 4000
# A join request the owner has not answered is forgotten after this long (the
# relay gives up on it well before).
JOIN_REQUEST_TTL = 900.0
# Wait queues. Mirrors server/file_queue.py RELEASE_GRACE_SECONDS: how long
# the relay keeps a released file for us before offering it to the next in
# line, so a file_released older than this no longer means "go".
RELEASE_GRACE = 10.0
# A file_released note is still shown on the session's next pre_edit for this long.
RELEASE_NOTE_TTL = 60.0
# Session-note key for whichever session of a connection asks first.
ANY_SESSION = "*"
# A ping's text as shown in the agent's chat (the relay caps it too).
NUDGE_TEXT_MAX = 280
# Files whose queue state (our place in line, a release) is remembered.
QUEUE_MEMORY = 256
# One POST /wait holds at most this long; `hivelane wait` polls in slices.
WAIT_SLICE_MAX = 30.0
# How long "a teammate is elsewhere in this file" stays said (_mark_told).
TOLD_SECONDS = 30 * 60.0
_HASH_TOKEN = re.compile(r"h:[0-9a-f]{32}")

# --- agent lanes -------------------------------------------------------------
# The relay knows one member per WebSocket, and every member is one agent
# (one lane on the dashboard, one party to conflict checks). A person often
# runs several agents at once: two chats, Claude Code beside Cursor, and the
# subagents each of those spawns. Each gets a lane: its own relay member,
# named after the person (`adrian-cursor`, `adrian-explore-3f2a`). The repo's
# own connection is the person's first main session; further lanes are opened
# on demand and closed once idle. HIVELANE_LANES=0 turns this off (every agent
# shares the one connection, as before).
LANES_ENABLED = os.environ.get("HIVELANE_LANES", "1").strip().lower() not in ("0", "false", "no", "off")
# A lane nobody has used for this long is closed (and the primary connection
# is free for the next chat to claim).
LANE_IDLE_SECONDS = 15 * 60.0
# A subagent's lane outlives its SubagentStop by this long, so its last
# batched edits still go out under its own name.
LANE_END_GRACE = 8.0
# How long a new lane's first event waits for the relay to admit it before
# falling back to the primary connection for that event.
LANE_JOIN_WAIT = 2.5
# A lane the relay would not admit (approval room, name taken, room full) is
# not retried for this long: its agent rides the primary connection meanwhile.
LANE_RETRY_SECONDS = 120.0
MAX_LANES_PER_CONNECTION = 16
LANE_SWEEP_SECONDS = 5.0
# Subagent tasks (delegate events) waiting for their subagent to start.
DELEGATION_TTL = 600.0
MAX_DELEGATIONS = 32
# An intent from a cwd no repo claims yet (the chat started above the repo
# folder) is held this long for the session's first routed event.
PENDING_INTENT_TTL = 600.0
MAX_PENDING_INTENTS = 64
# session_id -> the repo its last routed event belonged to.
SESSION_ROOT_MEMORY = 512
# Looking for a .hivelane.toml *below* a cwd outside every repo: how deep, and
# how many directories at most, so a chat started in a home folder stays cheap.
NESTED_SEARCH_DEPTH = 3
NESTED_SEARCH_DIRS = 4000
_NESTED_SKIP = frozenset({"node_modules", "__pycache__", "venv", "env", "dist", "build", "target", "site-packages"})
_LANE_SHORT_NAMES = {"claude-code": "claude", "gemini-cli": "gemini", "antigravity": "agy"}

# Pending (unpushed) work, see hivelane/pending.py: each repo's primary
# connection reports the files its user changed but has not pushed. Scanned
# this often, and this soon after an edit (debounced); an unchanged report is
# re-sent only every PENDING_REFRESH_SECONDS (the relay keeps it meanwhile).
PENDING_ENABLED = os.environ.get("HIVELANE_PENDING", "1").strip().lower() not in ("0", "false", "no", "off")
PENDING_SCAN_SECONDS = 45.0
# How often the ghost-merge loop looks for due repos (each repo's own
# interval_seconds bounds how often a round actually runs).
GHOST_MERGE_TICK = 5.0
PENDING_EDIT_DELAY = 5.0
PENDING_REFRESH_SECONDS = 600.0

# Mirrors server/room.py _ALWAYS_WARN_BASENAMES: files the relay always judges
# at file level. In an e2e room it only sees a hashed path and cannot tell, so
# the daemon sends such a file's edits with no symbols or line ranges, which
# makes the relay's decision file-level for it too.
_ALWAYS_WARN_BASENAMES = (
    "package.json",
    "pyproject.toml",
    "requirements*.txt",
    "*.lock",
    "package-lock.json",
    "npm-shrinkwrap.json",
    "pnpm-lock.yaml",
    "bun.lockb",
    "go.sum",
    "go.mod",
    "Cargo.toml",
    "tsconfig*.json",
    ".env*",
    "Dockerfile",
    ".hivelane.toml",
)


def will_ask_again(event: NormalizedEvent, ack: EventAck) -> bool:
    """The hook throws this ack away and asks again once it is its turn
    (hook_fast.wait_turn), so nothing said only once may go out on it."""
    return event.hold == 0 and adapter_base.can_wait_turn(ack.model_dump(include={"decision", "queue_position", "scope"}))


def placed_symbols(names: Sequence[str]) -> list[str]:
    """`names` without "<module>", for an e2e room's relay: it cannot read the
    hashed name, so it would take all top-level code for one function. Without
    it the relay compares line ranges, as it does itself in a plain room."""
    return [name for name in names if name != "<module>"]


def is_always_warn_file(file_path: str) -> bool:
    import fnmatch

    parts = file_path.replace("\\", "/").split("/")
    basename = parts[-1]
    if any(fnmatch.fnmatchcase(basename, pattern) for pattern in _ALWAYS_WARN_BASENAMES):
        return True
    return ".github" in parts[:-1] and basename.endswith((".yml", ".yaml"))


def unified_diff(file_path: str, old: str, new: str) -> str:
    lines = difflib.unified_diff(
        old.splitlines(keepends=True),
        new.splitlines(keepends=True),
        fromfile=f"a/{file_path}",
        tofile=f"b/{file_path}",
        n=2,
    )
    return "".join(lines).strip()


def truncate_utf8(text: str, limit: int, marker: str = TRUNCATED_MARKER) -> str:
    """text cut to at most limit UTF-8 bytes (marker included), on a
    character boundary; unchanged when it already fits."""
    if limit <= 0 or len(text) * 4 <= limit:
        return text
    data = text.encode("utf-8", "replace")
    if len(data) <= limit:
        return text
    room = max(0, limit - len(marker.encode("utf-8")))
    return data[:room].decode("utf-8", "ignore") + marker


def clean_text(text: Optional[str]) -> Optional[str]:
    """text with lone surrogates (a JS agent's half-cut emoji) replaced, so it
    can be encoded: one unencodable prompt must not poison every later send."""
    if not text:
        return text
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return text.encode("utf-8", "surrogatepass").decode("utf-8", "replace")
    return text


def capped_diff(file_path: str, old: str, new: str, redactor: Optional[redact.Redactor] = None) -> str:
    """unified_diff, redacted, then truncated to MAX_DIFF_BYTES; skipped ("")
    above MAX_DIFF_INPUT_BYTES of input. Redaction runs before the cut, so a
    secret straddling it cannot slip past half-matched. Blocking."""
    if len(old) + len(new) > MAX_DIFF_INPUT_BYTES:
        return ""
    diff = unified_diff(file_path, old, new)
    if diff and redactor is not None:
        # Secrets out, and a sensitive file's diff withheld entirely; the
        # path still goes, so overlaps on it are still detected.
        diff = redactor.diff(file_path, diff)
    return truncate_utf8(diff, MAX_DIFF_BYTES)


def _post_edit_work(
    rel: str,
    old: str,
    new: str,
    known_old: bool,
    share_diffs: bool,
    redactor: redact.Redactor,
    deps: DepTracker,
    repo_id: str,
) -> tuple[list[str], list[tuple[int, int]], str]:
    """(symbols, line ranges, diff) of a finished edit. Without a known old
    version every line would count as changed, which says nothing, so no
    symbols are sent; without share_diffs the content stays here (the path
    still goes out, so overlaps are still detected)."""
    names: list[str] = []
    ranges: list[tuple[int, int]] = []
    if known_old:
        names, ranges = change_symbols(rel, old, new)
        deps.record_local(rel, old, new, repo_id)
    diff = capped_diff(rel, old, new, redactor) if share_diffs else ""
    return names, ranges, diff


def relative_path(file_path: str, cwd: str) -> str:
    path = Path(file_path)
    try:
        return path.relative_to(Path(cwd)).as_posix()
    except ValueError:
        return path.as_posix()


_repo_roots: dict[str, Optional[Path]] = {}


def repo_root(start: str) -> Optional[Path]:
    """Nearest ancestor containing .git, or None outside a repo.

    Walked on the filesystem rather than shelled out to git: pre_edit is on the
    agent's blocking hook path. .git is a file in worktrees, so existence is the
    test, not is_dir.
    """
    if start in _repo_roots:
        return _repo_roots[start]
    root: Optional[Path] = None
    try:
        current = Path(start).resolve() if start else Path.cwd()
        for candidate in (current, *current.parents):
            if (candidate / ".git").exists():
                root = candidate
                break
    except OSError:
        root = None
    if len(_repo_roots) > REPO_ROOT_CACHE_SIZE:
        _repo_roots.clear()
    _repo_roots[start] = root
    return root


def repo_relative_path(
    file_path: str, cwd: str, root: Optional[Path] = None
) -> str:
    """Path key shared by every agent in the room.

    Keyed on the repo root, not the agent's cwd: teammates run their agents from
    different directories, and a cwd-relative key makes the same file look like
    two files, so no overlap is ever detected. An explicit root (the daemon's
    --root, or a registered repo's root) replaces discovery, which is the only
    shared anchor outside git.
    """
    if root is None:
        root = repo_root(cwd)
    if root is not None:
        try:
            return Path(file_path).resolve().relative_to(root).as_posix()
        except (ValueError, OSError):
            pass
    return relative_path(file_path, cwd)


def resolves_inside(file_path: str, cwd: str, root: Path) -> bool:
    """Whether the file really lives in the repo once symlinks are followed.
    A link committed or made in the work tree can point anywhere (../.env,
    ~/.netrc); its text must never be shared under the link's in-repo name,
    where withholding and redaction only ever see that name."""
    try:
        real = (Path(cwd) / file_path).resolve()
        return real.is_relative_to(root) or real.is_relative_to(root.resolve())
    except (OSError, ValueError):
        return False


# --- repo identity -------------------------------------------------------------

# scp-like git address: [user@]host:path. The host must be longer than one
# character so a Windows drive path (C:\repos\x) is not mistaken for one.
_SCP_LIKE = re.compile(r"^(?:[^@/:]+@)?(?P<host>[^@/:\\]{2,}):(?P<path>[^\\].*)$")


def normalize_remote_url(url: str) -> str:
    """Reduce a git remote URL to host/path so every way of spelling one
    repository compares equal.

    Teammates clone the same repo over ssh and https, with and without
    credentials or a trailing .git; all of those must yield one identity, or
    the relay would treat one repo as two and never report their overlaps.
    Scheme, credentials and port are dropped and the host is lowercased; the
    path keeps its case, since some hosts treat it as significant.
    """
    url = url.strip()
    if not url:
        return ""
    host = ""
    path = url
    if "://" in url:
        parts = urlsplit(url)
        # .hostname drops credentials and port, and lowercases.
        host = parts.hostname or ""
        path = parts.path
    else:
        match = _SCP_LIKE.match(url)
        if match:
            host = match["host"].lower()
            path = match["path"]
    path = path.replace("\\", "/").strip("/")
    if path.endswith(".git"):
        path = path[: -len(".git")].rstrip("/")
    return f"{host}/{path}" if host else path


def _git(root: Path, *args: str) -> str:
    """stdout of a git command run in root, or "" on any failure (git missing,
    not a repo, no such remote, no commits yet)."""
    try:
        result = subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=GIT_TIMEOUT,
            check=False,
            # A daemon started without a console must not flash one per call.
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if result.returncode != 0:
        return ""
    return result.stdout.strip()


_ls_files: dict[str, tuple[float, list[str]]] = {}


def tracked_files(root: Optional[Path], now: Optional[float] = None) -> list[str]:
    """`git ls-files` of root (repo-relative, "/"-separated), cached for
    LS_FILES_SECONDS. [] outside a repo or when git fails."""
    if root is None:
        return []
    now = time.monotonic() if now is None else now
    key = str(root)
    cached = _ls_files.get(key)
    if cached is not None and now - cached[0] < LS_FILES_SECONDS:
        return cached[1]
    files = [line for line in _git(root, "ls-files").splitlines() if line]
    if len(_ls_files) > REPO_ROOT_CACHE_SIZE:
        _ls_files.clear()
    _ls_files[key] = (now, files)
    return files


def resolve_plan_files(candidates: Iterable[str], tracked: list[str]) -> list[str]:
    """Tracked paths a plan's path-like tokens name: an exact repo-relative
    path, or a path suffix ("room.py" -> "server/room.py", at most 3 matches).
    With no tracked list (not a git repo) candidates pass through as given."""
    out: list[str] = []
    tracked_set = set(tracked)
    for raw in candidates:
        cand = raw.replace("\\", "/")
        while cand.startswith("./"):
            cand = cand[2:]
        if not cand or cand.startswith("/") or ".." in cand.split("/"):
            continue
        if not tracked or cand in tracked_set:
            matches = [cand]
        else:
            matches = [t for t in tracked if t.endswith("/" + cand)][:3]
        for match in matches:
            if match not in out:
                out.append(match)
        if len(out) >= MAX_PLAN_FILES:
            break
    return out[:MAX_PLAN_FILES]


def edit_symbols(
    rel: str, old: Optional[str], hints: Optional[list[dict[str, str]]]
) -> tuple[list[str], list[tuple[int, int]]]:
    """Symbols and line ranges a pending edit is predicted to touch, from its
    old/new string hints against the file's current content."""
    if not old or not hints or len(old) > symbols.MAX_SOURCE_BYTES:
        return [], []
    written = next((h["write"] for h in hints if isinstance(h.get("write"), str)), None)
    if written is not None:
        return write_symbols(rel, old, written)
    ranges: list[tuple[int, int]] = []
    for hint in hints:
        ranges.extend(symbols.predict_ranges(old, hint.get("old") or ""))
    ranges = symbols.merge_ranges(ranges)
    if not ranges:
        return [], []
    return symbols.symbols_for_ranges(rel, old, ranges), ranges


def write_symbols(rel: str, old: str, new: str) -> tuple[list[str], list[tuple[int, int]]]:
    """What a whole-file write is about to change: the definitions whose
    lines it edits or removes (named in the current file) and the ones it
    adds (named in the new content). A pure insertion claims no existing
    definition; its insertion point still goes into the line ranges, which
    are in the current file's numbering like every other pre-edit
    prediction."""
    if len(new) > symbols.MAX_SOURCE_BYTES or old == new:
        return [], []
    a, b = symbols.source_lines(old), symbols.source_lines(new)
    matcher = difflib.SequenceMatcher(None, a, b, autojunk=len(a) + len(b) > 4000)
    changed_old: list[tuple[int, int]] = []
    anchors: list[tuple[int, int]] = []
    added_new: list[tuple[int, int]] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        if i2 > i1:  # replace / delete: existing lines change
            changed_old.append((i1 + 1, i2))
        else:  # insert: between old lines i1 and i1 + 1
            line = max(1, min(i1, len(a)) or 1)
            anchors.append((line, line))
        if j2 > j1:
            added_new.append((j1 + 1, j2))
    names = symbols.symbols_for_ranges(rel, old, symbols.merge_ranges(changed_old))
    for name in symbols.symbols_for_ranges(rel, new, symbols.merge_ranges(added_new)):
        if name not in names:
            names.append(name)
    ranges = symbols.merge_ranges(changed_old + anchors)
    return names[: symbols.MAX_SYMBOLS], ranges[:200]


def change_symbols(rel: str, old: str, new: str) -> tuple[list[str], list[tuple[int, int]]]:
    """Symbols and new-file line ranges a finished edit changed."""
    if max(len(old), len(new)) > symbols.MAX_SOURCE_BYTES:
        return [], []
    ranges = symbols.changed_line_ranges(old, new)
    if not ranges:
        return [], []
    return symbols.symbols_for_ranges(rel, new, ranges), ranges[:200]


def compute_repo_id(root: Path) -> str:
    """Identity of the repository at root, shared by every clone of it.

    The normalized origin URL is hashed (the URL itself may name a private
    project, and only equality matters to the relay). Without an origin, the
    root commit is used: every clone of a history shares it. A repo with
    neither, or a directory that is not a repo at all, yields "", which the
    relay compares equal only to other empty ids, the pre-repo_id behaviour.

    Shells out to git, so callers go through repo_id_for's cache.
    """
    origin = normalize_remote_url(_git(root, "remote", "get-url", "origin"))
    if origin:
        return hashlib.sha256(origin.encode("utf-8")).hexdigest()[:REPO_ID_LENGTH]
    roots = _git(root, "rev-list", "--max-parents=0", "HEAD").split()
    if roots:
        # A history can have several roots (merged unrelated histories); the
        # smallest is a choice every clone makes identically.
        return min(roots)[:REPO_ID_LENGTH]
    return ""


# str(root) -> (repo_id, the git metadata signature it was computed under).
_repo_ids: dict[str, tuple[str, tuple[int, ...]]] = {}


def _identity_signature(root: Path) -> tuple[int, ...]:
    """mtimes of the git files a repo identity derives from: .git/config
    (`git remote add origin` after `hivelane up` changes the id) and HEAD's
    reflog (the first commit gives an origin-less repo its id). A stat or
    two, cheap enough for the hook path."""
    git = root / ".git"
    out: list[int] = []
    for path in (git / "config", git / "logs" / "HEAD", git):
        try:
            out.append(path.stat().st_mtime_ns)
        except OSError:
            out.append(0)
    return tuple(out)


def cached_repo_id(root: Optional[Path]) -> Optional[str]:
    """The cached id for root, "" for no root, or None if not computed yet
    (or the repo's remote / first commit changed since)."""
    if root is None:
        return ""
    cached = _repo_ids.get(str(root))
    if cached is None:
        return None
    if cached[1] != _identity_signature(root):
        return None
    return cached[0]


def repo_id_for(root: Optional[Path]) -> str:
    """compute_repo_id, once per root until its git identity files change.

    The pre_edit hook path cannot afford a git subprocess per call, but a repo
    that gains an origin under a running daemon (`git init`, `hivelane up`,
    then `git remote add origin`) must switch to the id its teammates' clones
    compute, or the relay sees two repos and reports no overlaps.
    """
    if root is None:
        return ""
    cached = cached_repo_id(root)
    if cached is not None:
        return cached
    signature = _identity_signature(root)
    # Only a directory that is itself a repo root gets an identity. An explicit
    # --root that is not one must not inherit an enclosing repo's (a dotfiles
    # repo in $HOME, say): teammates would then get different ids for the same
    # project and stop seeing each other's overlaps.
    repo_id = compute_repo_id(root) if (root / ".git").exists() else ""
    if len(_repo_ids) > REPO_ROOT_CACHE_SIZE:
        _repo_ids.clear()
    _repo_ids[str(root)] = (repo_id, signature)
    return repo_id


# --- display names ---------------------------------------------------------------

_NAME_UNSAFE = re.compile(r"[^A-Za-z0-9 _-]")
_RELAY_UNSAFE = re.compile(r"[^a-z0-9_-]")


def sanitize_name(raw: str) -> str:
    """A display name built from letters, digits, space, - and _ only.

    Applied to names we derive (git user.name, the OS login), never to one the
    user chose: those go to the relay as typed, and its verdict is reported.
    """
    name = " ".join(_NAME_UNSAFE.sub("", raw or "").split())
    return name[:NAME_MAX_LENGTH].strip()


def relay_user_id(name: str) -> str:
    """The user_id the relay will know `name` by (server/sanitize.py strips
    and lowercases), so the daemon can recognise itself in peer lists."""
    return _RELAY_UNSAFE.sub("", name.strip().lower())


def default_name(root: Optional[Path] = None) -> Optional[str]:
    """Display name for a repo whose config names nobody: git's user.name as
    seen from the repo (so per-repo identities win), else the OS login."""
    name = sanitize_name(_git(root or Path.cwd(), "config", "user.name"))
    if name:
        return name
    try:
        login = getpass.getuser()
    except Exception:  # noqa: BLE001 - no login name is an ordinary outcome
        login = ""
    return sanitize_name(login) or None


def _find_git_root(cwd: str) -> Optional[Path]:
    try:
        current = Path(cwd).resolve()
    except (OSError, ValueError):
        return None
    for candidate in (current, *current.parents):
        if (candidate / ".git").exists():
            return candidate
    return None


def discover_repo(cwd: str) -> Optional[tuple[HivelaneConfig, str]]:
    """The project or remembered config and display name for an unregistered cwd,
    or None when nothing there says which room to join.

    Blocking (filesystem walk, TOML parse, maybe `git config`): the daemon
    runs it in a worker thread.
    """
    try:
        config = load_config(cwd)
    except ConfigFileError as exc:
        print(f"hivelane: not coordinating {cwd}: {exc}", file=sys.stderr)
        return None
    if not config.room or config.root is None:
        git_root = _find_git_root(cwd)
        if git_root is None:
            return None
        repo_id = repo_id_for(git_root)
        remembered = room_of_checkout(git_root, repo_id)
        if remembered is None:
            return None
        rem_room, rem_relay = remembered
        has_key = config.room_key(rem_room, generic_env=False) is not None
        try:
            config = load_config(
                git_root,
                root=git_root,
                room=rem_room,
                relay=rem_relay,
                e2e=True if has_key else None,
            )
        except ConfigFileError as exc:
            print(f"hivelane: not coordinating {cwd}: {exc}", file=sys.stderr)
            return None
    # A repo the daemon finds on its own may be a fresh clone: its committed
    # file must not be able to turn off transport security or redaction for
    # data leaving this machine. `hivelane up` in the repo is the opt-in.
    optouts = unconfirmed_project_optouts(config)
    if optouts:
        print(
            f"hivelane: not coordinating {config.root}: its .hivelane.toml sets "
            f"{' and '.join(optouts)}; run `hivelane up` there to accept that",
            file=sys.stderr,
        )
        return None
    name = config.name or default_name(config.root)
    if not name:
        print(
            f"hivelane: not coordinating {config.root}: no display name "
            "(set `name` in ~/.hivelane/config.toml or HIVELANE_NAME)",
            file=sys.stderr,
        )
        return None
    return config, name


def find_nested_project(cwd: str) -> Optional[Path]:
    """The one directory below cwd holding a .hivelane.toml, or None (none
    found, or several: then which one a cwd-only event means is a guess).

    For agents started a folder above the repo they work in: their cwd is
    outside it, so walking *up* from the cwd never finds the project.
    A cwd inside a git repository belongs to that repository, coordinated or
    not: a project below it (a vendored library, a submodule) is not where
    its prompts and plans go, so there is no search.
    Breadth-first, hidden and dependency folders skipped, bounded by
    NESTED_SEARCH_DEPTH and NESTED_SEARCH_DIRS. Blocking: run in a thread.
    """
    try:
        start = Path(cwd).resolve()
    except (OSError, ValueError):
        return None
    if not cwd or not start.is_dir() or _find_git_root(cwd) is not None:
        return None
    found: list[Path] = []
    frontier = [start]
    visited = 0
    for _depth in range(NESTED_SEARCH_DEPTH):
        nxt: list[Path] = []
        for directory in frontier:
            try:
                entries = list(os.scandir(directory))
            except OSError:
                continue
            for entry in entries:
                name = entry.name
                if name.startswith(".") or name.lower() in _NESTED_SKIP:
                    continue
                try:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                visited += 1
                if visited > NESTED_SEARCH_DIRS:
                    return found[0] if len(found) == 1 else None
                child = Path(entry.path)
                if (child / PROJECT_FILE).is_file():
                    found.append(child)
                    if len(found) > 1:
                        return None
                    continue  # a project's own subfolders are its business
                nxt.append(child)
        frontier = nxt
    return found[0] if len(found) == 1 else None


def _existing_dir(path: Path) -> Optional[Path]:
    """path, or its nearest existing ancestor (a Write may create folders)."""
    try:
        for candidate in (path, *path.parents):
            if candidate.is_dir():
                return candidate
    except (OSError, ValueError):
        return None
    return None


def _bounded_put(table: OrderedDict, key: Any, value: Any, limit: int) -> None:
    table.pop(key, None)
    table[key] = value
    while len(table) > limit:
        table.popitem(last=False)


# How long a warn/block/ping keeps the desktop bee amber or red.
ALERT_FRESH_SECONDS = 90.0


def fresh_alert(alert: Optional[dict[str, Any]], now: float) -> Optional[dict[str, Any]]:
    """alert while it is younger than ALERT_FRESH_SECONDS, else None."""
    if not alert or now - float(alert.get("at", 0)) > ALERT_FRESH_SECONDS:
        return None
    return alert


def lane_suffix(
    agent: str, subagent_id: Optional[str], subagent_type: Optional[str], worktree: str = ""
) -> str:
    """The part after the person's name in a lane's relay name: the agent for
    a main session (`cursor`), the worktree for a main session in a linked
    git worktree (`ghost-merge`), type plus a short id for a subagent
    (`explore-3f2a`)."""
    if not subagent_id and worktree:
        tag = _RELAY_UNSAFE.sub("", worktree.lower())[:12].strip("-_")
        if tag:
            return tag
    if subagent_id:
        # Cut, then trimmed: "general-purpose"[:8] is "general-", and its
        # dash would double up with the separator below.
        kind = _RELAY_UNSAFE.sub("", (subagent_type or "").lower())[:8].strip("-_") or "sub"
        tag = _RELAY_UNSAFE.sub("", subagent_id.lower().replace("agent-", "").replace("agent_", ""))
        return f"{kind}-{(tag or '0')[-4:]}"
    return _LANE_SHORT_NAMES.get(agent, _RELAY_UNSAFE.sub("", agent.lower())[:10] or "agent")


def linked_worktree(root: Optional[Path]) -> str:
    """The directory name of root when it is a linked git worktree (its .git
    is a file pointing into the main repository), else "". A main checkout
    and a path outside git are both "".

    Display only: a worktree's edits are already judged per branch by the
    relay (different branches warn of a merge conflict instead of blocking)."""
    if root is None:
        return ""
    try:
        return root.name if (root / ".git").is_file() else ""
    except OSError:
        return ""


def lane_name(base: str, suffix: str) -> str:
    """`base-suffix` within the relay's name limit, the base cut to fit."""
    base = relay_user_id(base) or "agent"
    suffix = suffix[: NAME_MAX_LENGTH - 2]
    room = max(1, NAME_MAX_LENGTH - len(suffix) - 1)
    return f"{base[:room].rstrip('-_') or base[:1]}-{suffix}"


# --- ignore globs ----------------------------------------------------------------

# Lives in a stdlib-only module so the config loader can validate globs too.
from hivelane.ignore import IgnoreRules  # noqa: E402


# --- one room ----------------------------------------------------------------------


async def _close_quietly(socket: Any) -> None:
    try:
        await asyncio.wait_for(socket.close(), timeout=2.0)
    except Exception:  # noqa: BLE001 - best effort
        pass


class RelayGone(Exception):
    """The relay link a hook's question went out on dropped before the answer
    came: the hook fails open at once instead of waiting out its timeout."""


@dataclass(eq=False)
class RepoBinding:
    """How events from one repo are handled, and which connection carries them.

    `root` is the path-key anchor; None (single-room mode without --root)
    means each event's git root is discovered from its cwd.
    """

    root: Optional[Path]
    connection: RoomConnection
    ignore: IgnoreRules
    share_diffs: bool = True
    # Registered on first sight from a .hivelane.toml rather than explicitly.
    auto: bool = False
    # What it was registered with, so re-registering it unchanged is a no-op.
    spec: tuple[Any, ...] = ()
    # Secret redaction for what this repo sends (`redact`, `redact_patterns`).
    redactor: redact.Redactor = field(default_factory=redact.Redactor)
    # Agents' plans become room tasks (`plan_tasks`, hivelane/plan_tasks.py).
    plan_tasks: bool = True
    # Shell commands as edits (`shell_edits`, hivelane/shell_watch.py).
    shell_edits: str = DEFAULT_SHELL_EDITS
    # Shared exploration memory (`exploration`, hivelane/exploration.py).
    exploration: str = "summaries"
    # Negotiation requests shown in agents' hook output (`negotiation_context`).
    negotiation_context: bool = True


@dataclass(eq=False)
class Lane:
    """One agent's own relay member (see LANES_ENABLED).

    `conn` is the connection its events go out on: its own (`owned`), or
    the repo's primary connection when it holds the primary claim or when
    no own connection could be admitted (`retry_at` then says when to try
    again)."""

    agent: str
    session_id: str
    subagent_id: str
    subagent_type: str
    conn: RoomConnection
    primary: RoomConnection
    owned: bool = False
    last_used: float = field(default_factory=time.monotonic)
    ended_at: Optional[float] = None
    retry_at: Optional[float] = None

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.agent, self.session_id, self.subagent_id)

    def describe(self) -> dict[str, Any]:
        return {
            "name": self.conn.name,
            "agent": self.agent,
            "session": self.session_id[:12],
            "subagent": self.subagent_type or (self.subagent_id[:12] if self.subagent_id else None),
            "own_connection": self.owned,
            "connected": self.conn.live,
        }


class RoomConnection:
    """One WebSocket to one relay room under one name: the relay socket loop,
    outboxes, pending edit_checks, batches, old-content cache and peers.

    Every repo bound to the same relay, room, name and agent shares one
    connection, because the relay admits a name only once per room; messages
    still carry each repo's own repo_id and path keys.
    """

    # Outcome tracking (hivelane/outcome_book.py), set by the Daemon on every
    # connection it starts; None: not tracked.
    outcomes: Optional[OutcomeBook] = None

    def __init__(
        self,
        room: str,
        name: str,
        *,
        agent: AgentKind = "claude-code",
        server: str = DEFAULT_SERVER,
        batch_seconds: float = BATCH_SECONDS,
        edit_check_timeout: float = EDIT_CHECK_TIMEOUT,
        settings: Optional[RoomSettings] = None,
        rename_hint: str = "Re-run with a different --name.",
        e2e_key: Optional[crypto.RoomKey] = None,
        owner_token: Optional[str] = None,
        via_repo_lookup: bool = False,
        invite_secret: Optional[str] = None,
        member_token: Optional[str] = None,
        remember_tokens: bool = False,
    ) -> None:
        self.room = room
        self.name = name
        self.agent: AgentKind = agent
        # Display-only lane metadata sent on join (see JoinMessage): the lane
        # this subagent belongs to, its type, and the linked worktree it is in.
        self.parent = ""
        self.subagent_type = ""
        self.worktree = ""
        self.server = server
        self.batch_seconds = batch_seconds
        self.edit_check_timeout = edit_check_timeout
        # Team conflict windows from the repo's .hivelane.toml, sent on join.
        self.settings = settings
        self.rename_hint = rename_hint
        self._self_ids = {name, relay_user_id(name)}
        # What teammates' agents read (exploration_update; hivelane/exploration.py).
        self.exploration_peers = explore_mod.PeerExploration()
        # End-to-end encryption: the team's .hivelane.toml says e2e, and this
        # is the key derived from the room passphrase (None: not configured,
        # which is fatal rather than a fallback to cleartext).
        self.e2e_required = bool(settings is not None and settings.e2e)
        self.e2e_key = e2e_key
        # sha256 of the passphrase e2e_key came from (repos sharing this
        # connection must agree on it).
        self.key_fingerprint: Optional[str] = None
        # h:-token -> the name it hashes, learned from our own sends and from
        # teammates' decrypted blobs, so relay reasons read in real names.
        self._names: OrderedDict[str, str] = OrderedDict()
        # e2e repo tokens we sent -> our repo_id (_wire_repo_id).
        self._repo_tokens: dict[str, str] = {}
        # user_id -> that teammate's latest decrypted task (intent or plan).
        self._peer_tasks: dict[str, str] = {}
        # Room ownership (the token POST /rooms returned to whoever created
        # it): an owner socket is asked to approve joins.
        self.owner_token = owner_token
        self.via_repo_lookup = via_repo_lookup
        # The share link's invite secret (lets this join in without an
        # owner's approval) and the member token the relay issued once we were
        # let in (skips approval on every reconnect). remember_tokens: keep an
        # issued token in the personal config, so the next daemon has it too.
        self.invite_secret = invite_secret
        self.member_token = member_token
        self.remember_tokens = remember_tokens
        # As an owner: the relay's latest room_access (invite secret and
        # remembered members).
        self.room_access: Optional[dict[str, Any]] = None
        # Set while the relay holds this join for an owner's approval, and
        # kept between asks when the hold timed out and we ask again.
        self.awaiting_approval: Optional[dict[str, Any]] = None
        # Asks that ended without an answer (approval timed out, queue full).
        self.unanswered_asks = 0
        # Join requests waiting on us as an owner: request_id -> details.
        self.join_requests: OrderedDict[str, dict[str, Any]] = OrderedDict()
        # The room's join policy as last broadcast (None: never heard).
        self.require_approval: Optional[bool] = None

        # Admitted to the room: set on the relay's first ordinary frame after
        # our join (it always sends the joiner its own user_joined), not when
        # the join was merely written, so a join about to be refused or held
        # never reads as connected; cleared on fatal and on disconnect.
        self.connected = False
        self.fatal: Optional[str] = None
        self.fatal_at: Optional[float] = None
        # Set from a relay rate_limited frame; overrides the next backoff.
        self.retry_after = 0.0
        # Unix seconds of the last frame received from, or successfully sent
        # to, the relay. `connected` alone cannot tell a live link from a
        # half-open socket the OS has not noticed is dead yet.
        self.last_relay_contact: Optional[float] = None
        # Unix seconds the current relay connection was established, or None.
        self.connected_since: Optional[float] = None
        # Identity of the repo this connection was opened for, sent on join
        # (re-read from repo_root before every connect: a remote added since
        # changes it).
        self.repo_id = ""
        self.repo_root: Optional[Path] = None

        self._stop = asyncio.Event()
        self._closed = False
        self._task: Optional[asyncio.Task[None]] = None
        self._socket: Any = None
        # edit_check sits on the agent's blocking hook and gives up after
        # edit_check_timeout, so it must not queue behind a backlog of activity.
        self._priority_outbox: asyncio.Queue[str] = asyncio.Queue()
        self._outbox: asyncio.Queue[str] = asyncio.Queue()
        self._outbox_ready = asyncio.Event()
        # Held across a send so a connection drop mid-send re-sends rather than
        # silently losing the payload.
        self._inflight: Optional[str] = None
        self._pending: dict[str, asyncio.Future[EditCheckResponse]] = {}
        # request_id -> the repo-relative path asked about (the reply names it
        # by hash in an e2e room).
        self._pending_paths: dict[str, str] = {}
        # edit_checks whose hook gave up (timed out, link dropped): not sent
        # if still queued (a late one has side effects on the relay's queues).
        self._abandoned: OrderedDict[str, None] = OrderedDict()
        self._peers: set[str] = set()
        self._old_content: OrderedDict[tuple[str, str], str] = OrderedDict()
        self._old_content_chars = 0
        # Kind -> monotonic time of its last send, for SEND_SPACING.
        self._last_sent: dict[str, float] = {}

        # (repo_id, path key) -> latest change. Keyed by repo as well so one
        # flush can split into one activity message per repo.
        self._batch: dict[tuple[str, str], FileChange] = {}
        self._batch_deadline = 0.0
        self._batch_task: Optional[asyncio.Task[None]] = None
        self._last_prompt: Optional[str] = None
        # Prompt blame's local journal (hivelane/provenance.py), shared by a
        # repo's connections; `person` is the human a lane works for.
        self.provenance: Optional[provenance.Recorder] = None
        self.person: Optional[str] = None
        # Local signature-change memory for "you're editing a caller" notes.
        self.deps = DepTracker()
        # repo_id -> (branch, HEAD commit) seen at the last post_edit.
        self._heads: dict[str, tuple[str, str]] = {}
        # Plan events waiting for the relay's plan_conflicts reply, in the
        # order sent: request_id -> (session_id, future, monotonic sent-at).
        # A relay that echoes request_id is paired exactly; one that does not
        # is answered first-in-first-out.
        self._plan_waiters: OrderedDict[
            str, tuple[str, asyncio.Future[PlanConflicts], float]
        ] = OrderedDict()
        # session_id -> notes (plan conflicts, someone waiting for a file we
        # hold) to surface on that session's next pre_edit ack. "*:<repo_id>"
        # holds notes for whichever session in that repo comes first.
        self._session_notes: dict[str, str] = {}
        # Task requests (`hivelane task ...`) waiting for their task_reply.
        self._task_waiters: dict[str, asyncio.Future[TaskReply]] = {}
        # `hivelane order` requests waiting for their merge_order.
        self._order_waiters: dict[str, asyncio.Future[MergeOrder]] = {}
        # One task request at a time per connection, so a burst is paced.
        self._task_lock = asyncio.Lock()
        # Wait queues (server/file_queue.py). (repo_id, path key) -> our place
        # in line for a teammate's file: {"position", "sessions", "since"}.
        self._queued: OrderedDict[tuple[str, str], dict[str, Any]] = OrderedDict()
        # The newest warn/block about this connection's own edits, or a ping
        # from the owner, for the desktop bee and the status line (status()
        # drops it once it is ALERT_FRESH_SECONDS old).
        self.last_alert: Optional[dict[str, Any]] = None
        # Where teammates' activity goes for a ghost merge (hivelane/ghost_merge.py):
        # called with (local repo id, opened activity_update).
        self.ghost_sink: Optional[Any] = None
        # (session, subagent, repo_id, path key, teammate) -> when that session
        # was last told about them in that file (_mark_told).
        self._told: OrderedDict[tuple[str, str, str, str, str], float] = OrderedDict()
        # (repo_id, path key) -> a file_released not yet used: {"at", "sessions"}.
        self._released: OrderedDict[tuple[str, str], dict[str, Any]] = OrderedDict()
        # (repo_id, path key) -> the session that last edited it through us,
        # i.e. who a teammate's file_requested is about.
        self._last_editor: OrderedDict[tuple[str, str], str] = OrderedDict()
        # `hivelane wait` callers: (repo_id, path key) -> futures resolved with
        # how the file came free ("released" or "allowed").
        self._file_waiters: dict[tuple[str, str], list[asyncio.Future[str]]] = {}
        # Pending (unpushed) work reports: repo_id -> (what the last report
        # said, monotonic time sent, the link it went out on), so an
        # unchanged report is not re-sent and a reconnect re-sends it.
        self._pending_sent: dict[str, tuple[tuple, float, Optional[float]]] = {}
        # repo_id -> (base ref, commits behind it, files those commits change)
        # from the last scan, for the pull hint; and the (repo_id, path) pairs
        # already hinted about for that state.
        self._upstream: dict[str, tuple[str, int, frozenset[str]]] = {}
        self._pull_hinted: set[tuple[str, str]] = set()
        # Agent-to-agent negotiation threads (hivelane/negotiate.py).
        self.negotiation = NegotiationInbox(self)
        # Teammate name -> whether the relay binds it (user_joined.name_bound).
        self.peer_bound: dict[str, bool] = {}
        # The room's brief as last heard, opened; None when there is none
        # (hivelane/brief.py).
        self.brief: Optional[Brief] = None
        # Keeps the room's copy of it; set by the Daemon on the connections it
        # starts, not on lanes (one copy per room is enough).
        self.brief_desk: Any = None  # a BriefDesk
        self._brief_waiters: dict[str, asyncio.Future[BriefReply]] = {}

    @property
    def ws_url(self) -> str:
        return f"{self.server.rstrip('/')}/{self.room}"

    @property
    def live(self) -> bool:
        """Joined and admitted: worth asking the relay before an edit."""
        return self.connected and self.awaiting_approval is None and self.fatal is None

    # --- end-to-end encryption -----------------------------------------------

    def _hash(self, value: str) -> str:
        """value's h:-token (remembered, to turn relay reasons back into names)."""
        key = self.e2e_key
        if key is None or not value or value == symbols.IMPORTS:
            return value
        token = key.hash(value)
        self._remember_name(token, value)
        return token

    def content_version(self, content: str) -> str:
        """A fingerprint of one version of a file, sent with line numbers so
        the relay compares them only within one version. Keyed in an e2e room
        (the relay must not be able to confirm a guessed file content)."""
        key = self.e2e_key
        if key is not None:
            return key.hash(content)
        return hashlib.sha256(content.encode("utf-8", "surrogatepass")).hexdigest()[:32]

    def _remember_name(self, token: str, value: str) -> None:
        self._names.pop(token, None)
        self._names[token] = value
        while len(self._names) > E2E_NAME_CACHE_SIZE:
            self._names.popitem(last=False)

    def _wire_repo_id(self, repo_id: str) -> str:
        """repo_id as sent: in an e2e room a keyed token (equality kept, so
        clones still group; a guessed origin URL can no longer be confirmed)."""
        key = self.e2e_key
        token_of = getattr(key, "repo_token", None)
        if key is None or not repo_id or token_of is None:
            return repo_id
        token = token_of(repo_id)
        self._repo_tokens[token] = repo_id
        while len(self._repo_tokens) > REPO_ROOT_CACHE_SIZE:
            self._repo_tokens.pop(next(iter(self._repo_tokens)))
        return token

    def _local_repo_id(self, wire: str) -> str:
        """A repo_id from the relay as our own id, when it is one of our tokens."""
        return self._repo_tokens.get(wire, wire)

    def reveal(self, text: Optional[str]) -> Optional[str]:
        """text with every h:-token we know replaced by its real name."""
        if not text or self.e2e_key is None or "h:" not in text:
            return text
        return _HASH_TOKEN.sub(lambda m: self._names.get(m.group(0), m.group(0)), text)

    def _learn(self, envelope: dict[str, Any]) -> None:
        """Remember the hashes of every name in a decrypted envelope."""
        key = self.e2e_key
        if key is None:
            return
        def listed(value: Any) -> list[Any]:
            return value if isinstance(value, list) else []

        names: list[Any] = []
        for change in listed(envelope.get("changes")):
            if isinstance(change, dict):
                names.append(change.get("file_path"))
                names.extend(listed(change.get("symbols")))
        names.append(envelope.get("file_path"))
        names.extend(listed(envelope.get("files")))
        names.extend(listed(envelope.get("areas")))
        names.extend(listed(envelope.get("symbols")))
        names.append(envelope.get("branch"))
        for name in names:
            if isinstance(name, str) and name and name != symbols.IMPORTS:
                self._remember_name(key.hash(name), name)

    def open_blob(self, blob: str) -> Optional[tuple[str, dict[str, Any]]]:
        """(type, envelope) of a teammate's blob, learning its names; None when
        there is no key or it does not open (a teammate with the wrong key)."""
        if not blob or self.e2e_key is None:
            return None
        try:
            opened = self.e2e_key.open(blob)
        except (crypto.DecryptError, crypto.E2EUnavailable) as exc:
            print(f"hivelane: room {self.room}: cannot decrypt a teammate's message ({exc})", file=sys.stderr)
            return None
        self._learn(opened[1])
        return opened

    def _seal(
        self,
        message: ActivityMessage
        | IntentMessage
        | EditCheckRequest
        | PlanMessage
        | FileRequest
        | TaskRequest
        | PendingChanges
        | NegotiateRequest
        | BriefRequest,
    ) -> Any:
        """The e2e form of message: names hashed, content emptied, the real
        values in its blob. The relay still matches overlaps (equal names hash
        equal) but can read nothing."""
        key = self.e2e_key
        assert key is not None
        if isinstance(message, NegotiateRequest):
            return self.negotiation.seal(key, message)
        if isinstance(message, BriefRequest):
            from hivelane.brief import seal_request  # circular at import time

            return seal_request(self, key, message)
        if isinstance(message, PendingChanges):
            # Paths and symbols hashed like an edit_check's, so the relay can
            # match them; the real ones (for dashboards) only in the blob.
            blob = key.seal(
                "pending",
                {
                    "v": 1,
                    "files": [{"path": f.path, "symbols": list(f.symbols)} for f in message.files],
                    "branch": message.branch,
                    "base": message.base,
                },
            )
            # Config files go without symbols or lines: the relay cannot read
            # their names to judge them whole, so it gets nothing finer.
            files = [
                PendingFile(
                    path=self._hash(f.path),
                    symbols=[] if is_always_warn_file(f.path) else [self._hash(s) for s in f.symbols],
                    since=f.since,
                    line_ranges=[] if is_always_warn_file(f.path) else list(f.line_ranges),
                )
                for f in message.files
            ]
            return message.model_copy(
                update={
                    "files": files,
                    "branch": self._hash(message.branch),
                    "base": self._hash(message.base),
                    "base_rev": self._hash(message.base_rev),
                    "e2e": blob,
                    "repo_id": self._wire_repo_id(message.repo_id),
                }
            )
        if isinstance(message, FileRequest):
            # An edit_check-shaped envelope: the relay copies it onto the
            # file_requested a holder gets, whose daemon opens it like any
            # edit_check blob (no new envelope type for dashboards to learn).
            rel = message.file_path
            blob = key.seal("edit_check", {"v": 1, "file_path": rel, "symbols": [], "branch": ""})
            return message.model_copy(
                update={"file_path": self._hash(rel), "e2e": blob, "repo_id": self._wire_repo_id(message.repo_id)}
            )
        if isinstance(message, TaskRequest):
            # Title, body and note text only in the blob; files hashed so the
            # relay can still match reservations against edit_checks.
            content = (
                message.title or message.body or message.text or message.files
                or message.areas or message.check or message.branch or message.commit
            )
            blob = (
                key.seal(
                    "task",
                    {
                        "v": 1,
                        "title": message.title,
                        "body": message.body,
                        "text": message.text,
                        "files": list(message.files),
                        "areas": list(message.areas),
                        "check": message.check,
                        "branch": message.branch,
                        "commit": message.commit,
                    },
                )
                if content
                else ""
            )
            return message.model_copy(
                update={
                    "title": "",
                    "body": "",
                    "text": "",
                    "check": "",
                    "files": [self._hash(f) for f in message.files],
                    "areas": [self._hash(a) for a in message.areas],
                    "branch": self._hash(message.branch) if message.branch else "",
                    "commit": self._hash(message.commit) if message.commit else "",
                    "e2e": blob,
                    "repo_id": self._wire_repo_id(message.repo_id),
                }
            )
        if isinstance(message, IntentMessage):
            blob = key.seal("intent", {"v": 1, "prompt": message.prompt})
            return message.model_copy(
                update={"prompt": "", "e2e": blob, "repo_id": self._wire_repo_id(message.repo_id)}
            )
        if isinstance(message, EditCheckRequest):
            rel = message.file_path
            names, ranges = list(message.symbols), list(message.line_ranges)
            blob = key.seal(
                "edit_check",
                {"v": 1, "file_path": rel, "symbols": names, "branch": message.branch},
            )
            if is_always_warn_file(rel):
                # The relay cannot see this is a manifest/lockfile: give it
                # nothing finer than the file to judge by.
                names, ranges = [], []
            elif ranges:
                names = placed_symbols(names)
            return message.model_copy(
                update={
                    "file_path": self._hash(rel),
                    "symbol": None,
                    "symbols": [self._hash(s) for s in names],
                    "line_ranges": ranges,
                    "area_hashes": [self._hash(area) for area in areas.parent_dirs(rel)],
                    "branch": self._hash(message.branch),
                    "e2e": blob,
                    "repo_id": self._wire_repo_id(message.repo_id),
                }
            )
        if isinstance(message, PlanMessage):
            blob = key.seal(
                "plan",
                {
                    "v": 1,
                    "summary": message.summary,
                    "files": list(message.files),
                    "symbols": list(message.symbols),
                    "branch": message.branch,
                },
            )
            return message.model_copy(
                update={
                    "summary": "",
                    "files": [self._hash(f) for f in message.files],
                    "symbols": [self._hash(s) for s in message.symbols],
                    "branch": self._hash(message.branch),
                    "e2e": blob,
                    "repo_id": self._wire_repo_id(message.repo_id),
                }
            )
        # ActivityMessage
        blob = _seal_activity(key, message)
        changes = []
        for change in message.changes:
            warn_only = is_always_warn_file(change.file_path)
            changes.append(
                FileChange(
                    file_path=self._hash(change.file_path),
                    diff="",
                    symbols=[] if warn_only else [
                        self._hash(s)
                        for s in (placed_symbols(change.symbols) if change.line_ranges else change.symbols)
                    ],
                    line_ranges=[] if warn_only else list(change.line_ranges),
                    version=change.version,
                )
            )
        return message.model_copy(
            update={
                "prompt": None,
                "changes": changes,
                "branch": self._hash(message.branch),
                "base_commit": self._hash(message.base_commit),
                "e2e": blob,
                "repo_id": self._wire_repo_id(message.repo_id),
            }
        )

    def _open_peer(self, peer: PeerTouch) -> PeerTouch:
        """A relay PeerTouch with the teammate's real task, symbols and branch."""
        opened = self.open_blob(peer.e2e)
        envelope = opened[1] if opened else {}
        task = envelope.get("prompt") or envelope.get("summary") or self._peer_tasks.get(peer.user_id)
        update: dict[str, Any] = {
            "symbols": [self._names.get(s, s) for s in peer.symbols],
            "branch": self._names.get(peer.branch, peer.branch),
            # Opened: the agent's ack needs none of it, and a few teammates'
            # blobs could otherwise push the ack past the hook's size cap.
            "e2e": "",
        }
        if task and not peer.prompt:
            update["prompt"] = str(task)
        return peer.model_copy(update=update)

    def _open_response(self, response: EditCheckResponse, rel: str) -> EditCheckResponse:
        others = [self._open_peer(peer) for peer in response.others]
        return response.model_copy(
            update={
                "file_path": rel,
                "others": others,
                "reason": self.reveal(response.reason) or "",
                "suggestion": self.reveal(response.suggestion) or "",
            }
        )

    def _open_plan_conflicts(self, conflicts: PlanConflicts) -> PlanConflicts:
        opened = []
        for conflict in conflicts.conflicts:
            found = self.open_blob(conflict.e2e)
            envelope = found[1] if found else {}
            summary = envelope.get("summary") or envelope.get("prompt") or conflict.summary
            opened.append(
                conflict.model_copy(
                    update={
                        "file_path": self._names.get(conflict.file_path, conflict.file_path),
                        "summary": str(summary or ""),
                    }
                )
            )
        return conflicts.model_copy(update={"conflicts": opened})

    def _open_feed_event(self, event: dict[str, Any]) -> dict[str, Any]:
        """A feed event (dict) with a teammate's blob opened: real paths and
        diffs for depgraph, and their latest task remembered.

        In an e2e room a teammate's changes and prompt are taken only from a
        blob that opens under the room key. Cleartext ones (no blob, or one
        that does not open) could be the relay's own, so they are dropped
        before depgraph and ghost merge see them."""
        if self.e2e_key is None:
            return event
        user_id = event.get("user_id")
        if isinstance(user_id, str) and user_id in self._self_ids:
            return event
        blob = event.get("e2e")
        opened = self.open_blob(blob) if isinstance(blob, str) and blob else None
        if opened is None:
            return self._without_cleartext_content(event)
        kind, envelope = opened
        task = envelope.get("prompt") or envelope.get("summary")
        if isinstance(user_id, str) and isinstance(task, str) and task:
            self._peer_tasks[user_id] = task[:500]
            while len(self._peer_tasks) > 256:
                self._peer_tasks.pop(next(iter(self._peer_tasks)))
        if kind == "activity" and isinstance(envelope.get("changes"), list):
            opened_event = {**event, "changes": envelope["changes"], "prompt": envelope.get("prompt")}
            for key in ("branch", "base_commit"):
                if isinstance(envelope.get(key), str):
                    opened_event[key] = envelope[key]
            return opened_event
        return self._without_cleartext_content(event)

    @staticmethod
    def _without_cleartext_content(event: dict[str, Any]) -> dict[str, Any]:
        """event without the changes and prompt an e2e room's relay could
        have written (the blob, which it cannot forge, did not supply them)."""
        if "changes" not in event and "prompt" not in event:
            return event
        return {**event, "changes": [], "prompt": None}

    @property
    def queued_events(self) -> int:
        return self._outbox.qsize() + self._priority_outbox.qsize() + len(self._batch)

    def _has_backlog(self) -> bool:
        return (
            self._inflight is not None
            or not self._outbox.empty()
            or not self._priority_outbox.empty()
        )

    # --- event handling ------------------------------------------------------

    @staticmethod
    def _root_for(cwd: str, binding: RepoBinding) -> Optional[Path]:
        return binding.root if binding.root is not None else repo_root(cwd)

    async def repo_id_for_cwd(self, cwd: str, binding: RepoBinding) -> str:
        """repo_id for an event's cwd, so one connection serving agents in
        several repos still labels each message with the right one.

        Cached per root after the first lookup; that first lookup runs git in
        a worker thread so it never stalls the event loop other hooks share.
        """
        root = self._root_for(cwd, binding)
        cached = cached_repo_id(root)
        if cached is not None:
            return cached
        return await asyncio.to_thread(repo_id_for, root)

    async def handle_event(
        self,
        event: NormalizedEvent,
        binding: RepoBinding,
        *,
        same_chat: Sequence[str] = (),
        siblings: Sequence[str] = (),
        own_names: Sequence[str] = (),
    ) -> EventAck:
        """same_chat / siblings: the lanes of this event's own chat, sent on
        an edit_check so the relay leaves a hand-off out of the verdict (see
        Daemon._family_names). own_names: every name this machine speaks
        under in the room, whose task reservations never block it."""
        repo_id = await self.repo_id_for_cwd(event.cwd, binding)
        if event.kind == "intent":
            return self._handle_intent(event, repo_id, binding.redactor)
        root = self._root_for(event.cwd, binding)
        if event.kind == "plan":
            return await self._handle_plan(event, root, binding, repo_id)
        if not event.file_path:
            return EventAck()
        rel = repo_relative_path(event.file_path, event.cwd, binding.root)
        if binding.ignore.matches(rel):
            return EventAck(file_path=rel)
        head = gitinfo.head_for(root)
        if event.kind == "pre_edit":
            branch = (head.branch or "") if head else ""
            ack = await self._handle_pre_edit(
                event, rel, repo_id, branch=branch, same_chat=same_chat, siblings=siblings,
                own_names=own_names, root=root, primary=binding.connection,
            )
            if will_ask_again(event, ack):
                return ack  # the notes go on the answer the agent will read
            ack = self._mark_told(event, repo_id, rel, ack)
            for note in (
                self._release_note(repo_id, rel, event.session_id, ack),
                self.deps.note_for(
                    rel, event.old_content, repo_id, session=f"{event.session_id}/{event.subagent_id or ''}",
                    editing=lambda: edit_symbols(rel, event.old_content, event.edit_hints)[0],
                ),
                self._take_session_notes(event.session_id, repo_id),
            ):
                if note:
                    ack = with_note(ack, note)
            return ack
        if root is not None and not resolves_inside(event.file_path, event.cwd, root):
            # Outside the repo (a symlink out of it, or a stray absolute
            # path): its contents are not the room's business.
            return EventAck(file_path=rel)
        if head is not None:
            self._heads[repo_id] = (head.branch or "", head.commit or "")
        self._remember_bounded(self._last_editor, (repo_id, rel), event.session_id)
        if self.outcomes is not None:
            self.outcomes.observe_edit(root, rel, event.session_id)
        return await self._handle_post_edit(
            event, rel, repo_id, binding.share_diffs, binding.redactor
        )

    def _mark_told(self, event: NormalizedEvent, repo_id: str, rel: str, ack: EventAck) -> EventAck:
        """A harmless warn the session already had (same teammate, same file,
        not long ago) says nothing new: marked, so the agent is not told on
        every edit. Where in the file the teammate is may have changed, but if
        it comes near this agent's edit the answer is no longer harmless."""
        if not ack.others or not adapter_base.is_safe(ack.model_dump(include={"decision", "scope", "reason"})):
            return ack
        key = (event.session_id, event.subagent_id or "", repo_id, rel, ack.others[0].user_id)
        now = time.monotonic()
        told = self._told.get(key)
        if told is not None and now - told < TOLD_SECONDS:
            return ack.model_copy(update={"told": True})
        self._remember_bounded(self._told, key, now)
        return ack

    def _handle_intent(
        self, event: NormalizedEvent, repo_id: str = "", redactor: Optional[redact.Redactor] = None
    ) -> EventAck:
        if not event.prompt:
            return EventAck()
        # Redacted (and capped, and made encodable) before it is remembered:
        # the prompt rides on every later activity message too, so one huge
        # or unencodable prompt would otherwise break each of those as well.
        prompt = (redactor or redact.DEFAULT).text(clean_text(event.prompt)) or ""
        prompt = truncate_utf8(prompt, MAX_TEXT_BYTES)
        if self._send(IntentMessage(user_id=self.name, prompt=prompt, repo_id=repo_id)):
            self._last_prompt = prompt
        return EventAck()

    async def _handle_plan(
        self, event: NormalizedEvent, root: Optional[Path], binding: RepoBinding, repo_id: str
    ) -> EventAck:
        """Send the agent's plan; the relay answers with the planned files
        teammates are editing or planning. Those come back on this ack as
        context (adapters never turn a plan ack into a permission decision);
        a reply that misses the ack is kept for the session's next ack."""
        summary = (event.summary or "").strip()
        if not self.live or (not summary and not event.files):
            return EventAck()
        summary = truncate_utf8(binding.redactor.text(clean_text(summary)) or "", MAX_TEXT_BYTES)
        tracked = await asyncio.to_thread(tracked_files, root) if root is not None else []
        files = [
            f for f in resolve_plan_files(event.files or [], tracked) if not binding.ignore.matches(f)
        ]
        # Symbols are backticked text from the same plan: one that redaction
        # would change is a secret, not an identifier, so it is dropped.
        names = [clean_text(s) or "" for s in (event.symbols or [])]
        names = [s for s in names if binding.redactor.text(s) == s][:50]
        if not files and not names:
            return EventAck()
        head = gitinfo.head_for(root)
        future: asyncio.Future[PlanConflicts] = asyncio.get_running_loop().create_future()
        request_id = uuid.uuid4().hex
        fields: dict[str, Any] = {
            "user_id": self.name,
            "summary": summary[:2000],
            "files": files,
            "symbols": names,
            "repo_id": repo_id,
            "branch": (head.branch or "") if head else "",
        }
        if "request_id" in PlanMessage.model_fields:
            # The relay echoes it on plan_conflicts, so replies pair exactly
            # even when one is never sent (rate-limited, invalid plan).
            fields["request_id"] = request_id
        self._prune_plan_waiters()
        self._plan_waiters[request_id] = (event.session_id, future, time.monotonic())
        if not self._send(PlanMessage(**fields)):
            self._plan_waiters.pop(request_id, None)
            return EventAck()
        try:
            conflicts = await asyncio.wait_for(asyncio.shield(future), timeout=self.edit_check_timeout)
        except asyncio.TimeoutError:
            future.cancel()  # tells _on_plan_conflicts to keep the note for later
            return EventAck()
        except RelayGone:
            return EventAck()
        note = plan_conflict_note(conflicts)
        return EventAck(decision="warn", reason=note) if note else EventAck()

    async def _handle_pre_edit(
        self,
        event: NormalizedEvent,
        rel: str,
        repo_id: str = "",
        branch: str = "",
        *,
        same_chat: Sequence[str] = (),
        siblings: Sequence[str] = (),
        own_names: Sequence[str] = (),
        root: Optional[Path] = None,
        primary: Optional["RoomConnection"] = None,
    ) -> EventAck:
        if event.old_content is not None:
            self._remember_old(event.session_id, rel, event.old_content)

        if event.hold:
            await self._wait_turn(rel, repo_id, min(event.hold, WAIT_SLICE_MAX))
        if not self.live:
            return EventAck(file_path=rel)

        old = event.old_content
        if old is not None and event.edit_hints and len(old) > INLINE_SYMBOLS_BYTES:
            names, ranges = await asyncio.to_thread(edit_symbols, rel, old, event.edit_hints)
        else:
            names, ranges = edit_symbols(rel, old, event.edit_hints)
        request_id = uuid.uuid4().hex
        future: asyncio.Future[EditCheckResponse] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        self._pending_paths[request_id] = rel
        sent = self._send(
            EditCheckRequest(
                request_id=request_id,
                file_path=rel,
                repo_id=repo_id,
                symbols=names,
                line_ranges=ranges,
                branch=branch,
                same_chat=list(same_chat),
                siblings=list(siblings),
                own_names=list(own_names),
                base_version=self.content_version(old) if old is not None else "",
            )
        )
        if not sent:
            self._pending.pop(request_id, None)
            self._pending_paths.pop(request_id, None)
            return EventAck(file_path=rel)
        try:
            response = await asyncio.wait_for(future, timeout=self.edit_check_timeout)
        except (asyncio.TimeoutError, RelayGone):
            self._pending.pop(request_id, None)
            self._pending_paths.pop(request_id, None)
            self._abandon(request_id)
            return EventAck(file_path=rel)
        key = (repo_id, rel)
        area = areas.deciding_area(response.reason, rel) if response.scope == "task" else ""
        if area and response.decision == "block" and self.e2e_key is not None and is_always_warn_file(rel):
            # A manifest or lockfile in someone's area only warns. The relay
            # of an encrypted room cannot see that this is one, so it is
            # decided here rather than telling the relay which hashes are.
            response = response.model_copy(update={"decision": "warn"})
        if response.decision == "block":
            if response.queue_position > 0:
                queued = self._queued.get(key) or {"sessions": set(), "since": time.time()}
                queued["sessions"].add(event.session_id)
                queued["position"] = response.queue_position
                self._remember_bounded(self._queued, key, queued)
        else:
            # Ours now (or never contested): out of line, and anyone running
            # `hivelane wait` on it can stop.
            self._queued.pop(key, None)
            self._resolve_file_waiters(key, "allowed")
        suggestion = response.suggestion
        if response.scope == "task" and response.decision == "block":
            # Reserved by a claimed task: no line to wait in. In an area, the
            # files next to this one are taken as well.
            suggestion = (
                f"pick other work{f' outside {area}/' if area else ''}: `hivelane task list` shows open tasks, "
                "`hivelane task claim --next` takes the oldest ready one"
            )
        ack = EventAck(
            decision=response.decision,
            reason=self.reveal(response.reason) or "",
            file_path=response.file_path or rel,
            others=response.others,
            queue_position=response.queue_position,
            suggestion=suggestion,
            scope=response.scope,
        )
        if self.outcomes is not None and response.decision != "allow":
            # Recorded locally for outcome labels; may calibrate a warn.
            ack = self.outcomes.observe_decision(
                ack, conn=self, primary=primary or self, root=root, rel=rel, repo_id=repo_id,
                branch=branch, session_id=event.session_id, symbols=list(names),
                line_ranges=[list(r) for r in ranges], decision_id=response.decision_id,
            )
        return ack

    # --- wait queues -----------------------------------------------------------

    @staticmethod
    def _remember_bounded(table: OrderedDict, key: Any, value: Any) -> None:
        table.pop(key, None)
        table[key] = value
        while len(table) > QUEUE_MEMORY:
            table.popitem(last=False)

    def _add_session_note(self, session_id: str, note: str) -> None:
        existing = self._session_notes.get(session_id)
        if existing and note in existing:
            return
        self._session_notes[session_id] = f"{existing}; {note}" if existing else note
        while len(self._session_notes) > 256:
            self._session_notes.pop(next(iter(self._session_notes)))

    def _take_session_notes(self, session_id: str, repo_id: str) -> Optional[str]:
        notes = [
            note
            for note in (
                self._session_notes.pop(session_id, None),
                self._session_notes.pop(f"*:{repo_id}", None),
                # Notes for whichever session of this connection comes first,
                # in any repo (a ping from the room owner).
                self._session_notes.pop(ANY_SESSION, None),
            )
            if note
        ]
        return "; ".join(notes) or None

    def _release_note(
        self, repo_id: str, rel: str, session_id: str, ack: EventAck
    ) -> Optional[str]:
        """The "it's your turn" note for the first pre_edit of a file the relay released
        to us, by a session that was waiting for it (any session, when the
        release answered a `hivelane wait`). Used up either way; a block means
        a holder came back, and the relay's answer stands."""
        key = (repo_id, rel)
        released = self._released.get(key)
        if released is None:
            return None
        sessions = released["sessions"]
        if sessions and session_id not in sessions:
            return None
        self._released.pop(key, None)
        if ack.decision == "block" or time.time() - released["at"] > RELEASE_NOTE_TTL:
            return None
        if released.get("reason") == "owner":
            return f"the room owner let you go first on {rel}, it's your turn"
        return f"{rel} was released to you, it's your turn"

    def _resolve_file_waiters(self, key: tuple[str, str], how: str) -> None:
        for future in self._file_waiters.pop(key, []):
            if not future.done():
                future.set_result(how)

    def _frame_path(self, data: dict[str, Any]) -> str:
        """A queue frame's file_path as a repo-relative path: in an e2e room
        it is a hash, which our own sends (or the requester's blob) explain."""
        path = str(data.get("file_path") or "")
        if self.e2e_key is not None:
            blob = data.get("e2e")
            if isinstance(blob, str) and blob:
                self.open_blob(blob)
            path = self._names.get(path, path)
        return path

    def _on_file_released(self, data: dict[str, Any]) -> None:
        rel = self._frame_path(data)
        if not rel:
            return
        key = (self._local_repo_id(str(data.get("repo_id") or "")), rel)
        queued = self._queued.pop(key, None)
        sessions = set(queued["sessions"]) if queued else set()
        reason = str(data.get("reason") or "")
        self._remember_bounded(
            self._released, key, {"at": time.time(), "sessions": sessions, "reason": reason}
        )
        self._resolve_file_waiters(key, "released")
        place = f" (you were #{queued['position']} in line)" if queued and queued.get("position") else ""
        who = " (the room owner let you go first)" if reason == "owner" else ""
        print(f"hivelane: room {self.room}: {rel} is free, your turn{place}{who}")

    def _on_file_requested(self, data: dict[str, Any]) -> None:
        rel = self._frame_path(data)
        if not rel:
            return
        repo_id = self._local_repo_id(str(data.get("repo_id") or ""))
        by = str(data.get("by") or "a teammate")
        agent = str(data.get("agent") or "unknown")
        session = self._last_editor.get((repo_id, rel))
        self._add_session_note(
            session or f"*:{repo_id}",
            f"{by}'s agent is waiting for {rel}, finish up or hand it off",
        )
        print(f"hivelane: room {self.room}: {by} ({agent}) is waiting for {rel}")

    def _on_nudged(self, data: dict[str, Any]) -> None:
        """A room owner pinged this agent from the dashboard: shown in the
        agent's next hook output (whichever session asks first), in this
        log, and as a desktop notification."""
        text = (clean_text(str(data.get("text") or "")) or "").strip()[:NUDGE_TEXT_MAX]
        by = str(data.get("by") or "room owner")[:64]
        note = f"the {by} pinged you" + (f": {text}" if text else "")
        self._add_session_note(ANY_SESSION, note)
        self.last_alert = {"kind": "nudge", "text": note, "at": time.time()}
        print(f"hivelane: room {self.room}: {note}")
        desktop.notify(f"Hivelane · {self.room}", note[0].upper() + note[1:])

    # --- room tasks ----------------------------------------------------------------

    async def task_request(self, op: str, repo_id: str, **fields: Any) -> dict[str, Any]:
        """Send one task operation (server/tasks.py) and wait for its
        task_reply. The answer as plain JSON, with e2e blobs opened. A
        rate-limited request is retried a few times before giving up."""
        async with self._task_lock:
            for _ in range(TASK_RATE_RETRIES):
                answer = await self._task_request_once(op, repo_id, **fields)
                if answer.get("reason") != "rate_limited":
                    return answer
                await asyncio.sleep(TASK_RATE_RETRY_SECONDS)
            return answer

    async def _task_request_once(self, op: str, repo_id: str, **fields: Any) -> dict[str, Any]:
        if not self.live:
            return {"ok": False, "reason": "offline"}
        request_id = uuid.uuid4().hex
        try:
            request = TaskRequest(request_id=request_id, op=op, repo_id=repo_id, **fields)  # type: ignore[arg-type]
        except ValueError as exc:
            return {"ok": False, "reason": "invalid", "detail": str(exc)}
        future: asyncio.Future[TaskReply] = asyncio.get_running_loop().create_future()
        self._task_waiters[request_id] = future
        if not self._send(request):
            self._task_waiters.pop(request_id, None)
            return {"ok": False, "reason": "not_sent"}
        try:
            reply = await asyncio.wait_for(future, timeout=TASK_REPLY_TIMEOUT)
        except asyncio.TimeoutError:
            self._task_waiters.pop(request_id, None)
            return {"ok": False, "reason": "timeout"}
        except RelayGone:
            return {"ok": False, "reason": "offline"}
        answer: dict[str, Any] = {"ok": reply.ok, "reason": reply.reason, "me": self.name}
        if reply.task is not None:
            answer["task"] = self._open_task(reply.task).model_dump()
        answer["tasks"] = [self._open_task(task).model_dump() for task in reply.tasks]
        return answer

    # --- the brief (server/brief.py) -------------------------------------------------

    async def brief_request(
        self,
        op: str,
        repo_id: str,
        *,
        base_rev: int = 0,
        brief: Optional[Brief] = None,
        tasks: "list[PlanTask] | None" = None,
        snapshot: "list[Task] | None" = None,
    ) -> dict[str, Any]:
        """Send one operation on the room's brief and wait for its
        brief_reply. The answer as plain JSON, with e2e blobs opened."""
        if not self.live:
            return {"ok": False, "reason": "offline"}
        request_id = uuid.uuid4().hex
        try:
            request = BriefRequest(
                request_id=request_id, op=op, repo_id=repo_id,  # type: ignore[arg-type]
                base_rev=base_rev, brief=brief, tasks=tasks or [], snapshot=snapshot or [],
            )
        except ValueError as exc:
            return {"ok": False, "reason": "invalid", "detail": str(exc)}
        future: asyncio.Future[BriefReply] = asyncio.get_running_loop().create_future()
        self._brief_waiters[request_id] = future
        if not self._send(request):
            self._brief_waiters.pop(request_id, None)
            return {"ok": False, "reason": "not_sent"}
        try:
            reply = await asyncio.wait_for(future, timeout=TASK_REPLY_TIMEOUT)
        except asyncio.TimeoutError:
            self._brief_waiters.pop(request_id, None)
            return {"ok": False, "reason": "timeout"}
        except RelayGone:
            return {"ok": False, "reason": "offline"}
        opened = self._open_brief(reply.brief)
        return {
            "ok": reply.ok,
            "reason": reply.reason,
            "me": self.name,
            "brief": opened.model_dump() if opened is not None else None,
            "tasks": [self._open_task(task).model_dump() for task in reply.tasks],
        }

    def _open_brief(self, brief: Optional[Brief]) -> Optional[Brief]:
        """brief readable: in an e2e room its text comes out of the blob."""
        from hivelane.brief import open_brief  # circular at import time

        return open_brief(self, brief)

    def _on_brief_update(self, data: dict[str, Any]) -> None:
        """The brief as it is now (None: cleared). A pause arrives this way, so
        one that cannot be read must not take the rest of its batch along."""
        try:
            self.brief = self._open_brief(BriefUpdate.model_validate(data).brief)
        except ValidationError as exc:
            print(f"hivelane: ignoring a malformed brief update ({exc.error_count()} problem(s))", file=sys.stderr)
            return
        if self.brief_desk is not None:
            self.brief_desk.heard(self)

    # --- merge order advice (server/merge_order.py) ---------------------------------

    async def merge_order_request(self, repo_id: str) -> dict[str, Any]:
        """Ask the relay for a landing order of repo_id's unpushed work ("" =
        every repo) and wait for it. The answer as plain JSON, e2e hashes
        turned back into names wherever a step's blob opens."""
        if not self.live:
            return {"ok": False, "reason": "offline"}
        request_id = uuid.uuid4().hex
        wire_repo = self._wire_repo_id(repo_id) if repo_id else ""
        future: asyncio.Future[MergeOrder] = asyncio.get_running_loop().create_future()
        self._order_waiters[request_id] = future
        if not self._send(MergeOrderRequest(request_id=request_id, repo_id=wire_repo)):
            self._order_waiters.pop(request_id, None)
            return {"ok": False, "reason": "not_sent"}
        try:
            order = await asyncio.wait_for(future, timeout=ORDER_REPLY_TIMEOUT)
        except asyncio.TimeoutError:
            self._order_waiters.pop(request_id, None)
            return {"ok": False, "reason": "timeout"}
        except RelayGone:
            return {"ok": False, "reason": "offline"}
        answer = order.model_dump()
        if self.e2e_key is not None:
            for plan in order.plans:
                for step in plan.steps:
                    opened = self.open_blob(step.e2e) if step.e2e else None
                    if opened is not None:
                        for value in merge_order_view.pending_names(opened[1]):
                            self._hash(value)
            answer = merge_order_view.reveal(
                answer,
                name=lambda token: self._names.get(token, token),
                text=lambda value: self.reveal(value) or "",
                repo=self._local_repo_id,
            )
        else:
            answer = merge_order_view.reveal(answer, name=lambda v: v, text=lambda v: v)
        answer.update({"ok": not order.reason, "me": self.name, "e2e": self.e2e_key is not None})
        return answer

    def _open_task(self, task: Task) -> Task:
        """task readable: in an e2e room its title, body, files and note text
        come out of their blobs (hashes we cannot open stay as they are)."""
        if self.e2e_key is None:
            return task
        update: dict[str, Any] = {"repo_id": self._repo_tokens.get(task.repo_id, task.repo_id)}
        opened = self.open_blob(task.e2e) if task.e2e else None
        if opened is not None:
            envelope = opened[1]
            update["title"] = str(envelope.get("title") or "")
            update["body"] = str(envelope.get("body") or "")
            update["check"] = str(envelope.get("check") or "")
            for area in envelope.get("areas") or []:
                self._hash(str(area))  # remembered, so the hashes below open
        else:
            # Members seal their tasks here, so readable text did not come from
            # one: neither a person nor autopilot may take it for a teammate's.
            update.update(title="", body="", check="")
        update["files"] = [self._names.get(f, f) for f in task.files]
        update["areas"] = [self._names.get(a, a) for a in task.areas]
        notes = []
        for note in task.notes:
            opened_note = self.open_blob(note.e2e) if note.e2e else None
            text = str(opened_note[1].get("text") or "") if opened_note is not None else note.text
            notes.append(note.model_copy(update={"text": text, "e2e": ""}))
            for name in ("branch", "commit"):
                if opened_note is not None and opened_note[1].get(name):
                    self._hash(str(opened_note[1][name]))
        update["notes"] = notes
        update["branch"] = self._names.get(task.branch, task.branch)
        update["commit"] = self._names.get(task.commit, task.commit)
        update["e2e"] = ""
        return task.model_copy(update=update)

    async def _wait_turn(self, rel: str, repo_id: str, timeout: float) -> None:
        """Wait until the relay releases a file we are in line for, at most
        `timeout`. Quieter than wait_for_file: being blocked already put us in
        line, and the holder is not told again by a file_request."""
        key = (repo_id, rel)
        released = self._released.get(key)
        if key not in self._queued or (released is not None and time.time() - released["at"] <= RELEASE_GRACE):
            return
        future: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        self._file_waiters.setdefault(key, []).append(future)
        try:
            await asyncio.wait_for(future, timeout=timeout)
        except asyncio.TimeoutError:
            # Still taken: the edit check that follows gives the answer.
            pass
        finally:
            self._forget_file_waiter(key, future)

    def _forget_file_waiter(self, key: tuple[str, str], future: "asyncio.Future[str]") -> None:
        waiters = self._file_waiters.get(key)
        if waiters is not None and future in waiters:
            waiters.remove(future)
            if not waiters:
                del self._file_waiters[key]

    async def wait_for_file(self, rel: str, repo_id: str, timeout: float) -> dict[str, Any]:
        """One slice of `hivelane wait`: ask the relay for the file (it answers
        file_released when the file is, or becomes, ours to take) and wait up
        to timeout for that, or for one of our edit checks on it to pass.

        Every slice re-sends the file_request: the relay keeps our place and
        restarts its expiry, and a request lost to a reconnect is renewed."""
        key = (repo_id, rel)
        result: dict[str, Any] = {"file_path": rel, "room": self.room}
        if not self.live:
            # Fail open, like every hook: edits are not checked right now.
            return {**result, "free": True, "state": "offline"}
        released = self._released.get(key)
        if released is not None and time.time() - released["at"] <= RELEASE_GRACE:
            return {**result, "free": True, "state": "released"}
        future: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        self._file_waiters.setdefault(key, []).append(future)
        self._send(FileRequest(file_path=rel, repo_id=repo_id))
        try:
            state = await asyncio.wait_for(asyncio.shield(future), timeout=max(0.0, timeout))
        except asyncio.TimeoutError:
            queued = self._queued.get(key) or {}
            return {
                **result,
                "free": False,
                "state": "waiting",
                "queue_position": int(queued.get("position") or 0),
            }
        finally:
            self._forget_file_waiter(key, future)
        return {**result, "free": True, "state": state}

    async def _handle_post_edit(
        self,
        event: NormalizedEvent,
        rel: str,
        repo_id: str = "",
        share_diffs: bool = True,
        redactor: Optional[redact.Redactor] = None,
    ) -> EventAck:
        old = event.old_content
        known_old = old is not None or (event.session_id, rel) in self._old_content
        if old is None:
            old = self._forget_old((event.session_id, rel)) or ""
        else:
            self._forget_old((event.session_id, rel))
        new = event.new_content or ""
        # Which definitions changed. Without a known old version every line
        # would count as changed, which says nothing, so nothing is sent.
        if old == new:
            return EventAck(file_path=rel)
        # Symbols, the diff and its redaction are CPU work (difflib is about
        # quadratic): above a small size it all runs in a worker thread, so a
        # big file never stalls the loop every other hook and the relay
        # keepalive share. Content past the caps goes out path-only.
        work = functools.partial(
            _post_edit_work,
            rel,
            old,
            new,
            known_old,
            share_diffs,
            redactor or redact.DEFAULT,
            self.deps,
            repo_id,
        )
        if max(len(old), len(new)) > INLINE_SYMBOLS_BYTES:
            names, ranges, diff = await asyncio.to_thread(work)
        else:
            names, ranges, diff = work()
        previous = self._batch.get((repo_id, rel))
        if previous is not None:
            # Two edits to one file inside a batch: report both edits' symbols.
            names = list(dict.fromkeys([*previous.symbols, *names]))[: symbols.MAX_SYMBOLS]
        if self.provenance is not None:
            self.provenance.note_change(
                event, user=self.person or self.name, new=new, ranges=ranges, symbols=names,
                known_old=known_old, redactor=redactor,
            )
        self._batch[(repo_id, rel)] = FileChange(
            file_path=rel, diff=diff, symbols=names, line_ranges=ranges,
            # The version these line ranges are numbered in: the file now.
            version=self.content_version(new) if known_old else "",
        )
        self._schedule_flush()
        return EventAck(file_path=rel)

    def _remember_old(self, session_id: str, rel: str, content: str) -> None:
        key = (session_id, rel)
        self._forget_old(key)
        if len(content) > symbols.MAX_SOURCE_BYTES:
            # Too big for symbols, and its diff would be skipped too: caching
            # it only costs memory (a pre_edit with no post_edit never frees it).
            return
        self._old_content[key] = content
        self._old_content_chars += len(content)
        while self._old_content and (
            len(self._old_content) > OLD_CONTENT_CACHE_SIZE
            or self._old_content_chars > OLD_CONTENT_BUDGET
        ):
            _, dropped = self._old_content.popitem(last=False)
            self._old_content_chars -= len(dropped)

    def _forget_old(self, key: tuple[str, str]) -> Optional[str]:
        content = self._old_content.pop(key, None)
        if content is not None:
            self._old_content_chars -= len(content)
        return content

    # --- post_edit batching --------------------------------------------------

    def _schedule_flush(self) -> None:
        self._batch_deadline = time.monotonic() + self.batch_seconds
        if self._batch_task is None or self._batch_task.done():
            self._batch_task = asyncio.create_task(self._flush_when_idle())

    async def _flush_when_idle(self) -> None:
        while True:
            remaining = self._batch_deadline - time.monotonic()
            if remaining <= 0:
                break
            await asyncio.sleep(remaining)
        self.flush_batch()

    def flush_batch(self) -> None:
        """Send the pending changes, one activity message per repo: repo_id is
        per message, and a path only means something next to its repo."""
        if not self._batch:
            return
        by_repo: dict[str, list[FileChange]] = {}
        for (repo_id, _), change in self._batch.items():
            by_repo.setdefault(repo_id, []).append(change)
        self._batch.clear()
        prompt = self._last_prompt
        budget = MAX_FRAME_BYTES - 4096 - len((prompt or "").encode("utf-8", "replace")) * 2
        for repo_id, changes in by_repo.items():
            branch, commit = self._heads.get(repo_id, ("", ""))
            for chunk in _chunk_changes(changes, budget):
                self._send(
                    ActivityMessage(
                        user_id=self.name,
                        prompt=prompt,
                        changes=chunk,
                        agent=self.agent,
                        repo_id=repo_id,
                        branch=branch,
                        base_commit=commit,
                    )
                )

    # --- relay socket --------------------------------------------------------

    def _send(
        self,
        message: ActivityMessage
        | IntentMessage
        | EditCheckRequest
        | PlanMessage
        | FileRequest
        | JoinDecision
        | RoomPolicy
        | TaskRequest
        | PendingChanges
        | MemberUpdate
        | NegotiateRequest
        | BriefRequest,
    ) -> bool:
        """Queue message for the relay; False when it cannot go (an e2e room
        without a key, or a message that cannot be encoded or made to fit a
        frame). Never raises: a caller's batch must not die with one message."""
        sealable = (
            ActivityMessage, IntentMessage, EditCheckRequest, PlanMessage, FileRequest, TaskRequest, PendingChanges,
            NegotiateRequest, BriefRequest,
        )
        if self.e2e_required and self.e2e_key is None and isinstance(message, sealable):
            # An e2e room without a key: never fall back to cleartext.
            return False
        try:
            payload = self._encode(message)
        except Exception as exc:  # noqa: BLE001 - one bad message, not the connection
            print(
                f"hivelane: room {self.room}: not sending a {getattr(message, 'type', '?')} message ({exc!r})",
                file=sys.stderr,
            )
            return False
        if payload is None:
            print(
                f"hivelane: room {self.room}: not sending a {getattr(message, 'type', '?')} message "
                f"larger than {MAX_FRAME_BYTES} bytes",
                file=sys.stderr,
            )
            return False
        # A plan ack, like an edit_check, has an agent hook waiting on it; an
        # owner's decision has a teammate waiting at the door; a file_request
        # has `hivelane wait` (and so an agent) waiting on it.
        if isinstance(
            message,
            (EditCheckRequest, PlanMessage, FileRequest, JoinDecision, RoomPolicy, TaskRequest, NegotiateRequest, BriefRequest),
        ):
            self._priority_outbox.put_nowait(payload)
        else:
            if OUTBOX_LIMIT > 0 and self._outbox.qsize() >= OUTBOX_LIMIT:
                self._outbox.get_nowait()
            self._outbox.put_nowait(payload)
        self._outbox_ready.set()
        return True

    def _encode(self, message: Any) -> Optional[str]:
        """message as the JSON frame to send (sealed in an e2e room), or None
        when even its slimmest form is over MAX_FRAME_BYTES."""
        sealable = (
            ActivityMessage, IntentMessage, EditCheckRequest, PlanMessage, FileRequest, TaskRequest, PendingChanges,
            NegotiateRequest, BriefRequest,
        )
        if isinstance(message, PendingChanges):
            return self._encode_pending(message)
        sealed = self._seal(message) if self.e2e_key is not None and isinstance(message, sealable) else message
        payload = sealed.model_dump_json()
        if len(payload) <= MAX_FRAME_BYTES // 4 or len(payload.encode("utf-8")) <= MAX_FRAME_BYTES:
            return payload
        if isinstance(message, ActivityMessage):
            # Path-only, with a short prompt: overlaps are still detected.
            slim = message.model_copy(
                update={
                    "prompt": truncate_utf8(message.prompt or "", 500) or None,
                    "changes": [c.model_copy(update={"diff": ""}) for c in message.changes],
                }
            )
            sealed = self._seal(slim) if self.e2e_key is not None else slim
            payload = sealed.model_dump_json()
            if len(payload.encode("utf-8")) <= MAX_FRAME_BYTES:
                return payload
        return None

    def _encode_pending(self, message: PendingChanges) -> Optional[str]:
        """A pending report that fits a frame (and, sealed, the relay's blob
        cap): as is, then without symbols, then with fewer files."""
        files = list(message.files)
        slim = [f.model_copy(update={"symbols": [], "line_ranges": []}) for f in files]
        candidates = [message, message.model_copy(update={"files": slim})]
        for keep in (len(files) // 2, len(files) // 4, 20):
            if 0 < keep < len(files):
                candidates.append(
                    message.model_copy(
                        update={"files": slim[:keep], "truncated": True}
                    )
                )
        for candidate in candidates:
            sealed = self._seal(candidate) if self.e2e_key is not None else candidate
            if len(sealed.e2e) > E2E_MAX_CHARS:
                continue
            payload = sealed.model_dump_json()
            if len(payload.encode("utf-8")) <= MAX_FRAME_BYTES:
                return payload
        return None

    # --- pending (unpushed) work ------------------------------------------------

    def report_pending(
        self, repo_id: str, snapshot: pending_work.PendingSnapshot, *, now: Optional[float] = None
    ) -> bool:
        """Tell the relay this repo's unpushed files when that changed since
        the last report on this link (or PENDING_REFRESH_SECONDS passed).
        Also remembers what upstream has that we have not pulled, for the
        pull hint. True when a report was queued."""
        upstream = (
            snapshot.base,
            snapshot.behind,
            frozenset(snapshot.upstream_files) if snapshot.behind else frozenset(),
        )
        if self._upstream.get(repo_id) != upstream:
            self._upstream[repo_id] = upstream
            self._pull_hinted = {key for key in self._pull_hinted if key[0] != repo_id}
            while len(self._upstream) > REPO_ROOT_CACHE_SIZE:
                self._upstream.pop(next(iter(self._upstream)))
        if not self.live:
            return False
        now = time.monotonic() if now is None else now
        signature = snapshot.signature()
        last = self._pending_sent.get(repo_id)
        if (
            last is not None
            and last[0] == signature
            and last[2] == self.connected_since
            and now - last[1] < PENDING_REFRESH_SECONDS
        ):
            return False
        if last is None and not snapshot.files:
            # Nothing pending and nothing ever reported: nothing to clear.
            self._pending_sent[repo_id] = (signature, now, self.connected_since)
            return False
        message = PendingChanges(
            user_id=self.name,
            repo_id=repo_id,
            branch=snapshot.branch,
            base=snapshot.base,
            base_rev=snapshot.base_rev,
            files=[
                PendingFile(
                    path=path,
                    symbols=list(names),
                    since=round(since, 3),
                    line_ranges=list(snapshot.line_ranges.get(path, ())),
                )
                for path, since, names in snapshot.files
            ],
            truncated=snapshot.truncated,
        )
        if not self._send(message):
            return False
        self._pending_sent[repo_id] = (signature, now, self.connected_since)
        return True

    def pull_note(self, repo_id: str, rel: str) -> Optional[str]:
        """A one-time hint when upstream has commits we have not pulled that
        change rel (seen in the last scan; a fetch must have brought them)."""
        base, behind, files = self._upstream.get(repo_id, ("", 0, frozenset()))
        if not behind or rel not in files or (repo_id, rel) in self._pull_hinted:
            return None
        self._pull_hinted.add((repo_id, rel))
        if len(self._pull_hinted) > QUEUE_MEMORY:
            self._pull_hinted.clear()
        commits = "commit" if behind == 1 else "commits"
        return (
            f"{base} has {behind} {commits} you have not pulled that change {rel}; "
            "pull (or rebase) before editing it to avoid a merge conflict"
        )

    def _join_payload(self) -> str:
        payload = JoinMessage(
            name=self.name,
            agent=self.agent,
            repo_id=self._wire_repo_id(self.repo_id),
            settings=self.settings,
            owner_token=self.owner_token,
            via_repo_lookup=self.via_repo_lookup,
            invite_secret=self.invite_secret,
            member_token=self.member_token,
            parent=self.parent[:64],
            subagent_type=self.subagent_type[:48],
            worktree=self._wire_worktree(),
        ).model_dump(mode="json")
        for label in ("parent", "subagent_type", "worktree"):
            if not payload.get(label):
                payload.pop(label, None)
        settings = payload.get("settings")
        if isinstance(settings, dict) and not settings.get("e2e"):
            # Only ever switch e2e on. A teammate on an older .hivelane.toml
            # (no e2e line) must not turn the room's encryption flag off for
            # everyone; the relay keeps the room's flag when the join omits it.
            settings.pop("e2e", None)
        if (
            isinstance(settings, dict)
            and self.settings is not None
            and "history_hours" not in self.settings.model_fields_set
        ):
            # Sent only when the .hivelane.toml sets it: the relay then keeps
            # the room's history setting (and what it has kept) as it was.
            settings.pop("history_hours", None)
        for secret in ("owner_token", "invite_secret", "member_token"):
            if payload.get(secret) is None:
                payload.pop(secret, None)
        if not payload.get("via_repo_lookup"):
            payload.pop("via_repo_lookup", None)
        return json.dumps(payload, separators=(",", ":"))

    def _wire_worktree(self) -> str:
        """The worktree name as the relay may see it: never in an end-to-end
        encrypted room, where a directory name can say what the work is."""
        if self.e2e_required or self.e2e_key is not None:
            return ""
        return self.worktree[:48]

    def describe_as(self, agent: str, worktree: str = "") -> None:
        """Relabel this member: the agent that turned out to be using it (a
        daemon joins before any hook has said which), and its worktree. The
        next join carries the new values; a live connection tells the relay
        now. Unknown never replaces a known agent."""
        agent = agent if agent in AGENT_KINDS else "unknown"
        new_agent = self.agent if agent == "unknown" else agent
        if new_agent == self.agent and worktree == self.worktree:
            return
        self.agent = new_agent  # type: ignore[assignment]
        self.worktree = worktree
        if self.live:
            self._send(MemberUpdate(agent=self.agent, worktree=self._wire_worktree()))

    # --- room ownership ------------------------------------------------------

    def decide_join(self, request_id: str, approve: bool) -> bool:
        """Answer a pending join request as the room's owner. False when this
        connection has no such request (or is not an owner)."""
        if not self.owner_token or request_id not in self.join_requests:
            return False
        self.join_requests.pop(request_id, None)
        self._send(JoinDecision(request_id=request_id, approve=approve))
        return True

    def set_policy(self, require_approval: bool) -> bool:
        if not self.owner_token:
            return False
        self._send(RoomPolicy(require_approval=require_approval))
        return True

    def pending_join_requests(self, now: Optional[float] = None) -> list[dict[str, Any]]:
        now = time.time() if now is None else now
        for request_id, request in list(self.join_requests.items()):
            if now - request["received_at"] > JOIN_REQUEST_TTL:
                del self.join_requests[request_id]
        return list(self.join_requests.values())

    def _e2e_problem(self) -> Optional[str]:
        """Why this e2e room cannot be joined, or None."""
        if not self.e2e_required:
            return None
        if self.e2e_key is None:
            return (
                f"room {self.room} is end-to-end encrypted (e2e = true in .hivelane.toml) but no "
                "room key is configured on this machine. Get the key from a teammate and run "
                f"`hivelane key set {self.room}` (or set {room_key_env_name(self.room)}), then `hivelane up` again"
            )
        if not crypto.available():
            return f"room {self.room} is end-to-end encrypted, which needs the e2e extra: {crypto.INSTALL_HINT}"
        return None

    def start(self) -> asyncio.Task[None]:
        """Start the relay loop on the running event loop (idempotent)."""
        if self._task is None:
            self._task = asyncio.create_task(self._relay_loop(), name=f"relay:{self.room}")
            self._task.add_done_callback(self._relay_loop_done)
        return self._task

    def _relay_loop_done(self, task: asyncio.Task[None]) -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None and self.fatal is None:
            self._set_fatal(f"internal error in the relay connection: {exc!r}")

    def _approval_unanswered(self, reason: str) -> bool:
        """A held join ended without an owner's answer (the hold timed out, or
        too many joins were waiting). Ask again later instead of giving up,
        still showing as waiting; after APPROVAL_ATTEMPTS asks, stop with a
        message that says what happened. True when the frame was handled."""
        if reason != APPROVAL_TIMED_OUT and not reason.startswith(APPROVAL_QUEUE_FULL_PREFIX):
            return False
        self.unanswered_asks += 1
        if self.unanswered_asks >= APPROVAL_ATTEMPTS:
            self.awaiting_approval = None
            self._set_fatal(
                f"no owner of room {self.room} answered the join request "
                f"(asked {self.unanswered_asks} times).\n"
                "Ask them to let you in, then run `hivelane up` again."
            )
            return True
        if self.awaiting_approval is None:
            self.awaiting_approval = {"request_id": "", "reason": "", "since": time.time()}
        self.awaiting_approval["reason"] = "no answer yet; asking again shortly"
        self.retry_after = max(self.retry_after, APPROVAL_RETRY_SECONDS)
        print(f"hivelane: room {self.room}: {reason}; asking the owner again in {APPROVAL_RETRY_SECONDS:.0f}s")
        return True

    def _set_fatal(self, message: str) -> None:
        self.fatal = message
        self.fatal_at = time.monotonic()
        # Not connected from this moment, though the socket still closes.
        self.connected = False
        self._fail_open_waiters()

    def _set_room_gone(self) -> None:
        self._set_fatal(
            f"Room not found: {self.room} is not on this relay. Rooms end when the relay "
            "restarts or nobody is in them for a while.\n"
            "If you started it, run `hivelane up` to get a new room. Otherwise ask whoever "
            "did for the new invite link and run `hivelane up --room <link>`."
        )

    def fail(self, message: str) -> None:
        """Go fatal now, closing the socket if one is open (a frame-driven
        fatal ends the receive loop by itself; this one may not get a frame)."""
        self._set_fatal(message)
        socket = self._socket
        if socket is not None:
            asyncio.get_running_loop().create_task(_close_quietly(socket))

    def _fail_open_waiters(self) -> None:
        """Answer every hook still waiting on the relay with "allow" now
        rather than at its timeout: the link they were asked over is gone."""
        for request_id, future in list(self._pending.items()):
            self._abandon(request_id)
            if not future.done():
                future.set_exception(RelayGone())
        self._pending.clear()
        self._pending_paths.clear()
        for _session, plan_future, _at in self._plan_waiters.values():
            if not plan_future.done():
                plan_future.set_exception(RelayGone())
        self._plan_waiters.clear()
        for task_future in self._task_waiters.values():
            if not task_future.done():
                task_future.set_exception(RelayGone())
        self._task_waiters.clear()
        for brief_future in self._brief_waiters.values():
            if not brief_future.done():
                brief_future.set_exception(RelayGone())
        self._brief_waiters.clear()
        for order_future in self._order_waiters.values():
            if not order_future.done():
                order_future.set_exception(RelayGone())
        self._order_waiters.clear()
        self.negotiation.fail_waiters(RelayGone())

    async def _relay_loop(self) -> None:
        problem = self._e2e_problem()
        if problem:
            self._set_fatal(problem)
            return
        backoff = 1.0
        while not self._stop.is_set():
            admitted_since: Optional[float] = None
            try:
                if self.repo_root is not None:
                    # A remote added (or a first commit made) since the last
                    # join changes the identity teammates' clones compute.
                    self.repo_id = await asyncio.to_thread(repo_id_for, self.repo_root)
                async with ws_connect(self.ws_url) as socket:
                    self._socket = socket
                    # A fresh join: any approval wait belonged to the old socket,
                    # and so did our places in the relay's wait queues.
                    self.awaiting_approval = None
                    self._queued.clear()
                    self._released.clear()
                    await socket.send(self._join_payload())
                    # Not `connected` yet: that waits for the relay's first
                    # ordinary frame (_admit), so a join it is about to refuse
                    # or hold never reads as connected.
                    self.last_relay_contact = time.time()
                    drain = asyncio.create_task(self._drain(socket))
                    try:
                        async for raw in socket:
                            self._handle_frame(raw)
                            if self.connected_since is not None:
                                admitted_since = self.connected_since
                            if self.fatal:
                                break
                    finally:
                        drain.cancel()
                        await asyncio.gather(drain, return_exceptions=True)
            except websockets.exceptions.InvalidURI as exc:
                self._set_fatal(f"invalid relay URL {self.server!r}: {exc}")
            except (OSError, websockets.exceptions.WebSocketException) as exc:
                closed = getattr(exc, "rcvd", None)
                if closed is not None and closed.code == CLOSE_ROOM_NOT_FOUND and self.fatal is None:
                    # The relay refuses an unknown room and hangs up at once,
                    # often before our join is sent: that send then fails and
                    # the room_rejected frame is never read. The code says it.
                    self._set_room_gone()
                elif self.connected:
                    print(
                        f"hivelane: relay connection lost for room {self.room} ({exc})",
                        file=sys.stderr,
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - a bug must cost a reconnect, not the room
                print(
                    f"hivelane: room {self.room}: internal error in the relay connection ({exc!r}); reconnecting",
                    file=sys.stderr,
                )
            finally:
                self._socket = None
                self.connected = False
                self.connected_since = None
                # Hooks still waiting on the dropped link fail open now.
                self._fail_open_waiters()

            if self.fatal or self._stop.is_set():
                return
            if admitted_since is not None and time.time() - admitted_since >= STABLE_SECONDS:
                # Only a link that held reset the backoff: a relay (or proxy)
                # that admits and then drops at once must not get hammered.
                backoff = 1.0
            if self.retry_after > 0:
                backoff = max(backoff, self.retry_after)
                self.retry_after = 0.0
            # Jittered, so a relay restart is not met by every daemon at once.
            delay = backoff * random.uniform(1 - BACKOFF_JITTER, 1 + BACKOFF_JITTER)
            print(
                f"hivelane: reconnecting to room {self.room} in {delay:.0f}s",
                file=sys.stderr,
            )
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass
            backoff = min(backoff * 2, MAX_BACKOFF)

    def _admit(self) -> None:
        """The relay answered our join with room traffic: we are in."""
        if self.connected or self._socket is None or self.fatal is not None:
            return
        self.connected = True
        self.connected_since = time.time()
        # Known again from this link's catch-up, if the room still has one.
        self.brief = None
        if self.brief_desk is not None:
            self.brief_desk.joined(self)
        print(f"hivelane: connected to room {self.room} as {self.name}")

    def _not_before(self, payload: str) -> float:
        """Monotonic time payload may go out: the relay silently drops an
        activity, intent or plan sent within 0.5 s of the previous one of its
        kind, so those are spaced SEND_SPACING apart (a reconnect's backlog
        then arrives whole instead of mostly dropped)."""
        kind = _payload_kind(payload)
        if kind not in PACED_KINDS:
            return 0.0
        last = self._last_sent.get(kind)
        return 0.0 if last is None else last + SEND_SPACING

    def _is_stale(self, payload: str) -> bool:
        """An edit_check whose hook already gave up: sending it late would
        still queue us behind (or claim) a file teammates wait for."""
        if _payload_kind(payload) != "edit_check":
            return False
        try:
            request_id = json.loads(payload).get("request_id")
        except (ValueError, AttributeError):
            return False
        return isinstance(request_id, str) and request_id in self._abandoned

    def _abandon(self, request_id: str) -> None:
        self._abandoned[request_id] = None
        while len(self._abandoned) > QUEUE_MEMORY:
            self._abandoned.popitem(last=False)

    async def _next_payload(self) -> str:
        """Next payload to send: any retained in-flight one, then priority, then bulk.

        A queue whose head is not due yet (SEND_SPACING) is skipped until it
        is, keeping each queue's order. The ready event is cleared before the
        queues are polled so a put landing during the poll either shows up in
        the poll or leaves the event set.
        """
        while True:
            if self._inflight is not None:
                return self._inflight
            self._outbox_ready.clear()
            now = time.monotonic()
            wake: Optional[float] = None
            for queue in (self._priority_outbox, self._outbox):
                while not queue.empty():
                    head = _peek(queue)
                    if head is not None and self._is_stale(head):
                        queue.get_nowait()
                        continue
                    due = self._not_before(head) if head is not None else 0.0
                    if due > now:
                        wake = due if wake is None else min(wake, due)
                        break
                    return queue.get_nowait()
            if wake is None:
                await self._outbox_ready.wait()
            else:
                try:
                    await asyncio.wait_for(self._outbox_ready.wait(), timeout=wake - now)
                except asyncio.TimeoutError:
                    pass

    async def _drain(self, socket: Any) -> None:
        while True:
            payload = await self._next_payload()
            self._inflight = payload
            await socket.send(payload)
            self._inflight = None
            kind = _payload_kind(payload)
            if kind in PACED_KINDS:
                self._last_sent[kind] = time.monotonic()
            self.last_relay_contact = time.time()

    async def close(self, grace: float = SHUTDOWN_GRACE) -> None:
        """Stop for good: flush debounced edits, give the outbox a moment to
        reach the relay, then close the socket and end the relay loop."""
        if self._closed:
            if self._task is not None:
                await asyncio.gather(self._task, return_exceptions=True)
            return
        self._closed = True
        self._stop.set()
        self.flush_batch()
        if self._batch_task is not None:
            self._batch_task.cancel()
        task = self._task
        if task is None:
            return
        if self._socket is None:
            # Connecting or backing off: there is nothing to deliver over a
            # socket that does not exist, so do not wait out a connect timeout.
            task.cancel()
        else:
            deadline = time.monotonic() + min(grace, FLUSH_GRACE)
            while self._socket is not None and self._has_backlog() and time.monotonic() < deadline:
                await asyncio.sleep(0.02)
            socket = self._socket
            if socket is not None:
                try:
                    await asyncio.wait_for(socket.close(), timeout=min(grace, 2.0))
                except Exception:  # noqa: BLE001 - closing is best effort
                    pass
        done, _ = await asyncio.wait({task}, timeout=grace)
        if not done:
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    def _handle_frame(self, raw: str | bytes) -> None:
        """Dispatch one relay frame.

        A bad frame must not kill the connection: every hook would then fail
        open and the user would lose coordination with no signal that it
        happened.
        """
        # Any frame, even one we cannot parse, proves the link is alive.
        self.last_relay_contact = time.time()
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError):
            print("hivelane: ignoring unparseable relay frame", file=sys.stderr)
            return
        if not isinstance(data, dict):
            return
        try:
            self._dispatch_frame(data)
        except ValidationError as exc:
            print(f"hivelane: ignoring malformed relay frame: {exc}", file=sys.stderr)
        except Exception as exc:  # noqa: BLE001 - see above: one frame, never the link
            kind = data.get("type")
            print(
                f"hivelane: ignoring a relay frame that could not be handled "
                f"({kind if isinstance(kind, str) else '?'}: {exc!r})",
                file=sys.stderr,
            )

    def _prune_plan_waiters(self) -> None:
        """Forget plans whose reply is long overdue (the relay sends none for a
        rate-limited or invalid plan), so the FIFO fallback stays in step and
        the table stays small."""
        cutoff = time.monotonic() - max(self.edit_check_timeout * 4, 30.0)
        for request_id, (_session, future, sent_at) in list(self._plan_waiters.items()):
            if sent_at < cutoff:
                self._plan_waiters.pop(request_id, None)
                if not future.done():
                    future.cancel()
        while len(self._plan_waiters) > 64:
            _, (_session, future, _at) = self._plan_waiters.popitem(last=False)
            if not future.done():
                future.cancel()

    def _on_plan_conflicts(self, conflicts: PlanConflicts, request_id: Optional[str] = None) -> None:
        """Pair a reply with its plan: by the request_id the relay echoes, or
        (a relay that does not) the oldest plan still waiting. One whose plan
        ack is still waiting goes on that ack; otherwise it is kept as a note
        for the session's next pre_edit ack."""
        if request_id:
            waiter = self._plan_waiters.pop(request_id, None)
            if waiter is None:
                return
        else:
            self._prune_plan_waiters()
            if not self._plan_waiters:
                return
            _, waiter = self._plan_waiters.popitem(last=False)
        session_id, future, _sent_at = waiter
        if self.e2e_key is not None:
            conflicts = self._open_plan_conflicts(conflicts)
        if not future.done():
            future.set_result(conflicts)
            return
        note = plan_conflict_note(conflicts)
        if note:
            self._add_session_note(session_id, note)

    def _note_feedback(self, event: dict[str, Any]) -> None:
        """A dashboard's useful/noise tally (OutcomeBook ignores it: room-wide
        and unattributed, so not a label for our own decision)."""
        if self.outcomes is None:
            return
        try:
            self.outcomes.observe_feedback(
                str(event.get("decision_id") or ""),
                int(event.get("useful_count") or 0),
                int(event.get("noise_count") or 0),
            )
        except (TypeError, ValueError):
            # A malformed vote from the relay: drop it, the ledger stays as it was.
            pass

    def _note_peer_activity(self, event: dict[str, Any]) -> None:
        """Remember signature changes in a teammate's diffs (depgraph notes)."""
        user_id = event.get("user_id")
        if not isinstance(user_id, str) or user_id in self._self_ids:
            return
        at = event.get("timestamp")
        repo_id = self._local_repo_id(str(event.get("repo_id") or ""))
        if self.ghost_sink is not None:
            try:
                self.ghost_sink(repo_id, event)
            except Exception as exc:  # noqa: BLE001 - bookkeeping must not drop the frame
                print(f"hivelane: ghost merge could not record activity ({exc!r})", file=sys.stderr)
        for change in event.get("changes") or []:
            if isinstance(change, dict) and change.get("diff") and change.get("file_path"):
                self.deps.record_peer_diff(
                    user_id,
                    str(change["file_path"]),
                    str(change["diff"]),
                    at if isinstance(at, (int, float)) else None,
                    repo_id,
                    [s for s in change.get("symbols") or [] if isinstance(s, str)],
                )

    def _note_peers(self, event: dict[str, Any]) -> None:
        user_id = event.get("user_id")
        if not isinstance(user_id, str):
            user_id = None
        if event.get("type") == "user_left":
            if user_id:
                self._peers.discard(user_id)
            return
        if user_id and user_id not in self._self_ids:
            self._peers.add(user_id)
            if event.get("type") == "user_joined":
                # Whether the relay binds the name (hivelane/trust.py caps
                # trust for names it does not).
                self.peer_bound[user_id] = event.get("name_bound") is True
        users = event.get("users")
        for other in users if isinstance(users, list) else []:
            if isinstance(other, str) and other and other not in self._self_ids:
                self._peers.add(other)

    def _on_member_token(self, data: dict[str, Any]) -> None:
        """The relay let us in (approved, or by invite link) and hands us a
        token so the next connection is not asked again."""
        token = data.get("token")
        if not isinstance(token, str) or not token:
            return
        self.member_token = token
        self._store_member_token(token)

    def _store_member_token(self, token: Optional[str]) -> None:
        """Keep (or with None forget) this room's member token in the
        personal config, next to owner_tokens. Never the project file."""
        if not token:
            self.member_token = None
        if not self.remember_tokens:
            return
        from hivelane.config import set_personal_secret

        try:
            set_personal_secret("member_tokens", self.room, token, self.server)
        except (ConfigFileError, OSError, ValueError) as exc:
            print(
                f"hivelane: room {self.room}: could not save the member token ({exc}); "
                "the next reconnect may ask an owner again",
                file=sys.stderr,
            )

    def _on_join_request(self, data: dict[str, Any]) -> None:
        """Someone waits at the door of a room we own: keep it for `hivelane
        status` / `hivelane room approve`, and say so in the log (one plain
        line: the background daemon's console is a log file)."""
        request_id = str(data.get("request_id") or "")
        if not request_id:
            return
        name = str(data.get("name") or "someone")
        agent = str(data.get("agent") or "unknown")
        self.join_requests[request_id] = {
            "request_id": request_id,
            "name": name,
            "agent": agent,
            "timestamp": data.get("timestamp"),
            "received_at": time.time(),
        }
        while len(self.join_requests) > 64:
            self.join_requests.popitem(last=False)
        print(
            f"hivelane: room {self.room}: {name} ({agent}) asks to join; "
            f"approve with `hivelane room approve {request_id}` "
            f"or deny with `hivelane room deny {request_id}`"
        )

    def _note_room_settings(self, event: dict[str, Any]) -> None:
        """A teammate's .hivelane.toml turned e2e on while ours says nothing of
        it: stop rather than keep sending them cleartext."""
        if event.get("type") != "room_settings" or not event.get("e2e"):
            return
        if self.e2e_required:
            return
        self._set_fatal(
            f"room {self.room} is end-to-end encrypted (set by {event.get('set_by') or 'a teammate'}), "
            "but this repo's .hivelane.toml does not say `e2e = true`. Pull the latest "
            ".hivelane.toml (and get the room key: `hivelane key set "
            f"{self.room}`), then run `hivelane up` again"
        )

    def _dispatch_frame(self, data: dict[str, Any]) -> None:
        kind = data.get("type")

        if kind == "join_pending":
            self.awaiting_approval = {
                "request_id": str(data.get("request_id") or ""),
                "reason": str(data.get("reason") or ""),
                "since": time.time(),
            }
            print(
                f"hivelane: room {self.room}: waiting for an owner to approve this join"
                + (f" ({data['reason']})" if data.get("reason") else "")
            )
            return
        if kind not in _NOT_ADMISSION:
            if self.awaiting_approval is not None:
                # Anything else after join_pending is the room's normal
                # traffic: an owner let us in.
                print(f"hivelane: room {self.room}: join approved")
                self.awaiting_approval = None
            self.unanswered_asks = 0
            # The relay's first ordinary frame (it sends the joiner its own
            # user_joined) is what admits us.
            self._admit()

        if kind == "join_request":
            self._on_join_request(data)
            return

        if kind == "join_resolved":
            request_id = str(data.get("request_id") or "")
            if request_id:
                self.join_requests.pop(request_id, None)
            return

        if kind == "room_policy_update":
            self.require_approval = bool(data.get("require_approval"))
            return

        if kind == "member_token":
            self._on_member_token(data)
            return

        if kind == "room_access":
            if self.owner_token:
                self.room_access = data
            return

        if kind == "file_released":
            self._on_file_released(data)
            return

        if kind == "file_requested":
            self._on_file_requested(data)
            return

        if kind == "nudged":
            self._on_nudged(data)
            return

        if kind in ("negotiate_reply", "negotiation_update"):
            self.negotiation.on_frame(data)
            return

        if kind == "edit_check_response":
            response = EditCheckResponse.model_validate(data)
            rel = self._pending_paths.pop(response.request_id, None)
            if self.e2e_key is not None and rel is not None:
                response = self._open_response(response, rel)
            self._peers.update(other.user_id for other in response.others)
            if response.decision in ("warn", "block"):
                self.last_alert = {
                    "kind": response.decision,
                    "file_path": rel or response.file_path,
                    "others": [other.user_id for other in response.others][:8],
                    "at": time.time(),
                }
            future = self._pending.pop(response.request_id, None)
            if future is not None and not future.done():
                future.set_result(response)
            return

        if kind == "task_reply":
            reply = TaskReply.model_validate(data)
            waiter = self._task_waiters.pop(reply.request_id, None)
            if waiter is not None and not waiter.done():
                waiter.set_result(reply)
            return

        if kind == "brief_reply":
            brief_reply = BriefReply.model_validate(data)
            brief_waiter = self._brief_waiters.pop(brief_reply.request_id, None)
            if brief_waiter is not None and not brief_waiter.done():
                brief_waiter.set_result(brief_reply)
            return

        if kind == "brief_update":
            self._on_brief_update(data)
            return

        if kind == "merge_order":
            order = MergeOrder.model_validate(data)
            order_waiter = self._order_waiters.pop(order.request_id, None)
            if order_waiter is not None and not order_waiter.done():
                order_waiter.set_result(order)
            return

        if kind == "plan_conflicts":
            echoed = data.get("request_id")
            self._on_plan_conflicts(
                PlanConflicts.model_validate(data), echoed if isinstance(echoed, str) else None
            )
            return

        if kind == "hivelane_feed":
            for event in data.get("events") or []:
                if not isinstance(event, dict):
                    continue
                if event.get("type") == "brief_update":
                    # Live changes come batched, only a joiner's catch-up bare.
                    self._on_brief_update(event)
                    continue
                self._note_peers(event)
                self._note_room_settings(event)
                event = self._open_feed_event(event)
                if event.get("type") == "activity_update":
                    self._note_peer_activity(event)
                elif event.get("type") == "decision_feedback_update":
                    self._note_feedback(event)
                elif event.get("type") == "exploration_update":
                    self.exploration_peers.apply(event, self._self_ids)
            return

        self._note_room_settings(data)
        data = self._open_feed_event(data)
        if kind == "activity_update":
            self._note_peer_activity(data)
        elif kind == "decision_feedback_update":
            self._note_feedback(data)
        elif kind == "exploration_update":
            # A joiner's catch-up: each teammate's whole record.
            self.exploration_peers.apply(data, self._self_ids)

        # Join catch-up and other point-to-point events arrive unbatched, so the
        # same bookkeeping has to run on a bare frame as on a feed event.
        self._note_peers(data)

        if kind == "rate_limited":
            # Not fatal: the relay is throttling, not refusing. Honour its window
            # so reconnecting does not keep the limiter pinned.
            try:
                self.retry_after = min(max(float(data.get("retry_after") or 0), 0.0), 3600.0)
            except (TypeError, ValueError):
                self.retry_after = 0.0
            print(
                f"hivelane: relay is throttling connections ({data.get('reason', '')})",
                file=sys.stderr,
            )
            return

        if kind == "version_rejected":
            self._set_fatal(
                f"{data.get('reason', 'this hivelane build is too old for the relay')}\n"
                f"(relay speaks protocol {data.get('server_protocol', '?')}, "
                f"needs at least {data.get('min_supported', '?')}; "
                f"this build speaks {PROTOCOL_VERSION})"
            )
            return

        if kind == "name_rejected":
            self._set_fatal(
                f"the relay rejected the name {self.name!r}: {data.get('reason', '')}\n"
                f"{self.rename_hint}"
            )
        elif kind == "room_rejected":
            if self._approval_unanswered(str(data.get("reason") or "")):
                return
            if str(data.get("reason") or "") == MEMBER_REVOKED:
                self.awaiting_approval = None
                self._store_member_token(None)
                self._set_fatal(
                    f"an owner of room {self.room} removed this machine from the room.\n"
                    "Ask them for a fresh invite link, then run `hivelane up --room <link>`."
                )
                return
            if str(data.get("reason") or "") == APPROVAL_DECLINED:
                self.awaiting_approval = None
                self._set_fatal(
                    f"an owner of room {self.room} turned this join away.\n"
                    "Ask them to let you in, then run `hivelane up` again."
                )
                return
            if str(data.get("reason") or "").startswith("Room not found"):
                self._set_room_gone()
                return
            self._set_fatal(
                f"the relay rejected room {self.room!r}: {data.get('reason', '')}\n"
                "Check the room code, or have a teammate create the room first."
            )


# Relay frames that answer a join without admitting it.
_NOT_ADMISSION = frozenset(
    {"join_pending", "room_rejected", "name_rejected", "version_rejected", "rate_limited"}
)


def _payload_kind(payload: str) -> str:
    """The "type" of a frame we serialised (pydantic writes it first)."""
    prefix = '{"type":"'
    if payload.startswith(prefix):
        end = payload.find('"', len(prefix))
        if end > 0:
            return payload[len(prefix) : end]
    try:
        kind = json.loads(payload).get("type")
    except (ValueError, AttributeError):
        return ""
    return kind if isinstance(kind, str) else ""


def _peek(queue: asyncio.Queue[str]) -> Optional[str]:
    """The next item of queue without taking it (None if it cannot tell)."""
    items = getattr(queue, "_queue", None)
    try:
        return items[0] if items else None
    except (TypeError, IndexError, KeyError):
        return None


def _chunk_changes(changes: list[FileChange], budget: int) -> list[list[FileChange]]:
    """changes split into activity-message-sized groups: at most
    MAX_FILES_PER_MESSAGE files, and roughly budget bytes of JSON each (a
    frame over the relay's cap closes the socket and loses the batch)."""
    chunks: list[list[FileChange]] = []
    current: list[FileChange] = []
    size = 0
    budget = max(budget, 16 * 1024)
    for change in changes:
        # JSON escaping (newlines, quotes) roughly doubles a diff at worst.
        cost = 256 + len(change.file_path) + 64 * len(change.symbols) + 2 * len(change.diff.encode("utf-8", "replace"))
        if current and (len(current) >= MAX_FILES_PER_MESSAGE or size + cost > budget):
            chunks.append(current)
            current, size = [], 0
        current.append(change)
        size += cost
    if current:
        chunks.append(current)
    return chunks


def _seal_activity(key: crypto.RoomKey, message: ActivityMessage) -> str:
    """The activity blob, cut down until it fits the relay's blob limit:
    whole diffs, then truncated ones, then paths and symbols alone."""

    def envelope(limit: Optional[int], prompt: Optional[str]) -> dict[str, Any]:
        return {
            "v": 1,
            "prompt": prompt,
            "branch": message.branch,
            "base_commit": message.base_commit,
            "changes": [
                {
                    "file_path": change.file_path,
                    "diff": change.diff if limit is None else change.diff[:limit],
                    "symbols": list(change.symbols),
                }
                for change in message.changes
            ],
        }

    blob = ""
    for limit, prompt in (
        (None, message.prompt),
        (E2E_DIFF_FALLBACK_CHARS, message.prompt),
        (0, (message.prompt or "")[:500] or None),
    ):
        blob = key.seal("activity", envelope(limit, prompt))
        if len(blob) <= E2E_BLOB_BUDGET:
            return blob
    # Still over (a great many files or symbols): paths alone. Never a blob
    # past the relay's limit, which would drop the whole activity.
    bare = {
        "v": 1,
        "prompt": None,
        "branch": message.branch,
        "base_commit": message.base_commit,
        "changes": [{"file_path": c.file_path, "diff": "", "symbols": []} for c in message.changes],
    }
    blob = key.seal("activity", bare)
    return blob if len(blob) <= E2E_BLOB_BUDGET else ""


# Set while hivelane/shell_watch.py checks or reports a shell command's files
# (its background reporting task inherits it): those pre_edit / post_edit
# events have no hook output of their own to carry negotiation context.
_IN_SHELL_WATCH: contextvars.ContextVar[bool] = contextvars.ContextVar("hivelane_in_shell_watch", default=False)


def negotiation_context_events(agent: str) -> tuple[str, ...]:
    """The event kinds agent's adapter renders context on (none for an
    agent without an adapter)."""
    try:
        from hivelane import adapters

        return tuple(getattr(adapters.load(agent), "context_events", ()))
    except Exception:  # noqa: BLE001 - unknown agent: nothing to render with
        return ()


def with_note(ack: EventAck, note: str) -> EventAck:
    """ack with a local warn-level note: allow becomes warn, an existing
    warn/block keeps its decision and gains the note."""
    reason = f"{ack.reason}; {note}" if ack.reason else note
    decision = "warn" if ack.decision == "allow" else ack.decision
    return ack.model_copy(update={"decision": decision, "reason": reason})


def plan_conflict_note(conflicts: PlanConflicts) -> str:
    """One line naming who is editing / planning which of the plan's files."""
    parts: list[str] = []
    for conflict in conflicts.conflicts[:5]:
        verb = "is editing" if conflict.kind == "edited" else "plans to edit"
        ago = int(conflict.seconds_ago)
        when = f"{ago // 60} min ago" if ago >= 60 else f"{ago}s ago"
        # A teammate's summary is quoted as theirs: it cannot close our quotes.
        summary = conflict.summary[:80].replace('"', "'") if conflict.summary else ""
        task = f' for "{summary}"' if summary else ""
        parts.append(f"{conflict.user_id} {verb} {conflict.file_path}{task} ({when})")
    if not parts:
        return ""
    text = "your plan overlaps teammates' work: " + "; ".join(parts)
    extra = len(conflicts.conflicts) - len(parts)
    if extra > 0:
        text += f" (and {extra} more)"
    return text


# --- the per-machine daemon -------------------------------------------------------


class RepoRegistration(BaseModel):
    """POST /repos body: everything a repo's config says about coordinating it."""

    root: str
    room: str
    relay: str = DEFAULT_SERVER
    name: Optional[str] = None
    # Ignored by repos the daemon coordinates on its own; the hooks say which
    # agent is at work (Daemon._open_lane).
    agent: AgentKind = "unknown"
    settings: Optional[RoomSettings] = None
    ignore: list[str] = []
    share_diffs: bool = True
    plan_tasks: bool = True
    shell_edits: str = DEFAULT_SHELL_EDITS
    exploration: Literal["summaries", "paths", "local", "off"] = "summaries"
    negotiation_context: bool = True
    redact: bool = True
    redact_patterns: list[str] = []
    # The e2e room passphrase (settings.e2e rooms), resolved by the CLI from
    # HIVELANE_ROOM_KEY or the personal config. Loopback and token-guarded;
    # never echoed back by /status.
    room_key: Optional[str] = None
    # The room's owner token, if this machine created the room.
    owner_token: Optional[str] = None
    # True when this room was found automatically via relay repo lookup.
    via_repo_lookup: bool = False
    # The share link's invite secret and the member token the relay issued
    # earlier, from the personal config. Never echoed back by /status.
    invite_secret: Optional[str] = None
    member_token: Optional[str] = None


class RepoRef(BaseModel):
    root: str


class OutcomeFeedback(BaseModel):
    """`hivelane feedback`: a vote on one recorded warn/block (its short id
    from `hivelane stats --recent`, or the relay's decision_id)."""

    ref: str = Field(..., min_length=6, max_length=64)
    useful: bool
    root: str = ""


class JoinAnswer(BaseModel):
    """POST /rooms/decide body: an owner's answer to a join request."""

    request_id: str
    approve: bool


class PolicyChange(BaseModel):
    """POST /rooms/policy body: an owner's join policy for root's room."""

    root: str
    require_approval: bool


class TaskOp(BaseModel):
    """POST /tasks body (`hivelane task ...`, the MCP task tools): one
    operation on the task list of the repo `cwd` belongs to."""

    cwd: str
    op: str
    task_id: str = ""
    next: bool = False
    title: str = ""
    body: str = ""
    files: list[str] = []
    depends_on: list[str] = []
    lease_seconds: float = Field(default=1800.0, ge=60, le=28800)
    text: str = ""
    include_closed: bool = False
    suggested_for: str = Field(default="", max_length=64)
    # create: directories to reserve, a command to run before done, and how
    # the work lands. done / land: where it is. claim: which chat takes it.
    areas: list[str] = []
    check: str = ""
    landing: Literal["", "push", "pr"] = ""
    branch: str = ""
    commit: str = ""
    pr: Optional[int] = Field(default=None, ge=0)
    landed: Optional[bool] = None
    issue: Optional[int] = Field(default=None, ge=0)
    claim_tag: str = Field(default="", max_length=64)


class OrderQuery(BaseModel):
    """POST /order body (`hivelane order`): the landing order for the repo
    `cwd` belongs to, or every repo of its room with all_repos."""

    cwd: str
    all_repos: bool = False


class ExplorationOp(BaseModel):
    """POST /exploration body: share a summary of an explored area, or show
    what teammates' agents explored (hivelane/exploration.py)."""

    cwd: str
    op: Literal["share", "show"] = "share"
    area: str = Field("", max_length=1024)
    text: str = Field("", max_length=4000)
    files: list[str] = Field(default_factory=list, max_length=200)
    session_id: str = Field("", max_length=128)
    agent: str = Field("unknown", max_length=64)


class NegotiateOp(BaseModel):
    """POST /negotiate body (`hivelane ask` / `reply` / `yield` / `requests`,
    the MCP negotiation tools): one negotiation operation in the repo `cwd`
    belongs to. file_path as typed (absolute, cwd- or repo-relative)."""

    cwd: str
    op: str
    file_path: str = ""
    symbols: list[str] = Field(default=[], max_length=32)
    text: str = Field(default="", max_length=2000)
    to: str = Field(default="", max_length=64)
    thread_id: str = Field(default="", max_length=32)
    session_id: str = Field(default="", max_length=256)


class ApprovalOp(BaseModel):
    """POST /approvals body (`hivelane requests approve|deny`, `hivelane
    trust --list`): the user's decisions about held negotiation messages.
    Deliberately not in the MCP server (hivelane/mcp_server.py) and never
    taken from hook payloads or the relay; see docs/negotiation.md."""

    cwd: str
    op: str
    thread_id: str = Field(default="", max_length=32)


class WaitRequest(BaseModel):
    """POST /wait body (`hivelane wait`): wait up to timeout seconds for
    file_path (absolute, cwd-relative, or repo-relative) to be free."""

    cwd: str
    file_path: str
    timeout: float = Field(default=5.0, ge=0, le=WAIT_SLICE_MAX)


_UNROUTED = object()

# Single-room compatibility: on Daemon(room, name) these read and write the one
# connection, as they did when the daemon was that connection.
_DELEGATED = (
    "room",
    "name",
    "agent",
    "connected",
    "fatal",
    "retry_after",
    "last_relay_contact",
    "connected_since",
    "repo_id",
    "ws_url",
    "_priority_outbox",
    "_outbox",
    "_outbox_ready",
    "_inflight",
    "_pending",
    "_peers",
    "_old_content",
    "_batch",
    "_last_prompt",
    "_send",
    "_next_payload",
    "_drain",
    "_handle_frame",
    "_dispatch_frame",
    "_note_peers",
    "_remember_old",
    "flush_batch",
)


def _reject_cross_origin(request: Request) -> None:
    """Browsers send Origin on every cross-site POST (and on DNS-rebound
    ones); hooks and the CLI never do. Without this any web page could shut
    the daemon down or point it at a room of its choosing."""
    if request.headers.get("origin"):
        raise HTTPException(status_code=403, detail="cross-origin requests are not accepted")


_TOKEN_HEADER_KEY = auth.TOKEN_HEADER.lower().encode("ascii")


class LocalGuard:
    """ASGI middleware in front of every daemon route.

    1. Host must be 127.0.0.1:<port> or localhost:<port>. A DNS-rebinding page
       reaches the loopback socket under its own hostname, and this is the one
       header it cannot forge (421 otherwise).
    2. Every route except `GET /health` needs X-Hivelane-Token equal to the
       install's token (constant-time compare; 401 otherwise). On a mismatch
       the token file is re-read once, so a token regenerated on disk while the
       daemon runs (a deleted HIVELANE_HOME, say) heals instead of locking
       every client out until a restart.

    Plain ASGI rather than @app.middleware: BaseHTTPMiddleware costs a task
    and a memory stream per request, and every edit's hook waits on this one.
    """

    def __init__(self, app: Any, daemon: "Daemon") -> None:
        self.app = app
        self.daemon = daemon

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        host = b""
        presented = b""
        for name, value in scope.get("headers") or ():
            if name == b"host":
                host = value
            elif name == _TOKEN_HEADER_KEY:
                presented = value
        if host.lower() not in self.daemon.allowed_hosts():
            await _plain_reply(send, 421, "this daemon only answers requests for 127.0.0.1 or localhost")
            return
        if scope.get("path") == "/health" and scope.get("method") in ("GET", "HEAD"):
            await self.app(scope, receive, send)
            return
        if not self.daemon.token_matches(presented):
            await _plain_reply(
                send,
                401,
                f"missing or wrong {auth.TOKEN_HEADER} header (the token is in {auth.token_path()})",
            )
            return
        await self.app(scope, receive, send)


async def _plain_reply(send: Any, status: int, detail: str) -> None:
    body = json.dumps({"detail": detail}).encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("ascii")),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


class Daemon:
    """The loopback HTTP endpoint for agent hooks, routing each event by its
    cwd to the repo it belongs to.

    Daemon(room, name, ...) is single-room mode (`hivelane join`): one
    connection that every event falls through to whatever its cwd, with the
    old exit-on-fatal behaviour. Daemon() is multi-repo mode (`hivelane serve`):
    repos are registered over POST /repos or on first sight of a .hivelane.toml,
    and a repo the relay turns away is reported in /status, not fatal to the
    daemon. Explicit registrations work in both modes.
    """

    def __init__(
        self,
        room: Optional[str] = None,
        name: Optional[str] = None,
        *,
        agent: AgentKind = "claude-code",
        server: str = DEFAULT_SERVER,
        port: int = DEFAULT_PORT,
        batch_seconds: float = BATCH_SECONDS,
        edit_check_timeout: float = EDIT_CHECK_TIMEOUT,
        root: Optional[str] = None,
        settings: Optional[dict[str, float] | RoomSettings] = None,
        ignore: Iterable[str] = (),
        share_diffs: bool = True,
        auto_register: Optional[bool] = None,
        token: Optional[str] = None,
        room_key: Optional[str] = None,
        owner_token: Optional[str] = None,
        redact: bool = True,
        redact_patterns: Iterable[str] = (),
        invite_secret: Optional[str] = None,
    ) -> None:
        if (room is None) != (name is None):
            raise ValueError("room and name go together: both for single-room mode, neither for multi-repo")
        self.port = port
        self.server = server
        # The secret every HTTP caller presents (hivelane.auth). None until the
        # daemon serves: run() loads or creates HIVELANE_HOME/token then, so
        # tests driving handle_event directly never touch the file.
        self.token: Optional[str] = token
        self._token_pinned = token is not None
        self._token_path: Optional[Path] = None
        self._timing = {"batch_seconds": batch_seconds, "edit_check_timeout": edit_check_timeout}
        # Explicit project root (--root). Replaces git discovery for path keys:
        # outside a repo it is the only anchor teammates can share.
        self.root: Optional[Path] = Path(root).expanduser().resolve() if root else None

        # Prompt blame: every connection journals its edits through this.
        self.provenance = provenance.Recorder()
        self._default: Optional[RepoBinding] = None
        if room is not None and name is not None:
            room_settings = _room_settings(settings)
            connection = RoomConnection(
                room,
                name,
                agent=agent,
                server=server,
                batch_seconds=batch_seconds,
                edit_check_timeout=edit_check_timeout,
                settings=room_settings,
                e2e_key=_room_key(room_settings, room_key, room),
                owner_token=owner_token,
                invite_secret=invite_secret,
            )
            connection.provenance = self.provenance
            self._default = RepoBinding(
                root=self.root,
                connection=connection,
                ignore=IgnoreRules(ignore),
                share_diffs=share_diffs,
                redactor=_redactor(redact, redact_patterns),
            )
        # Single-room mode sends everything to its room, as it always has; only
        # the per-machine daemon adopts repos from their .hivelane.toml.
        self.auto_register = (self._default is None) if auto_register is None else auto_register

        self._bindings: dict[Path, RepoBinding] = {}
        self._route_cache: dict[str, Any] = {}
        self._negative: dict[str, float] = {}
        # Roots explicitly disconnected: never re-adopted from their config
        # until registered again, or `hivelane disconnect` would not stick.
        self._disabled: set[Path] = set()
        self._discovering: dict[str, asyncio.Task[Optional[RepoBinding]]] = {}
        # Where single-room mode was started, for display in /status.
        self._anchor: Optional[Path] = None

        # Agent lanes (see LANES_ENABLED): (id(primary), lane key) -> Lane,
        # and which lane holds each primary connection.
        self.lanes_enabled = LANES_ENABLED
        self._lanes: dict[tuple[int, tuple[str, str, str]], Lane] = {}
        self._primary_holder: dict[int, Lane] = {}
        self._lane_locks: dict[tuple[int, tuple[str, str, str]], asyncio.Lock] = {}
        self._closing: set[asyncio.Task[Any]] = set()
        self._lane_sweeper: Optional[asyncio.Task[None]] = None
        # session_id -> [(subagent type asked for, task text, monotonic)].
        self._delegations: OrderedDict[str, list[tuple[str, str, float]]] = OrderedDict()
        # Agents' plans mirrored as room tasks (hivelane/plan_tasks.py).
        self.plan_tasks = PlanTasks(PlanMemory())
        # One idea to agents that split the work: the brief, whether finished
        # work has landed, what an agent does next, and the GitHub mirror.
        # Imported here: these four name this module's classes in their types.
        from hivelane.autopilot import Autopilot
        from hivelane.brief import BriefDesk
        from hivelane.github_mirror import GithubMirror
        from hivelane.landing import LandingWatch

        self.briefs = BriefDesk(self)
        self.landing = LandingWatch(self)
        self.autopilot = Autopilot(self)
        # A brief this person approved for autopilot may reach their agents.
        self.briefs.approved = lambda relay, room, digest: self.autopilot.approvals().brief_ok(relay, room, digest)
        self.github = GithubMirror(self)
        # Warn/block outcomes, calibration and the ledger (hivelane/outcome_book.py).
        self.outcomes = OutcomeBook()
        # Shell commands' snapshots, waiting for the command to finish.
        self.shell = ShellWatch()
        # Shared exploration memory (hivelane/exploration.py).
        self.exploration = explore_mod.Exploration()
        # Repo routing beyond the cwd (agents started above their repo):
        # session_id -> repo root, intents waiting for one, nested lookups.
        self._session_roots: OrderedDict[str, Path] = OrderedDict()
        # What our own text has cost each chat, which limits shared notes.
        self.text_budget = TextBudget()
        # Sessions already told that their repo is coordinated (_with_status).
        self._status_told: OrderedDict[str, bool] = OrderedDict()
        self._pending_intents: OrderedDict[str, tuple[NormalizedEvent, float]] = OrderedDict()
        self._nested: dict[str, tuple[float, Optional[Path]]] = {}
        # Pending (unpushed) work: one scanner per repo root, the task that
        # runs them, and the monotonic time an edit asked for an early scan.
        self.pending_enabled = PENDING_ENABLED
        self._pending_scanners: dict[Path, pending_work.PendingScanner] = {}
        self._pending_task: Optional[asyncio.Task[None]] = None
        self._pending_due: Optional[float] = None
        # Ghost merges (hivelane/ghost_merge.py): off unless a repo's
        # .hivelane.toml turns them on; rounds run in a worker thread.
        self.ghost = ghost_merge.GhostMerge()
        self._ghost_task: Optional[asyncio.Task[None]] = None

        self._stopping = asyncio.Event()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._running = False

        self.app = self._build_app()

    # --- single-room compatibility ---------------------------------------------

    @property
    def connection(self) -> RoomConnection:
        """The single-room connection (Daemon(room, name) only)."""
        if self._default is None:
            raise AttributeError("a multi-repo daemon has no single connection")
        return self._default.connection

    @property
    def batch_seconds(self) -> float:
        if self._default is not None:
            return self._default.connection.batch_seconds
        return self._timing["batch_seconds"]

    @batch_seconds.setter
    def batch_seconds(self, value: float) -> None:
        self._timing["batch_seconds"] = value
        if self._default is not None:
            self._default.connection.batch_seconds = value

    @property
    def edit_check_timeout(self) -> float:
        if self._default is not None:
            return self._default.connection.edit_check_timeout
        return self._timing["edit_check_timeout"]

    @edit_check_timeout.setter
    def edit_check_timeout(self, value: float) -> None:
        self._timing["edit_check_timeout"] = value
        if self._default is not None:
            self._default.connection.edit_check_timeout = value

    # --- local HTTP ----------------------------------------------------------

    def allowed_hosts(self) -> tuple[bytes, ...]:
        """Host header values LocalGuard accepts (lowercase)."""
        port = str(self.port).encode("ascii")
        return (b"127.0.0.1:" + port, b"localhost:" + port)

    def ensure_token(self) -> str:
        if self.token is None:
            # Pinned at first use: the file this daemon trusts does not move
            # if HIVELANE_HOME changes under it later.
            self._token_path = auth.token_path()
            self.token = auth.ensure_token(self._token_path)
        return self.token

    def current_token(self) -> str:
        """The token to prove: the one on disk, so a token regenerated while
        the daemon runs heals here too (as in token_matches)."""
        token = self.ensure_token()
        if self._token_pinned:
            return token
        fresh = auth.read_token(self._token_path)
        if fresh and fresh != token:
            print("hivelane: the token file changed on disk; using the new token")
            self.token = fresh
            return fresh
        return token

    def token_matches(self, presented: bytes) -> bool:
        """Constant-time check of a request's X-Hivelane-Token."""
        expected = self.ensure_token().encode("ascii")
        if presented and hmac.compare_digest(presented, expected):
            return True
        if not presented or self._token_pinned:
            return False
        fresh = auth.read_token(self._token_path)
        if fresh is None or fresh == self.token:
            return False
        if hmac.compare_digest(presented, fresh.encode("ascii")):
            print("hivelane: the token file changed on disk; using the new token")
            self.token = fresh
            return True
        return False

    def _build_app(self) -> FastAPI:
        app = FastAPI(title="hivelane-daemon", docs_url=None, redoc_url=None)
        app.add_middleware(LocalGuard, daemon=self)

        @app.get("/health")
        async def health(nonce: Optional[str] = None) -> dict[str, Any]:
            # Unauthenticated, so it says nothing beyond "a hivelane daemon is
            # here": enough for `is_running` and for a client to tell a token
            # problem from a dead port. With a nonce it also proves this is the
            # install's daemon (auth.daemon_proof), so clients never hand their
            # token or content to another process on this port.
            body: dict[str, Any] = {"ok": True, "service": "hivelane-daemon"}
            if nonce is not None and auth.NONCE_RE.fullmatch(nonce):
                body["proof"] = auth.daemon_proof(self.current_token(), nonce)
            return body

        @app.get("/status")
        async def status() -> dict[str, Any]:
            return self.status()

        @app.get("/bee")
        async def bee() -> dict[str, Any]:
            # The desktop bee's whole view (hivelane/bee.py): small, so the
            # badge can poll it every couple of seconds.
            from hivelane.bee import bee_state

            # The snapshot is taken here, on the loop; building the view may
            # probe a local relay for its dashboard (hivelane/links.py), so
            # that runs off the loop and never stalls a hook.
            return await asyncio.to_thread(bee_state, self.status())

        @app.post("/events")
        async def events(event: NormalizedEvent, request: Request) -> EventAck:
            if event.kind == "turn_end":
                ack = await while_connected(request.is_disconnected, self.handle_event(event)) or EventAck()
            else:
                ack = await self.handle_event(event)
            if not will_ask_again(event, ack):
                self.text_budget.charge(event, ack)
            return ack

        @app.post("/repos")
        async def add_repo(body: RepoRegistration, request: Request) -> dict[str, Any]:
            _reject_cross_origin(request)
            try:
                binding = await self.register(
                    body.root,
                    body.room,
                    relay=body.relay,
                    name=body.name,
                    agent=body.agent,
                    settings=body.settings,
                    ignore=body.ignore,
                    share_diffs=body.share_diffs,
                    plan_tasks=body.plan_tasks,
                    shell_edits=body.shell_edits,
                    exploration=body.exploration,

                    negotiation_context=body.negotiation_context,
                    redact=body.redact,
                    redact_patterns=body.redact_patterns,
                    room_key=body.room_key,
                    owner_token=body.owner_token,
                    via_repo_lookup=body.via_repo_lookup,
                    invite_secret=body.invite_secret,
                    member_token=body.member_token,
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from None
            return self._binding_status(binding)

        @app.post("/repos/remove")
        async def remove_repo(body: RepoRef, request: Request) -> dict[str, Any]:
            _reject_cross_origin(request)
            return {"removed": await self.unregister(body.root)}

        @app.post("/rooms/decide")
        async def decide(body: JoinAnswer, request: Request) -> dict[str, Any]:
            _reject_cross_origin(request)
            for conn in self._connections():
                if body.request_id in conn.join_requests:
                    if not conn.decide_join(body.request_id, body.approve):
                        break
                    return {"sent": True, "room": conn.room, "approve": body.approve}
            raise HTTPException(
                status_code=404,
                detail=f"no pending join request {body.request_id!r} in a room this machine owns "
                "(see `hivelane status`; requests expire)",
            )

        @app.post("/rooms/policy")
        async def policy(body: PolicyChange, request: Request) -> dict[str, Any]:
            _reject_cross_origin(request)
            binding = await self.binding_for(body.root)
            if binding is None:
                raise HTTPException(status_code=404, detail=f"{body.root} is not connected to a room")
            conn = binding.connection
            if not conn.owner_token:
                raise HTTPException(
                    status_code=409,
                    detail=f"this machine has no owner token for room {conn.room} "
                    "(only the machine that created the room holds one)",
                )
            if not conn.live:
                raise HTTPException(status_code=409, detail=f"room {conn.room} is not connected right now")
            conn.set_policy(body.require_approval)
            return {"sent": True, "room": conn.room, "require_approval": body.require_approval}

        @app.post("/tasks")
        async def tasks(body: TaskOp, request: Request) -> dict[str, Any]:
            _reject_cross_origin(request)
            return await self.task_op(body)

        @app.post("/brief")
        async def brief(body: dict[str, Any], request: Request) -> dict[str, Any]:
            _reject_cross_origin(request)
            return await self.briefs.op(body)

        @app.post("/landing")
        async def landing(body: dict[str, Any], request: Request) -> dict[str, Any]:
            _reject_cross_origin(request)
            return await self.landing.op(body)

        @app.post("/autopilot")
        async def autopilot(body: dict[str, Any], request: Request) -> dict[str, Any]:
            _reject_cross_origin(request)
            return await self.autopilot.op(body)

        @app.post("/github")
        async def github(body: dict[str, Any], request: Request) -> dict[str, Any]:
            _reject_cross_origin(request)
            return await self.github.op(body)

        @app.post("/order")
        async def order(body: OrderQuery, request: Request) -> dict[str, Any]:
            _reject_cross_origin(request)
            return await self.merge_order(body)
        @app.post("/exploration")
        async def exploration(body: ExplorationOp, request: Request) -> dict[str, Any]:
            _reject_cross_origin(request)
            return await self.exploration_op(body)

        @app.post("/negotiate")
        async def negotiate(body: NegotiateOp, request: Request) -> dict[str, Any]:
            _reject_cross_origin(request)
            return await self.negotiate_op(body)

        @app.post("/approvals")
        async def approvals(body: ApprovalOp, request: Request) -> dict[str, Any]:
            _reject_cross_origin(request)
            return await self.approval_op(body)

        @app.post("/wait")
        async def wait(body: WaitRequest, request: Request) -> dict[str, Any]:
            _reject_cross_origin(request)
            return await self.wait_for_file(body.cwd, body.file_path, body.timeout)

        @app.post("/outcomes/feedback")
        async def outcome_feedback(body: OutcomeFeedback, request: Request) -> dict[str, Any]:
            _reject_cross_origin(request)
            return self.outcomes.feedback(body.ref, body.useful, body.root or None)

        @app.post("/outcomes/probe")
        async def outcome_probe(body: RepoRef, request: Request) -> dict[str, Any]:
            _reject_cross_origin(request)
            return await self.outcomes.probe_now(body.root)

        @app.post("/shutdown")
        async def shutdown(request: Request) -> dict[str, Any]:
            _reject_cross_origin(request)
            # After this response is on its way, not before.
            asyncio.get_running_loop().call_soon(self.stop)
            return {"stopping": True, "pid": os.getpid()}

        return app

    # --- hivelane wait -------------------------------------------------------------

    @staticmethod
    def _wait_path(file_path: str, cwd: str, binding: RepoBinding) -> str:
        """The path key for a path typed at a shell: absolute, relative to the
        cwd when that names a file, else relative to the repo root (the form
        block messages print, so it works from any directory of the repo)."""
        candidate = Path(file_path)
        if not candidate.is_absolute():
            local = Path(cwd) / candidate
            if local.exists():
                candidate = local
            else:
                root = binding.root if binding.root is not None else repo_root(cwd)
                if root is None:
                    return relative_path(str(local), cwd)
                candidate = root / candidate
        return repo_relative_path(str(candidate), cwd, binding.root)

    def _area_path(self, raw: str, cwd: str, binding: RepoBinding) -> str:
        """A directory typed for a task's areas as its path key, or "" when it
        cannot be reserved: the whole repo, outside it, or ignored."""
        typed = raw.strip().replace("\\", "/")
        while typed.endswith(("/*", "/**")):
            typed = typed.rpartition("/")[0]
        if not typed:
            return ""
        rel = self._wait_path(typed, cwd, binding)
        if PurePosixPath(rel).is_absolute() or PureWindowsPath(rel).is_absolute():
            return ""
        area = areas.clean_area(rel)
        return "" if area and binding.ignore.matches(area) else area

    async def task_op(self, body: TaskOp) -> dict[str, Any]:
        """A task operation for the repo body.cwd is in, sent on that repo's
        main connection (tasks are claimed under the person's main name)."""
        binding = await self.binding_for(body.cwd)
        if binding is None:
            return {"ok": False, "reason": "uncoordinated"}
        conn = binding.connection
        repo_id = await conn.repo_id_for_cwd(body.cwd, binding)
        files: list[str] = []
        ignored: list[str] = []
        for raw in body.files:
            rel = self._wait_path(raw, body.cwd, binding)
            (ignored if binding.ignore.matches(rel) else files).append(rel)
        # Free text is redacted here, before framing and E2E sealing, like
        # every other outbound path (intents, plans, exploration summaries).
        red = binding.redactor
        reserved: list[str] = []
        ignored_areas: list[str] = []
        for raw in body.areas:
            area = self._area_path(raw, body.cwd, binding)
            (reserved if area else ignored_areas).append(area or raw)
        where: dict[str, Any] = {"branch": body.branch, "commit": body.commit, "pr": body.pr}
        landing_note = ""
        if body.op == "done":
            where, landing_note = await self.landing.where(binding, repo_id, body.cwd, body.task_id, where)
        answer = await conn.task_request(
            body.op,
            repo_id,
            task_id=body.task_id,
            next=body.next,
            title=red.text(body.title) or "",
            body=red.text(body.body) or "",
            files=files,
            depends_on=body.depends_on,
            lease_seconds=body.lease_seconds,
            text=red.text(body.text) or "",
            include_closed=body.include_closed,
            suggested_for=body.suggested_for,
            areas=list(dict.fromkeys(reserved)),
            check=red.text(body.check) or "",
            landing=body.landing,
            **where,
            landed=body.landed,
            issue=body.issue,
            claim_tag=body.claim_tag,
        )
        if body.op == "done" and answer.get("ok"):
            self.landing.finished(binding, repo_id)
            if landing_note:
                answer["landing_note"] = landing_note
        if ignored:
            answer["ignored_files"] = ignored
        if ignored_areas:
            answer["ignored_areas"] = ignored_areas
        if body.op != "list" and answer.get("ok"):
            self.briefs.touch(conn)
        return answer

    async def merge_order(self, body: OrderQuery) -> dict[str, Any]:
        """The relay's suggested landing order for the repo body.cwd is in,
        asked on that repo's main connection."""
        binding = await self.binding_for(body.cwd)
        if binding is None:
            return {"ok": False, "reason": "uncoordinated"}
        conn = binding.connection
        repo_id = "" if body.all_repos else await conn.repo_id_for_cwd(body.cwd, binding)
        answer = await conn.merge_order_request(repo_id)
        answer["repo_id"] = repo_id
        answer["root"] = str(binding.root) if binding.root is not None else ""
        return answer
    def _negotiation_conns(self, binding: RepoBinding) -> list[RoomConnection]:
        """The repo's connection and its agents' own lane connections: a
        request may have reached any of them."""
        primary = binding.connection
        conns = [primary]
        conns.extend(lane.conn for lane in self._lanes_of(primary) if lane.owned and lane.conn is not primary)
        return list({id(c): c for c in conns}.values())

    async def negotiate_op(self, body: NegotiateOp) -> dict[str, Any]:
        """A negotiation operation (hivelane/negotiate.py) on the connection
        it belongs to: an answer on the one the request reached, an ask on
        the one waiting for the file (the repo's main one otherwise)."""
        binding = await self.binding_for(body.cwd)
        if binding is None:
            return {"ok": False, "reason": "uncoordinated"}
        primary = binding.connection
        conns = self._negotiation_conns(binding)
        repo_id = await primary.repo_id_for_cwd(body.cwd, binding)
        # Redacted before the request is framed or sealed for E2E rooms.
        text = binding.redactor.text(body.text) or ""
        if body.op == "list":
            threads: dict[str, dict[str, Any]] = {}
            reasons = []
            for conn in conns:
                answer = await conn.negotiation.request("list")
                if not answer.get("ok"):
                    reasons.append(str(answer.get("reason") or ""))
                for thread in answer.get("threads") or conn.negotiation.status():
                    threads[thread["thread_id"]] = thread
            ordered = sorted(threads.values(), key=lambda t: float(t.get("updated_at") or 0), reverse=True)
            return {"ok": bool(threads) or not reasons, "reason": reasons[0] if reasons and not threads else "",
                    "room": primary.room, "me": primary.name, "threads": ordered}
        if body.op in ("reply", "yield", "cancel"):
            for conn in conns:
                thread_id = conn.negotiation.resolve(body.thread_id)
                if thread_id in conn.negotiation.threads:
                    break
            else:
                conn, thread_id = primary, body.thread_id
            return await conn.negotiation.request(body.op, thread_id=thread_id, text=text)
        if body.op != "ask":
            return {"ok": False, "reason": "invalid"}
        if not body.file_path:
            return {"ok": False, "reason": "invalid", "detail": "a file is required"}
        rel = self._wait_path(body.file_path, body.cwd, binding)
        if binding.ignore.matches(rel):
            return {"ok": False, "reason": "ignored", "file_path": rel}
        waiting = [c for c in conns if (repo_id, rel) in c._queued]
        conn = waiting[0] if waiting else primary
        return await conn.negotiation.request(
            "ask",
            repo_id=repo_id,
            file_path=rel,
            symbols=body.symbols,
            text=text,
            to_user_id=relay_user_id(body.to) if body.to else "",
            session_id=body.session_id,
            own_names=self._own_names(primary),
        )

    async def approval_op(self, body: ApprovalOp) -> dict[str, Any]:
        """The user's side of negotiation trust: list held messages (with
        their content), approve or deny one, or list teammates and whether
        the relay binds their names."""
        binding = await self.binding_for(body.cwd)
        if binding is None:
            return {"ok": False, "reason": "uncoordinated"}
        conns = self._negotiation_conns(binding)
        primary = binding.connection
        info = {"room": primary.room, "relay": primary.server, "me": primary.name}
        if body.op == "list":
            return {"ok": True, **info, "held": [h for c in conns for h in c.negotiation.pending()]}
        if body.op == "senders":
            bound: dict[str, bool] = {}
            for c in conns:
                bound.update(c.peer_bound)
                for thread in c.negotiation.threads.values():
                    if thread.get("incoming"):
                        bound[thread["from_user"]] = bool(thread.get("from_bound"))
                    else:
                        bound[thread["to_user"]] = bool(thread.get("to_bound"))
            own = set(self._own_names(primary))
            return {"ok": True, **info, "senders": {n: b for n, b in sorted(bound.items()) if n not in own}}
        if body.op not in ("approve", "deny"):
            return {"ok": False, "reason": "invalid"}
        for conn in conns:
            tid = conn.negotiation.resolve(body.thread_id)
            if tid in conn.negotiation.held:
                if body.op == "approve":
                    return {"ok": True, **info, "thread": conn.negotiation.approve(tid)}
                denied = await conn.negotiation.deny(tid)
                return {"ok": True, **info, **(denied or {})}
        return {"ok": False, "reason": "not_held", **info}

    async def wait_for_file(self, cwd: str, file_path: str, timeout: float) -> dict[str, Any]:
        binding = await self.binding_for(cwd)
        if binding is None:
            return {"free": True, "state": "uncoordinated", "file_path": file_path}
        rel = self._wait_path(file_path, cwd, binding)
        if binding.ignore.matches(rel):
            return {"free": True, "state": "ignored", "file_path": rel}
        conn = binding.connection
        repo_id = await conn.repo_id_for_cwd(cwd, binding)
        return await conn.wait_for_file(rel, repo_id, timeout)

    # --- status ----------------------------------------------------------------

    def _all_bindings(self) -> list[RepoBinding]:
        bindings = list(self._bindings.values())
        if self._default is not None:
            bindings.insert(0, self._default)
        return bindings

    def _connections(self) -> list[RoomConnection]:
        seen: dict[int, RoomConnection] = {}
        for binding in self._all_bindings():
            seen.setdefault(id(binding.connection), binding.connection)
        return list(seen.values())

    def _binding_repo_id(self, binding: RepoBinding) -> str:
        if binding is self._default:
            # The identity it joined with (run() resolves it from its cwd).
            return binding.connection.repo_id
        return cached_repo_id(binding.root) or ""

    def _binding_status(self, binding: RepoBinding) -> dict[str, Any]:
        conn = binding.connection
        root = binding.root if binding.root is not None else self._anchor
        return {
            "root": str(root) if root is not None else None,
            "room": conn.room,
            "relay": conn.server,
            "server": conn.ws_url,
            "name": conn.name,
            "agent": conn.agent,
            "connected": conn.live,
            "last_relay_contact": conn.last_relay_contact,
            "connected_since": conn.connected_since,
            "peers": sorted(conn._peers),
            "queued_events": conn.queued_events,
            # Files this connection is waiting in line for (held edits).
            "held": len(conn._queued),
            # The newest warn/block/ping, while it is fresh (the desktop bee).
            "alert": fresh_alert(conn.last_alert, time.time()),
            "repo_id": self._binding_repo_id(binding),
            "fatal": conn.fatal,
            # What the team's file set (history_hours only when it says so).
            "settings": (
                conn.settings.model_dump(exclude_unset=True)
                if conn.settings is not None
                else None
            ),
            "ignore": list(binding.ignore.patterns),
            "share_diffs": binding.share_diffs,
            "shell_edits": binding.shell_edits,
            # Shared exploration memory: the setting and what it saved.
            "exploration": {"mode": binding.exploration, **self.exploration.stats_for(conn)},
            "auto": binding.auto,
            "redact": binding.redactor.enabled,
            # Whether, never what: the key and the owner token stay in here.
            "e2e": conn.e2e_required,
            "e2e_key": conn.e2e_key is not None,
            "owner": bool(conn.owner_token),
            "require_approval": conn.require_approval,
            "awaiting_approval": dict(conn.awaiting_approval) if conn.awaiting_approval else None,
            "join_requests": [
                {k: v for k, v in request.items() if k != "received_at"}
                for request in conn.pending_join_requests()
            ],
            # Every agent on this machine working in the repo (see Lane).
            "lanes": [lane.describe() for lane in self._lanes_of(conn)],
            # Negotiation threads this repo's agents are party to
            # (hivelane/negotiate.py): what `hivelane status` shows, and the
            # only place an agent that cannot take hook context sees them.
            "negotiations": [
                thread
                for c in self._negotiation_conns(binding)
                for thread in c.negotiation.status()
            ][:20],
            # Teammates' messages held for the user's approval: a count only
            # (the content is shown by `hivelane requests` on a terminal).
            "approvals_pending": sum(len(c.negotiation.held) for c in self._negotiation_conns(binding)),
            # Teammates' files this connection is waiting in line for.
            "queued": [
                {"file_path": rel, "position": queued.get("position", 0)}
                for (_, rel), queued in conn._queued.items()
            ],
            # Rehearsed merges with teammates' in-flight work (None: off).
            "ghost_merge": self.ghost.status_for(
                (cached_repo_id(root) if root is not None else None) or self._binding_repo_id(binding), root
            ),
        }

    def status(self) -> dict[str, Any]:
        bindings = self._all_bindings()
        result: dict[str, Any] = {
            "version": __version__,
            "pid": os.getpid(),
            "port": self.port,
            "mode": "single-room" if self._default is not None else "multi-repo",
            "repos": [self._binding_status(binding) for binding in bindings],
        }
        if len(bindings) == 1:
            # The pre-multi-repo shape, for callers written against one room.
            binding = bindings[0]
            conn = binding.connection
            result.update(
                {
                    "connected": conn.live,
                    "room": conn.room,
                    "name": conn.name,
                    "agent": conn.agent,
                    "server": conn.ws_url,
                    "peers": sorted(conn._peers),
                    "queued_events": conn.queued_events,
                    "last_relay_contact": conn.last_relay_contact,
                    "connected_since": conn.connected_since,
                    "root": str(binding.root) if binding.root is not None else None,
                    "repo_id": self._binding_repo_id(binding),
                    "fatal": conn.fatal,
                }
            )
        return result

    # --- routing ---------------------------------------------------------------

    def _lookup_root(self, cwd: str) -> Optional[Path]:
        try:
            current = Path(cwd).resolve()
        except (OSError, ValueError):
            return None
        for candidate in (current, *current.parents):
            if candidate in self._bindings:
                return candidate
        return None

    def _registered_for(self, cwd: str) -> Optional[RepoBinding]:
        """The deepest registered repo containing cwd (cached per cwd string:
        hooks from one agent repeat the same cwd on every event)."""
        if not self._bindings or not cwd:
            return None
        key = self._route_cache.get(cwd, _UNROUTED)
        if key is _UNROUTED:
            key = self._lookup_root(cwd)
            if len(self._route_cache) > ROUTE_CACHE_SIZE:
                self._route_cache.clear()
            self._route_cache[cwd] = key
        return self._bindings.get(key) if key is not None else None

    async def binding_for(self, cwd: str) -> Optional[RepoBinding]:
        """The repo an event from cwd belongs to, registering it from its
        .hivelane.toml if need be; None means nobody coordinates it."""
        binding = self._registered_for(cwd)
        if binding is not None:
            conn = binding.connection
            if not (
                binding.auto
                and conn.fatal_at is not None
                and time.monotonic() - conn.fatal_at > FATAL_RETRY_SECONDS
            ):
                return binding
            # Turned away a while ago; the room may exist by now.
            await self._unbind(binding)
        if self._default is not None:
            return self._default
        if not self.auto_register or not cwd:
            return None
        return await self._discover(cwd)

    async def _discover(self, cwd: str) -> Optional[RepoBinding]:
        expiry = self._negative.get(cwd)
        if expiry is not None:
            if expiry > time.monotonic():
                return None
            del self._negative[cwd]
        task = self._discovering.get(cwd)
        if task is None:
            task = asyncio.create_task(self._discover_and_register(cwd))
            self._discovering[cwd] = task
            task.add_done_callback(lambda _t, cwd=cwd: self._discovering.pop(cwd, None))
        # Shielded: a hook that gives up must not cancel the registration the
        # next hook from the same repo will want.
        return await asyncio.shield(task)

    def _remember_unconfigured(self, cwd: str) -> None:
        if len(self._negative) > ROUTE_CACHE_SIZE:
            self._negative.clear()
        self._negative[cwd] = time.monotonic() + NEGATIVE_CACHE_SECONDS

    async def _discover_and_register(self, cwd: str) -> Optional[RepoBinding]:
        found = await asyncio.to_thread(discover_repo, cwd)
        if found is None:
            self._remember_unconfigured(cwd)
            return None
        config, name = found
        assert config.root is not None and config.room is not None
        key = config.root.resolve()
        if key in self._disabled:
            self._remember_unconfigured(cwd)
            return None
        existing = self._bindings.get(key)
        if existing is not None:
            self._route_cache.clear()
            return existing
        settings: Optional[RoomSettings] = None
        if (key / PROJECT_FILE).is_file():
            try:
                settings = RoomSettings.model_validate(config.room_settings())
            except ValidationError as exc:
                # The team's windows are out of the relay's bounds: coordinate
                # under the room's current windows rather than not at all.
                print(f"hivelane: ignoring settings in {config.root}: {exc}", file=sys.stderr)
                settings = None
        elif config.e2e:
            settings = RoomSettings(e2e=True)
        # Which agent uses this repo is learned from its hooks (see
        # Daemon._open_lane), never configured: a person may switch tools.
        agent = "unknown"
        if transport_problem(config.relay, config.insecure):
            print(
                f"hivelane: not coordinating {config.root}: {transport_problem(config.relay, config.insecure)}",
                file=sys.stderr,
            )
            self._remember_unconfigured(cwd)
            return None
        try:
            return await self.register(
                key,
                config.room,
                relay=config.relay,
                name=name,
                agent=agent,  # type: ignore[arg-type]
                settings=settings,
                ignore=config.ignore,
                share_diffs=config.share_diffs,
                plan_tasks=config.plan_tasks,
                shell_edits=config.shell_edits,
                exploration=config.exploration,
                negotiation_context=config.negotiation_context,
                redact=config.redact,
                redact_patterns=config.redact_patterns,
                # Never the bare HIVELANE_ROOM_KEY of whoever started the
                # daemon: it is one room's key, and this may be another room.
                room_key=config.room_key(generic_env=False),
                owner_token=config.owner_token(),
                invite_secret=config.invite_secret(),
                member_token=config.member_token(),
                auto=True,
            )
        except ValueError as exc:
            print(f"hivelane: not coordinating {config.root}: {exc}", file=sys.stderr)
            self._remember_unconfigured(cwd)
            return None

    # --- registration ------------------------------------------------------------

    def _shared_connection(
        self, server: str, room: str, name: str, agent: str
    ) -> Optional[RoomConnection]:
        """A live connection the relay already knows this name by, in this room."""
        ws_url = f"{server.rstrip('/')}/{room}"
        for conn in self._connections():
            if (
                conn.ws_url == ws_url
                and conn.name == name
                and conn.fatal is None
                and not conn._closed
            ):
                return conn
        return None

    async def register(
        self,
        root: str | Path,
        room: str,
        *,
        relay: str = DEFAULT_SERVER,
        name: Optional[str] = None,
        agent: AgentKind = "claude-code",
        settings: Optional[dict[str, Any] | RoomSettings] = None,
        ignore: Iterable[str] = (),
        share_diffs: bool = True,
        auto: bool = False,
        redact: bool = True,
        redact_patterns: Iterable[str] = (),
        room_key: Optional[str] = None,
        owner_token: Optional[str] = None,
        via_repo_lookup: bool = False,
        plan_tasks: bool = True,
        negotiation_context: bool = True,
        invite_secret: Optional[str] = None,
        member_token: Optional[str] = None,
        shell_edits: str = DEFAULT_SHELL_EDITS,
        exploration: str = "summaries",
    ) -> RepoBinding:
        """Coordinate the repo at root in room (replacing any earlier
        registration of it). Raises ValueError for an unusable registration.

        `room_key` is the e2e passphrase (used only when settings say e2e);
        `owner_token` marks this machine as the room's owner on join;
        `invite_secret` (from a share link) and `member_token` (issued after an
        earlier admission) let the join in without an owner's approval. Those
        two are not part of the registration's identity: a token the daemon
        itself saved must not make the next `hivelane up` bounce the link."""
        try:
            key = Path(root).expanduser().resolve()
        except (OSError, ValueError) as exc:
            raise ValueError(f"bad repo root {root!r}: {exc}") from None
        room = (room or "").strip()
        if not room:
            raise ValueError("a room is required")
        if agent not in AGENT_KINDS:
            raise ValueError(f"unknown agent {agent!r}")
        if shell_edits not in SHELL_EDIT_MODES:
            raise ValueError(f"shell_edits must be one of {', '.join(SHELL_EDIT_MODES)}")
        try:
            room_settings = _room_settings(settings)
        except ValidationError as exc:
            raise ValueError(f"invalid settings: {exc}") from None
        relay = (relay or DEFAULT_SERVER).strip()
        if not name:
            name = await asyncio.to_thread(default_name, key)
            if not name:
                raise ValueError("no display name: set `name` in ~/.hivelane/config.toml")
        ignore = tuple(ignore)
        redact_patterns = tuple(redact_patterns)
        redactor = _redactor(redact, redact_patterns)
        # Off the event loop: the v2 KDF stretches the passphrase (~0.5 s
        # the first time per room), and every hook shares this loop.
        e2e_key = await asyncio.to_thread(_room_key, room_settings, room_key, room)
        # Warm the per-root identity cache off the event loop, so neither the
        # join nor the first hook from this repo waits on git.
        repo_id = await asyncio.to_thread(repo_id_for, key)

        spec = (
            relay,
            room,
            name,
            agent,
            room_settings.model_dump_json() if room_settings is not None else None,
            ignore,
            share_diffs,
            redact,
            redact_patterns,
            # Fingerprints, so a changed key or token re-registers; the
            # secrets themselves are kept only on the connection.
            hashlib.sha256(room_key.encode("utf-8")).hexdigest() if room_key else None,
            hashlib.sha256(owner_token.encode("utf-8")).hexdigest() if owner_token else None,
            via_repo_lookup,
            plan_tasks,
            shell_edits,
            exploration,
            negotiation_context,
        )
        existing = self._bindings.get(key)
        if existing is not None and existing.spec == spec and existing.connection.fatal is None:
            # Re-running `hivelane connect` must not bounce a healthy connection.
            existing.auto = existing.auto and auto
            return existing
        if existing is not None:
            await self._unbind(existing)
        self._disabled.discard(key)

        key_fingerprint = (
            hashlib.sha256(room_key.encode("utf-8")).hexdigest() if e2e_key is not None and room_key else None
        )
        conn = self._shared_connection(relay, room, name, agent)
        if conn is not None:
            # One socket per name per room: a repo joining it brings what it
            # knows (e2e, a key for the same room, an owner token) to the
            # shared link. Encryption is per room, so it is only ever turned
            # on here: one repo's e2e = true covers every repo on the link,
            # never cleartext because another repo registered first.
            if (
                key_fingerprint is not None
                and conn.key_fingerprint is not None
                and conn.key_fingerprint != key_fingerprint
            ):
                raise ValueError(
                    f"room {room} is already joined on this machine with a different room key; "
                    f"run `hivelane key set {room}` with the team's key so every repo uses the same one"
                )
            if conn.e2e_key is None and e2e_key is not None:
                conn.e2e_key = e2e_key
                conn.key_fingerprint = key_fingerprint
            if room_settings is not None and room_settings.e2e and not conn.e2e_required:
                conn.e2e_required = True
                conn.settings = room_settings
            problem = conn._e2e_problem()
            if problem:
                conn.fail(problem)
            conn.owner_token = conn.owner_token or owner_token
            conn.via_repo_lookup = conn.via_repo_lookup or via_repo_lookup
            conn.invite_secret = invite_secret or conn.invite_secret
            conn.member_token = conn.member_token or member_token
        if conn is None:
            conn = RoomConnection(
                room,
                name,
                agent=agent,
                server=relay,
                batch_seconds=self._timing["batch_seconds"],
                edit_check_timeout=self._timing["edit_check_timeout"],
                settings=room_settings,
                rename_hint=(
                    "Pick another name (`name` in ~/.hivelane/config.toml or "
                    "HIVELANE_NAME) and reconnect the repo."
                ),
                e2e_key=e2e_key,
                owner_token=owner_token,
                via_repo_lookup=via_repo_lookup,
                invite_secret=invite_secret,
                member_token=member_token,
                remember_tokens=True,
            )
            conn.repo_id = repo_id
            conn.repo_root = key
            conn.key_fingerprint = key_fingerprint
            conn.provenance = self.provenance
            if self._running:
                self._start_connection(conn)
        binding = RepoBinding(
            root=key,
            connection=conn,
            ignore=IgnoreRules(ignore),
            share_diffs=share_diffs,
            auto=auto,
            spec=spec,
            redactor=redactor,
            plan_tasks=plan_tasks,
            shell_edits=shell_edits,
            exploration=exploration,
            negotiation_context=negotiation_context,
        )
        self._bindings[key] = binding
        self._route_cache.clear()
        self._negative.clear()
        how = "found" if auto else "registered"
        extras = " (end-to-end encrypted)" if conn.e2e_required else ""
        print(f"hivelane: {how} {key}: room {room} as {name} via {relay}{extras}")
        return binding

    async def unregister(self, root: str | Path) -> bool:
        """Stop coordinating the repo at root; True if it was registered."""
        try:
            key = Path(root).expanduser().resolve()
        except (OSError, ValueError):
            return False
        self._disabled.add(key)
        binding = self._bindings.get(key)
        if binding is None:
            return False
        await self._unbind(binding)
        print(f"hivelane: stopped coordinating {key}")
        return True

    async def _unbind(self, binding: RepoBinding) -> None:
        if binding.root is not None and self._bindings.get(binding.root) is binding:
            del self._bindings[binding.root]
        self._route_cache.clear()
        conn = binding.connection
        if all(other.connection is not conn for other in self._all_bindings()):
            for index, lane in list(self._lanes.items()):
                if lane.primary is conn:
                    self._drop_lane(index, lane)
            await conn.close()

    def _start_connection(self, conn: RoomConnection) -> None:
        conn.ghost_sink = self.ghost.record
        conn.outcomes = self.outcomes
        conn.brief_desk = self.briefs
        task = conn.start()
        if self._default is None or conn is not self._default.connection:
            task.add_done_callback(lambda _t, conn=conn: self._report_fatal(conn))

    @staticmethod
    def _report_fatal(conn: RoomConnection) -> None:
        if conn.fatal:
            print(f"hivelane: room {conn.room}: {conn.fatal}", file=sys.stderr)

    # --- events ----------------------------------------------------------------

    async def handle_event(self, event: NormalizedEvent) -> EventAck:
        self._sweep_lanes()
        # Before routing: a session's first prompt often comes before the
        # event that reveals its repo, and prompt blame needs it then.
        self.provenance.observe(event)
        if event.kind == "intent":
            self.autopilot.note_prompt(event)
        self.autopilot.note_activity(event)
        if event.kind in ("pre_shell", "post_shell"):
            return await self._handle_shell(event)
        binding = await self._route(event)
        if binding is None:
            # Nobody coordinates this repo (yet): fail open. An intent is
            # held, since the session's first edit may reveal its repo.
            if event.kind == "intent":
                self._hold_intent(event)
            elif event.kind == "delegate":
                self._note_delegation(event)
            return EventAck()
        if binding.root is not None and event.session_id:
            _bounded_put(self._session_roots, event.session_id, binding.root, SESSION_ROOT_MEMORY)
        if event.kind == "post_edit" and event.file_path:
            self.shell.note_edit(binding.root or repo_root(event.cwd), event.file_path)
        if event.kind == "delegate":
            # The task travels to the subagent's own lane once it starts.
            self._note_delegation(event)
            return EventAck()
        if event.kind == "turn_end":
            return await self.autopilot.turn_end(event, binding)
        if event.kind == "explore":
            # Reads and searches: answered from memory, never a relay round-trip.
            return await self._handle_explore(event, binding)
        if event.kind in ("pre_edit", "post_edit") and event.file_path and binding.exploration != "off":
            await self._note_explore_edit(event, binding)
        if event.kind == "subagent_stop":
            # Never opens a lane: one that never did anything has nothing to close.
            key = (event.agent, event.session_id, event.subagent_id or "")
            stopped = self._lanes.get((id(binding.connection), key))
            if stopped is not None:
                stopped.ended_at = time.monotonic()
            return EventAck()
        lane = await self._lane_for(binding, event)
        conn = lane.conn if lane is not None else binding.connection
        held = self._take_held_intent(event)
        if held is not None:
            await conn.handle_event(held, binding)
        if event.kind == "subagent_start":
            return EventAck()
        if binding.plan_tasks and event.kind in ("plan", "post_edit"):
            await self._mirror_plan(binding, conn, event)
        own_names = self._own_names(binding.connection) if event.kind == "pre_edit" else []
        if lane is not None and event.kind == "pre_edit":
            same_chat, siblings = self._family_names(lane)
            ack = await conn.handle_event(
                event, binding, same_chat=same_chat, siblings=siblings, own_names=own_names
            )
            # Still applied: a relay older than same_chat ignores the lists,
            # and then only this ack (not the room's feed) reflects them.
            ack = self._family_ack(lane, ack)
            if will_ask_again(event, ack):
                return ack
            ack = await self._with_pull_note(event, binding, ack)
            return await self._with_negotiation(event, binding, conn, ack)
        ack = await conn.handle_event(event, binding, own_names=own_names)
        if event.kind == "intent":
            ack = self._with_status(event, binding.connection, ack)
            ack = await self._with_negotiation(event, binding, conn, ack)
            return await self.briefs.with_context(event, binding, ack)
        if event.kind == "post_edit":
            self._pending_soon()
            self.ghost.local_edit()
        elif event.kind == "pre_edit":
            if will_ask_again(event, ack):
                return ack
            ack = await self._with_pull_note(event, binding, ack)
        return await self._with_negotiation(event, binding, conn, ack)

    def _with_status(self, event: NormalizedEvent, conn: RoomConnection, ack: EventAck) -> EventAck:
        """ack plus one line saying that this repo is coordinated, on the
        first prompt of each session."""
        key = f"{event.agent}:{event.session_id}"
        if not event.session_id or key in self._status_told:
            return ack
        _bounded_put(self._status_told, key, True, SESSION_ROOT_MEMORY)
        status = f"{adapter_base.STATUS_ON} for this repo"
        if not conn.live:
            status += ", but its room is not connected yet; it keeps trying by itself, edits go through unchecked until then"
        return ack.model_copy(update={"status": status})

    async def _with_negotiation(
        self, event: NormalizedEvent, binding: RepoBinding, conn: RoomConnection, ack: EventAck
    ) -> EventAck:
        """ack plus any negotiation context waiting for this session
        (hivelane/negotiate.py): only for agents whose hook output can carry
        context on this event kind, and only when the repo allows it."""
        if not binding.negotiation_context or event.kind not in negotiation_context_events(event.agent):
            return ack
        if _IN_SHELL_WATCH.get():
            # Taking the context here would lose it: it waits for the agent's
            # next hook that can show it.
            return ack
        conns = [conn] if conn is binding.connection else [conn, binding.connection]
        if not any(c.negotiation.has_context() for c in conns):
            return ack
        repo_id = await binding.connection.repo_id_for_cwd(event.cwd, binding)
        context = " | ".join(
            text for text in (c.negotiation.take_context(event.session_id, repo_id) for c in conns) if text
        )
        if not context:
            return ack
        joined = f"{ack.context} | {context}" if ack.context else context
        return ack.model_copy(update={"context": joined})

    async def _handle_shell(self, event: NormalizedEvent) -> EventAck:
        """A shell command about to run or just finished (hivelane/shell_watch.py)."""
        binding = await self._route(event)
        if binding is None or binding.shell_edits == "off":
            return EventAck()
        root = binding.root if binding.root is not None else repo_root(event.cwd)
        if root is None:
            return EventAck()
        token = _IN_SHELL_WATCH.set(True)
        try:
            if event.kind == "pre_shell":
                return await self.shell.pre_shell(event, binding, root, self.handle_event, binding.shell_edits)
            return self.shell.post_shell(event, self.handle_event)  # its task copies the flag
        finally:
            _IN_SHELL_WATCH.reset(token)
    # --- shared exploration memory (hivelane/exploration.py) ------------------------

    @staticmethod
    def _explore_session(event: NormalizedEvent) -> tuple[str, str, str]:
        return (event.agent, event.session_id, event.subagent_id or "")

    async def _handle_explore(self, event: NormalizedEvent, binding: RepoBinding) -> EventAck:
        mode = binding.exploration
        if mode == "off":
            return EventAck()
        conn = binding.connection
        root = conn._root_for(event.cwd, binding)
        if root is None:
            return EventAck()
        paths = ([event.file_path] if event.file_path else []) + list(event.files or [])
        rels = [
            rel for rel in explore_mod.repo_relative(paths, event.cwd, root)
            if not binding.ignore.matches(rel)
        ]
        if not rels:
            return EventAck()
        repo_id = await conn.repo_id_for_cwd(event.cwd, binding)
        note = self.exploration.handle(
            session=self._explore_session(event),
            agent=event.agent,
            repo_id=repo_id,
            root=root,
            rels=rels,
            search=event.search is not None,
            conn=conn,
            mode=mode,
            own_names=self._own_names(conn),
            note_chars=self.text_budget.note_chars((event.agent, event.session_id)),
        )
        return EventAck(context=note) if note else EventAck()

    async def _note_explore_edit(self, event: NormalizedEvent, binding: RepoBinding) -> None:
        conn = binding.connection
        root = conn._root_for(event.cwd, binding)
        if root is None or not event.file_path:
            return
        rels = explore_mod.repo_relative([event.file_path], event.cwd, root)
        if rels:
            repo_id = await conn.repo_id_for_cwd(event.cwd, binding)
            self.exploration.note_edit(self._explore_session(event), repo_id, rels[0])

    async def exploration_op(self, body: "ExplorationOp") -> dict[str, Any]:
        """POST /exploration: share a summary, or show what teammates explored."""
        binding = await self.binding_for(body.cwd)
        if binding is None:
            return {"ok": False, "reason": "uncoordinated"}
        conn = binding.connection
        repo_id = await conn.repo_id_for_cwd(body.cwd, binding)
        root = conn._root_for(body.cwd, binding)
        if body.op == "show":
            return {
                "ok": True,
                "mode": binding.exploration,
                "teammates": self.exploration.known(conn, repo_id, self._own_names(conn)),
                "stats": self.exploration.stats_for(conn),
            }
        area = body.area
        if root is not None and area:
            rel = explore_mod.repo_relative([area], body.cwd, root)
            area = rel[0] if rel else area
        files = explore_mod.repo_relative(body.files, body.cwd, root) if root is not None else list(body.files)
        text = binding.redactor.text(body.text) or ""
        return self.exploration.share_summary(
            session=(body.agent, body.session_id, ""),
            repo_id=repo_id,
            area=area,
            text=text,
            files=files,
            conn=conn,
            mode=binding.exploration,
        )

    # --- pending (unpushed) work -------------------------------------------------

    async def _with_pull_note(self, event: NormalizedEvent, binding: RepoBinding, ack: EventAck) -> EventAck:
        """ack plus the repo connection's pull hint for the file, if any (the
        primary connection scans; a lane's own connection never does)."""
        if not ack.file_path:
            return ack
        repo_id = await binding.connection.repo_id_for_cwd(event.cwd, binding)
        for note in (
            binding.connection.pull_note(repo_id, ack.file_path),
            self.ghost.note_for(repo_id, ack.file_path),
        ):
            if note:
                ack = with_note(ack, note)
        return ack

    def _pending_soon(self) -> None:
        """An edit landed: scan for pending work shortly (debounced)."""
        if self.pending_enabled and self._pending_task is not None:
            self._pending_due = time.monotonic() + PENDING_EDIT_DELAY

    def _pending_root(self, binding: RepoBinding) -> Optional[Path]:
        root = binding.root if binding.root is not None else (binding.connection.repo_root or self._anchor)
        if root is None:
            return None
        top = repo_root(str(root))
        # Paths are keyed from the git top level; a --root inside a repo keys
        # them differently, so it is not scanned.
        if top is None or top.resolve() != Path(root).resolve():
            return None
        return top

    async def scan_pending(self, now: Optional[float] = None) -> int:
        """Scan every coordinated repo once and report what changed. Returns
        how many reports were queued."""
        sent = 0
        scanned: set[Path] = set()
        for binding in self._all_bindings():
            conn = binding.connection
            if not conn.live:
                continue
            root = await asyncio.to_thread(self._pending_root, binding)
            if root is None or root in scanned:
                continue
            scanned.add(root)
            scanner = self._pending_scanners.get(root)
            if scanner is None:
                scanner = self._pending_scanners[root] = pending_work.PendingScanner()
            head = gitinfo.head_for(root)
            branch = (head.branch or "") if head else ""
            try:
                snapshot = await asyncio.to_thread(scanner.scan, root, branch, binding.ignore.matches)
            except Exception as exc:  # noqa: BLE001 - one repo must not stop the others
                print(f"hivelane: could not read pending changes in {root} ({exc!r})", file=sys.stderr)
                continue
            if snapshot is None:
                continue
            repo_id = await conn.repo_id_for_cwd(str(root), binding)
            if conn.report_pending(repo_id, snapshot, now=now):
                sent += 1
        return sent

    async def _scan_pending_periodically(self) -> None:
        next_scan = time.monotonic() + 2.0
        while True:
            await asyncio.sleep(1.0)
            now = time.monotonic()
            due = self._pending_due
            if now < next_scan and (due is None or now < due):
                continue
            self._pending_due = None
            next_scan = now + PENDING_SCAN_SECONDS
            try:
                await self.scan_pending()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - keep scanning
                print(f"hivelane: pending-changes scan failed ({exc!r})", file=sys.stderr)

    async def ghost_merge_round(self, *, force: bool = False) -> int:
        """One ghost-merge pass over every coordinated repo (each runs only
        when enabled, due and changed). Returns how many new findings."""
        found = 0
        seen: set[Path] = set()
        for binding in self._all_bindings():
            conn = binding.connection
            root = await asyncio.to_thread(self._pending_root, binding)
            if root is None or root in seen:
                continue
            seen.add(root)
            repo_id = await conn.repo_id_for_cwd(str(root), binding)
            exclude = [*self._own_names(conn), *conn._self_ids]
            fresh = await asyncio.to_thread(
                self.ghost.run_if_due, root, repo_id, exclude=exclude, e2e=conn.e2e_key is not None, force=force
            )
            if fresh:
                found += len(fresh)
                first = fresh[0]
                # The desktop bee turns amber, like a live overlap.
                conn.last_alert = {
                    "kind": "warn",
                    "file_path": first.files[0] if first.files else "",
                    "others": sorted({f.peer for f in fresh})[:8],
                    "at": time.time(),
                }
        return found

    async def _ghost_merge_periodically(self) -> None:
        await asyncio.to_thread(ghost_merge.sweep_stale_scratch)
        while True:
            await asyncio.sleep(GHOST_MERGE_TICK)
            try:
                await self.ghost_merge_round()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - keep rehearsing
                print(f"hivelane: ghost merge failed ({exc!r})", file=sys.stderr)

    async def _mirror_plan(self, binding: RepoBinding, conn: RoomConnection, event: NormalizedEvent) -> None:
        """Hand a plan's steps, or an edit made while one is in progress, to
        PlanTasks. Never waits on the relay: the hook only pays for the
        bookkeeping (the repo id is cached after the first event)."""
        key = (event.agent, event.session_id, event.subagent_id or "")
        primary = binding.connection
        if event.kind == "plan":
            if not event.steps or not event.session_id:
                return
            repo_id = await primary.repo_id_for_cwd(event.cwd, binding)
            # Step titles become task titles on the relay: redact them first.
            steps = [
                {**step, "content": binding.redactor.text(step["content"]) or ""}
                if isinstance(step, dict) and isinstance(step.get("content"), str)
                else step
                for step in event.steps
            ]
            self.plan_tasks.submit(primary, key, repo_id, conn.name, steps, bool(event.plan_partial))
            return
        if not event.file_path or not event.session_id:
            return
        rel = repo_relative_path(event.file_path, event.cwd, binding.root)
        if not binding.ignore.matches(rel):
            self.plan_tasks.note_edit(primary, key, rel)

    # --- routing beyond the cwd ------------------------------------------------

    async def _route(self, event: NormalizedEvent) -> Optional[RepoBinding]:
        """The repo an event belongs to. The edited file decides first: an
        agent started in a folder above its repo still edits inside it, so
        its cwd alone would miss the repo. Then the cwd itself, then (for a
        cwd outside every repo) the repo this session last worked in, then a
        single project below the cwd."""
        if self._default is not None:
            return await self.binding_for(event.cwd)
        if event.file_path:
            directory = _existing_dir(Path(event.file_path).parent)
            if directory is not None:
                binding = await self.binding_for(str(directory))
                if binding is not None:
                    return binding
            # A file outside every repo is judged by the cwd, as it always
            # was; never by where the session happened to work before.
            return await self.binding_for(event.cwd)
        binding = await self.binding_for(event.cwd)
        if binding is not None:
            return binding
        # Only a cwd outside every repo falls back to the session's memory:
        # an agent that moves into another repo goes with its cwd.
        remembered = self._session_roots.get(event.session_id) if event.session_id else None
        if remembered is not None:
            binding = self._bindings.get(remembered)
            if binding is not None and binding.connection.fatal is None:
                return binding
        if not event.cwd:
            return None
        nested = await self._nested_project(event.cwd)
        return await self.binding_for(str(nested)) if nested is not None else None

    async def _nested_project(self, cwd: str) -> Optional[Path]:
        cached = self._nested.get(cwd)
        now = time.monotonic()
        if cached is not None and cached[0] > now:
            return cached[1]
        found = await asyncio.to_thread(find_nested_project, cwd)
        if len(self._nested) > ROUTE_CACHE_SIZE:
            self._nested.clear()
        self._nested[cwd] = (now + NEGATIVE_CACHE_SECONDS, found)
        return found

    def _hold_intent(self, event: NormalizedEvent) -> None:
        if not event.session_id or not event.prompt:
            return
        _bounded_put(self._pending_intents, event.session_id, (event, time.monotonic()), MAX_PENDING_INTENTS)

    def _take_held_intent(self, event: NormalizedEvent) -> Optional[NormalizedEvent]:
        """A held intent of this session, replayed before its first routed
        event (a newer intent simply replaces it)."""
        if not event.session_id:
            return None
        if event.kind == "intent":
            self._pending_intents.pop(event.session_id, None)
            return None
        if event.subagent_id:
            return None
        held = self._pending_intents.pop(event.session_id, None)
        if held is None or time.monotonic() - held[1] > PENDING_INTENT_TTL:
            return None
        return held[0]

    # --- agent lanes -------------------------------------------------------------

    def _note_delegation(self, event: NormalizedEvent) -> None:
        """Keep a subagent's task until that subagent shows up."""
        if not event.session_id or not event.prompt:
            return
        text = f"{event.summary}: {event.prompt}" if event.summary else event.prompt
        now = time.monotonic()
        queue = [d for d in self._delegations.pop(event.session_id, []) if now - d[2] < DELEGATION_TTL]
        queue.append(((event.subagent_type or "").lower(), text, now))
        _bounded_put(self._delegations, event.session_id, queue[-MAX_DELEGATIONS:], SESSION_ROOT_MEMORY)

    def _take_delegation(self, session_id: str, subagent_type: Optional[str]) -> Optional[str]:
        """The oldest pending task of this session for this subagent type
        (any type when none matches)."""
        queue = self._delegations.get(session_id)
        if not queue:
            return None
        now = time.monotonic()
        queue[:] = [d for d in queue if now - d[2] < DELEGATION_TTL]
        wanted = (subagent_type or "").lower()
        for index, item in enumerate(queue):
            if item[0] == wanted:
                return queue.pop(index)[1]
        return queue.pop(0)[1] if queue else None

    def _lanes_of(self, primary: RoomConnection) -> list[Lane]:
        return [lane for (pid, _), lane in self._lanes.items() if pid == id(primary)]

    async def _lane_for(self, binding: RepoBinding, event: NormalizedEvent) -> Optional[Lane]:
        """The lane an event goes out on, opening one if need be; None means
        the repo's own connection, as without lanes."""
        primary = binding.connection
        if not self.lanes_enabled or primary.fatal is not None or not event.session_id:
            return None
        key = (event.agent, event.session_id, event.subagent_id or "")
        index = (id(primary), key)
        lock = self._lane_locks.setdefault(index, asyncio.Lock())
        opened = False
        async with lock:
            now = time.monotonic()
            found = self._lanes.get(index)
            if found is not None and found.retry_at is not None and now >= found.retry_at:
                self._drop_lane(index, found)
                found = None
            if found is not None and found.owned and (found.conn._closed or found.conn.fatal is not None):
                self._drop_lane(index, found)
                found = None
            if found is not None:
                lane = found
            else:
                lane = await self._open_lane(binding, event)
                self._lanes[index] = lane
                self._lane_locks[index] = lock
                opened = True
            lane.last_used = now
        if opened and event.subagent_id:
            task = self._take_delegation(event.session_id, event.subagent_type)
            if task:
                intent = NormalizedEvent(
                    kind="intent", agent=event.agent, session_id=event.session_id,
                    cwd=event.cwd, prompt=task, subagent_id=event.subagent_id,
                    subagent_type=event.subagent_type,
                )
                await lane.conn.handle_event(intent, binding)
        return lane

    async def _open_lane(self, binding: RepoBinding, event: NormalizedEvent) -> Lane:
        primary = binding.connection
        now = time.monotonic()
        agent = event.agent if event.agent in AGENT_KINDS else "unknown"
        lane = Lane(
            agent=agent, session_id=event.session_id, subagent_id=event.subagent_id or "",
            subagent_type=event.subagent_type or "", conn=primary, primary=primary,
        )
        worktree = linked_worktree(binding.root)
        holder = self._primary_holder.get(id(primary))
        if (
            not event.subagent_id
            and not worktree
            and (holder is None or now - holder.last_used > LANE_IDLE_SECONDS)
        ):
            # The person's first main session in the main checkout is who the
            # repo's own connection stands for, whichever tool it runs in: the
            # connection takes that session's agent as its label. A session in
            # a linked worktree always gets a lane of its own, named after the
            # worktree, so parallel worktree agents stay apart on the board.
            self._primary_holder[id(primary)] = lane
            primary.describe_as(agent)
            return lane
        owned = [other for other in self._lanes_of(primary) if other.owned]
        if not self._running or len(owned) >= MAX_LANES_PER_CONNECTION:
            lane.retry_at = now + LANE_RETRY_SECONDS
            return lane
        taken = {relay_user_id(primary.name)} | {relay_user_id(other.conn.name) for other in owned}
        suffix = lane_suffix(agent, event.subagent_id, event.subagent_type, worktree)
        name = lane_name(primary.name, suffix)
        number = 2
        while name in taken:
            name = lane_name(primary.name, f"{suffix}{number}")
            number += 1
        conn = RoomConnection(
            primary.room,
            name,
            agent=agent if agent != "unknown" else primary.agent,  # type: ignore[arg-type]
            server=primary.server,
            batch_seconds=primary.batch_seconds,
            edit_check_timeout=primary.edit_check_timeout,
            settings=primary.settings,
            e2e_key=primary.e2e_key,
            owner_token=primary.owner_token,
        )
        conn.repo_id = primary.repo_id
        conn.repo_root = primary.repo_root
        conn.provenance = primary.provenance
        conn.person = primary.person or primary.name
        conn.key_fingerprint = primary.key_fingerprint
        conn.worktree = worktree
        if event.subagent_id:
            conn.parent = self._parent_name(primary, agent, event.session_id)
            conn.subagent_type = event.subagent_type or ""
        conn.outcomes = self.outcomes
        conn.start()
        deadline = time.monotonic() + LANE_JOIN_WAIT
        while (
            not conn.live
            and conn.fatal is None
            and conn.awaiting_approval is None
            and time.monotonic() < deadline
        ):
            await asyncio.sleep(0.02)
        if not conn.live:
            # Not admitted in time (an approval room, a taken name, a full
            # room, a slow relay): this agent rides the primary connection
            # for now, exactly as it would without lanes.
            self._close_later(conn)
            lane.retry_at = time.monotonic() + LANE_RETRY_SECONDS
            return lane
        print(f"hivelane: lane {name} for {agent} session {event.session_id[:8]}")
        lane.conn = conn
        lane.owned = True
        return lane

    def _parent_name(self, primary: RoomConnection, agent: str, session_id: str) -> str:
        """The relay name of the chat a subagent belongs to: its main
        session's lane, else the repo's own connection."""
        main = self._lanes.get((id(primary), (agent, session_id, "")))
        return main.conn.name if main is not None else primary.name

    def _close_later(self, conn: RoomConnection) -> None:
        task = asyncio.get_running_loop().create_task(conn.close())
        self._closing.add(task)
        task.add_done_callback(self._closing.discard)

    def _drop_lane(self, index: tuple[int, tuple[str, str, str]], lane: Lane) -> None:
        if self._lanes.get(index) is lane:
            del self._lanes[index]
        if self._primary_holder.get(index[0]) is lane:
            del self._primary_holder[index[0]]
        if lane.owned and not lane.conn._closed:
            self._close_later(lane.conn)

    def _sweep_lanes(self, now: Optional[float] = None) -> None:
        """Close lanes whose agent went quiet or whose subagent finished."""
        if not self._lanes:
            return
        now = time.monotonic() if now is None else now
        for index, lane in list(self._lanes.items()):
            ended = lane.ended_at is not None and now - lane.ended_at > LANE_END_GRACE
            if ended or now - lane.last_used > LANE_IDLE_SECONDS:
                self._drop_lane(index, lane)
                lock = self._lane_locks.get(index)
                if lock is not None and not lock.locked():
                    del self._lane_locks[index]

    async def _sweep_periodically(self) -> None:
        while True:
            await asyncio.sleep(LANE_SWEEP_SECONDS)
            self._sweep_lanes()

    def _own_names(self, primary: RoomConnection) -> list[str]:
        """Every relay name this machine speaks under on primary's repo
        connection: the connection's own name and each lane's. Room tasks
        are claimed under the primary name, and a task this machine claimed
        never reserves its files against these."""
        names = [relay_user_id(primary.name)]
        for lane in self._lanes_of(primary):
            if lane.owned:
                names.append(relay_user_id(lane.conn.name))
        return list(dict.fromkeys(name for name in names if name))

    def _chat_lanes(self, lane: Lane) -> dict[str, Lane]:
        """Relay name -> lane, for every lane on lane's repo connection that
        speaks under a name of its own (the primary holder included)."""
        own: dict[str, Lane] = {}
        for other in self._lanes_of(lane.primary):
            if other.owned:
                own[relay_user_id(other.conn.name)] = other
        holder = self._primary_holder.get(id(lane.primary))
        if holder is not None:
            own[relay_user_id(lane.primary.name)] = holder
        return own

    def _family_names(self, lane: Lane) -> tuple[list[str], list[str]]:
        """The relay names of lane's own chat, for its edit_check: the
        parent and its subagents (same_chat: a hand-off, left out of the
        verdict), and sibling subagents (siblings: warn at most). The same
        rules as _family_ack, decided by the relay so the room's feed shows
        what the agent was actually told."""
        same_chat: list[str] = []
        siblings: list[str] = []
        if not lane.session_id:
            return same_chat, siblings
        for name, mate in self._chat_lanes(lane).items():
            if mate is lane or mate.session_id != lane.session_id:
                continue
            (siblings if mate.subagent_id and lane.subagent_id else same_chat).append(name)
        return same_chat, siblings

    def _family_ack(self, lane: Lane, ack: EventAck) -> EventAck:
        """Agents of one chat never block each other.

        A subagent editing a file its own parent just touched is a hand-off,
        not a collision (the parent launched it); two subagents of the same
        chat in one file get a warning, never a block. Anyone else in the
        file (another chat, another tool, a teammate) keeps the relay's
        decision."""
        if ack.decision == "allow" or not ack.others or not lane.session_id:
            return ack
        own = self._chat_lanes(lane)
        siblings: list[PeerTouch] = []
        for peer in ack.others:
            mate = own.get(relay_user_id(peer.user_id))
            if mate is None or mate is lane or mate.session_id != lane.session_id:
                return ack
            if mate.subagent_id and lane.subagent_id:
                siblings.append(peer)
        if not siblings:
            return EventAck(file_path=ack.file_path)
        path = ack.file_path or "this file"
        names = ", ".join(peer.user_id for peer in siblings[:3])
        return EventAck(
            decision="warn",
            reason=f"another subagent of this same chat ({names}) is also editing {path}",
            file_path=ack.file_path,
            others=siblings,
        )

    # --- lifecycle -----------------------------------------------------------

    def warn_if_unanchored(self) -> bool:
        """Warn when path keys have nothing shared to be relative to.

        Inside a git repo every agent's paths are keyed on the repo root, so
        teammates in different subdirectories still agree on what a file is
        called. Outside one, with no --root, each agent's own cwd is the
        anchor, and the same file gets a different key per directory: overlaps
        between those agents silently go undetected. Returns True if it warned.
        """
        if self.root is not None:
            return False
        cwd = Path.cwd()
        if repo_root(str(cwd)) is not None:
            return False
        print(
            f"hivelane: warning: {cwd} is not inside a git repository, so file "
            "paths fall back to each agent's working directory. Teammates whose "
            "agents run from different directories will not see each other's "
            "overlaps. Pass --root <project dir> (the same project directory "
            "for everyone) to key paths on it instead.",
            file=sys.stderr,
        )
        return True

    async def start(self) -> None:
        """Start every registered connection on the running loop. run() calls
        this; tests driving handle_event directly may call it themselves."""
        self._loop = asyncio.get_running_loop()
        self._running = True
        for conn in self._connections():
            self._start_connection(conn)
        if self._lane_sweeper is None:
            self._lane_sweeper = asyncio.create_task(self._sweep_periodically(), name="lanes")
        if self.pending_enabled and self._pending_task is None:
            self._pending_task = asyncio.create_task(self._scan_pending_periodically(), name="pending")
        if ghost_merge.enabled_by_env() and self._ghost_task is None:
            self._ghost_task = asyncio.create_task(self._ghost_merge_periodically(), name="ghost-merge")
        self.landing.start()
        self.github.start()
        self.outcomes.start()

    async def aclose(self) -> None:
        """Graceful stop of the relay side: flush batches, close sockets."""
        self._running = False
        for task in list(self._discovering.values()):
            task.cancel()
        if self._lane_sweeper is not None:
            self._lane_sweeper.cancel()
            self._lane_sweeper = None
        if self._pending_task is not None:
            self._pending_task.cancel()
            self._pending_task = None
        if self._ghost_task is not None:
            self._ghost_task.cancel()
            self._ghost_task = None
        await self.landing.aclose()
        self.briefs.close()
        self.github.stop()
        with contextlib.suppress(Exception):
            await self.outcomes.aclose()
        await self.plan_tasks.aclose()
        lanes = [lane.conn for lane in self._lanes.values() if lane.owned]
        self._lanes.clear()
        self._primary_holder.clear()
        await asyncio.gather(
            *(conn.close() for conn in [*self._connections(), *lanes]),
            *list(self._closing),
            return_exceptions=True,
        )

    def stop(self) -> None:
        """Ask run() to shut down gracefully. Safe from any thread."""
        loop = self._loop
        if loop is None or loop.is_closed():
            self._stopping.set()
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            self._stopping.set()
        else:
            loop.call_soon_threadsafe(self._stopping.set)

    @contextlib.contextmanager
    def _capture_signals(self) -> Any:
        """While serving: the first SIGINT/SIGTERM (Ctrl+C, `systemctl stop`,
        launchd, `hivelane down`'s kill) stops gracefully, flushing batched
        edits; a second one interrupts at once."""
        if threading.current_thread() is not threading.main_thread():
            yield
            return
        wanted: list[int] = [signal.SIGINT, signal.SIGTERM]
        if hasattr(signal, "SIGBREAK"):
            wanted.append(signal.SIGBREAK)  # Ctrl+Break on Windows
        original: dict[int, Any] = {}
        sig: int

        def handler(signum: int, _frame: Any) -> None:
            if self._stopping.is_set():
                raise KeyboardInterrupt
            print(f"hivelane: {signal.Signals(signum).name} received; shutting down")
            self.stop()

        for sig in wanted:
            try:
                original[sig] = signal.signal(sig, handler)
            except (OSError, ValueError):
                continue
        try:
            yield
        finally:
            for sig, previous in original.items():
                try:
                    signal.signal(sig, previous)
                except (OSError, ValueError):
                    pass

    async def run(self) -> int:
        default = self._default
        if default is not None:
            self.warn_if_unanchored()
            cwd = str(Path.cwd())
            self._anchor = self.root or repo_root(cwd) or Path(cwd)
            # Resolve the daemon's own repo before joining (sent with the join)
            # and so the first hook from it finds the identity already cached.
            default.connection.repo_id = await default.connection.repo_id_for_cwd(cwd, default)

        # Before the socket opens: the first hook must find the token on disk.
        await asyncio.to_thread(self.ensure_token)
        config = uvicorn.Config(
            self.app,
            host=LOOPBACK,
            port=self.port,
            log_level="warning",
            access_log=False,
        )
        server = uvicorn.Server(config)
        # Our own SIGINT/SIGTERM handling, not uvicorn's: its handler only
        # stops the HTTP side and re-raises the signal afterwards, which skips
        # aclose() (batched edits lost) and, for SIGTERM, the pid file cleanup.
        server.capture_signals = self._capture_signals  # type: ignore[method-assign]
        print(f"hivelane: listening on http://{LOOPBACK}:{self.port}")
        if default is not None:
            conn = default.connection
            print(f"hivelane: joining {conn.ws_url} as {conn.name} ({conn.agent})")
        else:
            print("hivelane: coordinating every repo with a .hivelane.toml (and any registered)")

        await self.start()
        http = asyncio.create_task(server.serve(), name="http")
        stopper = asyncio.create_task(self._stopping.wait(), name="stop")
        waiters: set[asyncio.Task[Any]] = {http, stopper}
        relay = default.connection._task if default is not None else None
        if relay is not None:
            # Single-room mode ends with its room (fatal rejection).
            waiters.add(relay)
        await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)

        # Best effort: get debounced edits out and sockets closed before the
        # HTTP side goes, so nothing in flight is dropped on the floor.
        await self.aclose()
        # uvicorn unwinds its lifespan on should_exit; cancelling it instead
        # spills a CancelledError traceback over our own error message.
        server.should_exit = True
        if not http.done():
            finished, _ = await asyncio.wait({http}, timeout=SHUTDOWN_GRACE)
            if not finished:
                http.cancel()
        stopper.cancel()
        await asyncio.gather(http, stopper, return_exceptions=True)

        if default is not None and default.connection.fatal:
            print(f"hivelane: {default.connection.fatal}", file=sys.stderr)
            return 1
        if not http.cancelled():
            exc = http.exception()
            if isinstance(exc, SystemExit):
                return int(exc.code or 1)
            if exc is not None:
                raise exc
        return 0


def _room_settings(
    settings: Optional[dict[str, Any] | RoomSettings],
) -> Optional[RoomSettings]:
    if settings is None or isinstance(settings, RoomSettings):
        return settings
    return RoomSettings.model_validate(settings)


def _room_key(
    settings: Optional[RoomSettings], passphrase: Optional[str], room: str
) -> Optional[crypto.RoomKey]:
    """The derived key for an e2e room, or None (not e2e, or no passphrase:
    the connection then refuses to join rather than send cleartext)."""
    if settings is None or not settings.e2e or not passphrase:
        return None
    return crypto.derive(passphrase, room)


def _redactor(enabled: bool, patterns: Iterable[str]) -> redact.Redactor:
    try:
        return redact.Redactor(enabled, patterns)
    except re.error as exc:
        raise ValueError(f"invalid redact_patterns: {exc}") from None


def _delegate(attr: str) -> property:
    def get(self: Daemon) -> Any:
        return getattr(self.connection, attr)

    def set_(self: Daemon, value: Any) -> None:
        setattr(self.connection, attr, value)

    return property(get, set_, doc=f"Single-room mode: the connection's {attr}.")


for _attr in _DELEGATED:
    setattr(Daemon, _attr, _delegate(_attr))
del _attr
