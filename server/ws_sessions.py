"""One WebSocket connection, from the upgrade to the disconnect: the checks
before a join, the handshake (join_handshake.py), then the serve loop that
catches the socket up and hands each frame to the module that owns its type.

The two loops (a named member, a dashboard) are the only place that decides
which frame types a kind of socket may send, and what each one costs: a
member's frames draw on the room's quota, a dashboard's on its own, and edit
checks on a per-member budget that is answered, never dropped, when it is
used up.
"""

from __future__ import annotations

import contextlib
import logging
import time

from fastapi import WebSocket, WebSocketDisconnect
from pydantic import BaseModel, ValidationError

try:
    from . import brief, history, ledger, limits, merge_order_relay, metrics, negotiation
    from .activity_relay import (
        _answer_plan,
        handle_activity,
        handle_exploration,
        handle_intent,
        handle_pending_changes,
        handle_plan,
    )
    from .edit_check_relay import (
        _answer_throttled_edit_check,
        handle_decision_feedback,
        handle_edit_check,
        handle_file_request,
    )
    from .join_handshake import Admission, HandshakeTimeout, JoinRefused, VersionTooOld, handshake
    from .limits import check_ws_attempt_async, client_ip
    from .models import (
        MemberUpdate,
        NegotiationUpdate,
        RateLimited,
        RoomRejected,
        RoomSettings,
        TaskUpdate,
        UserJoined,
        UserLeft,
    )
    from .owner_relay import (
        handle_hold_release,
        handle_invite_rotate,
        handle_join_decision,
        handle_member_revoke,
        handle_nudge,
        handle_queue_order,
        handle_room_policy,
    )
    from .room import Room
    from .room_manager import RoomManager, redact_code
    from .store import StoreReadError
    from .task_relay import _answer_task, handle_dashboard_task, handle_task
    from .ws_frames import (
        WS_CLOSE_HANDSHAKE_TIMEOUT,
        WS_CLOSE_JOIN_REFUSED,
        WS_CLOSE_RATE_LIMITED,
        WS_CLOSE_ROOM_NOT_FOUND,
        WS_CLOSE_VERSION_TOO_OLD,
        FrameTooLarge,
        _close_frame_too_large,
        _close_quietly,
        _drop_invalid,
        receive_frame,
    )
except ImportError:  # Render runs with rootDir=server as a flat module tree
    if __package__:  # imported as server.*: a real missing dependency, not the flat tree
        raise
    import brief  # type: ignore[no-redef]
    import history  # type: ignore[no-redef]
    import ledger  # type: ignore[no-redef]
    import limits  # type: ignore[no-redef]
    import merge_order_relay  # type: ignore[no-redef]
    import metrics  # type: ignore[no-redef]
    import negotiation  # type: ignore[no-redef]
    from activity_relay import (  # type: ignore[no-redef]
        _answer_plan,
        handle_activity,
        handle_exploration,
        handle_intent,
        handle_pending_changes,
        handle_plan,
    )
    from edit_check_relay import (  # type: ignore[no-redef]
        _answer_throttled_edit_check,
        handle_decision_feedback,
        handle_edit_check,
        handle_file_request,
    )
    from join_handshake import Admission, HandshakeTimeout, JoinRefused, VersionTooOld, handshake  # type: ignore[no-redef]
    from limits import check_ws_attempt_async, client_ip  # type: ignore[no-redef]
    from models import (  # type: ignore[no-redef]
        MemberUpdate,
        NegotiationUpdate,
        RateLimited,
        RoomRejected,
        RoomSettings,
        TaskUpdate,
        UserJoined,
        UserLeft,
    )
    from owner_relay import (  # type: ignore[no-redef]
        handle_hold_release,
        handle_invite_rotate,
        handle_join_decision,
        handle_member_revoke,
        handle_nudge,
        handle_queue_order,
        handle_room_policy,
    )
    from room import Room  # type: ignore[no-redef]
    from room_manager import RoomManager, redact_code  # type: ignore[no-redef]
    from store import StoreReadError  # type: ignore[no-redef]
    from task_relay import _answer_task, handle_dashboard_task, handle_task  # type: ignore[no-redef]
    from ws_frames import (  # type: ignore[no-redef]
        WS_CLOSE_HANDSHAKE_TIMEOUT,
        WS_CLOSE_JOIN_REFUSED,
        WS_CLOSE_RATE_LIMITED,
        WS_CLOSE_ROOM_NOT_FOUND,
        WS_CLOSE_VERSION_TOO_OLD,
        FrameTooLarge,
        _close_frame_too_large,
        _close_quietly,
        _drop_invalid,
        receive_frame,
    )

