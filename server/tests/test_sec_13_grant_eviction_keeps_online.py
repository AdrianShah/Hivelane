"""The remembered-member cap must not forget a grant a socket is still
connected under: that socket would drop out of room_access and member_revoke
could no longer remove it."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any, Optional

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

try:
    from server import main, metrics
    from server import access
    from server.main import app
    from server.owner_relay import REASON_MEMBER_REVOKED
    from server.ws_frames import WS_CLOSE_JOIN_REFUSED
    from server.models import PROTOCOL_VERSION
    from server.room import Room, hash_owner_token, new_owner_token
    from server.room_manager import RoomManager
    from server.store import MemoryRoomStore
except ImportError:  # Render rootDir=server
    import main  # type: ignore[no-redef]
    import metrics  # type: ignore[no-redef]
    import access  # type: ignore[no-redef]
    from main import app  # type: ignore[no-redef]
    from owner_relay import REASON_MEMBER_REVOKED  # type: ignore[no-redef]
    from ws_frames import WS_CLOSE_JOIN_REFUSED  # type: ignore[no-redef]
    from models import PROTOCOL_VERSION  # type: ignore[no-redef]
    from room import Room, hash_owner_token, new_owner_token  # type: ignore[no-redef]
    from room_manager import RoomManager  # type: ignore[no-redef]
    from store import MemoryRoomStore  # type: ignore[no-redef]

pytestmark = pytest.mark.invite_links

MAX_FRAMES = 30
CAP = 3


@pytest.fixture
def relay(monkeypatch: pytest.MonkeyPatch) -> Iterator[RoomManager]:
    manager = RoomManager(store=MemoryRoomStore())
    monkeypatch.setattr(main, "room_manager", manager)
    monkeypatch.setattr(access, "MAX_REMEMBERED_MEMBERS", CAP)
    metrics.registry.reset()
    yield manager
    metrics.registry.reset()


def _frames(socket: Any) -> Iterator[dict]:
    for _ in range(MAX_FRAMES):
        frame = socket.receive_json()
        if frame.get("type") == "hivelane_feed":
            yield from frame["events"]
        else:
            yield frame


def _next(socket: Any, type_name: str) -> dict:
    for event in _frames(socket):
        if event.get("type") == type_name:
            return event
    raise AssertionError(f"never received {type_name}")


def _join(socket: Any, name: Optional[str], **secrets: str) -> None:
    frame: dict[str, Any] = {"type": "join", "name": name}
    if name is not None:
        frame.update({"agent": "claude-code", "protocol_version": PROTOCOL_VERSION})
    frame.update(secrets)
    socket.send_json(frame)


def _admitted(socket: Any) -> bool:
    socket.send_json({"type": "edit_check", "request_id": "probe", "file_path": "x.py"})
    return _next(socket, "edit_check_response")["request_id"] == "probe"


def test_the_cap_skips_grants_a_socket_is_connected_under() -> None:
    room = Room()
    room.set_owner_hash(hash_owner_token(new_owner_token()))
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(access, "MAX_REMEMBERED_MEMBERS", CAP)
        online_id, online_token = room.remember_member("online", now=0.0)
        room.bind_grant(object(), online_id)  # type: ignore[arg-type]
        for i in range(CAP + 2):
            room.remember_member(f"m{i}", now=float(i + 1))

        members = room.remembered_members()
        assert len(members) == CAP
        assert members[0].member_id == online_id and members[0].online
        assert room.verify_member_token(online_token) == online_id
        assert room.revoke_member(online_id) is not None


def test_an_online_member_whose_grant_aged_past_the_cap_can_still_be_revoked(
    relay: RoomManager,
) -> None:
    client = TestClient(app)
    body = client.post("/rooms").json()
    room_id, token, secret = body["room_id"], body["owner_token"], body["invite_secret"]

    with client.websocket_connect(f"/ws/{room_id}") as mallory:
        _join(mallory, "mallory", invite_secret=secret)
        issued = mallory.receive_json()
        assert issued["type"] == "member_token"
        assert _admitted(mallory)

        # Push CAP newer grants through with short invite-link joins.
        for _ in range(CAP):
            with client.websocket_connect(f"/ws/{room_id}") as other:
                _join(other, None, invite_secret=secret)
                assert other.receive_json()["type"] == "member_token"

        with client.websocket_connect(f"/ws/{room_id}") as owner:
            _join(owner, None, owner_token=token)
            access = _next(owner, "room_access")
            assert issued["member_id"] in {m["member_id"] for m in access["members"]}

            owner.send_json({"type": "member_revoke", "member_id": issued["member_id"]})
            assert _next(mallory, "room_rejected")["reason"] == REASON_MEMBER_REVOKED
            with pytest.raises(WebSocketDisconnect) as closed:
                for _ in range(MAX_FRAMES):
                    mallory.receive_json()
            assert closed.value.code == WS_CLOSE_JOIN_REFUSED
