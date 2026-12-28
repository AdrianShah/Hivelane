"""The room's brief: what the team is building, published with its tasks.

One person explains the idea to their agent; that agent writes the brief and
splits the work into tasks. Both arrive in one `publish`, which either
happens completely or not at all. The tasks live on the room's ordinary board
(server/tasks.py, server/plan_board.py); this module keeps the brief, decides who may do what, and
tells everyone.

A brief is a **draft** until somebody starts it: everyone can read it, nobody
can claim its tasks. **Live** is started; **paused** asks agents that work on
their own to take nothing new, while people still claim by hand. Publishing
again replaces the plan's unclaimed tasks and leaves claimed and finished ones
alone.

What the relay guards here, since any member can send any of this:

- **Lost updates.** `publish` names the revision it replaces; `start` and
  `clear` may. Revisions only go up, also across a `clear`.
- **Somebody else's running plan.** Once a brief was started, only its author,
  a room owner, or (when the author has left) any member may replace or clear
  it. Anyone may still pause it: stopping is always the safe side.
- **Names.** The author and the tasks' creator are the connection's own name,
  whatever the message says; `*_bound` is the relay's finding.
- **Restore.** The relay stores no room contents on disk, so a member's daemon
  offers its copy to a room that lost it. That is one member's word: accepted
  only by an empty room, never over a brief cleared here, and never as bound,
  claimed or landed.
- **e2e rooms.** Any readable text is refused rather than blanked, so a client
  that forgot to seal finds out. Task keys are text too.
- **Volume.** Text, blobs and counts are capped (server/sanitize.py), and
  publishing is limited per member and per room.

Approving a plan is not the relay's business: daemons compare the content
itself with what their person approved, so nothing sent from here can make an
agent start work.
"""

from __future__ import annotations

import logging
import re
import time
from collections import OrderedDict
from typing import TYPE_CHECKING, Any, Optional

from pydantic import ValidationError

try:
    from .limits import TokenBucket
    from .models import (
        BRIEF_MAX_SNAPSHOT,
        BRIEF_MAX_TASKS,
        Brief,
        BriefReply,
        BriefRequest,
        BriefUpdate,
        PlanTask,
        Task,
        TaskUpdate,
    )
    from .sanitize import (
        BRIEF_TEXT_FIELDS,
        MAX_PLAN_BLOB_CHARS,
        MAX_TASK_DEPENDS,
        cap_brief,
        cap_plan_task,
        cap_restored_task,
        sanitize_name,
    )
    from .tasks import MAX_NOTES, TaskError
except ImportError:  # Render rootDir=server
    from limits import TokenBucket  # type: ignore[no-redef]
    from models import (  # type: ignore[no-redef]
        BRIEF_MAX_SNAPSHOT,
        BRIEF_MAX_TASKS,
        Brief,
        BriefReply,
        BriefRequest,
        BriefUpdate,
        PlanTask,
        Task,
        TaskUpdate,
    )
    from sanitize import (  # type: ignore[no-redef]
        BRIEF_TEXT_FIELDS,
        MAX_PLAN_BLOB_CHARS,
        MAX_TASK_DEPENDS,
        cap_brief,
        cap_plan_task,
        cap_restored_task,
        sanitize_name,
    )
    from tasks import MAX_NOTES, TaskError  # type: ignore[no-redef]

if TYPE_CHECKING:  # pragma: no cover
    from fastapi import WebSocket

# `room` arguments are server.room.Room, typed Any like server/negotiation.py's:
# room.py imports this module, so importing it back would be a cycle.

log = logging.getLogger("hivelane.brief")

