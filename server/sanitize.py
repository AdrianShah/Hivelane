"""What the relay accepts from clients: display names, and the size of every
field it stores and fans out.

Names: the server is authoritative; clients may pre-validate with the same
rules purely for UX.

Payload caps: a member's message is held in memory (latest activity per
member, recent touches, plans) and copied to every socket in the room, so one
oversized prompt or diff costs memory and bandwidth for everyone. Text over a
cap is truncated with TRUNCATION_MARKER rather than dropped, so the dashboard
still shows that something happened; lists over a cap keep their first items.
The e2e blob is capped by the wire model itself (models.E2E_MAX_CHARS):
ciphertext cannot be truncated meaningfully, so an oversized one fails
validation and the message is dropped. Frames are capped before any of this,
in main.receive_frame.

Every cap is an environment variable read by server/config.py
(HIVELANE_MAX_FRAME_BYTES, HIVELANE_MAX_DIFF_BYTES, ...); 0 turns one off.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

try:
    from . import config
except ImportError:  # Render rootDir=server
    import config  # type: ignore[no-redef]

if TYPE_CHECKING:
    try:
        from .models import (
            ActivityMessage,
            Brief,
            EditCheckRequest,
            IntentMessage,
            PendingChanges,
            PlanMessage,
            PlanTask,
            Task,
            TaskRequest,
        )
    except ImportError:  # Render rootDir=server
        from models import (  # type: ignore[no-redef]
            ActivityMessage,
            Brief,
            EditCheckRequest,
            IntentMessage,
            PendingChanges,
            PlanMessage,
            PlanTask,
            Task,
            TaskRequest,
        )

# Best-effort layer only. The charset strip below is the real safety mechanism.
BLOCKLIST = {
    "admin",
    "root",
    "system",
    "moderator",
    "fuck",
    "shit",
    "bitch",
    "cunt",
    "nigg",
    "rape",
}

_UNSAFE = re.compile(r"[^a-z0-9_-]")

MAX_LENGTH = 20


def sanitize_name(raw: str) -> str:
    """Return a safe display name or raise ValueError with a client-facing reason."""
    name = _UNSAFE.sub("", raw.strip().lower())
    if not name or len(name) > MAX_LENGTH:
        raise ValueError("Invalid name")
    if any(bad in name for bad in BLOCKLIST):
        raise ValueError("Name not allowed")
    return name


def is_probably_valid(raw: str) -> bool:
    """Non-raising variant for client-side pre-checks."""
    try:
        sanitize_name(raw)
    except ValueError:
        return False
    return True


# --- payload caps ---------------------------------------------------------------
# From server/config.py; 0 means no cap (see docs/self-hosting.md).

# Any single WebSocket frame. Larger frames close the socket (1009).
MAX_FRAME_BYTES = config.MAX_FRAME_BYTES
# One file's diff in an activity message.
MAX_DIFF_BYTES = config.MAX_DIFF_BYTES
# A prompt (activity or intent) or a plan summary.
MAX_TEXT_BYTES = config.MAX_TEXT_BYTES
# Files per activity message or plan.
MAX_FILES = config.MAX_FILES_PER_MESSAGE
# Symbols per file change, plan or edit check.
MAX_SYMBOLS = config.MAX_SYMBOLS_PER_MESSAGE
# Line ranges per file change or edit check.
MAX_LINE_RANGES = config.MAX_LINE_RANGES_PER_MESSAGE
# Same-chat member names per edit check (a daemon opens at most 16 lanes per
# repo connection, plus the connection itself).
MAX_SAME_CHAT = 32

TRUNCATION_MARKER = "…[truncated]"


def truncate_utf8(text: str, limit: int) -> str:
    """text if it fits in `limit` UTF-8 bytes, else a prefix that does once
    TRUNCATION_MARKER is appended. Never splits a multi-byte character.
    A limit of 0 (or less) means no limit."""
    # Cheap exits first: a character is at most 4 bytes.
    if limit <= 0 or len(text) * 4 <= limit:
        return text
    encoded = text.encode("utf-8")
    if len(encoded) <= limit:
        return text
    room = max(0, limit - len(TRUNCATION_MARKER.encode("utf-8")))
    return encoded[:room].decode("utf-8", errors="ignore") + TRUNCATION_MARKER


def _cap_optional(text: str | None, limit: int) -> str | None:
    return None if text is None else truncate_utf8(text, limit)


def _trim(items: list, limit: int) -> None:
    """Keep the first `limit` items in place; a limit of 0 keeps them all."""
    if limit > 0:
        del items[limit:]


def cap_activity(message: ActivityMessage) -> None:
    """Trim an activity message in place to the caps above."""
    message.prompt = _cap_optional(message.prompt, MAX_TEXT_BYTES)
    _trim(message.changes, MAX_FILES)
    for change in message.changes:
        change.diff = truncate_utf8(change.diff, MAX_DIFF_BYTES)
        _trim(change.symbols, MAX_SYMBOLS)
        _trim(change.line_ranges, MAX_LINE_RANGES)


def cap_intent(message: IntentMessage) -> None:
    message.prompt = truncate_utf8(message.prompt, MAX_TEXT_BYTES)


def cap_plan(message: PlanMessage) -> None:
    message.summary = truncate_utf8(message.summary, MAX_TEXT_BYTES)
    _trim(message.files, MAX_FILES)
    _trim(message.symbols, MAX_SYMBOLS)


def cap_edit_check(message: EditCheckRequest) -> None:
    _trim(message.symbols, MAX_SYMBOLS)
    _trim(message.line_ranges, MAX_LINE_RANGES)
    _trim(message.same_chat, MAX_SAME_CHAT)
    _trim(message.siblings, MAX_SAME_CHAT)
    _trim(message.own_names, MAX_SAME_CHAT)
    # Only ever hashes: a clear path speaks for itself.
    message.area_hashes = [
        a for a in message.area_hashes if a.startswith("h:") and len(a) <= MAX_AREA_HASH_CHARS
    ]


# Room tasks (server/tasks.py).
MAX_TASK_TITLE_BYTES = 200
MAX_TASK_BODY_BYTES = 2000
MAX_TASK_TEXT_BYTES = 500
MAX_TASK_FILES = 50
# Directories a task reserves. Fewer than files: each covers a whole tree, and
# every edit in the room is checked against all of them.
MAX_TASK_AREAS = 20
# An e2e area hash is "h:" and 32 hex digits.
MAX_AREA_HASH_CHARS = 64
MAX_TASK_DEPENDS = 10
MAX_TASK_PATH_CHARS = 1024
MAX_TASK_CHECK_BYTES = 500
# Issue and pull request numbers: far above any real one, and safely below
# where a dashboard's JavaScript loses digits.
MAX_TASK_NUMBER = 2**31 - 1


# C0 controls (ESC among them), DEL, C1 controls and bidi overrides/isolates:
# enough to drive or reorder a teammate's terminal when `hivelane task` prints
# a task. A body keeps its tabs and newlines; titles and notes are one line.
_BIDI = r"\u200e\u200f\u202a-\u202e\u2066-\u2069"
_TASK_LINE_CONTROL = re.compile(rf"[\x00-\x1f\x7f-\x9f{_BIDI}]")
_TASK_BODY_CONTROL = re.compile(rf"[\x00-\x08\x0b-\x1f\x7f-\x9f{_BIDI}]")


def clean_area(raw: str) -> str:
    """raw as a directory prefix ("api", "web/src"), or "" when it cannot be
    one. "api/", "./api" and "api/**" all mean "api"; an e2e hash stays as it
    is. "" would be the whole repo and ".." could be anywhere, so neither is
    an area, and nor is a pattern: areas are compared, never expanded.
    hivelane/areas.py has the client's copy (it hashes the result)."""
    if len(raw) > MAX_TASK_PATH_CHARS or _TASK_LINE_CONTROL.search(raw):
        return ""
    parts = [p for p in raw.strip().replace("\\", "/").split("/") if p not in ("", ".")]
    while parts and parts[-1] in ("*", "**"):
        parts.pop()
    if any(part == ".." or "*" in part for part in parts):
        return ""
    return "/".join(parts)


