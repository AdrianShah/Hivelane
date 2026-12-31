"""Frames only a room owner may send: who gets in (join_decision, room_policy,
invite_rotate, member_revoke) and who goes first (hold_release, queue_order,
nudge).

Every handler here checks room.is_owner(socket) before anything else: from a
socket that did not present the owner token, these are just frames.
"""

from __future__ import annotations

import contextlib
import logging
import re
import time
import uuid
from typing import Optional

from fastapi import WebSocket
from pydantic import BaseModel, ValidationError

try:
    from . import metrics
    from .models import (
        EditDecision,
        HoldRelease,
        HoldReleased,
        InviteRotate,
        JoinDecision,
        MemberRevoke,
        Nudge,
        Nudged,
        QueueOrder,
        QueueReordered,
        RoomPolicy,
        RoomRejected,
    )
    from .room import GoFirst, Room
    from .room_manager import RoomManager, redact_code
    from .ws_frames import WS_CLOSE_JOIN_REFUSED, _close_quietly, _validation_summary
except ImportError:  # Render runs with rootDir=server as a flat module tree
    if __package__:  # imported as server.*: a real missing dependency, not the flat tree
        raise
    import metrics  # type: ignore[no-redef]
    from models import (  # type: ignore[no-redef]
        EditDecision,
        HoldRelease,
        HoldReleased,
        InviteRotate,
        JoinDecision,
        MemberRevoke,
        Nudge,
        Nudged,
        QueueOrder,
        QueueReordered,
        RoomPolicy,
        RoomRejected,
    )
    from room import GoFirst, Room  # type: ignore[no-redef]
    from room_manager import RoomManager, redact_code  # type: ignore[no-redef]
    from ws_frames import WS_CLOSE_JOIN_REFUSED, _close_quietly, _validation_summary  # type: ignore[no-redef]

log = logging.getLogger("relay")

# room_rejected reason for a socket whose remembered grant an owner revoked.
REASON_MEMBER_REVOKED = "an owner removed you from this room"

# What a relay-made notice calls the person acting: the dashboard's owner is
# not a member, so it has no name in the room.
OWNER_LABEL = "room owner"
# Control characters (and the zero-width / bidi ones) never reach an agent's
# chat or a desktop notification.
_NUDGE_UNSAFE = re.compile(r"[\x00-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2066-\u2069]")


def _owner_frame(room: Room, socket: WebSocket, raw: dict, model: type[BaseModel]) -> Optional[BaseModel]:
    """raw as `model` when it came from an owner's socket and validates;
    None (and the reason logged) otherwise."""
    kind = model.model_fields["type"].default
    if not room.is_owner(socket):
        log.debug("Ignoring %s from a socket without the owner token", kind)
        return None
    try:
        return model.model_validate(raw)
    except ValidationError as exc:
        metrics.messages_dropped_total.inc("invalid")
        log.debug("Ignoring malformed %s: %s", kind, _validation_summary(exc))
        return None


async def handle_join_decision(room: Room, socket: WebSocket, raw: dict) -> None:
    """An owner admits or declines someone waiting. Ignored from non-owners:
    without the owner token, a join_decision is just a frame."""
    if not room.is_owner(socket):
        log.debug("Ignoring join_decision from a socket without the owner token")
        return
    try:
        decision = JoinDecision.model_validate(raw)
    except ValidationError as exc:
        metrics.messages_dropped_total.inc("invalid")
        log.debug("Ignoring malformed join_decision: %s", _validation_summary(exc))
        return
    if not room.resolve_pending(decision.request_id, decision.approve):
        log.debug("join_decision for unknown or settled request %s", decision.request_id[:8])


async def handle_room_policy(
    room_manager: RoomManager, room: Room, room_id: str, socket: WebSocket, raw: dict
) -> None:
    """An owner turns join approval on or off: persisted, then broadcast."""
    if not room.is_owner(socket):
        log.debug("Ignoring room_policy from a socket without the owner token")
        return
    try:
        policy = RoomPolicy.model_validate(raw)
    except ValidationError as exc:
        metrics.messages_dropped_total.inc("invalid")
        log.debug("Ignoring malformed room_policy: %s", _validation_summary(exc))
        return
    update = room.set_require_approval(policy.require_approval)
    if update is None:
        return
    room_manager.save_access(room_id, room)
    log.info(
        "Room %s now %s approval to join",
        redact_code(room_id),
        "requires" if update.require_approval else "does not require",
    )
    await room.broadcast(update)


async def handle_invite_rotate(
    room_manager: RoomManager, room: Room, room_id: str, socket: WebSocket, raw: dict
) -> None:
    """An owner replaces the invite link: old links only knock from now on."""
    if _owner_frame(room, socket, raw, InviteRotate) is None:
        return
    if room.rotate_invite() is None:
        return
    room_manager.save_access(room_id, room)
    log.info("Room %s invite link rotated", redact_code(room_id))
    await room.send_to_owners(room.access_update())


