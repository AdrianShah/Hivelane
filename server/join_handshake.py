"""The join handshake: who is this socket, and may it come in?

Owns everything between accepting a WebSocket and admitting it to a room:
the name and protocol checks, owner, member and invite tokens, the wait for
an owner's approval, and whether the name is bound to who is joining. It ends
with an Admission; what an admitted socket may then do is ws_sessions.py.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from dataclasses import dataclass
from typing import Optional

from fastapi import WebSocket, WebSocketDisconnect
from pydantic import ValidationError

try:
    from . import metrics
    from .limits import client_ip
    from .models import (
        MIN_E2E_PROTOCOL,
        MIN_SUPPORTED_PROTOCOL,
        AgentKind,
        JoinMessage,
        JoinPending,
        JoinResolved,
        MemberToken,
        NameRejected,
        RoomSettings,
        VersionRejected,
    )
    from .room import Room
    from .room_manager import RoomManager, room_is_full, spectators_full
    from .sanitize import sanitize_name
    from .ws_frames import receive_frame, validation_summary
except ImportError:  # Render runs with rootDir=server as a flat module tree
    if __package__:  # imported as server.*: a real missing dependency, not the flat tree
        raise
    import metrics  # type: ignore[no-redef]
    from limits import client_ip  # type: ignore[no-redef]
    from models import (  # type: ignore[no-redef]
        MIN_E2E_PROTOCOL,
        MIN_SUPPORTED_PROTOCOL,
        AgentKind,
        JoinMessage,
        JoinPending,
        JoinResolved,
        MemberToken,
        NameRejected,
        RoomSettings,
        VersionRejected,
    )
    from room import Room  # type: ignore[no-redef]
    from room_manager import RoomManager, room_is_full, spectators_full  # type: ignore[no-redef]
    from sanitize import sanitize_name  # type: ignore[no-redef]
    from ws_frames import receive_frame, validation_summary  # type: ignore[no-redef]

log = logging.getLogger("relay")

# How long a connection may take to send a valid join (not counting an
# approval wait, which has its own timeout), and how many invalid joins it
# may send, before it is closed. Pre-join sockets count against no member
# limit, so without these they could be held open indefinitely.
HANDSHAKE_TIMEOUT_SECONDS = 15.0
MAX_HANDSHAKE_ATTEMPTS = 5

# How long a joiner waits for an owner's answer before being turned away.
JOIN_APPROVAL_TIMEOUT_SECONDS = 5 * 60.0
# What owners see for a dashboard waiting to watch an approval-required room.
SPECTATOR_DISPLAY_NAME = "dashboard viewer"

# room_rejected reasons for an approval-required room. Short and stable: a
# client may show them verbatim.
REASON_APPROVAL_DECLINED = "an owner declined your request"
REASON_APPROVAL_TIMED_OUT = "approval timed out"
REASON_APPROVAL_QUEUE_FULL = (
    "too many join requests are waiting for approval; try again later"
)


class VersionTooOld(Exception):
    """Raised by the handshake so the caller closes with the right code."""


class JoinRefused(Exception):
    """Raised while waiting for approval: the joiner may not come in.

    `reason` goes to the client as room_rejected; `metric` is the
    hivelane_ws_rejections_total label."""

    def __init__(self, reason: str, metric: str) -> None:
        super().__init__(reason)
        self.reason = reason
        self.metric = metric


class HandshakeTimeout(Exception):
    """No valid join in HANDSHAKE_TIMEOUT_SECONDS, or too many invalid ones."""


@dataclass
class Admission:
    """Who a socket turned out to be once the handshake (and any approval)
    finished. user_id is None for a spectator."""

    user_id: Optional[str]
    agent: AgentKind
    settings: Optional[RoomSettings]
    is_owner: bool = False
    # The name is bound to a stable identity (name_binding): teammates'
    # daemons honour per-teammate negotiation trust only for bound names.
    name_bound: bool = False

    @property
    def is_spectator(self) -> bool:
        return self.user_id is None


def _parse_join(raw: object) -> Optional[JoinMessage]:
    """Validate a join frame, dropping settings that do not validate.

    Settings come from a teammate's committed .hivelane.toml. An out-of-range
    value there must not surface as "Invalid name", the daemon treats a name
    rejection as fatal, so the join is retried without them and the room keeps
    the windows it has. Returns None when the join is invalid regardless.
    """
    try:
        return JoinMessage.model_validate(raw)
    except ValidationError as exc:
        if not isinstance(raw, dict) or raw.get("settings") is None:
            return None
        try:
            join = JoinMessage.model_validate(
                {key: value for key, value in raw.items() if key != "settings"}
            )
        except ValidationError:
            return None
        # Never the raw name or the validation message (which echoes input):
        # client input can be 512 KB, and this runs on every retry.
        log.warning(
            "Ignoring invalid room settings in a join: %s", validation_summary(exc)
        )
        return join


async def _until_disconnect(socket: WebSocket) -> None:
    """Read and discard frames from a joiner still waiting for approval, and
    return once it disconnects. Nothing it sends counts until it is admitted."""
    while True:
        message = await socket.receive()
        if message["type"] == "websocket.disconnect":
            return


def _pending_reason(room: Room) -> str:
    minutes = int(JOIN_APPROVAL_TIMEOUT_SECONDS // 60)
    if room.require_approval or not room.invite_required:
        lead = "This room requires an owner's approval to join."
    else:
        # Same words for a missing and a wrong (or rotated) invite secret.
        lead = (
            "Joining with the room code alone (no invite link) needs an "
            "owner's approval."
        )
    if room.owner_count == 0:
        return (
            f"{lead} No owner is "
            f"connected right now; you will be let in if one approves within "
            f"{minutes} minutes."
        )
    return (
        f"{lead} Waiting up to "
        f"{minutes} minutes for an owner to let you in."
    )


def _needs_approval(room: Room, join: JoinMessage, *, trusted: bool, by_invite: bool) -> bool:
    """Whether this join waits for an owner.

    `trusted`: it presented the owner token or a remembered member token;
    those are never held. `require_approval` holds everyone else, invite
    link holders too. Otherwise the invite secret admits, and a join without
    it waits in a room that has invite links or is bound to a repository
    (whose code is discoverable). Rooms from before invite links, unbound,
    admit the code alone, as they always did."""
    if trusted:
        return False
    if room.require_approval:
        return True
    if by_invite:
        return False
    return room.invite_required or room.has_repo_binding or join.via_repo_lookup


def name_binding(
    room: Room, name: str, *, is_owner: bool, grant: Optional[str], approved: bool
) -> bool:
    """Whether name is bound to who is joining, as far as the relay can tell
    (it cannot authenticate people; see docs/security.md):

    - a member token used under the name its grant was issued under, when
      no other remembered grant uses or was issued under it and the owner
      token has not bound it (the token keeps the name);
    - an owner's approval of this join under this name (a person looked),
      when no remembered grant uses or was issued under it;
    - the owner token, under a name it bound before or that no grant was
      issued under.

    A code-only join, a first join by invite link (its name is a first
    claim) and a token used under a new name are not bound. Using a token
    under another name never moves what it binds, so a member cannot take
    over the owner's (or another member's) bound name by reconnecting
    under it."""
    if grant is not None:
        return (
            room.grant_bound_name(grant) == name
            and not room.name_has_grant(name, exclude=grant)
            and not room.is_owner_name(name)
        )
    if is_owner:
        return room.is_owner_name(name) or not room.name_bound_by_grant(name)
    return approved and not room.name_has_grant(name)


async def _remember_joiner(
    room_manager: RoomManager,
    socket: WebSocket,
    room: Room,
    name: str,
    kind: str,
    grant: Optional[str],
) -> None:
    """After an admission: bind the socket to its grant (a member token it
    presented), or issue a fresh one to someone an owner just approved or who
    came in by invite link, so their next connection is not asked again.
    Owners hear about it in room_access."""
    if grant is not None:
        room.bind_grant(socket, grant)
        if room.rename_member(grant, name) and room.code:
            room_manager.save_access(room.code, room)
    else:
        member_id, token = room.remember_member(name, kind)
        room.bind_grant(socket, member_id)
        if room.code:
            room_manager.save_access(room.code, room)
        await room.send(socket, MemberToken(member_id=member_id, token=token))
    await room.send_to_owners(room.access_update())


async def await_approval(
    socket: WebSocket, room: Room, name: str, agent: AgentKind, *, ip: str = ""
) -> str:
    """Hold a joiner that needs approval until an owner answers.

    Returns the request id once approved; the caller confirms admission to
    the joiner with admit_joiner once nothing else stands in the way. Raises
    JoinRefused (declined, timed out, queue full) or WebSocketDisconnect (the
    joiner left). Either way the request leaves the queue and every owner is
    told how it ended.

    Frames the joiner sends while waiting are read and discarded (that is how
    a disconnect is noticed), which is why the joiner must wait for its own
    join_resolved before sending anything.
    """
    pending = room.open_pending(name, agent, ip=ip)
    if pending is None:
        raise JoinRefused(REASON_APPROVAL_QUEUE_FULL, "approval_queue_full")
    outcome = "withdrawn"
    try:
        await room.send(
            socket,
            JoinPending(request_id=pending.request_id, reason=_pending_reason(room)),
        )
        await room.send_to_owners(pending.request())
        log.info(
            "Join request %s from %s waiting for approval (%d pending, %d owner(s) online)",
            pending.request_id[:8],
            name,
            room.pending_count,
            room.owner_count,
        )
        watcher = asyncio.create_task(_until_disconnect(socket))
        try:
            done, _ = await asyncio.wait(
                {pending.decision, watcher},
                timeout=JOIN_APPROVAL_TIMEOUT_SECONDS,
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            watcher.cancel()
            with contextlib.suppress(BaseException):
                await watcher
        if watcher in done:
            raise WebSocketDisconnect(1001)
        if pending.decision not in done:
            outcome = "timed_out"
            raise JoinRefused(REASON_APPROVAL_TIMED_OUT, "approval_timeout")
        if not pending.decision.result():
            outcome = "declined"
            raise JoinRefused(REASON_APPROVAL_DECLINED, "approval_declined")
        outcome = "approved"
        return pending.request_id
    finally:
        room.close_pending(pending.request_id)
        log.info("Join request %s %s", pending.request_id[:8], outcome)
        # Its own task, shielded: when the joiner's handler is being cancelled
        # (it hung up), the owners must still hear how the request ended.
        announce = asyncio.ensure_future(room.announce_resolved(pending.request_id, outcome))
        with contextlib.suppress(BaseException):
            await asyncio.shield(announce)


async def admit_joiner(socket: WebSocket, room: Room, request_id: str) -> None:
    """Tell an approved joiner it is in. Until this frame arrives it cannot
    know: a member's normal join has no acknowledgement of its own."""
    await room.send(socket, JoinResolved(request_id=request_id, outcome="approved"))