log = logging.getLogger("relay")

# Keep empty rooms around so a shared Vercel link / daemon reconnect still
# works after a brief disconnect (Render free-tier blips, laptop sleep, etc.).
EMPTY_ROOM_GRACE_SECONDS = 30 * 60

# Inbound frames per minute from one dashboard socket. Spectators have their
# own budget instead of drawing on the room's, so no dashboard can starve
# the members' traffic.
SPECTATOR_MESSAGE_LIMIT = 120


def _schedule_empty_room_cleanup(room_manager: RoomManager, room_id: str) -> None:
    """(Re)arm the room's single cleanup timer: the grace is measured from the
    latest departure, and a room that is in use when it fires is kept."""
    room_manager.schedule_cleanup(room_id, EMPTY_ROOM_GRACE_SECONDS)


def _over_quota(room: Room) -> bool:
    """Spend one unit of the room's message quota; True means drop the frame."""
    if room.allow_message():
        return False
    metrics.messages_dropped_total.inc("room_quota")
    return True


async def serve_connection(room_manager: RoomManager, socket: WebSocket, room_id: str) -> None:
    # Checked before any room lookup: even an 8-character code is ~40 bits
    # (legacy 6-character ones ~30), and it stays valid for a week, so
    # unlimited connection attempts would make codes brute-forceable.
    allowance = await check_ws_attempt_async(socket)
    if not allowance.allowed:
        log.warning("WebSocket attempt rate-limited for %s", client_ip(socket))
        metrics.ws_rejections_total.inc("rate_limited")
        with contextlib.suppress(Exception):
            await socket.accept()
            await socket.send_json(
                RateLimited(
                    reason=(
                        "Too many connection attempts from this address. "
                        "Wait a moment and reconnect."
                    ),
                    retry_after=allowance.retry_after_seconds,
                ).model_dump()
            )
        await _close_quietly(socket, WS_CLOSE_RATE_LIMITED, "Rate limited")
        return

    try:
        room = room_manager.get(room_id)
    except StoreReadError:
        # The registry cannot answer: refuse (fail closed) rather than revive
        # the room without its owner and approval policy. 1013 tells clients
        # to retry, unlike 4404.
        log.warning("Room registry unreadable; refusing %s for now", redact_code(room_id))
        metrics.ws_rejections_total.inc("store_unavailable")
        with contextlib.suppress(Exception):
            await socket.accept()
        await _close_quietly(socket, 1013, "Room registry unavailable, retry")
        return
    if room is None:
        # Accept + JSON reject (then close) so browsers and the daemon get a
        # clear signal. Closing before accept becomes an opaque 1006 in Chrome;
        # closing after accept without a body often arrives as "no close frame"
        # through Render's proxy.
        log.info("Rejecting unknown room %s", redact_code(room_id))
        metrics.ws_rejections_total.inc("room_not_found")
        await _reject_unknown_room(socket)
        return

    # From here until it is a member or spectator (or gone), this connection
    # keeps the room from being evicted under it.
    room.connecting += 1
    try:
        await socket.accept()
        try:
            admission = await handshake(room_manager, socket, room)
        except VersionTooOld:
            await _close_quietly(socket, WS_CLOSE_VERSION_TOO_OLD, "Client too old")
            return
        except JoinRefused as refusal:
            metrics.ws_rejections_total.inc(refusal.metric)
            with contextlib.suppress(Exception):
                await room.send(socket, RoomRejected(reason=refusal.reason))
            await _close_quietly(socket, WS_CLOSE_JOIN_REFUSED, "Join refused")
            return
        except HandshakeTimeout:
            metrics.ws_rejections_total.inc("handshake_timeout")
            await _close_quietly(socket, WS_CLOSE_HANDSHAKE_TIMEOUT, "No valid join in time")
            return
        except FrameTooLarge:
            metrics.ws_rejections_total.inc("frame_too_large")
            await _close_frame_too_large(socket)
            return
        except (WebSocketDisconnect, RuntimeError):
            return

        if room_manager.live(room_id) is not room:
            # The room was evicted (and maybe revived as a new Room) while this
            # joiner waited: joining the old object would orphan it.
            if admission.user_id is not None:
                room.remove_member(admission.user_id, socket)
            log.info("Room %s went away during a join", redact_code(room_id))
            await _reject_unknown_room(socket)
            return

        if admission.is_spectator:
            await serve_spectator(room_manager, socket, room, room_id, admission)
        else:
            await serve_member(room_manager, socket, room, room_id, admission)
    finally:
        room.connecting -= 1
        _schedule_empty_room_cleanup(room_manager, room_id)


