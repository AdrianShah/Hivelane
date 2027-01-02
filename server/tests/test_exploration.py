"""Shared exploration memory, relay side (server/exploration.py): each
member's reads and summaries are kept per repo with a TTL and caps, and every
change is fanned out to members and dashboards."""

from __future__ import annotations

from typing import Any, Optional

import pytest
from fastapi.testclient import TestClient

try:
    from server import exploration
    from server.main import app
    from server.models import (
        EXPLORATION_SUMMARY_CHARS,
        PROTOCOL_VERSION,
        ExplorationReport,
        ExplorationStats,
        ExplorationSummary,
        ExploredPath,
    )
except ImportError:  # Render rootDir=server
    import exploration  # type: ignore[no-redef]
    from main import app  # type: ignore[no-redef]
    from models import (  # type: ignore[no-redef]
        EXPLORATION_SUMMARY_CHARS,
        PROTOCOL_VERSION,
        ExplorationReport,
        ExplorationStats,
        ExplorationSummary,
        ExploredPath,
    )


def _report(
    user: str = "bob", paths: tuple[str, ...] = (), summaries: tuple[tuple[str, str], ...] = (), **extra: Any
) -> ExplorationReport:
    return ExplorationReport(
        user_id=user,
        repo_id=extra.pop("repo_id", "repo"),
        paths=[ExploredPath(path=p, area=p.rsplit("/", 1)[0] if "/" in p else "") for p in paths],
        summaries=[ExplorationSummary(area=a, text=t) for a, t in summaries],
        **extra,
    )


def test_record_merges_stamps_and_returns_only_the_change() -> None:
    store = exploration.ExplorationStore()
    first = store.record(_report(paths=("server/auth/a.py", "server/auth/b.py")), 100.0, "claude-code")
    assert first is not None and not first.full
    assert [p.path for p in first.paths] == ["server/auth/a.py", "server/auth/b.py"]
    assert all(p.at == 100.0 for p in first.paths)
    assert first.agent == "claude-code"

    second = store.record(
        _report(paths=("server/auth/c.py",), summaries=(("server/auth", "tokens live in jwt.py"),)), 110.0
    )
    assert second is not None
    assert [p.path for p in second.paths] == ["server/auth/c.py"]
    assert second.summaries[0].at == 110.0

    (snapshot,) = store.snapshot(120.0)
    assert snapshot.full
    assert {p.path for p in snapshot.paths} == {"server/auth/a.py", "server/auth/b.py", "server/auth/c.py"}
    assert snapshot.summaries[0].text == "tokens live in jwt.py"


def test_an_empty_report_changes_nothing_but_new_stats_do() -> None:
    store = exploration.ExplorationStore()
    assert store.record(_report(), 1.0) is None
    stats = ExplorationStats(notes=2, reads_avoided=1, tokens_saved=800)
    update = store.record(_report(stats=stats), 2.0)
    assert update is not None and update.stats == stats
    # The same counters again: nothing to fan out.
    assert store.record(_report(stats=stats), 3.0) is None