def member_meta(join: JoinMessage) -> dict[str, str]:
    """The display-only lane metadata a join declares."""
    return {"parent": join.parent, "subagent_type": join.subagent_type, "worktree": join.worktree}


async def handshake(room_manager: RoomManager, socket: WebSocket, room: Room) -> Admission:
    """Run the join handshake: who is this socket, and may it come in?

    Re-prompts on the same socket when a name is rejected, up to
    MAX_HANDSHAKE_ATTEMPTS joins within HANDSHAKE_TIMEOUT_SECONDS (the clock
    restarts after an approval wait, which has its own timeout). A join
    carrying the room's owner token is an owner. Any other joiner, spectators
    too, waits in await_approval first when _needs_approval says so. An
    approval covers only the name the owner saw: it survives a later "Name
    taken" or "Room full" when the joiner retries under that name, but a
    join under another name (or as a spectator) queues it again.

    A member is registered (room.add_member) here, synchronously after the
    last check passes, so two concurrent joins under one name cannot both get
    in. The caller owns removing it again. Settings are returned rather than
    applied: only a member who is actually admitted gets to change the room's
    windows."""
    deadline = time.monotonic() + HANDSHAKE_TIMEOUT_SECONDS
    attempts = 0
    approved: Optional[str] = None
    # The name the owner saw in the join_request that approved this socket.
    approved_name: Optional[str] = None
    ip = client_ip(socket)

    async def reject(reason: str) -> None:
        metrics.ws_rejections_total.inc("name")
        await room.send(socket, NameRejected(reason=reason))

    while True:
        attempts += 1
        if attempts > MAX_HANDSHAKE_ATTEMPTS:
            raise HandshakeTimeout
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise HandshakeTimeout
        try:
            raw = await asyncio.wait_for(receive_frame(socket), remaining)
        except asyncio.TimeoutError:
            raise HandshakeTimeout from None
        join = _parse_join(raw)
        if join is None:
            await reject("Invalid name")
            continue

        is_owner = room.verify_owner_token(join.owner_token)
        # A remembered member (approved before, or came in by invite link).
        grant = None if is_owner else room.verify_member_token(join.member_token)
        by_invite = (
            not is_owner and grant is None and room.verify_invite_secret(join.invite_secret)
        )
        # Knowing a repository's remote URL only proves read/clone awareness, not
        # team membership, and a room code alone proves no invitation. Any room
        # with invite links or bound to a repo key (as well as any join marked
        # via_repo_lookup) holds a join without the invite secret or a token
        # for owner approval, even if require_approval is off and even if a
        # modified client omits via_repo_lookup.
        needs_approval = _needs_approval(
            room, join, trusted=is_owner or grant is not None, by_invite=by_invite
        )
        # Who gets a member token (or is bound to the one they presented), in
        # a room with an owner: whoever came by invite link, by approval or
        # with a token. Not an owner, nor a join the code alone let in.
        remember = not is_owner and room.has_owner and (
            grant is not None or by_invite or needs_approval
        )

        if join.is_spectator:
            # An owner always gets in, so a full room can still be managed.
            if not is_owner and spectators_full(room):
                await reject("Room full")
                continue
            if approved_name != SPECTATOR_DISPLAY_NAME:
                approved = None
            if needs_approval and approved is None:
                approved = await await_approval(
                    socket, room, SPECTATOR_DISPLAY_NAME, join.agent, ip=ip
                )
                await admit_joiner(socket, room, approved)
            if remember:
                await _remember_joiner(room_manager, socket, room, SPECTATOR_DISPLAY_NAME, "dashboard", grant)
            return Admission(None, join.agent, None, is_owner)

        if join.protocol_version < MIN_SUPPORTED_PROTOCOL:
            log.info(
                "Rejecting protocol %s (need >= %s)",
                join.protocol_version,
                MIN_SUPPORTED_PROTOCOL,
            )
            metrics.ws_rejections_total.inc("version")
            await room.send(
                socket,
                VersionRejected(
                    reason=(
                        "This hivelane build is too old for the relay and would "
                        "silently skip conflict checks. Upgrade with "
                        "`uv tool install --force hivelane` (or `pip install -U hivelane`)."
                    )
                ),
            )
            raise VersionTooOld

        if join.protocol_version < MIN_E2E_PROTOCOL and (
            room.settings.e2e or (join.settings is not None and join.settings.e2e)
        ):
            log.info("Rejecting protocol %s in an e2e room", join.protocol_version)
            metrics.ws_rejections_total.inc("version")
            await room.send(
                socket,
                VersionRejected(
                    reason=(
                        "This room is end-to-end encrypted with v3 room keys, which this "
                        "hivelane build predates: its edits would go unchecked. Upgrade with "
                        "`uv tool install --force hivelane` (or `pip install -U hivelane`)."
                    )
                ),
            )
            raise VersionTooOld

        try:
            user_id = sanitize_name(join.name or "")
        except ValueError as exc:
            await reject(str(exc))
            continue

        if room.is_taken(user_id):
            await reject("Name taken")
            continue

        if room_is_full(room):
            await reject("Room full")
            continue

        # An approval covers only the name the owner saw.
        if approved_name != user_id:
            approved = None
        if needs_approval and approved is None:
            approved = await await_approval(socket, room, user_id, join.agent, ip=ip)
            approved_name = user_id
            deadline = time.monotonic() + HANDSHAKE_TIMEOUT_SECONDS
            # Waiting took time: the name or the last seat may be gone since.
            if room.is_taken(user_id):
                await reject("Name taken")
                continue
            if room_is_full(room):
                await reject("Room full")
                continue

        bound = name_binding(
            room, user_id, is_owner=is_owner, grant=grant, approved=needs_approval and approved is not None
        )
        # Every check passed: take the name now, with no await since the
        # checks, so a concurrent join under the same name sees it taken.
        room.add_member(user_id, socket, join.agent, member_meta(join))
        room.set_name_bound(user_id, bound)
        if is_owner and bound and room.reserve_owner_name(user_id) and room.code:
            room_manager.save_access(room.code, room)
        room.begin_catch_up(socket)
        try:
            if approved is not None:
                await admit_joiner(socket, room, approved)
            if remember:
                await _remember_joiner(room_manager, socket, room, user_id, "member", grant)
        except BaseException:
            room.remove_member(user_id, socket)
            raise
        return Admission(user_id, join.agent, join.settings, is_owner, bound)
