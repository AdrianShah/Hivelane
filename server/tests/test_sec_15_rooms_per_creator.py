"""One creator cannot hold the relay's whole room budget.

POST /rooms is anonymous. The unclaimed-room TTL evicts a room nobody joined,
but a creator who joins each of its own rooms with the owner_token keeps them
past it, so without a per-creator bound one address could fill
HIVELANE_MAX_ROOMS and every other caller would get 503."""

from __future__ import annotations

import contextlib
import time
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

try:
    from server import config, main, room_manager as room_manager_module
    from server.models import PROTOCOL_VERSION
    from server.room_manager import CreatorRoomLimitError, RoomManager
    from server.store import MemoryRoomStore
except ImportError:  # Render rootDir=server
    import config  # type: ignore[no-redef]
    import main  # type: ignore[no-redef]
    import room_manager as room_manager_module  # type: ignore[no-redef]
    from models import PROTOCOL_VERSION  # type: ignore[no-redef]
    from room_manager import CreatorRoomLimitError, RoomManager  # type: ignore[no-redef]
    from store import MemoryRoomStore  # type: ignore[no-redef]


@pytest.fixture
def relay(monkeypatch: pytest.MonkeyPatch) -> Iterator[RoomManager]:
    manager = RoomManager(store=MemoryRoomStore())
    monkeypatch.setattr(main, "room_manager", manager)
    monkeypatch.setattr(room_manager_module, "MAX_ROOMS", 3)
    monkeypatch.setattr(room_manager_module, "MAX_ROOMS_PER_CREATOR", 2)
    monkeypatch.setattr(room_manager_module, "UNCLAIMED_ROOM_TTL_SECONDS", 0.3)
    yield manager


def _wait_for(predicate: Any, timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("condition never became true")


def _owner_join(socket: Any, name: str, owner_token: str) -> None:
    socket.send_json(
        {
            "type": "join",
            "name": name,
            "agent": "claude-code",
            "protocol_version": PROTOCOL_VERSION,
            "owner_token": owner_token,
        }
    )


def test_joined_rooms_from_one_address_cannot_fill_the_relay(relay: RoomManager) -> None:
    attacker = TestClient(main.app, client=("198.51.100.7", 40000))
    victim = TestClient(main.app, client=("203.0.113.9", 40001))
    with contextlib.ExitStack() as stack:
        held = []
        for index in range(3):
            reply = attacker.post("/rooms")
            if reply.status_code != 200:
                assert index == 2
                assert reply.status_code == 429
                break
            body = reply.json()
            socket = stack.enter_context(attacker.websocket_connect(f"/ws/{body['room_id']}"))
            _owner_join(socket, f"holder{index}", body["owner_token"])
            room_id = body["room_id"]
            _wait_for(lambda: relay.get(room_id).member_count == 1)
            held.append(room_id)
        else:
            pytest.fail("one address created more rooms than its share")

        assert len(held) == 2
        time.sleep(0.6)  # past the unclaimed TTL: the joined rooms stay
        assert all(relay.live(room_id) is not None for room_id in held)

        # Another caller can still create a room.
        assert victim.post("/rooms").status_code == 200


def test_a_creator_gets_its_slot_back_when_a_room_is_evicted(
    relay: RoomManager,
) -> None:
    first = relay.create_room(creator="creator-a")
    relay.create_room(creator="creator-a")
    with pytest.raises(CreatorRoomLimitError):
        relay.create_room(creator="creator-a")

    relay.cleanup_if_empty(first)

    assert relay.live(first) is None
    assert relay.create_room(creator="creator-a")


def test_the_per_creator_limit_waits_for_a_room_cap(relay: RoomManager, monkeypatch: pytest.MonkeyPatch) -> None:
    """A relay with no room cap has no shared budget to hold: it keeps
    accepting rooms from one creator (the creation rate limit still applies)."""
    monkeypatch.setattr(room_manager_module, "MAX_ROOMS", 0)
    for _ in range(3):
        relay.create_room(creator="creator-a")


def test_the_per_creator_limit_is_configurable_and_on_by_default() -> None:
    assert config.load_settings({}).max_rooms_per_creator == 20
    assert config.load_settings({"HIVELANE_MAX_ROOMS_PER_CREATOR": "0"}).max_rooms_per_creator == 0
    assert room_manager_module.MAX_ROOMS_PER_CREATOR == config.MAX_ROOMS_PER_CREATOR