async def _reject_unknown_room(socket: WebSocket) -> None:
    with contextlib.suppress(Exception):
        if socket.client_state.name == "CONNECTING":
            await socket.accept()
        await socket.send_json(
            RoomRejected(
                reason=(
                    "Room not found. It may have expired after the relay "
                    "restarted, create a new workspace on the dashboard."
                )
            ).model_dump()
        )
    await _close_quietly(socket, WS_CLOSE_ROOM_NOT_FOUND, "Room not found")


def user_joined(room: Room, user_id: str) -> UserJoined:
    """How a member is announced: its agent, its lane metadata and whether its
    name is bound to a stable identity (negotiation trust)."""
    meta = room.member_meta(user_id)
    return UserJoined(
        user_id=user_id,
        agent=room.member_agent(user_id),
        parent=meta.get("parent", ""),
        subagent_type=meta.get("subagent_type", ""),
        worktree=meta.get("worktree", ""),
        name_bound=room.is_name_bound(user_id),
    )


async def handle_member_update(room: Room, user_id: str, raw: dict) -> None:
    """A member saying which agent it turned out to be (or where it works):
    re-announced to everyone so dashboards relabel its lane."""
    try:
        update = MemberUpdate.model_validate(raw)
    except ValidationError as exc:
        _drop_invalid("member_update", user_id, exc)
        return
    if room.update_member(user_id, update.agent, update.worktree):
        await room.broadcast(user_joined(room, user_id))


async def apply_member_settings(
    room_manager: RoomManager, room: Room, room_id: str, user_id: str, settings: RoomSettings
) -> None:
    """Adopt a joining member's committed windows room-wide and announce them.

    Last join wins: a team shares one .hivelane.toml, so differing settings mean
    someone is on an older or newer commit, and the member joining now is the
    best evidence of the current one. Persisted so a revived room keeps them.

    e2e is the exception to "last join wins": a join can switch it on but
    never off. A daemon that predates the flag sends only the windows, and a
    teammate on a stale .hivelane.toml (or a hostile client) must not be able
    to tell everyone else the room is cleartext again. Turning e2e off takes a
    new room.

    history_hours follows "last join wins" only when the join states it: a
    daemon that predates it, or a .hivelane.toml without the key, keeps the
    room's (server/history.py), so it cannot switch replay off by joining.
    """
    if room.settings.e2e and not settings.e2e:
        if "e2e" in settings.model_fields_set:
            log.info("Ignoring e2e=false from %s: a join cannot clear e2e", user_id)
        settings = settings.model_copy(update={"e2e": True})
    if "history_hours" not in settings.model_fields_set:
        settings = settings.model_copy(update={"history_hours": room.settings.history_hours})
    update = room.apply_settings(settings, set_by=user_id)
    if update is None:
        return
    room_manager.save_settings(room_id, room.settings)
    await room.broadcast(update)


