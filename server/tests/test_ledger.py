"""Members' outcome ledgers on the relay (server/ledger.py)."""

from __future__ import annotations

import asyncio
from typing import Any

from server import ledger
from server.models import OutcomeLedgerUpdate


class FakeRoom:
    def __init__(self) -> None:
        self.sent: list[tuple[Any, bool]] = []

    def member_agent(self, user_id: str) -> str:
        return "claude-code"

    async def broadcast(self, message: Any, *, spectators_only: bool = False) -> None:
        self.sent.append((message, spectators_only))


def frame(warnings: int, repo: str = "r1") -> dict:
    return {
        "type": "outcome_ledger",
        "repo_id": repo,
        "counts": {"warnings": warnings, "by_scope": [{"scope": "symbol", "issued": warnings}]},
    }


def test_latest_ledger_is_kept_forwarded_to_dashboards_and_caught_up() -> None:
    room = FakeRoom()
    asyncio.run(ledger.handle(room, "ada", frame(3)))
    ((update, spectators_only),) = room.sent
    assert isinstance(update, OutcomeLedgerUpdate) and spectators_only
    assert update.user_id == "ada" and update.counts.warnings == 3
    asyncio.run(ledger.handle(room, "ada", frame(4)))  # too soon: dropped
    assert len(room.sent) == 1
    asyncio.run(ledger.handle(room, "ada", frame(5, repo="r2")))
    assert [u.repo_id for u in ledger.catch_up(room)] == ["r1", "r2"]
    assert ledger.catch_up(FakeRoom()) == []


def test_malformed_and_negative_ledgers_are_dropped() -> None:
    room = FakeRoom()
    asyncio.run(ledger.handle(room, "ada", {"type": "outcome_ledger", "counts": {"warnings": -1}}))
    asyncio.run(ledger.handle(room, "ada", {"type": "outcome_ledger", "counts": {"by_scope": [{"scope": "nope"}]}}))
    assert room.sent == []


def test_ledgers_per_room_are_bounded(monkeypatch: Any) -> None:
    monkeypatch.setattr(ledger, "MAX_LEDGERS_PER_ROOM", 3)
    room = FakeRoom()
    for i in range(5):
        asyncio.run(ledger.handle(room, f"u{i}", frame(1)))
    assert [u.user_id for u in ledger.catch_up(room)] == ["u2", "u3", "u4"]
