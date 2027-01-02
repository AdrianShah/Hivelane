"""Merge order advice on the relay: merge_order_request over a real
WebSocket, from members and dashboards, answered to the requester only,
throttled, filterable by repo, hash-only in e2e rooms, and off with
HIVELANE_MERGE_ORDER=0. Also the new pending fields it reads (base_rev and
per-file base line ranges) as the relay stores and caps them."""

from __future__ import annotations

from typing import Any, Iterator, Optional

import pytest
from fastapi.testclient import TestClient

try:
    from server import merge_order_relay
    from server.main import app
    from server.models import PROTOCOL_VERSION, MergeOrderRequest, PendingChanges, PendingFile
    from server.room import Room
    from server.sanitize import MAX_PENDING_LINE_RANGES, cap_pending
except ImportError:  # Render rootDir=server
    import merge_order_relay  # type: ignore[no-redef]
    from main import app  # type: ignore[no-redef]
    from models import PROTOCOL_VERSION, MergeOrderRequest, PendingChanges, PendingFile  # type: ignore[no-redef]
    from room import Room  # type: ignore[no-redef]
    from sanitize import MAX_PENDING_LINE_RANGES, cap_pending  # type: ignore[no-redef]

ROOM_PY = "server/room.py"
MAX_FRAMES = 32


@pytest.fixture(autouse=True)
def _fresh_throttle() -> Iterator[None]:
    merge_order_relay.reset_throttles()
    yield
    merge_order_relay.reset_throttles()


def _join(socket: Any, name: Optional[str], settings: Optional[dict] = None) -> None:
    frame: dict[str, Any] = {"type": "join", "name": name, "agent": "claude-code", "protocol_version": PROTOCOL_VERSION}
    if settings is not None:
        frame["settings"] = settings
    socket.send_json(frame)


def _next_frame(socket: Any, type_name: str) -> dict:
    for _ in range(MAX_FRAMES):
        frame = socket.receive_json()
        if frame.get("type") == type_name:
            return frame
    raise AssertionError(f"never received a top-level {type_name} frame")


def _next_feed_event(socket: Any, type_name: str) -> dict:
    for _ in range(MAX_FRAMES):
        frame = socket.receive_json()
        if frame.get("type") == type_name:
            return frame
        if frame.get("type") == "hivelane_feed":
            for event in frame["events"]:
                if event.get("type") == type_name:
                    return event
    raise AssertionError(f"never received a {type_name} event")


def _pending(path: str, symbols: list[str], lines: list[list[int]], **extra: Any) -> dict:
    return {
        "type": "pending_changes",
        "repo_id": extra.pop("repo_id", "repo-1"),
        "branch": extra.pop("branch", ""),
        "base": "origin/main",
        "base_rev": extra.pop("base_rev", "abc123"),
        "files": [{"path": path, "symbols": symbols, "since": extra.pop("since", 1.0), "line_ranges": lines}],
        **extra,
    }


def test_members_and_dashboards_get_the_order_and_only_they_get_it() -> None:
    client = TestClient(app)
    room_id = client.post("/rooms").json()["room_id"]
    with client.websocket_connect(f"/ws/{room_id}") as dashboard:
        _join(dashboard, None)
        with client.websocket_connect(f"/ws/{room_id}") as alice, client.websocket_connect(f"/ws/{room_id}") as bob:
            _join(alice, "alice")
            _join(bob, "bob")
            alice.send_json(_pending(ROOM_PY, ["Room.check_edit"], [[100, 160]], branch="feat/alice", since=50.0))
            _next_feed_event(dashboard, "pending_update")
            bob.send_json(_pending(ROOM_PY, ["Room.check_edit"], [[120, 125]], branch="feat/bob", since=10.0))
            stored = _next_feed_event(dashboard, "pending_update")
            assert stored["base_rev"] == "abc123"
            assert stored["files"][0]["line_ranges"] == [[120, 125]]

            bob.send_json({"type": "merge_order_request", "request_id": "q1", "repo_id": "repo-1"})
            answer = _next_frame(bob, "merge_order")

            dashboard.send_json({"type": "merge_order_request", "request_id": "d1"})
            seen = _next_frame(dashboard, "merge_order")

            # alice asked nothing and is told nothing (a ping round-trips
            # behind anything the relay might have queued for her).
            alice.send_json({"type": "merge_order_request", "request_id": "a1", "repo_id": "elsewhere"})
            own = _next_frame(alice, "merge_order")

    assert answer["request_id"] == "q1"
    assert answer["reason"] == ""
    (plan,) = answer["plans"]
    assert plan["repo_id"] == "repo-1"
    assert [s["user_id"] for s in plan["steps"]] == ["alice", "bob"]
    assert [s["branch"] for s in plan["steps"]] == ["feat/alice", "feat/bob"]
    assert plan["steps"][1]["rebase_onto"] == ["alice"]
    assert plan["summary"].startswith(
        "Land alice's branch first; bob then rebases over server/room.py (Room.check_edit)."
    )
    assert plan["pairs"][0]["files"][0]["scope"] == "symbol"
    assert seen["request_id"] == "d1" and seen["plans"] == answer["plans"]
    # A repo nobody reports in has an empty plan, not an error.
    assert own["request_id"] == "a1"
    assert own["plans"][0]["steps"] == []


