"""Agent-to-agent negotiation: a member asks the member holding a file for
something specific, and the holder replies or yields the file.

A blocked or warned agent used to get only "wait" or "work elsewhere"
(suggest.py). With a negotiation it can say what it actually needs, "add a
`timeout` parameter to `connect()` in net/client.py", and the agent holding
the file hears it in its next hook output (its daemon's job), whatever
vendor either agent is.

The relay's part, all here:

- **Routing.** A request goes to one member holding the file for the asker
  (Room.file_holders: recent touches, claims, task reservations, unpushed
  work), never to anyone else. A named recipient who does not hold the file
  is refused with the actual holders.
- **State.** Each request is a thread: open until the holder answers
  (replied or yielded), the asker cancels, either party leaves or its TTL
  passes (expired). Closed threads are kept a further TTL for the
  dashboards and `list`, then forgotten.
- **Bounds.** Per member: a token bucket of asks per minute, a few open asks
  at a time, one open ask per (holder, file). Per holder: a bounded inbox.
  Per room: a bounded table. Text is capped and cleaned (no control or bidi
  characters), symbols are capped, e2e blobs are capped well below the
  general blob limit.
- **e2e rooms.** Paths and symbols arrive as h: hashes, text arrives empty
  and the real values travel in the "negotiate" e2e blobs the relay copies
  untouched; any cleartext text sent to an e2e room is dropped.
- **Yield.** Room.yield_file: the holder's touches stop blocking the asker
  for a while, its claim goes, and the asker is put in the file's wait queue,
  which the ordinary sweep releases to it once nobody else holds the file.

Every change is sent point to point to both parties and broadcast to the
dashboards as a negotiation_update. HIVELANE_NEGOTIATION=false turns it off
(every request is answered "disabled").
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
import uuid
from collections import OrderedDict
from typing import TYPE_CHECKING, Any, Callable, Optional

from pydantic import ValidationError

try:
    from .limits import TokenBucket
    from .models import (
        NEGOTIATION_TEXT_MAX,
        AgentKind,
        NegotiateReply,
        NegotiateRequest,
        NegotiationThread,
        NegotiationUpdate,
    )
except ImportError:  # Render rootDir=server
    from limits import TokenBucket  # type: ignore[no-redef]
    from models import (  # type: ignore[no-redef]
        NEGOTIATION_TEXT_MAX,
        AgentKind,
        NegotiateReply,
        NegotiateRequest,
        NegotiationThread,
        NegotiationUpdate,
    )

if TYPE_CHECKING:  # pragma: no cover
    from fastapi import WebSocket

# `room` arguments are server.room.Room, typed Any like server/ledger.py's:
# room.py imports this module, so importing it back would be a cycle.

log = logging.getLogger("hivelane.negotiation")


def _env_number(name: str, default: float) -> float:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        log.warning("Ignoring %s=%r: not a number", name, raw)
        return default
    return value if value >= 0 else default


def _env_enabled(name: str) -> bool:
    return (os.environ.get(name) or "").strip().lower() not in ("0", "false", "no", "off")


ENABLED = _env_enabled("HIVELANE_NEGOTIATION")
# How long a request stays open, and how long a closed one is kept after.
TTL_SECONDS = min(max(_env_number("HIVELANE_NEGOTIATION_TTL_SECONDS", 300.0), 30.0), 3600.0)
# Asks per member per minute (a burst of that many, refilling evenly).
ASKS_PER_MINUTE = max(_env_number("HIVELANE_NEGOTIATION_ASKS_PER_MINUTE", 6.0), 1.0)
# Answers (reply / yield / cancel) per member per minute.
ANSWERS_PER_MINUTE = 30.0
MAX_OPEN_PER_ASKER = 4
MAX_OPEN_PER_HOLDER = 8
MAX_THREADS_PER_ROOM = 256
MAX_SYMBOLS = 8
MAX_SYMBOL_CHARS = 128
# A request's or answer's e2e blob: a path, a few symbols and 500 characters
# of text, sealed, fit easily.
MAX_E2E_CHARS = 8192
SWEEP_INTERVAL_SECONDS = 1.0

_UNSAFE = re.compile(r"[\x00-\x1f\x7f​-‏‪-‮⁦-⁩]")


def clean_text(text: str, limit: int = NEGOTIATION_TEXT_MAX) -> str:
    """One line of plain text: control and bidi characters gone, whitespace
    collapsed, at most limit characters. It ends up in an agent's context."""
    return " ".join(_UNSAFE.sub(" ", text or "").split())[:limit]


