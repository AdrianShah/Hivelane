"""Members' outcome ledgers, for the dashboard's "Collisions prevented" card.

A daemon labels the warn/block decisions its user received from local git
evidence and votes (hivelane/outcomes.py, docs/outcomes.md) and sends the
counts as ``outcome_ledger``: integers per repo, no paths, symbols, branches
or names. The relay keeps the latest per (member, repo) and forwards each as
``outcome_ledger_update`` to the room's dashboards, which add them up. Daemons
never send one in an e2e room.

In memory only, bounded per room (MAX_LEDGERS_PER_ROOM, oldest dropped), kept
while the room lives, so a dashboard opened later still sees the counts of a
member who has since left.
"""

from __future__ import annotations

import logging
import time
import weakref
from collections import OrderedDict
from typing import Any

from pydantic import ValidationError

try:
    from . import metrics
    from .models import OutcomeLedger, OutcomeLedgerUpdate
except ImportError:  # Render rootDir=server
    if __package__:  # imported as server.*: a real missing dependency
        raise
    import metrics  # type: ignore[no-redef]
    from models import OutcomeLedger, OutcomeLedgerUpdate  # type: ignore[no-redef]

log = logging.getLogger("hivelane.ledger")

MAX_LEDGERS_PER_ROOM = 256
# A daemon sends at most one a minute per repo; anything faster is dropped.
MIN_INTERVAL_SECONDS = 20.0

_boards: "weakref.WeakKeyDictionary[Any, LedgerBoard]" = weakref.WeakKeyDictionary()


class LedgerBoard:
    def __init__(self) -> None:
        self.latest: OrderedDict[tuple[str, str], OutcomeLedgerUpdate] = OrderedDict()

    def record(self, user_id: str, agent: Any, message: OutcomeLedger, now: float) -> OutcomeLedgerUpdate | None:
        key = (user_id, message.repo_id)
        previous = self.latest.get(key)
        if previous is not None and now - previous.timestamp < MIN_INTERVAL_SECONDS:
            return None
        update = OutcomeLedgerUpdate(
            user_id=user_id, agent=agent, repo_id=message.repo_id, timestamp=now, counts=message.counts
        )
        self.latest.pop(key, None)
        self.latest[key] = update
        while len(self.latest) > MAX_LEDGERS_PER_ROOM:
            self.latest.popitem(last=False)
        return update


def board_for(room: Any) -> LedgerBoard:
    board = _boards.get(room)
    if board is None:
        board = _boards[room] = LedgerBoard()
    return board


def catch_up(room: Any) -> list[OutcomeLedgerUpdate]:
    board = _boards.get(room)
    return list(board.latest.values()) if board is not None else []


async def handle(room: Any, user_id: str, raw: dict) -> None:
    try:
        message = OutcomeLedger.model_validate(raw)
    except ValidationError:
        metrics.messages_dropped_total.inc("invalid")
        log.debug("Ignoring malformed outcome_ledger from %s", user_id)
        return
    update = board_for(room).record(user_id, room.member_agent(user_id), message, time.time())
    if update is None:
        log.debug("Rate-limiting outcome_ledger from %s", user_id)
        return
    await room.broadcast(update, spectators_only=True)
