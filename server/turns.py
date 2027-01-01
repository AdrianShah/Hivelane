"""Whose turn a file is: an edit check, or a request for the file, meets its
wait line.

server/file_queue.py keeps the lines and says when they move. This is what a
member's own action does to one: a blocked check joins it, a passing check
takes the file from it, and a check that no touch blocks is still held while
the file is promised to someone else.

Functions over a FileQueues, handed what they ask about the room (who is
connected, whose touches block). They change the line and return the notices
to send; nothing here sends or awaits.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Optional

try:
    from . import suggest
    from .decision import EditVerdict, FileTouch
    from .file_queue import CLAIM_MAX_SECONDS, FileQueues, QueueEntry, QueueKey, QueueNotice
    from .models import AgentKind, Decision, DecisionScope
except ImportError:  # Render rootDir=server
    import suggest  # type: ignore[no-redef]
    from decision import EditVerdict, FileTouch  # type: ignore[no-redef]
    from file_queue import (  # type: ignore[no-redef]
        CLAIM_MAX_SECONDS,
        FileQueues,
        QueueEntry,
        QueueKey,
        QueueNotice,
    )
    from models import AgentKind, Decision, DecisionScope  # type: ignore[no-redef]

IsActive = Callable[[str], bool]


@dataclass
class QueueOutcome:
    """take_turn's answer: the decision after the file's wait queue had its
    say. reason is set only when the queue itself blocked (the usual reason
    sentence describes touches, which then did not block)."""

    decision: Decision
    peers: list[FileTouch]
    scope: DecisionScope = "file"
    reason: str = ""
    # 1-based place in the file's line; 0 = not queued.
    queue_position: int = 0
    wait: Optional[suggest.WaitHint] = None
    # file_requested frames for the holders, to send after the reply.
    notices: list[QueueNotice] = field(default_factory=list)


def notify_holders(
    key: QueueKey, entry: QueueEntry, holders: list[str], now: float, is_active: IsActive
) -> list[QueueNotice]:
    """file_requested for each holder not yet told that entry waits."""
    notices: list[QueueNotice] = []
    for holder in dict.fromkeys(holders):
        if holder == entry.user_id or holder in entry.notified or not is_active(holder):
            continue
        entry.notified.add(holder)
        notices.append(QueueNotice("requested", holder, key, entry, now))
    return notices


def take_turn(
    queues: FileQueues,
    key: QueueKey,
    user_id: str,
    agent: AgentKind,
    verdict: EditVerdict,
    now: float,
    *,
    e2e: str = "",
    symbols: Optional[list[str]] = None,
    line_ranges: Optional[list[tuple[int, int]]] = None,
    branch: str = "",
    block_window: float,
    is_active: IsActive,
    agent_of: Callable[[str], AgentKind],
) -> QueueOutcome:
    """Put an edit check's verdict through the file's wait queue.

    Sweep the queues first, so lapsed holders have been released. Then:

    * block: the requester joins (or keeps its place in) the line, and
      the holders are told once that it waits;
    * not blocked by any touch, but the file was just released to the
      member ahead, or someone else just took it from the line (a
      claim): blocked anyway, behind them;
    * otherwise the verdict stands, and a requester that was in line
      (or passes while others wait) takes the file.
    """
    repo_id, file_path = key

    def join_line() -> tuple[int, Optional[QueueEntry]]:
        position = queues.enqueue(
            key,
            user_id,
            agent,
            now,
            e2e=e2e,
            symbols=symbols,
            line_ranges=line_ranges,
            branch=branch,
        )
        return position, queues.entry(key, user_id)

    if verdict.decision == "block" and verdict.scope == "task":
        # A task can hold its files for hours: no line to wait in, the
        # reason points at the task instead.
        return QueueOutcome("block", verdict.peers, "task", reason=verdict.reason)
    if verdict.decision == "block":
        position, entry = join_line()
        notices: list[QueueNotice] = []
        if entry is not None:
            if entry is queues.head(key):
                # A holder is back: any release to this member is void.
                entry.released_at = None
            notices = notify_holders(
                key, entry, [touch.user_id for touch in verdict.peers], now, is_active
            )
        newest = max((touch.timestamp for touch in verdict.peers), default=now)
        age = max(0.0, now - newest)
        return QueueOutcome(
            "block",
            verdict.peers,
            verdict.scope,
            queue_position=position,
            wait=suggest.WaitHint(block_window - age, f"they edited it {int(age)}s ago"),
            notices=notices,
        )

    claimers = queues.claimers(key, exclude=user_id)
    head = queues.head(key)
    ahead: Optional[FileTouch] = None
    reason = ""
    wait: Optional[suggest.WaitHint] = None
    if claimers:
        taker, since = max(claimers.items(), key=lambda item: item[1])
        reason = f"{taker} just took {file_path} from the wait queue ({int(now - since)}s ago)"
        wait = suggest.WaitHint(
            min(block_window, CLAIM_MAX_SECONDS) - (now - since), f"{taker} just took it"
        )
        ahead = FileTouch(
            user_id=taker,
            file_path=file_path,
            diff="",
            prompt=None,
            timestamp=since,
            agent=agent_of(taker),
            repo_id=repo_id,
            kind="planned",
        )
    elif head is not None and head.user_id != user_id and head.released_at is not None:
        since = head.released_at
        reason = (
            f"{head.user_id} is next in line for {file_path} "
            f"(released to them {int(now - since)}s ago)"
        )
        wait = suggest.WaitHint(
            queues.grace_seconds - (now - since), f"{head.user_id} is next in line"
        )
        ahead = FileTouch(
            user_id=head.user_id,
            file_path=file_path,
            diff="",
            prompt=None,
            timestamp=since,
            agent=head.agent,  # type: ignore[arg-type]
            repo_id=repo_id,
            kind="planned",
            e2e=head.e2e,
        )
    if ahead is not None:
        position, entry = join_line()
        notices = (
            notify_holders(key, entry, list(claimers), now, is_active)
            if entry is not None
            else []
        )
        return QueueOutcome(
            "block",
            [ahead],
            "file",
            reason=reason,
            queue_position=position,
            wait=wait,
            notices=notices,
        )

    if head is not None:
        queues.take(key, user_id, now)
    return QueueOutcome(verdict.decision, verdict.peers, verdict.scope)


def request_file(
    queues: FileQueues,
    key: QueueKey,
    user_id: str,
    agent: AgentKind,
    now: float,
    *,
    e2e: str = "",
    branch: str = "",
    symbols: Optional[list[str]] = None,
    blockers: Callable[[QueueKey, QueueEntry, float], list[str]],
    is_active: IsActive,
) -> list[QueueNotice]:
    """An explicit ask for a file: join its line and tell the holders, or,
    when nothing keeps the requester out and nobody is ahead of it,
    release the file to it at once (it then has the grace to take it).
    Re-asking keeps the requester's place; a released requester is sent
    file_released again."""
    probe = queues.entry(key, user_id) or QueueEntry(
        user_id=user_id,
        agent=agent,
        enqueued_at=now,
        refreshed_at=now,
        symbols=list(symbols or []),
        branch=branch,
    )
    if symbols:
        probe.symbols = list(symbols)
    if branch:
        probe.branch = branch
    holders = blockers(key, probe, now)
    head = queues.head(key)
    if (
        queues.enqueue(
            key, user_id, agent, now, e2e=e2e, symbols=symbols, branch=branch
        )
        == 0
    ):
        # The line (or the room's table of lines) is full. When nothing
        # holds the file, say so at once; otherwise there is no frame for
        # "line full", and the requester's own timeout answers it.
        if not holders and head is None:
            released = QueueEntry(
                user_id=user_id, agent=agent, enqueued_at=now, refreshed_at=now, e2e=e2e
            )
            released.released_at = now
            return [QueueNotice("released", user_id, key, released, now)]
        return []
    entry = queues.entry(key, user_id)
    assert entry is not None
    if not holders and (head is None or head.user_id == user_id):
        if entry.released_at is None:
            entry.released_at = now
        return [QueueNotice("released", user_id, key, entry, now)]
    if holders and entry is queues.head(key):
        entry.released_at = None
    return notify_holders(key, entry, holders, now, is_active)