async def serve_spectator(
    room_manager: RoomManager, socket: WebSocket, room: Room, room_id: str, admission: Admission
) -> None:
    """A dashboard: catch-up, then votes, its own tasks (create, cancel) and
    (for owners) access decisions."""
    # Added and snapshotted with no await in between; feeds that arrive while
    # the catch-up is being sent are held and sent after it (finish_catch_up).
    room.add_spectator(socket)
    room.begin_catch_up(socket)
    if admission.is_owner:
        room.add_owner(socket)
    log.info(
        "Spectator connected to room %s%s",
        redact_code(room_id),
        " (owner)" if admission.is_owner else "",
    )
    voter = f"socket:{id(socket)}"
    quota = limits.TokenBucket(SPECTATOR_MESSAGE_LIMIT) if SPECTATOR_MESSAGE_LIMIT > 0 else None
    catch_up: list[BaseModel] = [room.settings_update(), room.policy_update()]
    catch_up.extend(
        user_joined(room, existing) for existing in room.member_ids
    )
    catch_up.extend(room.latest_intents())
    catch_up.extend(room.active_plans())
    catch_up.extend(room.pending_updates())
    catch_up.extend(ledger.catch_up(room))  # server/ledger.py
    catch_up.extend(room.exploration.snapshot(time.time()))
    catch_up.extend(room.latest_updates())
    catch_up.extend(room.brief.catch_up())
    catch_up.extend(TaskUpdate(task=task) for task in room.tasks.all())
    catch_up.extend(NegotiationUpdate(thread=thread) for thread in room.negotiations.all())
    if admission.is_owner:
        catch_up.append(room.access_update())
        catch_up.extend(room.pending_requests())
    try:
        # Catch up: the windows in force, the join policy, current lanes, and
        # each user's most recent activity snapshot. Settings go first: they
        # frame everything the dashboard renders after them.
        for frame in catch_up:
            await room.send(socket, frame)
        await room.finish_catch_up(socket)
        while True:
            raw = await receive_frame(socket)
            if quota is not None and not quota.take():
                metrics.messages_dropped_total.inc("spectator_quota")
                if isinstance(raw, dict) and raw.get("type") == "brief":
                    await brief.refuse(room, socket, raw, "rate_limited")
                continue
            if not isinstance(raw, dict):
                metrics.messages_dropped_total.inc("invalid")
                continue
            kind = raw.get("type")
            if kind == "decision_feedback":
                await handle_decision_feedback(room, voter, raw)
            elif kind == "join_decision":
                await handle_join_decision(room, socket, raw)
            elif kind == "room_policy":
                await handle_room_policy(room_manager, room, room_id, socket, raw)
            elif kind == "invite_rotate":
                await handle_invite_rotate(room_manager, room, room_id, socket, raw)
            elif kind == "member_revoke":
                await handle_member_revoke(room_manager, room, room_id, socket, raw)
            elif kind == "history_request":  # server/history.py
                await history.handle_request(room, socket, raw)
            elif kind == "merge_order_request":  # server/merge_order.py
                await merge_order_relay.handle_request(room, socket, raw)
            elif kind == "hold_release":
                await handle_hold_release(room, socket, raw)
            elif kind == "queue_order":
                await handle_queue_order(room, socket, raw)
            elif kind == "nudge":
                await handle_nudge(room, socket, raw)
            elif kind == "task":
                await handle_dashboard_task(room, socket, raw)
            elif kind == "brief":  # server/brief.py
                await brief.handle_dashboard(room, socket, raw)
    except FrameTooLarge:
        metrics.messages_dropped_total.inc("frame_too_large")
        await _close_frame_too_large(socket)
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        had_grant = room.grant_of(socket) is not None
        room.remove_spectator(socket)
        log.info("Spectator disconnected from room %s", redact_code(room_id))
        if had_grant:
            with contextlib.suppress(Exception):
                await room.send_to_owners(room.access_update())


# Frames that judge against the wait queues: lapsed holders are released
# (the lazy half of the sweep) before these, and only these.
_QUEUE_JUDGED = frozenset({"edit_check", "file_request"})