# publish, restore and clear, per member and minute, and for the whole room (a
# member could come back under another name). Each one can rewrite the board
# and is copied to everybody.
CHANGES_PER_MINUTE = 6.0
ROOM_CHANGES_PER_MINUTE = 20.0
# start, pause and resume, per member or dashboard and minute.
SWITCHES_PER_MINUTE = 20.0
MAX_BUCKETS = 512
# A restored revision continues the count; past this it is not one we made.
MAX_REV = 1_000_000
# The daemon refuses frames over 1 MiB. A reply lists tasks up to this.
REPLY_TASK_BYTES = 700 * 1024
MAX_GITHUB_NUMBER = 2**31 - 1

_CHANGES = frozenset({"publish", "restore", "clear"})
_DASHBOARD_OPS = frozenset({"get", "pause"})
_DASHBOARD_OWNER_OPS = _DASHBOARD_OPS | {"start", "resume"}

_HASH = re.compile(r"h:[0-9a-f]{32}")
# In an e2e room a key must say nothing: a hash, or a number ("7", "k7").
_OPAQUE_KEY = re.compile(r"h:[0-9a-f]{32}|[A-Za-z]?[0-9]{1,7}")
_KEY_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u200e\u200f\u202a-\u202e\u2066-\u2069]")
_TAG = re.compile(r"[0-9a-f]{16}")


class BriefError(Exception):
    """An operation refused; `reason` is the brief_reply reason."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class BriefBoard:
    """One room's brief, its revision count and its rate limits."""

    def __init__(self) -> None:
        self.current: Optional[Brief] = None
        # The highest revision this room has had. Outlives a clear, so a
        # revision number never means two different briefs.
        self.last_rev = 0
        self._last_change = 0.0
        self._changes: OrderedDict[str, TokenBucket] = OrderedDict()
        self._switches: OrderedDict[str, TokenBucket] = OrderedDict()
        self._room_changes = TokenBucket(ROOM_CHANGES_PER_MINUTE)

    def allow(self, who: str, op: str) -> bool:
        """Spend one unit of who's budget for op. Reading is free, as `task
        list` is (the room's message quota still counts it)."""
        if op == "get":
            return True
        if op in _CHANGES:
            return self._take(self._changes, who, CHANGES_PER_MINUTE) and self._room_changes.take()
        return self._take(self._switches, who, SWITCHES_PER_MINUTE)

    def tick(self, now: float) -> float:
        """The time to stamp a change with: now, but always later than the
        change before it. Dashboards keep the newest snapshot by updated_at,
        and a clock can stand still or step back between two changes."""
        self._last_change = max(now, self._last_change + 0.001)
        return self._last_change

    @staticmethod
    def _take(table: OrderedDict[str, TokenBucket], who: str, rate: float) -> bool:
        bucket = table.setdefault(who, TokenBucket(rate))
        table.move_to_end(who)
        while len(table) > MAX_BUCKETS:
            table.popitem(last=False)
        return bucket.take()

    def catch_up(self) -> list[BriefUpdate]:
        """For a joiner: the brief, or that it was cleared (one that knew it
        from an earlier connection would go on showing it). Nothing in a room
        that never had one."""
        return [BriefUpdate(brief=self.current)] if self.last_rev else []


# --- the relay handlers ---------------------------------------------------------


async def refuse(room: Any, socket: "WebSocket", raw: Any, reason: str) -> None:
    """A refused request still gets its reply (the daemon waits on it)."""
    request_id = raw.get("request_id") if isinstance(raw, dict) else None
    if isinstance(request_id, str) and request_id:
        await room.send(socket, BriefReply(request_id=request_id[:128], ok=False, reason=reason))


async def handle(room: Any, socket: "WebSocket", user_id: str, raw: dict) -> None:
    """One `brief` from member user_id: exactly one brief_reply to it, and a
    brief_update to everyone when the brief changed."""
    message = await _parse(room, socket, raw)
    if message is not None:
        await _run(room, socket, message, user_id, user_id)


