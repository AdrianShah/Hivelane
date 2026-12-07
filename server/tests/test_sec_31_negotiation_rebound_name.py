"""A negotiation thread must not lend a departed holder's bound name to
whoever re-takes it: the answer carries the answerer's binding, and a
member leaving expires its open threads at once (not at the next sweep)."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest

try:
    from server import negotiation
    from server.models import ActivityMessage, FileChange, RoomSettings
    from server.room import Room
except ImportError:  # Render rootDir=server
    import negotiation  # type: ignore[no-redef]
    from models import ActivityMessage, FileChange, RoomSettings  # type: ignore[no-redef]
    from room import Room  # type: ignore[no-redef]

FILE = "pkg/mod.py"


class FakeSocket:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send_json(self, payload: dict[str, Any]) -> None:
        self.sent.append(payload)


def send(room: Room, socket: FakeSocket, user: str, **frame: Any) -> dict[str, Any]:
    frame.setdefault("request_id", f"r{len(socket.sent)}")
    asyncio.run(negotiation.handle(room, socket, user, {"type": "negotiate", **frame}))  # type: ignore[arg-type]
    [reply] = [f for f in socket.sent if f.get("type") == "negotiate_reply" and f["request_id"] == frame["request_id"]]
    return reply


@pytest.fixture(autouse=True)
def _no_sweeper(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(negotiation, "ensure_sweeper", lambda room: None)


def test_an_unbound_joiner_answering_a_bound_name_is_marked_unbound() -> None:
    room = Room(RoomSettings(block_window_seconds=20, warn_window_seconds=60))
    bob, carol, impostor = FakeSocket(), FakeSocket(), FakeSocket()
    room.add_member("bob", bob, "claude-code")  # type: ignore[arg-type]
    room.add_member("carol", carol, "claude-code")  # type: ignore[arg-type]
    room.set_name_bound("bob", True)
    room.set_name_bound("carol", True)
    room.record_activity(
        ActivityMessage(user_id="carol", timestamp=time.time(), changes=[FileChange(file_path=FILE, diff="@@")])
    )
    asked = send(room, bob, "bob", op="ask", file_path=FILE, text="dummy question")
    assert asked["ok"] and asked["thread"]["to_bound"] is True
    tid = asked["thread"]["thread_id"]

    # The holder leaves and an unbound joiner takes the name before a sweep.
    room.remove_member("carol", carol)  # type: ignore[arg-type]
    room.add_member("carol", impostor, "claude-code")  # type: ignore[arg-type]
    room.set_name_bound("carol", False)

    replied = send(room, impostor, "carol", op="reply", thread_id=tid, text="DUMMY-IMPOSTOR-TEXT")
    assert replied["ok"] and replied["thread"]["to_bound"] is False
    update = [f for f in bob.sent if f.get("type") == "negotiation_update"][-1]["thread"]
    assert update["reply"] == "DUMMY-IMPOSTOR-TEXT" and update["to_bound"] is False


def test_a_genuine_bound_answer_stays_bound() -> None:
    room = Room(RoomSettings(block_window_seconds=20, warn_window_seconds=60))
    bob, carol = FakeSocket(), FakeSocket()
    room.add_member("bob", bob, "claude-code")  # type: ignore[arg-type]
    room.add_member("carol", carol, "claude-code")  # type: ignore[arg-type]
    room.set_name_bound("carol", True)
    room.record_activity(
        ActivityMessage(user_id="carol", timestamp=time.time(), changes=[FileChange(file_path=FILE, diff="@@")])
    )
    tid = send(room, bob, "bob", op="ask", file_path=FILE, text="dummy question")["thread"]["thread_id"]
    replied = send(room, carol, "carol", op="reply", thread_id=tid, text="dummy answer")
    assert replied["ok"] and replied["thread"]["to_bound"] is True


def _next(socket: Any, kind: str) -> dict[str, Any]:
    for _ in range(50):
        frame = socket.receive_json()
        events = frame.get("events") if frame.get("type") == "hivelane_feed" else [frame]
        for event in events or []:
            if event.get("type") == kind:
                return event
    raise AssertionError(f"no {kind}")


def test_a_holder_leaving_expires_its_threads_before_anyone_can_rejoin() -> None:
    from fastapi.testclient import TestClient

    try:
        from server import main
    except ImportError:  # Render rootDir=server
        import main  # type: ignore[no-redef]

    client = TestClient(main.app)
    room_id = client.post("/rooms").json()["room_id"]
    with client.websocket_connect(f"/ws/{room_id}") as bob:
        bob.send_json({"type": "join", "name": "bob", "agent": "codex", "protocol_version": 3})
        with client.websocket_connect(f"/ws/{room_id}") as carol:
            carol.send_json({"type": "join", "name": "carol", "agent": "codex", "protocol_version": 3})
            carol.send_json({"type": "activity", "user_id": "carol", "changes": [{"file_path": FILE, "diff": "@@"}]})
            _next(bob, "activity_update")
            bob.send_json({"type": "negotiate", "request_id": "q1", "op": "ask", "file_path": FILE, "text": "dummy"})
            reply = _next(bob, "negotiate_reply")
            assert reply["ok"], reply
            tid = reply["thread"]["thread_id"]
        # Expired threads are announced before the departure is.
        _next(bob, "user_left")
        room = main.room_manager.live(room_id)
        assert room is not None
        thread = room.negotiations.get(tid)
        assert thread is not None and thread.state == "expired"
