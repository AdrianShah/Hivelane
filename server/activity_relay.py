"""What a member reports about its own work: activity, prompts, plans,
unpushed files and exploration.

Each handler validates and caps one frame, stamps it with the connection's
own name and the relay's clock, records it on the Room and broadcasts the
update. Activity is always recorded, because edit checks are judged against
it: only its broadcast is throttled. The others are dropped when they come too
fast.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import Optional

from fastapi import WebSocket
from pydantic import ValidationError

try:
    from . import exploration, metrics
    from .models import (
        ActivityMessage,
        ActivityUpdate,
        ConflictAlert,
        ExplorationReport,
        IntentMessage,
        PendingChanges,
        PlanConflict,
        PlanConflicts,
        PlanMessage,
        placeholder_caption,
    )
    from .room import FileOverlap, FileTouch, Room, fit_e2e
    from .sanitize import (
        MAX_FILES,
        MAX_FRAME_BYTES,
        cap_activity,
        cap_intent,
        cap_pending,
        cap_plan,
    )
    from .ws_frames import drop_invalid
except ImportError:  # Render runs with rootDir=server as a flat module tree
    if __package__:  # imported as server.*: a real missing dependency, not the flat tree
        raise
    import exploration  # type: ignore[no-redef]
    import metrics  # type: ignore[no-redef]
    from models import (  # type: ignore[no-redef]
        ActivityMessage,
        ActivityUpdate,
        ConflictAlert,
        ExplorationReport,
        IntentMessage,
        PendingChanges,
        PlanConflict,
        PlanConflicts,
        PlanMessage,
        placeholder_caption,
    )
    from room import FileOverlap, FileTouch, Room, fit_e2e  # type: ignore[no-redef]
    from sanitize import (  # type: ignore[no-redef]
        MAX_FILES,
        MAX_FRAME_BYTES,
        cap_activity,
        cap_intent,
        cap_pending,
        cap_plan,
    )
    from ws_frames import drop_invalid  # type: ignore[no-redef]

log = logging.getLogger("relay")

# Drop activity spam: same user must wait this long between accepted updates.
ACTIVITY_MIN_INTERVAL_SECONDS = 0.5


def _log_conflict_task_error(task: asyncio.Task) -> None:
    try:
        exc = task.exception()
    except asyncio.CancelledError:
        return
    if exc is not None:
        log.warning("Conflict broadcast phase failed: %s", exc)


def _window_text(seconds: float) -> str:
    """A warn window in words: "minute", "5 minutes", "90 seconds"."""
    count, unit = (seconds / 60, "minute") if seconds >= 60 and seconds % 60 == 0 else (seconds, "second")
    return unit if count == 1 else f"{count:g} {unit}s"


def heuristic_conflict_alert(
    file_path: str,
    current_user: str,
    other: FileTouch,
    window_seconds: float,
) -> ConflictAlert:
    """The conflict alert for a same-file overlap in the room's warn window:
    deterministic, built from room state alone (no model, no network)."""
    return ConflictAlert(
        users=[current_user, other.user_id],
        file_path=file_path,
        verdict="related",
        explanation=(
            f"{current_user} and {other.user_id} both edited {file_path} "
            f"within the last {_window_text(window_seconds)}."
        ),
    )


async def evaluate_and_broadcast_conflicts(
    room: Room,
    user_id: str,
    overlaps: list[FileOverlap],
) -> None:
    """Broadcast a conflict_alert for each overlapping file.

    Fully isolated from the activity_update path: any failure here is logged
    and swallowed so the main broadcast loop keeps working.
    """
    for overlap in overlaps:
        try:
            alert = heuristic_conflict_alert(
                overlap.file_path, user_id, overlap.other, room.settings.warn_window_seconds
            )
            log.info(
                "Conflict %s on %s between %s",
                alert.verdict,
                alert.file_path,
                alert.users,
            )
            await room.broadcast(alert)
        except Exception as exc:
            log.warning(
                "Conflict evaluation failed for %s on %s: %s",
                user_id,
                overlap.file_path,
                exc,
            )


def _activity_update(message: ActivityMessage, caption: Optional[str]) -> ActivityUpdate:
    return ActivityUpdate(
        user_id=message.user_id,
        timestamp=message.timestamp,
        prompt=message.prompt,
        changes=message.changes,
        caption=caption,
        agent=message.agent,
        repo_id=message.repo_id,
        branch=message.branch,
        base_commit=message.base_commit[:80],
        e2e=message.e2e,
    )


async def _publish_activity(room: Room, message: ActivityMessage) -> None:
    """Caption an accepted activity and broadcast it as activity_update.

    The caption is one deterministic line built from the message alone, with
    no model and no network call."""
    update = _activity_update(message, placeholder_caption(message))
    room.remember_update(update)
    await room.broadcast(update)


def _merge_deferred(pending: ActivityMessage, message: ActivityMessage) -> ActivityMessage:
    """Fold a rate-limited activity into the one already waiting.

    In an e2e room the blob describes exactly one message, so the newer one
    replaces the older; otherwise their changes merge (newest per file).
    The result keeps the caps of one inbound frame (MAX_FILES files,
    MAX_FRAME_BYTES serialized), dropping the least recently changed files
    first, so a burst of frames cannot coalesce into an oversized update."""
    if message.e2e or pending.e2e:
        return message
    by_path = {change.file_path: change for change in pending.changes}
    for change in message.changes:
        by_path.pop(change.file_path, None)
        by_path[change.file_path] = change
    changes = list(by_path.values())
    if MAX_FILES > 0:
        changes = changes[-MAX_FILES:]
    merged = message.model_copy()
    merged.changes = []
    merged.prompt = message.prompt or pending.prompt
    if MAX_FRAME_BYTES > 0:
        size = len(merged.model_dump_json().encode("utf-8"))
        costs = [len(change.model_dump_json().encode("utf-8")) + 1 for change in changes]
        size += sum(costs)
        start = 0
        while size > MAX_FRAME_BYTES and start < len(changes) - 1:
            size -= costs[start]
            start += 1
        changes = changes[start:]
    merged.changes = changes
    return merged


async def _publish_deferred(room: Room, key: tuple[str, str], delay: float) -> None:
    await asyncio.sleep(delay)
    message = room.deferred_activity.pop(key, None)
    if message is None or not room.is_active(key[0]):
        return
    # Counts as this sender's accepted broadcast for the next interval.
    room.is_activity_rate_limited(
        key[0], ACTIVITY_MIN_INTERVAL_SECONDS, channel="activity", scope=key[1]
    )
    await _publish_activity(room, message)


async def handle_activity(room: Room, user_id: str, raw: dict) -> None:
    try:
        message = ActivityMessage.model_validate(raw)
    except ValidationError as exc:
        drop_invalid("activity", user_id, exc)
        return
    cap_activity(message)

    # The connection owns its identity; never trust a client-supplied user_id.
    # agent is labeling-only and is taken from the client (validated by Pydantic).
    message.user_id = user_id
    # Server time is authoritative, ignore client-supplied timestamps.
    message.timestamp = time.time()
    metrics.activity_messages_total.inc()

    # Activity is state, not chatter: it is always recorded, or peers would
    # get "allow" on a file being edited. Detect same-file overlaps against
    # active peers BEFORE recording this batch.
    overlaps = room.find_overlaps(message)
    room.record_activity(message)

    # Alerts go out in the background, so a slow broadcast to a large room
    # never holds up this socket's receive loop.
    if overlaps:
        task = asyncio.create_task(
            evaluate_and_broadcast_conflicts(room, user_id, overlaps)
        )
        task.add_done_callback(_log_conflict_task_error)

    # Only the broadcast is rate-limited, per (member, repo): a daemon sends
    # one activity per repo back to back, and an outbox drain sends many.
    # Throttled updates are coalesced and published once the interval passes.
    key = (user_id, message.repo_id)
    if room.is_activity_rate_limited(
        user_id, ACTIVITY_MIN_INTERVAL_SECONDS, channel="activity", scope=message.repo_id
    ):
        pending = room.deferred_activity.get(key)
        if pending is None:
            room.deferred_activity[key] = message
            task = asyncio.create_task(
                _publish_deferred(room, key, ACTIVITY_MIN_INTERVAL_SECONDS)
            )
            task.add_done_callback(_log_conflict_task_error)
        else:
            room.deferred_activity[key] = _merge_deferred(pending, message)
        log.debug("Coalescing activity from %s", user_id)
        return

    log.debug(
        "activity from %s (%d file(s), prompt=%s)",
        user_id,
        len(message.changes),
        "yes" if message.prompt else "no",
    )
    await _publish_activity(room, message)


async def handle_intent(room: Room, user_id: str, raw: dict) -> None:
    try:
        message = IntentMessage.model_validate(raw)
    except ValidationError as exc:
        drop_invalid("intent", user_id, exc)
        return
    cap_intent(message)

    message.user_id = user_id
    message.timestamp = time.time()

    if room.is_activity_rate_limited(
        user_id, ACTIVITY_MIN_INTERVAL_SECONDS, channel="intent", scope=message.repo_id
    ):
        log.debug("Rate-limiting intent from %s", user_id)
        return
    metrics.intents_total.inc()

    update = room.record_intent(
        user_id,
        message.prompt,
        message.timestamp,
        room.member_agent(user_id),
        repo_id=message.repo_id,
        e2e=message.e2e,
    )
    # Never the prompt itself: it is the user's words, and logs outlive rooms.
    log.debug("intent from %s (%d chars)", user_id, len(message.prompt))
    await room.broadcast(update)


def _raw_request_id(raw: object) -> str:
    """A plan's request_id even when the plan itself does not validate."""
    value = raw.get("request_id") if isinstance(raw, dict) else None
    return value[:128] if isinstance(value, str) else ""