async def handle_dashboard(room: Any, socket: "WebSocket", raw: dict) -> None:
    """One `brief` from a dashboard. A viewer may read the brief and pause it;
    setting agents going (start, resume) takes the room's owner, and what the
    brief says is up to members, whose names the relay knows."""
    message = await _parse(room, socket, raw)
    if message is None:
        return
    allowed = _DASHBOARD_OWNER_OPS if room.is_owner(socket) else _DASHBOARD_OPS
    if message.op not in allowed:
        await refuse(room, socket, raw, "not_allowed")
        return
    await _run(room, socket, message, f"dashboard:{id(socket)}", "")


async def _parse(room: Any, socket: "WebSocket", raw: dict) -> Optional[BriefRequest]:
    try:
        return BriefRequest.model_validate(raw)
    except ValidationError as exc:
        # Never the text: the message may hold a plan.
        log.debug("Dropping an invalid brief request (%d problem(s))", exc.error_count())
        too_many = any(
            isinstance(raw.get(name), list) and len(raw[name]) > most
            for name, most in (("tasks", BRIEF_MAX_TASKS), ("snapshot", BRIEF_MAX_SNAPSHOT))
        )
        await refuse(room, socket, raw, "limit" if too_many else "invalid")
        return None


async def _run(room: Any, socket: "WebSocket", message: BriefRequest, who: str, user_id: str) -> None:
    """who: whose rate budget; user_id: the member asking, "" for a dashboard."""
    board: BriefBoard = room.brief
    reply = BriefReply(request_id=message.request_id, ok=True)
    before = board.current.model_copy() if board.current is not None else None
    changed: list[Task] = []
    try:
        if not board.allow(who, message.op):
            raise BriefError("rate_limited")
        # No await from here until the change is complete: two requests can
        # never see each other half done.
        now = time.time() if message.op == "get" else board.tick(time.time())
        if message.op == "publish":
            changed = _publish(room, socket, user_id, message, now)
        elif message.op == "restore":
            changed = _restore(room, user_id, message, now)
        elif message.op == "clear":
            changed = _clear(room, socket, user_id, message, now)
        elif message.op != "get":
            changed = _switch(room, message, now)
    except (BriefError, TaskError) as refusal:
        reply.ok = False
        reply.reason = refusal.reason
    reply.brief = board.current
    if reply.ok:
        reply.tasks = _within_budget(room.tasks.team_tasks())
    # Told before the reply is sent (this only queues): a sender that hangs up
    # now must not leave the others with the old plan.
    if board.current != before:
        log.info("Brief %s: revision %d", message.op, board.last_rev)
        await room.broadcast(BriefUpdate(brief=board.current))
    for task in changed:
        await room.broadcast(TaskUpdate(task=task), spectators_only=True)
    await room.send(socket, reply)


# --- operations -------------------------------------------------------------------


def _publish(
    room: Any, socket: "WebSocket", user_id: str, message: BriefRequest, now: float
) -> list[Task]:
    board: BriefBoard = room.brief
    current = board.current
    offered = message.brief
    if offered is None:
        raise BriefError("invalid")
    if message.base_rev != (current.rev if current is not None else 0):
        raise BriefError("conflict")
    _check_may_replace(room, socket, user_id, current)
    repo_id = message.repo_id or offered.repo_id
    if room.settings.e2e:
        _check_sealed_brief(offered, repo_id)
        for item in message.tasks:
            _check_sealed_task(item)
            if not all(_OPAQUE_KEY.fullmatch(key.strip()) for key in (item.key, *item.depends_on)):
                raise BriefError("invalid")
    cap_brief(offered)
    _check_says_something(offered)
    for item in message.tasks:
        _prepare(item)
    bound = room.is_name_bound(user_id)
    rev = board.last_rev + 1
    added, removed = room.tasks.publish_plan(
        user_id,
        now,
        message.tasks,
        plan_rev=rev,
        repo_id=repo_id,
        landing=offered.landing,
        created_bound=bound,
    )
    board.last_rev = rev
    board.current = _brief_from(
        offered, rev=rev, repo_id=repo_id, author=user_id, author_bound=bound, updated_at=now
    )
    return removed + added