def clean_areas(areas: list[str]) -> list[str]:
    """The usable areas of a task, normalised, each once, capped."""
    cleaned = dict.fromkeys(area for area in map(clean_area, areas) if area)
    return list(cleaned)[:MAX_TASK_AREAS]


def cap_task(message: TaskRequest) -> None:
    """Trim a task request in place, turning control and bidi characters in
    its text into spaces and dropping file paths that hold any (no real
    path does; e2e hashes never do)."""
    message.title = truncate_utf8(_TASK_LINE_CONTROL.sub(" ", message.title), MAX_TASK_TITLE_BYTES)
    message.body = truncate_utf8(_TASK_BODY_CONTROL.sub(" ", message.body), MAX_TASK_BODY_BYTES)
    message.text = truncate_utf8(_TASK_LINE_CONTROL.sub(" ", message.text), MAX_TASK_TEXT_BYTES)
    message.files = [
        f for f in message.files
        if f and len(f) <= MAX_TASK_PATH_CHARS and not _TASK_LINE_CONTROL.search(f)
    ]
    _trim(message.files, MAX_TASK_FILES)
    if message.areas:  # untouched when absent: an update without areas keeps them
        message.areas = clean_areas(message.areas)
    _trim(message.depends_on, MAX_TASK_DEPENDS)
    message.depends_on = [d[:16] for d in message.depends_on]
    message.check = truncate_utf8(_TASK_LINE_CONTROL.sub(" ", message.check), MAX_TASK_CHECK_BYTES).strip()
    message.branch = _task_ref(message.branch)
    message.commit = _task_ref(message.commit)
    if message.pr is not None and message.pr > MAX_TASK_NUMBER:
        message.pr = None
    if message.issue is not None and message.issue > MAX_TASK_NUMBER:
        message.issue = None
    if not _CLAIM_TAG.fullmatch(message.claim_tag):
        message.claim_tag = ""


