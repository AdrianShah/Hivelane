"""Regression test: merging a touch's line ranges in Room.record_activity is
linear in the number of ranges, so a frame at the activity caps (many files,
many ranges each) cannot stall the shared relay event loop."""

from __future__ import annotations

import time

from server.activity import MAX_RANGES_PER_TOUCH
from server.models import ActivityMessage, FileChange, RoomSettings
from server.room import Room

FILES = 50


def _frame(user: str, ts: float, base: int, ranges: int) -> ActivityMessage:
    return ActivityMessage(
        user_id=user,
        timestamp=ts,
        changes=[
            FileChange(
                file_path=f"src/f{i}.py",
                diff="",
                line_ranges=[(1, base + j) for j in range(ranges)],
            )
            for i in range(FILES)
        ],
    )


def _steady_cost(ranges: int, repeats: int = 7) -> float:
    """Best per-frame record_activity time once every file already holds a
    full set of ranges disjoint from the incoming ones."""
    room = Room(RoomSettings(block_window_seconds=600, warn_window_seconds=3600))
    frames = [_frame("alice", 1000.0 + i, 1000 if i % 2 else 50_000, ranges) for i in range(repeats + 2)]
    room.record_activity(frames[0])
    room.record_activity(frames[1])
    best = float("inf")
    for frame in frames[2:]:
        start = time.perf_counter()
        room.record_activity(frame)
        best = min(best, time.perf_counter() - start)
    return best


def test_range_merge_scales_linearly_at_the_caps() -> None:
    small, large = 32, MAX_RANGES_PER_TOUCH
    ratio = _steady_cost(large) / _steady_cost(small)
    # 8x the ranges: linear merging costs about 8x (less with fixed per-file
    # overhead); the quadratic list scan cost well over 20x.
    assert ratio < 14, f"range merge grew {ratio:.1f}x for {large // small}x the ranges"


def test_merge_keeps_disjoint_ranges_and_collapses_duplicates() -> None:
    room = Room(RoomSettings(block_window_seconds=600, warn_window_seconds=3600))
    room.record_activity(
        ActivityMessage(
            user_id="alice",
            timestamp=1000.0,
            changes=[FileChange(file_path="a.py", diff="", line_ranges=[(1, 2), (5, 6)])],
        )
    )
    room.record_activity(
        ActivityMessage(
            user_id="alice",
            timestamp=1001.0,
            changes=[FileChange(file_path="a.py", diff="", line_ranges=[(5, 6), (9, 9), (9, 9)])],
        )
    )
    touch = room.touches._file_activity["a.py"][("", "alice")]
    assert touch.line_ranges == [(1, 2), (5, 6), (9, 9)]
    assert [seen for _, _, seen in touch.range_seen] == [1000.0, 1001.0, 1001.0]