async def handle_member_revoke(
    room_manager: RoomManager, room: Room, room_id: str, socket: WebSocket, raw: dict
) -> None:
    """An owner forgets a remembered member: its token stops working and any
    socket connected under it is disconnected (room_rejected, close 4403)."""
    revoke = _owner_frame(room, socket, raw, MemberRevoke)
    if revoke is None:
        return
    assert isinstance(revoke, MemberRevoke)
    kicked = room.revoke_member(revoke.member_id)
    if kicked is None:
        log.debug("member_revoke for unknown member %s", revoke.member_id[:8])
        return
    room_manager.save_access(room_id, room)
    log.info(
        "Room %s: an owner revoked a remembered member (%d socket(s) disconnected)",
        redact_code(room_id),
        len(kicked),
    )
    for target in kicked:
        with contextlib.suppress(Exception):
            await room.send(target, RoomRejected(reason=REASON_MEMBER_REVOKED))
        await _close_quietly(target, WS_CLOSE_JOIN_REFUSED, "Removed by an owner")
    await room.send_to_owners(room.access_update())


async def _announce_go_first(room: Room, result: GoFirst, reason: str, now: float) -> None:
    """Deliver a go-first's notices, then tell the dashboards who waits: each
    member now in line behind result.user_id gets an edit_decision (block,
    with its queue_position), which an owner can in turn release."""
    await room.deliver_queue_notices(result.notices)
    room.ensure_queue_sweeper()
    for waiting, place in result.waiting:
        decision_id = uuid.uuid4().hex
        room.register_decision(decision_id, "file")
        room.record_hold(decision_id, waiting, result.repo_id, result.file_path, now, e2e=result.e2e)
        await room.broadcast(
            EditDecision(
                user_id=waiting,
                agent=room.member_agent(waiting),
                file_path=result.file_path,
                decision="block",
                others=[result.user_id],
                reason=f"{reason}; {waiting} is #{place} in line",
                timestamp=now,
                repo_id=result.repo_id,
                scope="file",
                decision_id=decision_id,
                queue_position=place,
                e2e=result.e2e,
            )
        )


async def handle_hold_release(room: Room, socket: WebSocket, raw: dict) -> None:
    """An owner lets a held edit go ahead: the held member goes first on
    the file (Room.go_first), and the dashboards hear hold_released."""
    release = _owner_frame(room, socket, raw, HoldRelease)
    if not isinstance(release, HoldRelease):
        return
    now = time.time()
    held = room.held_edit(release.decision_id, now)
    if held is None:
        log.debug("hold_release for an unknown or lapsed decision %s", release.decision_id[:8])
        return
    result = room.go_first(held.repo_id, held.file_path, held.user_id, now, e2e=held.e2e)
    if result is None:
        log.debug("hold_release for %s, who is no longer in the room", held.user_id)
        return
    log.info("Owner released a hold in room %s", redact_code(room.code))
    await room.broadcast(
        HoldReleased(
            decision_id=release.decision_id,
            user_id=held.user_id,
            file_path=held.file_path,
            repo_id=held.repo_id,
            by=OWNER_LABEL,
            timestamp=now,
            e2e=result.e2e,
        )
    )
    await _announce_go_first(
        room, result, f"the {OWNER_LABEL} let {held.user_id} go first on {held.file_path}", now
    )


async def handle_queue_order(room: Room, socket: WebSocket, raw: dict) -> None:
    """An owner settles who edits a contested file first."""
    order = _owner_frame(room, socket, raw, QueueOrder)
    if not isinstance(order, QueueOrder):
        return
    now = time.time()
    result = room.go_first(order.repo_id, order.file_path, order.first_user_id, now)
    if result is None:
        log.debug("queue_order for %s, who is not in the room", order.first_user_id)
        return
    log.info("Owner reordered a file queue in room %s", redact_code(room.code))
    await room.broadcast(
        QueueReordered(
            file_path=order.file_path,
            repo_id=order.repo_id,
            first_user_id=order.first_user_id,
            waiting=[user for user, _place in result.waiting],
            timestamp=now,
            e2e=result.e2e,
        )
    )
    await _announce_go_first(
        room, result, f"the {OWNER_LABEL} let {order.first_user_id} go first on {order.file_path}", now
    )


async def handle_nudge(room: Room, socket: WebSocket, raw: dict) -> None:
    """An owner pings one member's agent: point to point to that member
    (its daemon surfaces it), and to the dashboards as a feed event."""
    nudge = _owner_frame(room, socket, raw, Nudge)
    if not isinstance(nudge, Nudge):
        return
    if not room.is_active(nudge.to_user_id):
        log.debug("nudge for %s, who is not in the room", nudge.to_user_id)
        return
    # Ping text is not end-to-end encrypted, so an e2e room carries none:
    # the dashboard sends none there, and the relay drops any it is sent.
    text = "" if room.settings.e2e else " ".join(_NUDGE_UNSAFE.sub(" ", nudge.text).split())
    frame = Nudged(user_id=nudge.to_user_id, by=OWNER_LABEL, text=text, timestamp=time.time())
    frame.delivered = await room.send_to_member(nudge.to_user_id, frame)
    await room.broadcast(frame, spectators_only=True)
