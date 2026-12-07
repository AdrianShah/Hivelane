"""Room rate-limit keys are bounded: a member cycling client-chosen repo_ids
cannot grow the table without limit, and a dashboard's key goes with it."""

from __future__ import annotations

try:
    from server import room as room_module
    from server.room import Room
except ImportError:  # Render rootDir=server
    import room as room_module  # type: ignore[no-redef]
    from room import Room  # type: ignore[no-redef]


def test_distinct_repo_ids_stay_bounded(monkeypatch) -> None:
    monkeypatch.setattr(room_module, "MAX_RATE_KEYS_PER_ROOM", 50)
    room = Room()
    for i in range(1000):
        assert not room.is_activity_rate_limited("dummy-member", 1.0, channel="intent", scope=f"repo-{i:060d}")
    assert len(room._last_activity_at) <= 50
    # The newest key is still throttled within its interval.
    assert room.is_activity_rate_limited("dummy-member", 1.0, channel="intent", scope=f"repo-{999:060d}")


def test_expired_keys_are_dropped_first(monkeypatch) -> None:
    monkeypatch.setattr(room_module, "MAX_RATE_KEYS_PER_ROOM", 10)
    clock = [100.0]
    monkeypatch.setattr(room_module.time, "monotonic", lambda: clock[0])
    room = Room()
    for i in range(10):
        room.is_activity_rate_limited("dummy-member", 0.5, channel="plan", scope=f"r{i}")
    clock[0] += 1.0
    assert not room.is_activity_rate_limited("dummy-member", 0.5, channel="plan", scope="fresh")
    assert list(room._last_activity_at) == [("dummy-member", "plan", "fresh")]


def test_interval_still_enforced(monkeypatch) -> None:
    clock = [100.0]
    monkeypatch.setattr(room_module.time, "monotonic", lambda: clock[0])
    room = Room()
    assert not room.is_activity_rate_limited("dummy-member", 0.5)
    clock[0] += 0.2
    assert room.is_activity_rate_limited("dummy-member", 0.5)
    clock[0] += 0.4
    assert not room.is_activity_rate_limited("dummy-member", 0.5)


def test_remove_spectator_drops_dashboard_key() -> None:
    room = Room()
    socket = object()
    room.add_spectator(socket)  # type: ignore[arg-type]
    assert not room.is_activity_rate_limited(f"dashboard:{id(socket)}", 1.0, channel="task")
    room.remove_spectator(socket)  # type: ignore[arg-type]
    assert not any(k[0].startswith("dashboard:") for k in room._last_activity_at)
