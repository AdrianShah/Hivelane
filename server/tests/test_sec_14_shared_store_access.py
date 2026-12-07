"""Several relay instances share one room store (Redis in production), each
with its own in-memory Room copy. An invite rotation or member revocation made
on one instance must take effect on the others, and a stale copy's later save
must never write the old invite or a revoked grant back."""

from __future__ import annotations

try:
    from server.room import hash_owner_token, new_invite_secret, new_owner_token
    from server.room_manager import RoomManager
    from server.store import MemoryRoomStore
except ImportError:  # Render rootDir=server
    from room import hash_owner_token, new_invite_secret, new_owner_token  # type: ignore[no-redef]
    from room_manager import RoomManager  # type: ignore[no-redef]
    from store import MemoryRoomStore  # type: ignore[no-redef]


def _owned_room(store: MemoryRoomStore) -> tuple[RoomManager, str, str, str]:
    """Instance A creates a room as POST /rooms does: (A, code, owner, invite)."""
    first = RoomManager(store=store)
    room_id = first.create_room()
    room = first.get(room_id)
    assert room is not None
    owner, invite = new_owner_token(), new_invite_secret()
    room.set_owner_hash(hash_owner_token(owner))
    room.set_invite_secret(invite, owner)
    first.save_access(room_id, room)
    return first, room_id, owner, invite


def test_rotation_on_another_instance_reaches_the_owning_one() -> None:
    store = MemoryRoomStore()
    a, room_id, owner, old_invite = _owned_room(store)
    b = RoomManager(store=store)

    # The owner's HTTP rotate lands on instance B.
    b_room = b.get(room_id)
    assert b_room is not None and b_room.verify_owner_token(owner)
    new_invite = b_room.rotate_invite(owner)
    assert new_invite is not None
    b.save_access(room_id, b_room)

    # The next join for the room reaches A, its lease holder.
    a_room = a.get(room_id)
    assert a_room is not None
    assert not a_room.verify_invite_secret(old_invite)
    assert a_room.verify_invite_secret(new_invite)

    # A admits someone and saves: the rotation must survive.
    a_room.remember_member("sam")
    a.save_access(room_id, a_room)
    fresh = RoomManager(store=store).get(room_id)
    assert fresh is not None
    assert not fresh.verify_invite_secret(old_invite)
    assert fresh.verify_invite_secret(new_invite)


def test_stale_copy_save_does_not_undo_a_rotation() -> None:
    store = MemoryRoomStore()
    a, room_id, owner, old_invite = _owned_room(store)
    a_room = a.get(room_id)
    assert a_room is not None
    b = RoomManager(store=store)
    b_room = b.get(room_id)
    assert b_room is not None
    new_invite = b_room.rotate_invite(owner)
    b.save_access(room_id, b_room)

    # A's copy, loaded before the rotation, saves an admission without
    # looking the room up again (the joiner waited for approval).
    a_room.remember_member("sam")
    a.save_access(room_id, a_room)

    fresh = RoomManager(store=store).get(room_id)
    assert fresh is not None
    assert not fresh.verify_invite_secret(old_invite)
    assert fresh.verify_invite_secret(new_invite)
    assert len(fresh.remembered_members()) == 1


def test_stale_copy_save_does_not_restore_a_revoked_member() -> None:
    store = MemoryRoomStore()
    a, room_id, owner, _ = _owned_room(store)
    a_room = a.get(room_id)
    assert a_room is not None
    member_id, member_token = a_room.remember_member("sam")
    a.save_access(room_id, a_room)

    # Instance B picks up a copy that still holds the grant.
    b = RoomManager(store=store)
    b_room = b.get(room_id)
    assert b_room is not None and b_room.verify_member_token(member_token) == member_id

    # The owner revokes on A.
    assert a_room.revoke_member(member_id) is not None
    a.save_access(room_id, a_room)

    # B's stale copy saves (an HTTP rotate): the grant must stay gone.
    assert b_room.rotate_invite(owner) is not None
    b.save_access(room_id, b_room)

    for manager in (a, b, RoomManager(store=store)):
        room = manager.get(room_id)
        assert room is not None
        assert room.verify_member_token(member_token) is None


def test_stale_copy_save_keeps_owner_names_and_bound_names() -> None:
    store = MemoryRoomStore()
    a, room_id, owner, _ = _owned_room(store)
    a_room = a.get(room_id)
    assert a_room is not None
    b = RoomManager(store=store)
    b_room = b.get(room_id)
    assert b_room is not None

    # B reserves an owner name and issues a grant; A's stale copy then saves.
    assert b_room.reserve_owner_name("ada")
    member_id, _ = b_room.remember_member("sam")
    b.save_access(room_id, b_room)
    a_room.reserve_owner_name("bo")
    a.save_access(room_id, a_room)

    fresh = RoomManager(store=store).get(room_id)
    assert fresh is not None
    assert fresh.is_owner_name("ada") and fresh.is_owner_name("bo")
    assert fresh.grant_bound_name(member_id) == "sam"