# Opaque to the relay (a prefix of a hash), so only its alphabet is checked.
_CLAIM_TAG = re.compile(r"[A-Za-z0-9_-]{0,64}")


def _task_ref(ref: str) -> str:
    """A finished task's branch or commit, cleaned like a pending report's.
    Also "" for bidi characters, and for a leading dash: git refuses such a
    branch name, and a teammate's git would read it as an option."""
    ref = _pending_ref(ref)
    return "" if ref.startswith("-") or _TASK_LINE_CONTROL.search(ref) else ref


# The brief and the tasks published or restored with it (server/brief.py).
# All of the brief's text together: every agent in the room reads it, so it
# has to stay a page, not a document.
MAX_BRIEF_BYTES = 8 * 1024
MAX_PLAN_CHECK_BYTES = 500
MAX_PLAN_REF_CHARS = 256
# A sealed brief or task: its text, padded and encoded, with room to spare.
MAX_PLAN_BLOB_CHARS = 64 * 1024
# In the order they are kept when the whole is over the cap.
BRIEF_TEXT_FIELDS = ("goal", "stack", "constraints", "out_of_scope", "contracts")


def _line(text: str, limit: int) -> str:
    return truncate_utf8(_TASK_LINE_CONTROL.sub(" ", text).strip(), limit)


def _block(text: str, limit: int) -> str:
    return truncate_utf8(_TASK_BODY_CONTROL.sub(" ", text.replace("\r\n", "\n")).strip(), limit)


def _paths(paths: list[str], limit: int) -> list[str]:
    kept = [
        p for p in paths
        if p and len(p) <= MAX_TASK_PATH_CHARS and not _TASK_LINE_CONTROL.search(p)
    ]
    return list(dict.fromkeys(kept))[:limit]