def test_a_second_request_inside_the_interval_is_answered_rate_limited() -> None:
    client = TestClient(app)
    room_id = client.post("/rooms").json()["room_id"]
    with client.websocket_connect(f"/ws/{room_id}") as dashboard:
        _join(dashboard, None)
        dashboard.send_json({"type": "merge_order_request", "request_id": "1"})
        first = _next_frame(dashboard, "merge_order")
        dashboard.send_json({"type": "merge_order_request", "request_id": "2"})
        second = _next_frame(dashboard, "merge_order")
    assert first["reason"] == "" and first["plans"] == []
    assert (second["request_id"], second["reason"], second["plans"]) == ("2", "rate_limited", [])


def test_a_malformed_request_still_gets_an_answer() -> None:
    client = TestClient(app)
    room_id = client.post("/rooms").json()["room_id"]
    with client.websocket_connect(f"/ws/{room_id}") as dashboard:
        _join(dashboard, None)
        dashboard.send_json({"type": "merge_order_request", "request_id": "x" * 500, "repo_id": "r" * 500})
        answer = _next_frame(dashboard, "merge_order")
    assert answer["reason"] == "invalid"
    assert answer["request_id"] == "x" * merge_order_relay.MAX_REQUEST_ID_CHARS


def test_disabled_on_the_relay(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(merge_order_relay, "ENABLED", False)
    client = TestClient(app)
    room_id = client.post("/rooms").json()["room_id"]
    with client.websocket_connect(f"/ws/{room_id}") as member:
        _join(member, "ada")
        member.send_json({"type": "merge_order_request", "request_id": "r"})
        answer = _next_frame(member, "merge_order")
    assert answer["reason"] == "disabled"


def test_an_e2e_room_answers_in_hashes_and_hands_back_each_members_blob() -> None:
    client = TestClient(app)
    room_id = client.post("/rooms", json={"settings": {"e2e": True}}).json()["room_id"]
    path, symbol = "h:" + "a" * 32, "h:" + "b" * 32
    with client.websocket_connect(f"/ws/{room_id}") as ada, client.websocket_connect(f"/ws/{room_id}") as raj:
        _join(ada, "ada", {"e2e": True})
        _join(raj, "raj", {"e2e": True})
        ada.send_json(
            _pending(path, [symbol], [[1, 90]], base_rev="h:" + "c" * 32, branch="h:" + "d" * 32, e2e="3.ada-blob")
        )
        raj.send_json(
            _pending(path, [symbol], [[3, 4]], base_rev="h:" + "c" * 32, branch="h:" + "e" * 32, e2e="3.raj-blob")
        )
        raj.send_json({"type": "merge_order_request", "request_id": "q"})
        answer = _next_frame(raj, "merge_order")
    (plan,) = answer["plans"]
    assert [s["user_id"] for s in plan["steps"]] == ["ada", "raj"]
    assert [s["e2e"] for s in plan["steps"]] == ["3.ada-blob", "3.raj-blob"]
    assert plan["pairs"][0]["files"][0] == {
        "path": path,
        "scope": "symbol",
        "symbols": [symbol],
        "lines": 0,
        "weight": 1.0,
    }
    assert path in plan["summary"]


def test_reports_are_ordered_per_repo() -> None:
    room = Room()
    for user, repo in (("a", "r1"), ("b", "r1"), ("c", "r2")):
        room.add_member(user, object(), "cursor")
        room.record_pending(
            PendingChanges(user_id=user, repo_id=repo, files=[PendingFile(path="x.py", since=1.0)]), 10.0, "cursor"
        )
    both = merge_order_relay.answer(room, MergeOrderRequest(), 11.0)
    assert [(p.repo_id, len(p.steps), len(p.pairs)) for p in both.plans] == [("r1", 2, 1), ("r2", 1, 0)]
    one = merge_order_relay.answer(room, MergeOrderRequest(repo_id="r2"), 11.0)
    assert [p.repo_id for p in one.plans] == ["r2"]


def test_offline_members_reports_are_still_ordered_and_marked() -> None:
    room = Room()
    socket = object()
    room.add_member("gone", socket, "cursor")
    room.add_member("here", object(), "cursor")
    for user in ("gone", "here"):
        room.record_pending(
            PendingChanges(user_id=user, files=[PendingFile(path="x.py", symbols=["f"], since=1.0)]), 10.0, "cursor"
        )
    room.remove_member("gone", socket)
    plan = merge_order_relay.answer(room, MergeOrderRequest(), 20.0).plans[0]
    assert {s.user_id: s.online for s in plan.steps} == {"gone": False, "here": True}


def test_cap_pending_bounds_line_ranges_and_base_rev() -> None:
    message = PendingChanges(
        base_rev="x" * 1000,
        files=[PendingFile(path="a.py", line_ranges=[(5, 1), (0, 3), *[(i, i + 1) for i in range(1, 200)]])],
    )
    cap_pending(message)
    ranges = message.files[0].line_ranges
    assert len(ranges) == MAX_PENDING_LINE_RANGES
    assert all(0 < start <= end for start, end in ranges)
    assert len(message.base_rev) == 256


def test_line_ranges_count_toward_the_rooms_pending_bytes() -> None:
    room = Room()
    room.add_member("a", object(), "cursor")
    room.record_pending(PendingChanges(user_id="a", files=[PendingFile(path="x.py")]), 1.0)
    bare = room.pending_bytes
    room.record_pending(PendingChanges(user_id="a", files=[PendingFile(path="x.py", line_ranges=[(1, 2)] * 10)]), 2.0)
    assert room.pending_bytes == bare + 160
