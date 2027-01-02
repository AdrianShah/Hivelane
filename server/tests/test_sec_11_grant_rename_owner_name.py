"""A member token used under the owner's name must not bind that name.

Using a member token under a new name renames the grant (display only); the
name it can bind stays the one it was issued under, and names the owner token
has bound are reserved. Otherwise an invite-link member could reconnect twice
under the offline owner's name, have the relay call that name bound to itself,
and leave the real owner unbound."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any, Optional

import pytest
from fastapi.testclient import TestClient

try:
    from server import join_handshake, main
    from server.main import app
    from server.models import PROTOCOL_VERSION, RoomSettings
    from server.room import Room
    from server.room_manager import RoomManager
    from server.store import MemoryRoomStore
except ImportError:  # Render rootDir=server
    import join_handshake  # type: ignore[no-redef]
    import main  # type: ignore[no-redef]
    from main import app  # type: ignore[no-redef]
    from models import PROTOCOL_VERSION, RoomSettings  # type: ignore[no-redef]
    from room import Room  # type: ignore[no-redef]
    from room_manager import RoomManager  # type: ignore[no-redef]
    from store import MemoryRoomStore  # type: ignore[no-redef]

pytestmark = pytest.mark.invite_links


@pytest.fixture
def relay(monkeypatch: pytest.MonkeyPatch) -> Iterator[RoomManager]:
    manager = RoomManager(store=MemoryRoomStore())
    monkeypatch.setattr(main, "room_manager", manager)
    yield manager


def _join(socket: Any, name: str, **secrets: Optional[str]) -> None:
    frame: dict[str, Any] = {
        "type": "join",
        "name": name,
        "agent": "codex",
        "protocol_version": PROTOCOL_VERSION,
    }
    frame.update({k: v for k, v in secrets.items() if v is not None})
    socket.send_json(frame)


def _joined(socket: Any, user_id: str) -> dict:
    for _ in range(50):
        frame = socket.receive_json()
        events = frame.get("events") if frame.get("type") == "hivelane_feed" else [frame]
        for event in events or []:
            if event.get("type") == "user_joined" and event.get("user_id") == user_id:
                return event
    raise AssertionError(f"never saw {user_id} join")


def _member_token(socket: Any) -> str:
    for _ in range(50):
        frame = socket.receive_json()
        if frame.get("type") == "member_token":
            return frame["token"]
    raise AssertionError("never received member_token")


def test_member_token_under_owner_name_never_binds_it(relay: RoomManager) -> None:
    client = TestClient(app)
    body = client.post("/rooms").json()
    room_id, owner_token, invite = body["room_id"], body["owner_token"], body["invite_secret"]

    with client.websocket_connect(f"/ws/{room_id}") as owner:
        _join(owner, "ana", owner_token=owner_token)
        assert _joined(owner, "ana")["name_bound"] is True
        with client.websocket_connect(f"/ws/{room_id}") as eve:
            _join(eve, "eve", invite_secret=invite)
            token = _member_token(eve)

    # The owner is offline; eve reconnects twice under the owner's name.
    for _ in range(2):
        with client.websocket_connect(f"/ws/{room_id}") as eve:
            _join(eve, "ana", member_token=token)
            assert _joined(eve, "ana")["name_bound"] is False

    # The real owner still binds its name.
    with client.websocket_connect(f"/ws/{room_id}") as owner:
        _join(owner, "ana", owner_token=owner_token)
        assert _joined(owner, "ana")["name_bound"] is True


def test_invite_first_claim_of_owner_name_never_binds(relay: RoomManager) -> None:
    client = TestClient(app)
    body = client.post("/rooms").json()
    room_id, owner_token, invite = body["room_id"], body["owner_token"], body["invite_secret"]

    with client.websocket_connect(f"/ws/{room_id}") as owner:
        _join(owner, "ana", owner_token=owner_token)
        assert _joined(owner, "ana")["name_bound"] is True

    # With the owner offline, an invite-link joiner first claims "ana".
    with client.websocket_connect(f"/ws/{room_id}") as eve:
        _join(eve, "ana", invite_secret=invite)
        token = _member_token(eve)
    with client.websocket_connect(f"/ws/{room_id}") as eve:
        _join(eve, "ana", member_token=token)
        assert _joined(eve, "ana")["name_bound"] is False

    with client.websocket_connect(f"/ws/{room_id}") as owner:
        _join(owner, "ana", owner_token=owner_token)
        assert _joined(owner, "ana")["name_bound"] is True


def test_renamed_grant_binds_only_its_issued_name_after_reload() -> None:
    room = Room(RoomSettings())
    room.set_owner_hash("h" * 64)
    room.reserve_owner_name("ana")
    grant, _ = room.remember_member("eve")
    room.rename_member(grant, "ana")

    for current in (room, _reloaded(room)):
        assert not join_handshake.name_binding(current, "ana", is_owner=False, grant=grant, approved=False)
        assert join_handshake.name_binding(current, "ana", is_owner=True, grant=None, approved=False)
        # Back under its issued name, eve's token binds "eve" again.
        assert join_handshake.name_binding(current, "eve", is_owner=False, grant=grant, approved=False)


def _reloaded(room: Room) -> Room:
    copy = Room(RoomSettings())
    copy.load_access(room.access_record())
    return copy