def _symbols(names: list[str]) -> list[str]:
    kept: list[str] = []
    for name in names:
        if isinstance(name, str):
            name = clean_text(name, MAX_SYMBOL_CHARS)
            if name and name not in kept:
                kept.append(name)
        if len(kept) >= MAX_SYMBOLS:
            break
    return kept


class NegotiationError(Exception):
    """A refused operation; the message is the reply's reason."""

    def __init__(self, reason: str, holders: Optional[list[str]] = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.holders = holders or []


class NegotiationBoard:
    """One room's negotiation threads. Pure bookkeeping, like tasks.py: the
    caller supplies `now`, who holds what and who is connected, and sends the
    threads each call returns."""

    def __init__(
        self,
        *,
        ttl: float = TTL_SECONDS,
        asks_per_minute: float = ASKS_PER_MINUTE,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.ttl = ttl
        self._asks_per_minute = asks_per_minute
        self._clock = clock
        self._threads: OrderedDict[str, NegotiationThread] = OrderedDict()
        self._ask_buckets: dict[str, TokenBucket] = {}
        self._answer_buckets: dict[str, TokenBucket] = {}
        self.sweeper: Optional[asyncio.Task] = None

    def __bool__(self) -> bool:
        return bool(self._threads)

    def __len__(self) -> int:
        return len(self._threads)

    def get(self, thread_id: str) -> Optional[NegotiationThread]:
        return self._threads.get(thread_id)

    def _bucket(self, table: dict[str, TokenBucket], user_id: str, rate: float) -> TokenBucket:
        bucket = table.get(user_id)
        if bucket is None:
            bucket = table[user_id] = TokenBucket(rate, clock=self._clock)
            while len(table) > 4 * MAX_THREADS_PER_ROOM:
                table.pop(next(iter(table)))
        return bucket

    def _open(self) -> list[NegotiationThread]:
        return [t for t in self._threads.values() if t.state == "open"]

    def ask(
        self,
        asker: str,
        asker_agent: AgentKind,
        holder: str,
        holder_agent: AgentKind,
        now: float,
        *,
        repo_id: str,
        file_path: str,
        symbols: list[str],
        text: str,
        e2e: str,
    ) -> NegotiationThread:
        if len(e2e) > MAX_E2E_CHARS:
            raise NegotiationError("too_large")
        open_threads = self._open()
        for thread in open_threads:
            if (
                thread.from_user == asker
                and thread.to_user == holder
                and thread.repo_id == repo_id
                and thread.file_path == file_path
            ):
                raise NegotiationError("duplicate")
        if sum(1 for t in open_threads if t.from_user == asker) >= MAX_OPEN_PER_ASKER:
            raise NegotiationError("limit")
        if sum(1 for t in open_threads if t.to_user == holder) >= MAX_OPEN_PER_HOLDER:
            raise NegotiationError("limit")
        if not self._bucket(self._ask_buckets, asker, self._asks_per_minute).take():
            raise NegotiationError("rate_limited")
        self._make_room(now)
        if len(self._threads) >= MAX_THREADS_PER_ROOM:
            raise NegotiationError("limit")
        thread = NegotiationThread(
            thread_id=uuid.uuid4().hex[:16],
            repo_id=repo_id,
            file_path=file_path,
            symbols=_symbols(symbols),
            from_user=asker,
            from_agent=asker_agent,
            to_user=holder,
            to_agent=holder_agent,
            text=clean_text(text),
            created_at=now,
            updated_at=now,
            expires_at=now + self.ttl,
            e2e=e2e,
        )
        self._threads[thread.thread_id] = thread
        return thread

    def _make_room(self, now: float) -> None:
        """Forget the oldest closed threads while the table is full."""
        if len(self._threads) < MAX_THREADS_PER_ROOM:
            return
        for thread_id in [tid for tid, t in self._threads.items() if t.state != "open"]:
            del self._threads[thread_id]
            if len(self._threads) < MAX_THREADS_PER_ROOM:
                return

    def _party_thread(self, thread_id: str, user_id: str, role: str) -> NegotiationThread:
        thread = self._threads.get(thread_id)
        if thread is None:
            raise NegotiationError("not_found")
        party = thread.to_user if role == "holder" else thread.from_user
        if party != user_id:
            raise NegotiationError("not_party")
        if thread.state != "open":
            raise NegotiationError("closed")
        if not self._bucket(self._answer_buckets, user_id, ANSWERS_PER_MINUTE).take():
            raise NegotiationError("rate_limited")
        return thread

    def answer(
        self,
        thread_id: str,
        holder: str,
        outcome: str,
        now: float,
        *,
        text: str = "",
        e2e: str = "",
    ) -> NegotiationThread:
        """holder replied to (outcome "replied") or yielded (outcome
        "yielded") its open thread thread_id."""
        if len(e2e) > MAX_E2E_CHARS:
            raise NegotiationError("too_large")
        thread = self._party_thread(thread_id, holder, "holder")
        thread.state = "answered"
        thread.outcome = outcome  # type: ignore[assignment]
        thread.reply = clean_text(text)
        thread.reply_e2e = e2e
        thread.updated_at = now
        self._threads.move_to_end(thread_id)
        return thread

    def decline(self, thread_id: str, user_id: str, now: float) -> NegotiationThread:
        """user_id's user would not pass the latest message to its agent: an
        open ask (by its to_user) becomes "undelivered", an answer (by its
        from_user) is marked reply_undelivered. No reason is kept."""
        thread = self._threads.get(thread_id)
        if thread is None:
            raise NegotiationError("not_found")
        if thread.state == "open" and thread.to_user == user_id:
            thread.state = "undelivered"
        elif thread.state == "answered" and thread.from_user == user_id:
            if thread.reply_undelivered:
                raise NegotiationError("closed")
            thread.reply_undelivered = True
        elif user_id in (thread.from_user, thread.to_user):
            raise NegotiationError("closed")
        else:
            raise NegotiationError("not_party")
        if not self._bucket(self._answer_buckets, user_id, ANSWERS_PER_MINUTE).take():
            raise NegotiationError("rate_limited")
        thread.updated_at = now
        self._threads.move_to_end(thread_id)
        return thread

    def cancel(self, thread_id: str, asker: str, now: float) -> NegotiationThread:
        thread = self._party_thread(thread_id, asker, "asker")
        thread.state = "cancelled"
        thread.updated_at = now
        self._threads.move_to_end(thread_id)
        return thread

    def for_member(self, user_id: str) -> list[NegotiationThread]:
        """The threads user_id is a party to, oldest first."""
        return [t for t in self._threads.values() if user_id in (t.from_user, t.to_user)]

    def all(self) -> list[NegotiationThread]:
        return list(self._threads.values())

    def sweep(self, now: float, is_active: Callable[[str], bool]) -> list[NegotiationThread]:
        """Expire open threads past their TTL or with a party gone, forget
        closed ones kept long enough. The threads that expired now."""
        expired: list[NegotiationThread] = []
        for thread_id, thread in list(self._threads.items()):
            if thread.state == "open":
                if now >= thread.expires_at or not (
                    is_active(thread.from_user) and is_active(thread.to_user)
                ):
                    thread.state = "expired"
                    thread.updated_at = now
                    expired.append(thread)
            elif now - thread.updated_at > self.ttl:
                del self._threads[thread_id]
        return expired


# --- the relay handler ---------------------------------------------------------


async def _reply(room: Any, socket: "WebSocket", reply: NegotiateReply) -> None:
    await room.send(socket, reply)


async def refuse(room: Any, socket: "WebSocket", raw: dict, reason: str) -> None:
    request_id = raw.get("request_id") if isinstance(raw, dict) else None
    if isinstance(request_id, str) and request_id:
        await _reply(room, socket, NegotiateReply(request_id=request_id[:128], ok=False, reason=reason))


async def notify(room: Any, thread: NegotiationThread, *, skip: str = "") -> bool:
    """Both parties (point to point; skip is told by its reply instead) and
    the dashboards. True when to_user's connection took the frame."""
    frame = NegotiationUpdate(thread=thread)
    delivered = True
    for party in dict.fromkeys((thread.from_user, thread.to_user)):
        if party == skip:
            continue
        sent = await room.send_to_member(party, frame)
        if party == thread.to_user:
            delivered = sent
    await room.broadcast(frame, spectators_only=True)
    return delivered


async def sweep(room: Any, now: Optional[float] = None) -> None:
    board: NegotiationBoard = room.negotiations
    if not board:
        return
    for thread in board.sweep(time.time() if now is None else now, room.is_active):
        await notify(room, thread)


def expire_departed(room: Any) -> list[NegotiationThread]:
    """Expire, at once, the open threads of members no longer in the room.
    Call right after remove_member and before any await, so a joiner who
    re-takes the freed name cannot answer the departed member's threads;
    then notify() each returned thread."""
    board: NegotiationBoard = room.negotiations
    if not board:
        return []
    return board.sweep(time.time(), room.is_active)


def ensure_sweeper(room: Any) -> None:
    """Expire threads once a second while there are any."""
    board: NegotiationBoard = room.negotiations
    if not board or (board.sweeper is not None and not board.sweeper.done()):
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:  # pragma: no cover - synchronous unit tests sweep themselves
        return

    async def run() -> None:
        while board:
            await asyncio.sleep(SWEEP_INTERVAL_SECONDS)
            try:
                await sweep(room)
            except Exception:  # noqa: BLE001
                log.exception("Negotiation sweep failed")

    board.sweeper = loop.create_task(run())


async def handle(room: Any, socket: "WebSocket", user_id: str, raw: dict) -> None:
    """One `negotiate` from member user_id: exactly one negotiate_reply to
    it, and a negotiation_update to both parties and the dashboards for
    every thread that changed."""
    if not ENABLED:
        await refuse(room, socket, raw, "disabled")
        return
    try:
        message = NegotiateRequest.model_validate(raw)
    except ValidationError:
        await refuse(room, socket, raw, "invalid")
        return
    now = time.time()
    await sweep(room, now)
    board: NegotiationBoard = room.negotiations
    e2e_room = room.settings.e2e
    # Cleartext text never travels in an e2e room: it would bypass the blob.
    text = "" if e2e_room else message.text
    reply = NegotiateReply(request_id=message.request_id, ok=True)
    try:
        if message.op == "list":
            reply.threads = board.for_member(user_id)
            await _reply(room, socket, reply)
            return
        if message.op == "ask":
            thread = _ask(room, board, user_id, message, text, now)
        elif message.op in ("reply", "yield"):
            outcome = "yielded" if message.op == "yield" else "replied"
            thread = board.answer(
                message.thread_id, user_id, outcome, now, text=text, e2e=message.e2e
            )
            # Bound as of this answer, not the ask: the name may since have
            # been freed and re-taken by an unbound joiner.
            thread.to_bound = room.is_name_bound(user_id)
            if message.op == "yield":
                position = room.yield_file(
                    thread.repo_id, thread.file_path, user_id, thread.from_user, now, e2e=thread.e2e
                )
                log.debug("%s yielded a file to %s (position %s)", user_id, thread.from_user, position)
        elif message.op == "decline":
            thread = board.decline(message.thread_id, user_id, now)
        else:  # cancel
            thread = board.cancel(message.thread_id, user_id, now)
            thread.from_bound = room.is_name_bound(user_id)
    except NegotiationError as refusal:
        reply.ok = False
        reply.reason = refusal.reason
        reply.holders = refusal.holders
        if refusal.reason == "duplicate":
            reply.thread = next(
                (
                    t
                    for t in board.for_member(user_id)
                    if t.state == "open"
                    and t.from_user == user_id
                    and t.file_path == message.file_path
                    and t.repo_id == message.repo_id
                ),
                None,
            )
        await _reply(room, socket, reply)
        return
    delivered = await notify(room, thread, skip=user_id)
    if message.op == "ask" and not delivered:
        thread.delivered = False
    reply.thread = thread
    await _reply(room, socket, reply)
    if message.op == "yield":
        await room.tick_file_queues(now)
    ensure_sweeper(room)


def _ask(
    room: Any,
    board: NegotiationBoard,
    user_id: str,
    message: NegotiateRequest,
    text: str,
    now: float,
) -> NegotiationThread:
    if not message.file_path:
        raise NegotiationError("invalid")
    if not text and not message.e2e and not message.symbols:
        raise NegotiationError("invalid")
    own = {name.strip().lower() for name in message.own_names}
    holders = [
        holder
        for holder in room.file_holders(message.repo_id, message.file_path, user_id, now)
        if holder not in own
    ]
    target = message.to_user_id.strip().lower()
    if target == user_id or target in own:
        raise NegotiationError("self")
    if target:
        if target not in holders:
            raise NegotiationError("not_holder", holders)
    elif holders:
        target = holders[0]
    else:
        raise NegotiationError("no_holder")
    thread = board.ask(
        user_id,
        room.member_agent(user_id),
        target,
        room.member_agent(target),
        now,
        repo_id=message.repo_id,
        file_path=message.file_path,
        symbols=list(message.symbols),
        text=text,
        e2e=message.e2e,
    )
    thread.from_bound = room.is_name_bound(user_id)
    thread.to_bound = room.is_name_bound(target)
    return thread
