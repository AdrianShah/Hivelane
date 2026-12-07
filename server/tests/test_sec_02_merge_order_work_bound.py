"""A merge_order_request over many big offline reports must not stall the
relay's event loop: the plan's work is bounded, runs off the loop, one at a
time per room, and the socket's interval runs from the answer."""

from __future__ import annotations

import asyncio
import random
import time
from typing import Any, Iterator

import pytest

try:
    from server import merge_order, merge_order_relay
    from server.models import PendingChanges, PendingFile
    from server.room import Room
    from server.sanitize import cap_pending
except ImportError:  # Render rootDir=server
    import merge_order  # type: ignore[no-redef]
    import merge_order_relay  # type: ignore[no-redef]
    from models import PendingChanges, PendingFile  # type: ignore[no-redef]
    from room import Room  # type: ignore[no-redef]
    from sanitize import cap_pending  # type: ignore[no-redef]

MEMBERS = 64
FILES = 200
RANGES = 32


@pytest.fixture(autouse=True)
def _fresh_throttle() -> Iterator[None]:
    merge_order_relay.reset_throttles()
    yield
    merge_order_relay.reset_throttles()


class _Socket:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send_json(self, data: dict) -> None:
        self.sent.append(data)


def _crowded_room() -> Room:
    """64 offline members, each with 200 shared files of 32 disjoint ranges
    on the same base (what one anonymous caller can leave behind)."""
    room = Room()
    ranges = [(1 + 3 * k, 1 + 3 * k) for k in range(RANGES)]
    files = [PendingFile(path=f"f{i:03d}", line_ranges=ranges, since=1.0) for i in range(FILES)]
    for m in range(MEMBERS):
        user, socket = f"u{m:02d}", object()
        room.add_member(user, socket, "cursor")
        message = PendingChanges(user_id=user, repo_id="r0", base_rev="b", files=files)
        cap_pending(message)
        room.record_pending(message, 10.0 + m, "cursor")
        room.remove_member(user, socket)
    return room


def test_lines_overlap_matches_the_pairwise_definition() -> None:
    rng = random.Random(2)

    def brute(a: Any, b: Any, proximity: int) -> Any:
        shared, near = 0, False
        for a0, a1 in a:
            for b0, b1 in b:
                low, high = max(a0, b0), min(a1, b1)
                if low <= high:
                    shared += high - low + 1
                elif low - high <= proximity:
                    near = True
        return shared or (1 if near else None)

    for _ in range(2000):
        a = merge_order._merged((s, s + rng.randint(0, 4)) for s in rng.sample(range(1, 80), rng.randint(1, 8)))
        b = merge_order._merged((s, s + rng.randint(0, 4)) for s in rng.sample(range(1, 80), rng.randint(1, 8)))
        for proximity in (0, 1):
            assert merge_order.lines_overlap(a, b, proximity) == brute(a, b, proximity)


def test_a_plan_over_a_crowded_room_is_bounded_and_off_the_event_loop() -> None:
    room = _crowded_room()
    asker = _Socket()

    async def scenario() -> tuple[float, float]:
        stall = 0.0
        done = asyncio.Event()

        async def heartbeat() -> None:
            nonlocal stall
            while not done.is_set():
                before = time.perf_counter()
                await asyncio.sleep(0.01)
                stall = max(stall, time.perf_counter() - before)

        beat = asyncio.create_task(heartbeat())
        await asyncio.sleep(0)
        start = time.perf_counter()
        await merge_order_relay.handle_request(room, asker, {"type": "merge_order_request", "request_id": "q"})
        took = time.perf_counter() - start
        done.set()
        await beat
        return took, stall

    took, stall = asyncio.run(scenario())
    assert took < 5.0
    assert stall < 0.5
    (reply,) = asker.sent
    (plan,) = reply["plans"]
    assert len(plan["steps"]) == MEMBERS
    skipped = [s for s in plan["steps"] if "comparison budget" in s["reason"]]
    assert skipped and len(plan["steps"]) - len(skipped) >= 2
    # The interval starts when the answer is sent, however long it took.
    assert not merge_order_relay.request_throttle.allow(asker)


def test_the_comparison_budget_is_shared_across_repos() -> None:
    files = [PendingFile(path=f"f{i}", since=1.0) for i in range(10)]
    updates = [
        update
        for repo in ("r1", "r2")
        for update in (
            Room().record_pending(PendingChanges(user_id=u, repo_id=repo, files=files), 1.0) for u in ("a", "b", "c")
        )
    ]
    # r1 takes 3 pairs x 10 files = 30; r2 has 5 left: only its first member.
    plans = merge_order.plan_room(updates, budget=35)
    assert [len(p.pairs) for p in plans] == [3, 0]
    assert sum("comparison budget" in s.reason for s in plans[1].steps) == 2


def test_a_second_request_while_the_room_is_planning_is_rate_limited() -> None:
    room = _crowded_room()
    first, second = _Socket(), _Socket()

    async def scenario() -> None:
        request = {"type": "merge_order_request", "request_id": "q"}
        await asyncio.gather(
            merge_order_relay.handle_request(room, first, request),
            merge_order_relay.handle_request(room, second, request),
        )

    asyncio.run(scenario())
    assert first.sent[0]["plans"]
    assert second.sent[0]["reason"] == "rate_limited"
