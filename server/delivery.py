"""How a room's frames reach its sockets.

Room-wide events are queued and flushed together as one hivelane_feed every
BROADCAST_FLUSH_SECONDS. A feed is serialized once and sent to every socket at
the same time, each send bounded by SEND_TIMEOUT_SECONDS; a socket that does
not keep up is dropped, so one sleeping laptop cannot hold up a room. A socket
still receiving its catch-up gets the feeds it missed afterwards, in order.

Delivery owns the room's sockets because all of that is state about them. What
a member is (agent, worktree, bound name) stays with Room, and so does what
to say.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Callable, Optional

from fastapi import WebSocket
from pydantic import BaseModel

try:
    from .knobs import env_number
except ImportError:  # Render rootDir=server
    from knobs import env_number  # type: ignore[no-redef]

log = logging.getLogger(__name__)

# Debounce room-wide broadcasts into a single Hivelane feed frame.
BROADCAST_FLUSH_SECONDS = 0.5

# How long one outbound frame may take to reach one socket. A socket that
# does not drain in time is dropped (closed) rather than allowed to hold up
# the rest of the room. HIVELANE_SEND_TIMEOUT_SECONDS.
SEND_TIMEOUT_SECONDS = env_number("HIVELANE_SEND_TIMEOUT_SECONDS", 2.0)

# Byte budget for one outbound frame. The daemon's websockets client refuses
# frames over 1 MiB (and reconnects into the same traffic), so feeds are split
# and derived e2e copies trimmed to stay under this.
OUTBOUND_FRAME_BUDGET = int(env_number("HIVELANE_OUTBOUND_FRAME_BYTES", 768 * 1024))

# Close code for a socket dropped for missing a send deadline: "try again
# later" (RFC 6455 1013). Clients reconnect as after any other drop.
WS_CLOSE_TOO_SLOW = 1013


def _dumps(payload: object) -> str:
    """One frame's text, exactly as Starlette's send_json would write it."""
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False)


async def _send_text(socket: WebSocket, text: str) -> None:
    send_text = getattr(socket, "send_text", None)
    if send_text is not None:
        await send_text(text)
    else:  # test doubles that only implement send_json
        await socket.send_json(json.loads(text))


async def _close_stalled(socket: WebSocket) -> None:
    try:
        await asyncio.wait_for(
            socket.close(code=WS_CLOSE_TOO_SLOW, reason="Too slow to keep up"),
            max(SEND_TIMEOUT_SECONDS, 1.0),
        )
    except Exception:
        pass


_FEED_HEAD = '{"type":"hivelane_feed","events":['
_FEED_TAIL = "]}"


def feed_frames(events: list[dict], budget: Optional[int] = None) -> list[str]:
    """The hivelane_feed frame(s) for a batch of events, serialized once.

    Split so that no frame exceeds `budget` bytes (OUTBOUND_FRAME_BUDGET): a
    burst of large e2e activity would otherwise make one feed bigger than a
    daemon accepts, and it would reconnect into the same feed. An event that
    alone exceeds the budget goes in a frame of its own."""
    limit = OUTBOUND_FRAME_BUDGET if budget is None else budget
    frames: list[str] = []
    chunk: list[str] = []
    empty = len(_FEED_HEAD) + len(_FEED_TAIL)
    size = empty
    for event in events:
        text = _dumps(event)
        cost = len(text.encode("utf-8")) + 1
        if chunk and limit > 0 and size + cost > limit:
            frames.append(_FEED_HEAD + ",".join(chunk) + _FEED_TAIL)
            chunk, size = [], empty
        chunk.append(text)
        size += cost
    if chunk:
        frames.append(_FEED_HEAD + ",".join(chunk) + _FEED_TAIL)
    return frames


def fit_e2e(records: list, base_bytes: int, budget: Optional[int] = None) -> int:
    """Blank the e2e copies on derived records (PeerTouch, PlanConflict),
    from the last one back, until the frame fits the outbound budget.

    Each record otherwise carries a full copy of its peer's blob, so a reply
    about many files can grow far past what a daemon accepts. Returns how
    many copies were dropped; the records stay, with their plain fields."""
    limit = OUTBOUND_FRAME_BUDGET if budget is None else budget
    if limit <= 0:
        return 0
    total = base_bytes + sum(len(getattr(r, "e2e", "") or "") for r in records)
    dropped = 0
    for record in reversed(records):
        if total <= limit:
            break
        blob = getattr(record, "e2e", "")
        if blob:
            total -= len(blob)
            record.e2e = ""
            dropped += 1
    return dropped


class Delivery:
    """One room's sockets and the frames on their way to them."""

    def __init__(
        self,
        *,
        record: Callable[[list[dict]], None],
        on_drop: Callable[[WebSocket], None],
    ) -> None:
        # Told of every batch as it is flushed (the room's replay history).
        self._record = record
        # Told of a socket the moment it is given up on.
        self._on_drop = on_drop
        self._members: dict[str, WebSocket] = {}
        self._spectators: set[WebSocket] = set()
        # Queued room broadcasts → flushed as one hivelane_feed every 500ms.
        # Appending never awaits; deliveries are serialized by _deliver_lock
        # (so each socket sees feeds in order), which no broadcast() waits on.
        self._broadcast_queue: list[dict] = []
        # ids of queued payloads only dashboards get (see broadcast).
        self._spectator_only: set[int] = set()
        self._flush_task: Optional[asyncio.Task] = None
        self._deliver_lock = asyncio.Lock()
        # Sockets that missed a send deadline: skipped by every later send
        # and being closed; their handler's own cleanup removes them.
        self._stalled: set[WebSocket] = set()
        # Sockets still receiving their catch-up: feed frames for them are
        # held here and sent, in order, once the catch-up is done.
        self._catching_up: dict[WebSocket, list[str]] = {}

    # --- the room's sockets ---------------------------------------------------

    def is_member(self, user_id: str) -> bool:
        return user_id in self._members

    @property
    def member_ids(self) -> list[str]:
        return list(self._members)

    @property
    def member_count(self) -> int:
        return len(self._members)

    @property
    def spectator_count(self) -> int:
        return len(self._spectators)

    def member_socket(self, user_id: str) -> Optional[WebSocket]:
        return self._members.get(user_id)

    def add_member(self, user_id: str, socket: WebSocket) -> None:
        self._members[user_id] = socket

    def remove_member(self, user_id: str) -> Optional[WebSocket]:
        """Take user_id's socket out of the room and return it (None: not here)."""
        socket = self._members.pop(user_id, None)
        if socket is not None:
            self.forget(socket)
        return socket

    def add_spectator(self, socket: WebSocket) -> None:
        self._spectators.add(socket)

    def remove_spectator(self, socket: WebSocket) -> None:
        self._spectators.discard(socket)
        self.forget(socket)

    def forget(self, socket: WebSocket) -> None:
        """Drop what is kept about a socket whose connection is over."""
        self._stalled.discard(socket)
        self._catching_up.pop(socket, None)

    # --- catch-up ------------------------------------------------------------
    #
    # A socket added to the room starts receiving feeds at once, but its
    # catch-up (a snapshot taken right after it was added) is still being
    # sent. Feeds for it are held until the catch-up is out, so the snapshot
    # never lands after newer state.

    def begin_catch_up(self, socket: WebSocket) -> None:
        self._catching_up.setdefault(socket, [])

    async def finish_catch_up(self, socket: WebSocket) -> None:
        """Send the feeds held during the catch-up, then go live."""
        while True:
            held = self._catching_up.get(socket)
            if not held:
                # Nothing held (or the socket is gone): live from here, with
                # no await between this check and the switch.
                self._catching_up.pop(socket, None)
                return
            self._catching_up[socket] = []
            for text in held:
                if not await self._send_text_with_timeout(socket, text):
                    self._catching_up.pop(socket, None)
                    self._drop_socket(None, socket)
                    return

    # --- the feed --------------------------------------------------------------

    def queue(self, payload: dict, *, spectators_only: bool = False) -> None:
        """Add one event to the next feed. Never waits on any socket."""
        self._broadcast_queue.append(payload)
        if spectators_only:
            self._spectator_only.add(id(payload))
        if self._flush_task is None or self._flush_task.done():
            self._flush_task = asyncio.create_task(self._flush_broadcast_queue())

    async def _flush_broadcast_queue(self) -> None:
        await asyncio.sleep(BROADCAST_FLUSH_SECONDS)
        # Deliveries run one at a time, so every socket gets feeds in order.
        # Each is bounded (SEND_TIMEOUT_SECONDS per socket, all sockets at
        # once), so a flush waiting here waits at most that long.
        async with self._deliver_lock:
            events = self._broadcast_queue
            self._broadcast_queue = []
            dashboards_only = self._spectator_only
            self._spectator_only = set()
            if self._flush_task is asyncio.current_task():
                self._flush_task = None
            if not events:
                return
            log.debug("Flushing Hivelane feed (%d event(s))", len(events))
            # Kept exactly as spectators get them (a no-op while history is off).
            self._record(events)
            if not dashboards_only:
                for text in feed_frames(events):
                    await self._deliver_text(text)
                return
            for text in feed_frames(events):
                await self._deliver_text(text, members=False)
            shared = [event for event in events if id(event) not in dashboards_only]
            for text in feed_frames(shared):
                await self._deliver_text(text, spectators=False)

    async def deliver(self, payload: dict) -> None:
        """Send one frame to every member and spectator (see _deliver_text)."""
        await self._deliver_text(_dumps(payload))

    async def _deliver_text(self, text: str, *, members: bool = True, spectators: bool = True) -> None:
        """Send one serialized frame to every member and spectator at once.

        Serialized once, sent concurrently, each send bounded by
        SEND_TIMEOUT_SECONDS. A socket that misses the deadline (or fails) is
        dropped: skipped from then on and closed, so one stalled dashboard
        or sleeping laptop cannot hold up the room. Membership itself is
        left to the member's own handler, which removes it on disconnect
        (removing by name here could evict a reconnected successor).
        Sockets still receiving their catch-up get the frame afterwards."""
        targets: list[tuple[Optional[str], WebSocket]] = []
        if members:
            targets.extend((user_id, socket) for user_id, socket in self._members.items())
        if spectators:
            targets.extend((None, socket) for socket in self._spectators)
        live: list[tuple[Optional[str], WebSocket]] = []
        for user_id, socket in targets:
            if socket in self._stalled:
                continue
            held = self._catching_up.get(socket)
            if held is not None:
                held.append(text)
                continue
            live.append((user_id, socket))
        if not live:
            return
        results = await self._send_to_all([socket for _, socket in live], text)
        for (user_id, socket), ok in zip(live, results):
            if not ok:
                self._drop_socket(user_id, socket)

    # --- point to point --------------------------------------------------------

    async def send_to_member(self, user_id: str, message: BaseModel) -> bool:
        socket = self._members.get(user_id)
        if socket is None or socket in self._stalled:
            return False
        if await self._send_text_with_timeout(socket, _dumps(message.model_dump())):
            return True
        log.warning("Could not reach %s for a point-to-point frame", user_id)
        self._drop_socket(user_id, socket)
        return False

    async def send_to(self, sockets: list[WebSocket], payload: dict) -> list[WebSocket]:
        """Send payload to these sockets at once, now rather than with the
        feed. Returns those it did not reach (stalled ones are skipped)."""
        text = _dumps(payload)
        live = [socket for socket in sockets if socket not in self._stalled]
        results = await self._send_to_all(live, text)
        return [socket for socket, ok in zip(live, results) if not ok]

    # --- sending ---------------------------------------------------------------

    async def _send_to_all(self, sockets: list[WebSocket], text: str) -> list[bool]:
        """Send to every socket at once (one slow socket costs at most
        SEND_TIMEOUT_SECONDS, not one per socket). A single target is sent to
        in the calling task: no extra task is needed, and a caller already
        being cancelled (a handler's cleanup) still gets its frame out."""
        if not sockets:
            return []
        if len(sockets) == 1:
            return [await self._send_text_with_timeout(sockets[0], text)]
        return list(
            await asyncio.gather(
                *(self._send_text_with_timeout(socket, text) for socket in sockets)
            )
        )

    async def _send_text_with_timeout(self, socket: WebSocket, text: str) -> bool:
        try:
            if SEND_TIMEOUT_SECONDS > 0:
                await asyncio.wait_for(_send_text(socket, text), SEND_TIMEOUT_SECONDS)
            else:
                await _send_text(socket, text)
        except Exception:
            return False
        return True

    def _drop_socket(self, user_id: Optional[str], socket: WebSocket) -> None:
        """Stop sending to a socket that failed or stalled, and close it."""
        if socket in self._stalled:
            return
        log.warning(
            "Dropping unreachable or slow socket (%s)",
            "spectator" if user_id is None else f"user={user_id}",
        )
        self._stalled.add(socket)
        self._on_drop(socket)
        if user_id is None:
            self._spectators.discard(socket)
        try:
            asyncio.get_running_loop().create_task(_close_stalled(socket))
        except RuntimeError:
            pass
