"""Agent lanes: one relay member per agent at work on this machine.

The relay knows one member per WebSocket, and every member is one agent (one
lane on the dashboard, one party to conflict checks). A person often runs
several agents at once: two chats, Claude Code beside Cursor, and the
subagents each of those spawns. Each gets a lane: its own relay member, named
after the person (`adrian-cursor`, `adrian-explore-3f2a`). The repo's own
connection is the person's first main session; further lanes are opened on
demand and closed once idle.

AgentLanes keeps that table for the daemon: which lane an event goes out on,
when lanes open and close, and which of them belong to one chat (those never
block each other).
"""

from __future__ import annotations

import asyncio
import os
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Optional

from hivelane.events import EventAck, NormalizedEvent
from hivelane.names import lane_name, lane_suffix, relay_user_id
from hivelane.outcome_book import OutcomeBook
from hivelane.protocol import AGENT_KINDS, PeerTouch
from hivelane.repos import linked_worktree
from hivelane.room_connection import RepoBinding, RoomConnection

# HIVELANE_LANES=0 turns lanes off: every agent then shares the repo's one
# connection.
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
MAX_DELEGATING_SESSIONS = 512

# (id() of the repo's own connection, Lane.key).
LaneIndex = tuple[int, tuple[str, str, str]]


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


