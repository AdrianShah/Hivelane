"""Regression tests for judging line ranges in bounded time: FileTouch.ranges_time
merges the requester's ranges once instead of once per seen range, and a
throttled edit check does not trigger a sweep of the room's file queues."""

from __future__ import annotations

import random
from collections.abc import Iterator
from typing import Any, Optional

import pytest
from fastapi.testclient import TestClient

from server import main, room as room_module
from server.limits import TokenBucket
from server.main import app
from server.models import PROTOCOL_VERSION
from server.room import FileTouch
from server.room_manager import RoomManager
from server.store import MemoryRoomStore

FILE = "src/f000.py"


def _touch(range_seen: list[tuple[int, int, float]]) -> FileTouch:
    return FileTouch(
        user_id="holder",
        file_path=FILE,
        diff="",
        prompt=None,
        timestamp=1000.0,
        line_ranges=[(a, b) for a, b, _ in range_seen],
        range_seen=range_seen,
    )


def _brute_ranges_time(touch: FileTouch, ranges: list[tuple[int, int]], proximity: int) -> Optional[float]:
    def near(a: int, b: int, c: int, d: int) -> bool:
        a, b = min(a, b), max(a, b)
        c, d = min(c, d), max(c, d)
        return a <= d + proximity and c <= b + proximity

    times = [seen for s, e, seen in touch.range_seen if any(near(s, e, x, y) for x, y in ranges)]
    return max(times) if times else None


def test_ranges_time_matches_the_brute_force_answer() -> None:
    rng = random.Random(3)
    for _ in range(3000):
        seen = [
            (rng.randint(1, 200), rng.randint(1, 200), float(rng.randint(900, 1000))) for _ in range(rng.randint(1, 6))
        ]
        ranges = [(rng.randint(1, 200), rng.randint(1, 200)) for _ in range(rng.randint(1, 6))]
        proximity = rng.choice([0, 1, 10])
        touch = _touch(seen)
        assert touch.ranges_time(ranges, proximity) == _brute_ranges_time(touch, ranges, proximity), (
            seen,
            ranges,
            proximity,
        )


def test_ranges_time_merges_the_requester_ranges_a_bounded_number_of_times(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 256 seen ranges against 256 requester ranges (the per-message caps):
    # merging the requester's list once per seen range made one touch cost
    # 257 sorts, and the queue sweep repeats that for every file and touch.
    seen = [(1 + 30 * i, 1 + 30 * i, 900.0 + i) for i in range(256)]
    ranges = [(1 + 30 * i, 1 + 30 * i) for i in range(256)]
    touch = _touch(seen)

    calls = 0
    real = room_module._merged_ranges

    def counting(xs: list[tuple[int, int]]) -> list[tuple[int, int]]:
        nonlocal calls
        calls += 1
        return real(xs)

    monkeypatch.setattr(room_module, "_merged_ranges", counting)
    assert touch.ranges_time(ranges, 10) == 900.0 + 255
    assert calls <= 4


# --- a throttled edit check does not sweep the queues ---------------------------------------------


@pytest.fixture
def relay(monkeypatch: pytest.MonkeyPatch) -> Iterator[RoomManager]:
    manager = RoomManager(store=MemoryRoomStore())
    monkeypatch.setattr(main, "room_manager", manager)
    yield manager


def _next_event(socket: Any, type_name: str, frames: int = 30) -> dict:
    for _ in range(frames):
        frame = socket.receive_json()
        events = frame["events"] if frame.get("type") == "hivelane_feed" else [frame]
        for event in events:
            if event.get("type") == type_name:
                return event
    raise AssertionError(f"never received {type_name}")


def test_a_throttled_edit_check_does_not_sweep_the_file_queues(relay: RoomManager) -> None:
    client = TestClient(app)
    room_id = client.post("/rooms").json()["room_id"]
    with client.websocket_connect(f"/ws/{room_id}") as sam:
        sam.send_json({"type": "join", "name": "sam", "agent": "cursor", "protocol_version": PROTOCOL_VERSION})
        sam.send_json({"type": "edit_check", "request_id": "r0", "file_path": "a.py"})
        _next_event(sam, "edit_check_response")
        room = relay.live(room_id)
        assert room is not None

        sweeps = 0
        real_tick = room.tick_file_queues

        async def counting_tick(now: Optional[float] = None) -> None:
            nonlocal sweeps
            sweeps += 1
            await real_tick(now)

        room.tick_file_queues = counting_tick  # type: ignore[method-assign]
        room._edit_check_quotas["sam"] = TokenBucket(rate_per_minute=1)
        room._edit_check_quotas["sam"].take()
        sam.send_json({"type": "edit_check", "request_id": "r1", "file_path": "a.py"})
        reply = _next_event(sam, "edit_check_response")
        # Checked before leaving: a departure sweeps the queues on its own.
        assert sweeps == 0
    assert (reply["request_id"], reply["decision"]) == ("r1", "warn")