def _switch(room: Any, message: BriefRequest, now: float) -> list[Task]:
    """start, pause or resume."""
    brief: Optional[Brief] = room.brief.current
    if brief is None:
        raise BriefError("none")
    # Optional here: whoever says "go" to the draft they read should not start
    # the one that replaced it a moment ago.
    if message.base_rev and message.base_rev != brief.rev:
        raise BriefError("conflict")
    if message.op != "start" and brief.state == "draft":
        # Nothing runs yet. Pausing and resuming a draft must not start it.
        raise BriefError("invalid")
    target = "paused" if message.op == "pause" else "live"
    if brief.state == target:
        return []
    brief.state = target  # type: ignore[assignment]
    brief.updated_at = now
    if message.op == "pause":
        return []
    brief.started_at = brief.started_at or now
    return room.tasks.start_plan(now)


def _clear(
    room: Any, socket: "WebSocket", user_id: str, message: BriefRequest, now: float
) -> list[Task]:
    current = room.brief.current
    if current is None:
        raise BriefError("none")
    if message.base_rev and message.base_rev != current.rev:
        raise BriefError("conflict")
    _check_may_replace(room, socket, user_id, current)
    room.brief.current = None
    return room.tasks.drop_plan(now)


def _restore(room: Any, user_id: str, message: BriefRequest, now: float) -> list[Task]:
    board: BriefBoard = room.brief
    offered = message.brief
    if offered is None or not 1 <= offered.rev <= MAX_REV:
        raise BriefError("invalid")
    if board.current is not None or room.tasks.team_tasks():
        raise BriefError("not_empty")
    if offered.rev <= board.last_rev:
        # This very room had that revision and dropped it: a daemon that was
        # away then must not bring it back.
        raise BriefError("conflict")
    repo_id = message.repo_id or offered.repo_id
    if room.settings.e2e:
        _check_sealed_brief(offered, repo_id)
        for task in message.snapshot:
            _check_sealed_task(task)
            if any(note.text for note in task.notes):
                raise BriefError("invalid")
            if not _all_hashed([task.repo_id, task.branch, task.commit]):
                raise BriefError("invalid")
    cap_brief(offered)
    _check_says_something(offered)
    for task in message.snapshot:
        _prepare_restored(task, user_id, offered.rev, now)
    restored = room.tasks.restore(message.snapshot, now, draft=offered.state == "draft")
    board.last_rev = offered.rev
    board.current = _brief_from(
        offered,
        rev=offered.rev,
        state=offered.state,
        repo_id=repo_id,
        author=_name(offered.author) or user_id,
        updated_at=now,
        started_at=0 if offered.state == "draft" else _past(offered.started_at, now),
    )
    return restored


# --- checks -----------------------------------------------------------------------


def _check_may_replace(
    room: Any, socket: "WebSocket", user_id: str, current: Optional[Brief]
) -> None:
    """Refuse to take a started brief away from an author who is here."""
    if current is None or not current.started_at or room.is_owner(socket):
        return
    if current.author == user_id:
        # The same name, but is it the same person? Only the relay's own
        # binding can say, when there was one to begin with.
        if not current.author_bound or room.is_name_bound(user_id):
            return
    elif not room.is_active(current.author):
        return
    raise BriefError("not_allowed")


def _check_says_something(brief: Brief) -> None:
    if len(brief.e2e) > MAX_PLAN_BLOB_CHARS:
        raise BriefError("limit")
    if not (brief.title or brief.goal or brief.e2e):
        raise BriefError("invalid")


def _all_hashed(values: list[str]) -> bool:
    return all(not value or _HASH.fullmatch(value) for value in values)


def _check_sealed_brief(brief: Brief, repo_id: str) -> None:
    readable = brief.title or any(getattr(brief, name) for name in BRIEF_TEXT_FIELDS)
    if readable or not brief.e2e or not _all_hashed([repo_id]):
        raise BriefError("invalid")


