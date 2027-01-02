"""Retained activity snapshots stay within the room's bounds: coalesced
deferred activity keeps one frame's file and byte caps, and the latest
snapshots kept for catch-up truncate diffs and fit a per-room byte budget."""

from __future__ import annotations

import time

from server import activity, activity_relay, sanitize
from server.models import ActivityMessage, ActivityUpdate, FileChange
from server.room import Room


def _message(prefix: str, files: int, diff_bytes: int) -> ActivityMessage:
    return ActivityMessage(
        user_id="dummy-member",
        repo_id="repo-a",
        prompt="p" * 1000,
        changes=[FileChange(file_path=f"{prefix}/{i}.py", diff="x" * diff_bytes) for i in range(files)],
    )


def test_merged_deferred_activity_keeps_file_cap() -> None:
    merged = _message("f0", sanitize.MAX_FILES, 10)
    for n in range(1, 6):
        merged = activity_relay._merge_deferred(merged, _message(f"f{n}", sanitize.MAX_FILES, 10))
    assert len(merged.changes) == sanitize.MAX_FILES
    # The newest frame's files win.
    assert all(c.file_path.startswith("f5/") for c in merged.changes)


def test_merged_deferred_activity_keeps_frame_byte_cap() -> None:
    merged = _message("f0", 7, 64 * 1024)
    for n in range(1, 20):
        merged = activity_relay._merge_deferred(merged, _message(f"f{n}", 7, 64 * 1024))
    assert len(merged.model_dump_json().encode("utf-8")) <= sanitize.MAX_FRAME_BYTES
    assert merged.changes[-1].file_path == "f19/6.py"


def test_latest_update_diffs_truncated() -> None:
    room = Room()
    update = ActivityUpdate(
        user_id="dummy-member",
        timestamp=time.time(),
        repo_id="repo-a",
        changes=[FileChange(file_path="a.py", diff="x" * (64 * 1024))],
    )
    room.remember_update(update)
    (kept,) = room.latest_updates()
    assert len(kept.changes[0].diff) <= activity.STORED_DIFF_BYTES
    # The broadcast copy is not altered.
    assert len(update.changes[0].diff) == 64 * 1024


def test_latest_updates_bounded_per_room(monkeypatch) -> None:
    monkeypatch.setattr(activity, "MAX_LATEST_UPDATE_BYTES_PER_ROOM", 1024 * 1024)
    room = Room()
    for member in range(20):
        for repo in range(8):
            room.remember_update(
                ActivityUpdate(
                    user_id=f"dummy-{member}",
                    timestamp=time.time(),
                    repo_id=f"repo-{repo}",
                    prompt="p" * 4000,
                    changes=[FileChange(file_path=f"{i}.py", diff="x" * 10240) for i in range(50)],
                )
            )
    kept = room.latest_updates()
    total = sum(len(u.model_dump_json().encode("utf-8")) for u in kept)
    assert total <= 1024 * 1024
    # The most recent snapshot is always kept.
    assert any(u.user_id == "dummy-19" and u.repo_id == "repo-7" for u in kept)