def _command(text: str) -> str:
    """A check command, or "" when it is too long or holds control
    characters: a command cut short or patched is a different command."""
    text = text.strip()
    if len(text.encode("utf-8")) > MAX_PLAN_CHECK_BYTES or _TASK_LINE_CONTROL.search(text):
        return ""
    return text


def _git_ref(ref: str) -> str:
    """A branch or commit, or "": with control characters or a leading dash
    it is none, and a teammate's git would read the dash as an option."""
    bad = ref.startswith("-") or _TASK_LINE_CONTROL.search(ref)
    return "" if bad else ref[:MAX_PLAN_REF_CHARS]


def cap_brief(brief: Brief) -> None:
    """Clean a brief in place and cut its text to MAX_BRIEF_BYTES in all."""
    brief.title = _line(brief.title, MAX_TASK_TITLE_BYTES)
    left = MAX_BRIEF_BYTES - len(brief.title.encode("utf-8"))
    smallest = len(TRUNCATION_MARKER.encode("utf-8"))
    for name in BRIEF_TEXT_FIELDS:
        # truncate_utf8 reads a limit of 0 as "no limit".
        text = _block(getattr(brief, name), left) if left > smallest else ""
        setattr(brief, name, text)
        left -= len(text.encode("utf-8"))


def cap_plan_task(task: PlanTask | Task) -> None:
    """Clean the text and paths of a published or restored task in place."""
    task.title = _line(task.title, MAX_TASK_TITLE_BYTES)
    task.body = _block(task.body, MAX_TASK_BODY_BYTES)
    task.files = _paths(task.files, MAX_TASK_FILES)
    task.areas = clean_areas(task.areas)
    task.check = _command(task.check)


def cap_restored_task(task: Task) -> None:
    """cap_plan_task, and the parts of a task that collect as it is worked on."""
    cap_plan_task(task)
    for note in task.notes:
        note.text = _line(note.text, MAX_TASK_TEXT_BYTES)
    task.branch = _git_ref(task.branch)
    task.commit = _git_ref(task.commit)


# Pending (unpushed) work reports (Room.record_pending). One report per member
# and repo replaces the last, so these bound what one member can make the
# relay hold for as long as its work stays unpushed.
MAX_PENDING_FILES = 200
MAX_PENDING_SYMBOLS = 32
MAX_PENDING_REF_CHARS = 256
# Base line ranges per pending file (merge order advice, server/merge_order.py).
MAX_PENDING_LINE_RANGES = 32


# C0 controls, DEL and C1 controls: never in a git ref name (git check-ref-format
# refuses the first two), but enough to drive a teammate's terminal.
_REF_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def _pending_ref(ref: str) -> str:
    """A pending report's branch or base, capped; "" if it holds control
    characters (no real ref does; e2e `h:` hashes never do)."""
    ref = ref[:MAX_PENDING_REF_CHARS]
    return "" if _REF_CONTROL.search(ref) else ref


def cap_pending(message: PendingChanges) -> None:
    """Trim a pending_changes report in place. Over-long paths are dropped
    (a truncated path names another file); the list keeps its first files."""
    limit = config.MAX_PATH_CHARS
    kept = [f for f in message.files if f.path and (limit <= 0 or len(f.path) <= limit)]
    if len(kept) > MAX_PENDING_FILES:
        message.truncated = True
    message.files = kept[:MAX_PENDING_FILES]
    for pending in message.files:
        pending.symbols = [s for s in pending.symbols if s][:MAX_PENDING_SYMBOLS]
        _trim(pending.symbols, MAX_SYMBOLS)
        pending.line_ranges = [
            (start, end) for start, end in pending.line_ranges if 0 < start <= end
        ][:MAX_PENDING_LINE_RANGES]
    message.branch = _pending_ref(message.branch)
    message.base = _pending_ref(message.base)
    message.base_rev = message.base_rev[:MAX_PENDING_REF_CHARS]
