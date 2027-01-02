"""An owner's approval binds only the name the owner saw.

A joiner approved under one name whose name is then taken gets name_rejected
and may join again on the same socket. Under another name that join must be
queued for approval again, not admitted (and name-bound) on the earlier
approval. And an approval never binds a name another remembered grant uses,
so an approved code-only joiner cannot leave the real holder unbound."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any, Optional

import pytest
from fastapi.testclient import TestClient

try:
    from server import main, room_routes
    from server.main import app
    from server.models import PROTOCOL_VERSION
    from server.room import Room
    from server.room_manager import RoomManager
    from server.store import MemoryRoomStore
except ImportError:  # Render rootDir=server
    import main  # type: ignore[no-redef]
    import room_routes  # type: ignore[no-redef]
    from main import app  # type: ignore[no-redef]
    from models import PROTOCOL_VERSION  # type: ignore[no-redef]
    from room import Room  # type: ignore[no-redef]
    from room_manager import RoomManager  # type: ignore[no-redef]
    from store import MemoryRoomStore  # type: ignore[no-redef]

pytestmark = pytest.mark.invite_links

MAX_FRAMES = 40


@pytest.fixture
def relay(monkeypatch: pytest.MonkeyPatch) -> Iterator[RoomManager]:
    manager = RoomManager(store=MemoryRoomStore())
    monkeypatch.setattr(main, "room_manager", manager)
    monkeypatch.setattr(room_routes, "INVITE_LINKS", True)
    yield manager


def _create(client: TestClient) -> tuple[str, str, str]:
    body = client.post("/rooms").json()
    return body["room_id"], body["owner_token"], body["invite_secret"]


def _join(socket: Any, name: Optional[str], **secrets: Optional[str]) -> None:
    frame: dict[str, Any] = {
        "type": "join",
        "name": name,
        "agent": "claude-code",
        "protocol_version": PROTOCOL_VERSION,
    }
    frame.update({k: v for k, v in secrets.items() if v is not None})
    socket.send_json(frame)


def _next(socket: Any, type_name: str) -> dict:
    for _ in range(MAX_FRAMES):
        frame = socket.receive_json()
        events = frame["events"] if frame.get("type") == "hivelane_feed" else [frame]
        for event in events:
            if event.get("type") == type_name:
                return event
    raise AssertionError(f"never received {type_name}")


def _admitted(socket: Any) -> bool:
    socket.send_json({"type": "edit_check", "request_id": "probe", "file_path": "x.py"})
    return _next(socket, "edit_check_response")["request_id"] == "probe"


def _approve(owner: Any, name: str) -> None:
    request = _next(owner, "join_request")
    assert request["name"] == name
    owner.send_json({"type": "join_decision", "request_id": request["request_id"], "approve": True})


def _remember_alice(client: TestClient, room_id: str, invite: str) -> None:
    with client.websocket_connect(f"/ws/{room_id}") as alice:
        _join(alice, "alice", invite_secret=invite)
        assert _next(alice, "member_token")
        assert _admitted(alice)


def _room(relay: RoomManager, room_id: str) -> Room:
    room = relay.get(room_id)
    assert room is not None
    return room


def test_an_approval_does_not_carry_over_to_another_name(relay: RoomManager) -> None:
    client = TestClient(app)
    room_id, token, invite = _create(client)
    _remember_alice(client, room_id, invite)

    with client.websocket_connect(f"/ws/{room_id}") as owner:
        _join(owner, None, owner_token=token)
        with client.websocket_connect(f"/ws/{room_id}") as joiner:
            _join(joiner, "throwaway")
            assert joiner.receive_json()["type"] == "join_pending"
            request = _next(owner, "join_request")
            assert request["name"] == "throwaway"
            with client.websocket_connect(f"/ws/{room_id}") as squatter:
                # Someone else takes the name while the joiner waits.
                _join(squatter, "throwaway", invite_secret=invite)
                assert _admitted(squatter)
                owner.send_json(
                    {
                        "type": "join_decision",
                        "request_id": request["request_id"],
                        "approve": True,
                    }
                )
                assert joiner.receive_json() == {
                    "type": "name_rejected",
                    "reason": "Name taken",
                }

                # Same socket, another name: the owner must be asked again.
                _join(joiner, "alice")
                assert joiner.receive_json()["type"] == "join_pending"
                assert _next(owner, "join_request")["name"] == "alice"
                assert not _room(relay, room_id).is_taken("alice")


def test_an_approval_does_not_bind_a_name_another_grant_holds(
    relay: RoomManager,
) -> None:
    client = TestClient(app)
    room_id, token, invite = _create(client)
    _remember_alice(client, room_id, invite)

    with client.websocket_connect(f"/ws/{room_id}") as owner:
        _join(owner, None, owner_token=token)
        with client.websocket_connect(f"/ws/{room_id}") as impostor:
            _join(impostor, "alice")
            assert impostor.receive_json()["type"] == "join_pending"
            _approve(owner, "alice")
            assert _next(impostor, "join_resolved")["outcome"] == "approved"
            assert _admitted(impostor)
            assert not _room(relay, room_id).is_name_bound("alice")