async def serve_member(
    room_manager: RoomManager, socket: WebSocket, room: Room, room_id: str, admission: Admission
) -> None:
    """A named agent (already registered by the handshake): catch it up,
    announce it, then dispatch its messages until it leaves."""
    assert admission.user_id is not None
    user_id, agent, settings = admission.user_id, admission.agent, admission.settings
    try:
        # Tell the joiner who is already here before announcing them, so a
        # daemon that connects second still knows its peers. Feeds meanwhile
        # are held and follow the catch-up.
        for existing in [m for m in room.member_ids if m != user_id]:
            await room.send(socket, user_joined(room, existing))
        # What teammates' agents already read, so this one need not.
        for record in room.exploration.snapshot(time.time()):
            await room.send(socket, record)
        # What the team is building. Daemons that predate it ignore the type.
        for update in room.brief.catch_up():
            await room.send(socket, update)
        await room.finish_catch_up(socket)
        log.info(
            "%s joined room %s as %s (%d in room%s)",
            user_id,
            redact_code(room_id),
            agent,
            room.member_count,
            ", owner" if admission.is_owner else "",
        )
        await room.broadcast(user_joined(room, user_id))
        if settings is not None:
            await apply_member_settings(room_manager, room, room_id, user_id, settings)
        if admission.is_owner:
            room.add_owner(socket)
            await room.send(socket, room.policy_update())
            await room.send(socket, room.access_update())
            for request in room.pending_requests():
                await room.send(socket, request)
        while True:
            raw = await receive_frame(socket)
            if not isinstance(raw, dict):
                if _over_quota(room):
                    continue
                metrics.messages_dropped_total.inc("invalid")
                continue
            kind = raw.get("type")
            if kind == "edit_check":
                # Its own per-member budget, never the room's: a throttled
                # edit check is answered (warn), never silently dropped.
                # Throttled before the queue sweep, so an over-budget member
                # cannot buy sweeps of the room's file queues.
                if not room.allow_edit_check(user_id):
                    metrics.messages_dropped_total.inc("edit_check_quota")
                    await _answer_throttled_edit_check(room, socket, raw)
                    continue
                await room.tick_file_queues()
                await handle_edit_check(room, socket, user_id, raw)
                continue
            if _over_quota(room):
                if kind == "plan":
                    await _answer_plan(room, socket, raw, reason="rate_limited")
                elif kind == "task":
                    await _answer_task(room, socket, raw, reason="rate_limited")
                elif kind == "negotiate":
                    await negotiation.refuse(room, socket, raw, "rate_limited")
                elif kind == "brief":
                    await brief.refuse(room, socket, raw, "rate_limited")
                continue
            if kind in _QUEUE_JUDGED:
                await room.tick_file_queues()
            if kind == "activity":
                await handle_activity(room, user_id, raw)
            elif kind == "intent":
                await handle_intent(room, user_id, raw)
            elif kind == "file_request":
                await handle_file_request(room, user_id, raw)
            elif kind == "plan":
                await handle_plan(room, socket, user_id, raw)
            elif kind == "pending_changes":
                await handle_pending_changes(room, user_id, raw)
            elif kind == "outcome_ledger":  # server/ledger.py
                await ledger.handle(room, user_id, raw)
            elif kind == "exploration":
                await handle_exploration(room, user_id, raw)
            elif kind == "task":
                await handle_task(room, socket, user_id, raw)
            elif kind == "brief":  # server/brief.py
                await brief.handle(room, socket, user_id, raw)
            elif kind == "negotiate":  # server/negotiation.py
                await negotiation.handle(room, socket, user_id, raw)
            elif kind == "decision_feedback":
                await handle_decision_feedback(room, f"socket:{id(socket)}", raw)
            elif kind == "join_decision":
                await handle_join_decision(room, socket, raw)
            elif kind == "room_policy":
                await handle_room_policy(room_manager, room, room_id, socket, raw)
            elif kind == "invite_rotate":
                await handle_invite_rotate(room_manager, room, room_id, socket, raw)
            elif kind == "member_revoke":
                await handle_member_revoke(room_manager, room, room_id, socket, raw)
            elif kind == "history_request":  # server/history.py
                await history.handle_request(room, socket, raw)
            elif kind == "member_update":
                await handle_member_update(room, user_id, raw)
            elif kind == "merge_order_request":  # server/merge_order.py
                await merge_order_relay.handle_request(room, socket, raw)
            else:
                log.debug("Unhandled message type from %s: %.40r", user_id, kind)
    except FrameTooLarge:
        metrics.messages_dropped_total.inc("frame_too_large")
        await _close_frame_too_large(socket)
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        # Only if this socket still holds the name: a replaced connection's
        # handler must not evict (or announce the departure of) its successor.
        had_grant = room.grant_of(socket) is not None
        removed = room.remove_member(user_id, socket)
        # Synchronously, before an await lets a joiner re-take the name.
        expired = negotiation.expire_departed(room) if removed else []
        if had_grant:
            with contextlib.suppress(Exception):
                await room.send_to_owners(room.access_update())
        if removed:
            # Files it held go to whoever waits for them; its places in line go.
            with contextlib.suppress(Exception):
                await room.tick_file_queues()
            for thread in expired:
                with contextlib.suppress(Exception):
                    await negotiation.notify(room, thread)
            log.info(
                "%s left room %s (%d in room)", user_id, redact_code(room_id), room.member_count
            )
            with contextlib.suppress(Exception):
                await room.broadcast(UserLeft(user_id=user_id))
