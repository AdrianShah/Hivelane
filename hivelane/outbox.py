"""What waits to be sent on one relay connection, and in which order.

Two queues: urgent messages, which somebody is blocked on, overtake everything
else. The rest is paced to what the relay accepts and capped while the relay
is away. An edit check whose hook has already given up is dropped, and a
message cut off by a lost link is kept for the next one.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from collections import OrderedDict
from typing import Optional

# The relay drops a member's activity, intent or plan sent less than 0.5 s
# after the previous one of the same kind (server/activity_relay.py
# ACTIVITY_MIN_INTERVAL_SECONDS); sends of those kinds are spaced by this.
PACED_KINDS = ("activity", "intent", "plan", "pending_changes", "exploration")
SEND_SPACING = 0.6
# Ordinary (non-priority) messages kept for the relay while it is unreachable,
# per room connection; the oldest is dropped beyond it. HIVELANE_OUTBOX_LIMIT
# overrides it, 0 meaning unlimited (a long outage then grows memory).
DEFAULT_OUTBOX_LIMIT = 500


def _outbox_limit(raw: Optional[str]) -> int:
    try:
        value = int((raw or "").strip())
    except ValueError:
        return DEFAULT_OUTBOX_LIMIT
    return value if value >= 0 else DEFAULT_OUTBOX_LIMIT


OUTBOX_LIMIT = _outbox_limit(os.environ.get("HIVELANE_OUTBOX_LIMIT"))
# Edit checks whose hook gave up that are remembered.
ABANDONED_MEMORY = 256


class Outbox:
    """The connection sends what next_payload gives it: it sets inflight while
    the send runs, and calls sent when it is done."""

    def __init__(self) -> None:
        # edit_check sits on the agent's blocking hook and gives up after
        # edit_check_timeout, so it must not queue behind a backlog of activity.
        self.urgent: asyncio.Queue[str] = asyncio.Queue()
        self.bulk: asyncio.Queue[str] = asyncio.Queue()
        self._ready = asyncio.Event()
        # Held across a send so a connection drop mid-send re-sends rather than
        # silently losing the payload.
        self.inflight: Optional[str] = None
        # edit_checks whose hook gave up (timed out, link dropped): not sent
        # if still queued (a late one has side effects on the relay's queues).
        self._abandoned: OrderedDict[str, None] = OrderedDict()
        # Kind -> monotonic time of its last send, for SEND_SPACING.
        self._last_sent: dict[str, float] = {}

    @property
    def queued(self) -> int:
        return self.bulk.qsize() + self.urgent.qsize()

    def has_backlog(self) -> bool:
        return (
            self.inflight is not None
            or not self.bulk.empty()
            or not self.urgent.empty()
        )

    def put(self, payload: str, *, urgent: bool = False) -> None:
        if urgent:
            self.urgent.put_nowait(payload)
        else:
            if OUTBOX_LIMIT > 0 and self.bulk.qsize() >= OUTBOX_LIMIT:
                self.bulk.get_nowait()
            self.bulk.put_nowait(payload)
        self._ready.set()

    def abandon(self, request_id: str) -> None:
        self._abandoned[request_id] = None
        while len(self._abandoned) > ABANDONED_MEMORY:
            self._abandoned.popitem(last=False)

    def sent(self, payload: str) -> None:
        """payload, held in inflight since next_payload gave it out, went out."""
        self.inflight = None
        kind = _payload_kind(payload)
        if kind in PACED_KINDS:
            self._last_sent[kind] = time.monotonic()

    def _not_before(self, payload: str) -> float:
        """Monotonic time payload may go out: the relay silently drops an
        activity, intent or plan sent within 0.5 s of the previous one of its
        kind, so those are spaced SEND_SPACING apart (a reconnect's backlog
        then arrives whole instead of mostly dropped)."""
        kind = _payload_kind(payload)
        if kind not in PACED_KINDS:
            return 0.0
        last = self._last_sent.get(kind)
        return 0.0 if last is None else last + SEND_SPACING

    def _is_stale(self, payload: str) -> bool:
        """An edit_check whose hook already gave up: sending it late would
        still queue us behind (or claim) a file teammates wait for."""
        if _payload_kind(payload) != "edit_check":
            return False
        try:
            request_id = json.loads(payload).get("request_id")
        except (ValueError, AttributeError):
            return False
        return isinstance(request_id, str) and request_id in self._abandoned

    async def next_payload(self) -> str:
        """Next payload to send: any retained in-flight one, then priority, then bulk.

        A queue whose head is not due yet (SEND_SPACING) is skipped until it
        is, keeping each queue's order. The ready event is cleared before the
        queues are polled so a put landing during the poll either shows up in
        the poll or leaves the event set.
        """
        while True:
            if self.inflight is not None:
                return self.inflight
            self._ready.clear()
            now = time.monotonic()
            wake: Optional[float] = None
            for queue in (self.urgent, self.bulk):
                while not queue.empty():
                    head = _peek(queue)
                    if head is not None and self._is_stale(head):
                        queue.get_nowait()
                        continue
                    due = self._not_before(head) if head is not None else 0.0
                    if due > now:
                        wake = due if wake is None else min(wake, due)
                        break
                    return queue.get_nowait()
            if wake is None:
                await self._ready.wait()
            else:
                try:
                    await asyncio.wait_for(self._ready.wait(), timeout=wake - now)
                except asyncio.TimeoutError:
                    pass


def _payload_kind(payload: str) -> str:
    """The "type" of a frame we serialised (pydantic writes it first)."""
    prefix = '{"type":"'
    if payload.startswith(prefix):
        end = payload.find('"', len(prefix))
        if end > 0:
            return payload[len(prefix) : end]
    try:
        kind = json.loads(payload).get("type")
    except (ValueError, AttributeError):
        return ""
    return kind if isinstance(kind, str) else ""


def _peek(queue: asyncio.Queue[str]) -> Optional[str]:
    """The next item of queue without taking it (None if it cannot tell)."""
    items = getattr(queue, "_queue", None)
    try:
        return items[0] if items else None
    except (TypeError, IndexError, KeyError):
        return None