def test_paths_and_summaries_expire_after_the_ttl(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(exploration, "TTL_SECONDS", 60)
    store = exploration.ExplorationStore()
    store.record(_report(paths=("a/old.py",), summaries=(("a", "an old summary of a"),)), 0.0)
    store.record(_report(paths=("a/new.py",)), 50.0)
    (snapshot,) = store.snapshot(100.0)
    assert [p.path for p in snapshot.paths] == ["a/new.py"]
    assert snapshot.summaries == []
    assert store.snapshot(500.0) == []
    assert len(store) == 0


def test_per_member_and_per_room_caps(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(exploration, "MAX_PATHS", 3)
    monkeypatch.setattr(exploration, "MAX_SUMMARIES", 1)
    monkeypatch.setattr(exploration, "MAX_RECORDS", 2)
    store = exploration.ExplorationStore()
    store.record(
        _report(
            paths=tuple(f"d/{i}.py" for i in range(5)), summaries=(("d", "first summary"), ("e", "second summary"))
        ),
        1.0,
    )
    (snapshot,) = store.snapshot(2.0)
    assert [p.path for p in snapshot.paths] == ["d/2.py", "d/3.py", "d/4.py"]
    assert [s.area for s in snapshot.summaries] == ["e"]

    store.record(_report("ana", paths=("x.py",)), 3.0)
    store.record(_report("kai", paths=("y.py",)), 4.0)
    # The least recently updated record (bob's) made room.
    assert sorted(u.user_id for u in store.snapshot(5.0)) == ["ana", "kai"]


def test_cap_report_trims_text_files_and_long_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(exploration.config, "MAX_PATH_CHARS", 20)
    message = ExplorationReport(
        paths=[ExploredPath(path="ok.py"), ExploredPath(path="x" * 30), ExploredPath(path="")],
        summaries=[ExplorationSummary(area="a", text="t" * EXPLORATION_SUMMARY_CHARS, files=["f.py", "y" * 30])],
    )
    exploration.cap_report(message)
    assert [p.path for p in message.paths] == ["ok.py"]
    assert message.summaries[0].files == ["f.py"]


def test_e2e_records_are_kept_as_sent() -> None:
    """The relay keeps hashes and blobs opaque: it never needs to read them."""
    store = exploration.ExplorationStore()
    report = ExplorationReport(
        user_id="bob",
        paths=[ExploredPath(path="h:aaaa", area="h:bbbb")],
        summaries=[ExplorationSummary(area="h:bbbb", text="", files=["h:aaaa"], e2e="blob")],
    )
    update = store.record(report, 1.0)
    assert update is not None
    assert update.paths[0].path == "h:aaaa" and update.paths[0].area == "h:bbbb"
    assert update.summaries[0].e2e == "blob" and update.summaries[0].text == ""


# --- over the wire -------------------------------------------------------------------

MAX_FRAMES = 16


def _ws_join(socket: Any, name: Optional[str], agent: str = "cursor") -> None:
    socket.send_json({"type": "join", "name": name, "agent": agent, "protocol_version": PROTOCOL_VERSION})


def _next_frame(socket: Any, type_name: str) -> dict:
    for _ in range(MAX_FRAMES):
        frame = socket.receive_json()
        if frame.get("type") == type_name:
            return frame
    raise AssertionError(f"never received a top-level {type_name} frame")


def _next_feed_event(socket: Any, type_name: str) -> dict:
    for _ in range(MAX_FRAMES):
        frame = socket.receive_json()
        if frame.get("type") != "hivelane_feed":
            continue
        for event in frame["events"]:
            if event.get("type") == type_name:
                return event
    raise AssertionError(f"never received a {type_name} feed event")


def test_exploration_round_trip_to_members_dashboards_and_joiners() -> None:
    client = TestClient(app)
    room_id = client.post("/rooms").json()["room_id"]

    with client.websocket_connect(f"/ws/{room_id}") as dashboard:
        _ws_join(dashboard, None)
        with client.websocket_connect(f"/ws/{room_id}") as bob:
            _ws_join(bob, "bob", "claude-code")
            with client.websocket_connect(f"/ws/{room_id}") as ana:
                _ws_join(ana, "ana", "codex")
                bob.send_json(
                    {
                        "type": "exploration",
                        "user_id": "spoofed",
                        "repo_id": "repo",
                        "paths": [{"path": "server/auth/a.py", "area": "server/auth"}],
                        "summaries": [{"area": "server/auth", "text": "sessions are in a.py"}],
                        "stats": {"notes": 1, "reads_avoided": 2, "tokens_saved": 900},
                    }
                )
                to_ana = _next_feed_event(ana, "exploration_update")
                to_dashboard = _next_feed_event(dashboard, "exploration_update")

            # A member who joins later gets the record whole.
            with client.websocket_connect(f"/ws/{room_id}") as kai:
                _ws_join(kai, "kai", "cursor")
                caught_up = _next_frame(kai, "exploration_update")

    assert to_ana["user_id"] == "bob" and to_ana["agent"] == "claude-code"
    assert to_ana["paths"][0]["path"] == "server/auth/a.py"
    assert to_ana["paths"][0]["at"] > 0
    assert to_dashboard["stats"] == {"notes": 1, "duplicate_reads": 0, "reads_avoided": 2, "tokens_saved": 900}
    assert caught_up["full"] is True
    assert caught_up["summaries"][0]["text"] == "sessions are in a.py"


def test_an_invalid_exploration_report_is_dropped_quietly() -> None:
    client = TestClient(app)
    room_id = client.post("/rooms").json()["room_id"]
    with client.websocket_connect(f"/ws/{room_id}") as bob:
        _ws_join(bob, "bob")
        bob.send_json({"type": "exploration", "paths": "nope"})
        bob.send_json({"type": "exploration", "paths": [{"path": "ok.py"}]})
        with client.websocket_connect(f"/ws/{room_id}") as kai:
            _ws_join(kai, "kai")
            caught_up = _next_frame(kai, "exploration_update")
    assert [p["path"] for p in caught_up["paths"]] == ["ok.py"]