def _check_sealed_task(task: PlanTask | Task) -> None:
    if task.title or task.body or task.check or not task.e2e:
        raise BriefError("invalid")
    if not _all_hashed([*task.files, *task.areas]):
        raise BriefError("invalid")


# --- cleaning ---------------------------------------------------------------------


def _prepare(item: PlanTask) -> None:
    """Clean one task of a publish. Too many dependencies are refused, not
    trimmed: a task that lost one would start too early."""
    if len(item.e2e) > MAX_PLAN_BLOB_CHARS or len(item.depends_on) > MAX_TASK_DEPENDS:
        raise BriefError("limit")
    item.key = item.key.strip()
    item.depends_on = [key.strip() for key in item.depends_on]
    if _KEY_CONTROL.search(item.key):
        raise BriefError("invalid")
    item.suggested_for = _name(item.suggested_for)
    cap_plan_task(item)


def _prepare_restored(task: Task, user_id: str, rev: int, now: float) -> None:
    """Clean what a snapshot says about one task (PlanBoard.restore decides
    what of it still holds). Every value is the sender's, so also the ones a
    client normally never writes."""
    del task.notes[:-MAX_NOTES]
    del task.depends_on[MAX_TASK_DEPENDS:]
    if max(len(blob) for blob in (task.e2e, *(note.e2e for note in task.notes))) > MAX_PLAN_BLOB_CHARS:
        raise BriefError("limit")
    cap_restored_task(task)
    for note in task.notes:
        note.user_id = _name(note.user_id) or user_id
        note.timestamp = _past(note.timestamp, now)
    task.created_by = _name(task.created_by) or user_id
    task.claimer = _name(task.claimer or "") or None
    task.suggested_for = _name(task.suggested_for)
    # Kept when it looks like one: the mark that a dashboard's viewer, whom
    # nobody knows, wrote this must not be washed off by a restore.
    if task.dashboard_tag and not _TAG.fullmatch(task.dashboard_tag):
        task.dashboard_tag = "0" * 16
    task.repo_id = task.repo_id[:64]
    task.created_at = _past(task.created_at, now)
    task.plan_rev = min(max(task.plan_rev, 0), rev)
    task.pr = task.pr if 0 < task.pr <= MAX_GITHUB_NUMBER else 0
    task.issue = task.issue if 0 < task.issue <= MAX_GITHUB_NUMBER else 0


def _name(raw: str) -> str:
    """raw as a member could be called, or ""."""
    try:
        return sanitize_name(raw) if raw.strip() else ""
    except ValueError:
        return ""


def _past(moment: float, now: float) -> float:
    """moment if it is a time up to now. Also catches NaN and infinity, which
    JSON as browsers read it does not have."""
    return moment if 0 <= moment <= now else now


def _brief_from(offered: Brief, **facts: Any) -> Brief:
    """A brief with only the offered one's words; everything else about it
    is what the relay says (facts), or the default."""
    words = {name: getattr(offered, name) for name in ("title", *BRIEF_TEXT_FIELDS, "landing", "e2e")}
    return Brief(**words, **facts)


def _within_budget(tasks: list[Task]) -> list[Task]:
    """tasks as far as one frame carries them: a daemon drops the connection
    over a larger one. Unfinished ones first, then the latest finished."""
    left = REPLY_TASK_BYTES
    kept: set[str] = set()
    finished = [t for t in tasks if t.status in ("done", "cancelled")]
    unfinished = [t for t in tasks if t.status not in ("done", "cancelled")]
    for task in unfinished + sorted(finished, key=lambda t: t.updated_at, reverse=True):
        left -= len(task.model_dump_json().encode("utf-8"))
        if left < 0:
            log.warning("Brief reply lists %d of %d tasks", len(kept), len(tasks))
            break
        kept.add(task.task_id)
    return [task for task in tasks if task.task_id in kept]