async def answer_plan(room: Room, socket: WebSocket, raw: object, *, reason: str) -> None:
    """Every plan gets exactly one plan_conflicts: an unrecorded one says why."""
    with contextlib.suppress(Exception):
        await room.send(
            socket, PlanConflicts(conflicts=[], request_id=_raw_request_id(raw), reason=reason)
        )


def _fit_plan_conflicts(conflicts: list[PlanConflict], request_id: str) -> None:
    """Keep the reply under the outbound frame budget (see room.fit_e2e)."""
    base = len(PlanConflicts(conflicts=conflicts, request_id=request_id).model_dump_json())
    base -= sum(len(conflict.e2e) for conflict in conflicts)
    fit_e2e(conflicts, base)


async def handle_plan(room: Room, socket: WebSocket, user_id: str, raw: dict) -> None:
    """Store the sender's plan, reply with what it collides with, announce it."""
    try:
        message = PlanMessage.model_validate(raw)
    except ValidationError as exc:
        drop_invalid("plan", user_id, exc)
        await answer_plan(room, socket, raw, reason="invalid")
        return
    cap_plan(message)

    message.user_id = user_id
    if room.is_activity_rate_limited(
        user_id, ACTIVITY_MIN_INTERVAL_SECONDS, channel="plan", scope=message.repo_id
    ):
        log.debug("Rate-limiting plan from %s", user_id)
        await answer_plan(room, socket, raw, reason="rate_limited")
        return

    now = time.time()
    update = room.record_plan(message, now, room.member_agent(user_id))
    conflicts = room.plan_conflicts(update, now)
    _fit_plan_conflicts(conflicts, message.request_id)
    await room.send(socket, PlanConflicts(conflicts=conflicts, request_id=message.request_id))
    log.debug(
        "plan from %s (%d file(s), %d conflict(s))",
        user_id,
        len(message.files),
        len(conflicts),
    )
    await room.broadcast(update)