class AgentLanes:
    """The lanes on every repo connection of this daemon."""

    def __init__(self, outcomes: OutcomeBook) -> None:
        self.enabled = LANES_ENABLED
        # Given to every connection opened here, as the daemon does to its own.
        self._outcomes = outcomes
        # Between start() and stop(): a lane may have a connection of its own.
        self._running = False
        self._lanes: dict[LaneIndex, Lane] = {}
        # Which lane holds each repo's own connection.
        self._holders: dict[int, Lane] = {}
        self._locks: dict[LaneIndex, asyncio.Lock] = {}
        # Lane connections on their way out, for aclose() to wait on.
        self.closing: set[asyncio.Task[Any]] = set()
        self._sweeper: Optional[asyncio.Task[None]] = None
        # session_id -> [(subagent type asked for, task text, monotonic)].
        self._delegations: OrderedDict[str, list[tuple[str, str, float]]] = OrderedDict()

    # --- lifecycle -----------------------------------------------------------

    def start(self) -> None:
        self._running = True
        if self._sweeper is None:
            self._sweeper = asyncio.create_task(self._sweep_periodically(), name="lanes")

    def stop(self) -> None:
        """No new lanes from here on; clear() then gives up the open ones."""
        self._running = False
        if self._sweeper is not None:
            self._sweeper.cancel()
            self._sweeper = None

    def clear(self) -> list[RoomConnection]:
        """Forget every lane; the connections they had, for the caller to close."""
        owned = [lane.conn for lane in self._lanes.values() if lane.owned]
        self._lanes.clear()
        self._holders.clear()
        return owned

    def drop_for(self, primary: RoomConnection) -> None:
        """Close the lanes of a repo connection that is going away."""
        for index, lane in list(self._lanes.items()):
            if lane.primary is primary:
                self._drop(index, lane)

    def subagent_stopped(self, primary: RoomConnection, event: NormalizedEvent) -> None:
        """Never opens a lane: one that never did anything has nothing to close."""
        key = (event.agent, event.session_id, event.subagent_id or "")
        stopped = self._lanes.get((id(primary), key))
        if stopped is not None:
            stopped.ended_at = time.monotonic()

    # --- lanes ---------------------------------------------------------------

    def note_delegation(self, event: NormalizedEvent) -> None:
        """Keep a subagent's task until that subagent shows up."""
        if not event.session_id or not event.prompt:
            return
        text = f"{event.summary}: {event.prompt}" if event.summary else event.prompt
        now = time.monotonic()
        queue = [d for d in self._delegations.pop(event.session_id, []) if now - d[2] < DELEGATION_TTL]
        queue.append(((event.subagent_type or "").lower(), text, now))
        self._delegations[event.session_id] = queue[-MAX_DELEGATIONS:]
        while len(self._delegations) > MAX_DELEGATING_SESSIONS:
            self._delegations.popitem(last=False)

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

    def of(self, primary: RoomConnection) -> list[Lane]:
        return [lane for (pid, _), lane in self._lanes.items() if pid == id(primary)]

    async def lane_for(self, binding: RepoBinding, event: NormalizedEvent) -> Optional[Lane]:
        """The lane an event goes out on, opening one if need be; None means
        the repo's own connection, as without lanes."""
        primary = binding.connection
        if not self.enabled or primary.fatal is not None or not event.session_id:
            return None
        key = (event.agent, event.session_id, event.subagent_id or "")
        index = (id(primary), key)
        lock = self._locks.setdefault(index, asyncio.Lock())
        opened = False
        async with lock:
            now = time.monotonic()
            found = self._lanes.get(index)
            if found is not None and found.retry_at is not None and now >= found.retry_at:
                self._drop(index, found)
                found = None
            if found is not None and found.owned and (found.conn._closed or found.conn.fatal is not None):
                self._drop(index, found)
                found = None
            if found is not None:
                lane = found
            else:
                lane = await self._open(binding, event)
                self._lanes[index] = lane
                self._locks[index] = lock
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

    async def _open(self, binding: RepoBinding, event: NormalizedEvent) -> Lane:
        primary = binding.connection
        now = time.monotonic()
        agent = event.agent if event.agent in AGENT_KINDS else "unknown"
        lane = Lane(
            agent=agent, session_id=event.session_id, subagent_id=event.subagent_id or "",
            subagent_type=event.subagent_type or "", conn=primary, primary=primary,
        )
        worktree = linked_worktree(binding.root)
        holder = self._holders.get(id(primary))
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
            self._holders[id(primary)] = lane
            primary.describe_as(agent)
            return lane
        owned = [other for other in self.of(primary) if other.owned]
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
        conn.outcomes = self._outcomes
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
        self.closing.add(task)
        task.add_done_callback(self.closing.discard)

    def _drop(self, index: LaneIndex, lane: Lane) -> None:
        if self._lanes.get(index) is lane:
            del self._lanes[index]
        if self._holders.get(index[0]) is lane:
            del self._holders[index[0]]
        if lane.owned and not lane.conn._closed:
            self._close_later(lane.conn)

    def sweep(self, now: Optional[float] = None) -> None:
        """Close lanes whose agent went quiet or whose subagent finished."""
        if not self._lanes:
            return
        now = time.monotonic() if now is None else now
        for index, lane in list(self._lanes.items()):
            ended = lane.ended_at is not None and now - lane.ended_at > LANE_END_GRACE
            if ended or now - lane.last_used > LANE_IDLE_SECONDS:
                self._drop(index, lane)
                lock = self._locks.get(index)
                if lock is not None and not lock.locked():
                    del self._locks[index]

    async def _sweep_periodically(self) -> None:
        while True:
            await asyncio.sleep(LANE_SWEEP_SECONDS)
            self.sweep()

    def own_names(self, primary: RoomConnection) -> list[str]:
        """Every relay name this machine speaks under on primary's repo
        connection: the connection's own name and each lane's. Room tasks
        are claimed under the primary name, and a task this machine claimed
        never reserves its files against these."""
        names = [relay_user_id(primary.name)]
        for lane in self.of(primary):
            if lane.owned:
                names.append(relay_user_id(lane.conn.name))
        return list(dict.fromkeys(name for name in names if name))

    def _chat_lanes(self, lane: Lane) -> dict[str, Lane]:
        """Relay name -> lane, for every lane on lane's repo connection that
        speaks under a name of its own (the primary holder included)."""
        own: dict[str, Lane] = {}
        for other in self.of(lane.primary):
            if other.owned:
                own[relay_user_id(other.conn.name)] = other
        holder = self._holders.get(id(lane.primary))
        if holder is not None:
            own[relay_user_id(lane.primary.name)] = holder
        return own

    def family_names(self, lane: Lane) -> tuple[list[str], list[str]]:
        """The relay names of lane's own chat, for its edit_check: the
        parent and its subagents (same_chat: a hand-off, left out of the
        verdict), and sibling subagents (siblings: warn at most). The same
        rules as family_ack, decided by the relay so the room's feed shows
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

    def family_ack(self, lane: Lane, ack: EventAck) -> EventAck:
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