async def handle_pending_changes(room: Room, user_id: str, raw: dict) -> None:
    """Replace the sender's unpushed-files report for its repo and tell the
    dashboards. Members are not sent it: the relay judges edit_checks
    against it itself."""
    try:
        message = PendingChanges.model_validate(raw)
    except ValidationError as exc:
        drop_invalid("pending_changes", user_id, exc)
        return
    cap_pending(message)
    message.user_id = user_id
    if room.is_activity_rate_limited(
        user_id, ACTIVITY_MIN_INTERVAL_SECONDS, channel="pending", scope=message.repo_id
    ):
        log.debug("Rate-limiting pending_changes from %s", user_id)
        return
    update = room.record_pending(message, time.time(), room.member_agent(user_id))
    log.debug("pending_changes from %s (%d file(s))", user_id, len(update.files))
    await room.broadcast(update, spectators_only=True)


async def handle_exploration(room: Room, user_id: str, raw: dict) -> None:
    """Merge the sender's reads and summaries into its exploration record and
    fan out what changed, to members (their daemons write the notes) and
    dashboards (the value counters). See server/exploration.py."""
    try:
        message = ExplorationReport.model_validate(raw)
    except ValidationError as exc:
        drop_invalid("exploration", user_id, exc)
        return
    message.user_id = user_id
    if room.is_activity_rate_limited(
        user_id, exploration.MIN_INTERVAL_SECONDS, channel="exploration", scope=message.repo_id
    ):
        log.debug("Rate-limiting exploration from %s", user_id)
        return
    update = room.exploration.record(message, time.time(), room.member_agent(user_id))
    if update is not None:
        await room.broadcast(update)
