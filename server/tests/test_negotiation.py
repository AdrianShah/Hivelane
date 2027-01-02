"""Agent-to-agent negotiation on the relay (server/negotiation.py): routing to
holders only, the thread states and TTL, rate limits and caps, yielding
through the wait queue, e2e rooms, and the real WebSocket round trip."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest

try:
    from server import negotiation
    from server.models import ActivityMessage, FileChange, RoomSettings
    from server.negotiation import NegotiationBoard, NegotiationError
    from server.room import Room
except ImportError:  # Render rootDir=server
    import negotiation  # type: ignore[no-redef]
    from models import ActivityMessage, FileChange, RoomSettings  # type: ignore[no-redef]
    from negotiation import NegotiationBoard, NegotiationError  # type: ignore[no-redef]
    from room import Room  # type: ignore[no-redef]

FILE = "net/client.py"


class FakeSocket:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send_json(self, payload: dict[str, Any]) -> None:
        self.sent.append(payload)

    def of_type(self, kind: str) -> list[dict[str, Any]]:
        return [frame for frame in self.sent if frame.get("type") == kind]


def make_room(*names: str, e2e: bool = False) -> tuple[Room, dict[str, FakeSocket]]:
    room = Room(RoomSettings(block_window_seconds=20, warn_window_seconds=60, e2e=e2e))
    sockets = {}
    for name in names:
        sockets[name] = FakeSocket()
        room.add_member(name, sockets[name], "codex" if name == "ana" else "claude-code")  # type: ignore[arg-type]
    return room, sockets


def touch(room: Room, user: str, path: str = FILE, at: float | None = None, symbols: list[str] | None = None) -> None:
    room.record_activity(
        ActivityMessage(
            user_id=user,
            timestamp=time.time() if at is None else at,
            changes=[FileChange(file_path=path, diff="@@", symbols=symbols or [])],
        )
    )


def send(room: Room, sockets: dict[str, FakeSocket], user: str, **frame: Any) -> dict[str, Any]:
    frame.setdefault("request_id", f"r{len(sockets[user].sent)}")
    asyncio.run(negotiation.handle(room, sockets[user], user, {"type": "negotiate", **frame}))  # type: ignore[arg-type]
    [reply] = [f for f in sockets[user].of_type("negotiate_reply") if f["request_id"] == frame["request_id"]]
    return reply


def ask(room: Room, sockets: dict[str, FakeSocket], user: str = "ben", **frame: Any) -> dict[str, Any]:
    frame.setdefault("file_path", FILE)
    frame.setdefault("text", "I need a timeout parameter added to connect()")
    return send(room, sockets, user, op="ask", **frame)


@pytest.fixture(autouse=True)
def _no_sweeper(monkeypatch: pytest.MonkeyPatch) -> None:
    # The periodic sweep would outlive each asyncio.run; tests sweep themselves.
    monkeypatch.setattr(negotiation, "ensure_sweeper", lambda room: None)


# --- routing -----------------------------------------------------------------------


def test_an_ask_reaches_the_holder_only() -> None:
    room, sockets = make_room("ana", "ben", "cy")
    touch(room, "ana", symbols=["connect"])
    reply = ask(room, sockets, symbols=["connect"])
    assert reply["ok"], reply
    thread = reply["thread"]
    assert (thread["from_user"], thread["to_user"], thread["state"]) == ("ben", "ana", "open")
    assert thread["from_agent"] == "claude-code" and thread["to_agent"] == "codex"
    assert thread["symbols"] == ["connect"]
    assert thread["expires_at"] - thread["created_at"] == pytest.approx(negotiation.TTL_SECONDS)
    [update] = sockets["ana"].of_type("negotiation_update")
    assert update["thread"]["text"] == "I need a timeout parameter added to connect()"
    assert not sockets["cy"].of_type("negotiation_update")
    # The asker hears by its reply, not a second copy.
    assert not sockets["ben"].of_type("negotiation_update")


def test_nobody_to_ask_and_naming_someone_who_does_not_hold_the_file() -> None:
    room, sockets = make_room("ana", "ben", "cy")
    assert ask(room, sockets)["reason"] == "no_holder"
    touch(room, "ana")
    refused = ask(room, sockets, to_user_id="cy")
    assert (refused["ok"], refused["reason"], refused["holders"]) == (False, "not_holder", ["ana"])
    assert ask(room, sockets, to_user_id="ben")["reason"] == "self"
    # The sender's own lanes are never picked.
    assert ask(room, sockets, own_names=["ana"])["reason"] == "no_holder"


def test_the_most_recent_holder_is_asked_by_default() -> None:
    room, sockets = make_room("ana", "ben", "cy")
    now = time.time()
    touch(room, "ana", at=now - 10)
    touch(room, "cy", at=now - 2)
    assert ask(room, sockets)["thread"]["to_user"] == "cy"
    assert ask(room, sockets, to_user_id="ana")["thread"]["to_user"] == "ana"


def test_a_task_claimer_and_unpushed_work_count_as_holders() -> None:
    room, sockets = make_room("ana", "ben")
    room.tasks.create("ana", time.time(), title="x", files=[FILE], claim=True)
    assert ask(room, sockets)["thread"]["to_user"] == "ana"


# --- answering ---------------------------------------------------------------------


def test_reply_answers_and_only_the_holder_may() -> None:
    room, sockets = make_room("ana", "ben", "cy")
    touch(room, "ana")
    tid = ask(room, sockets)["thread"]["thread_id"]
    assert send(room, sockets, "cy", op="reply", thread_id=tid, text="no")["reason"] == "not_party"
    assert send(room, sockets, "ben", op="reply", thread_id=tid, text="x")["reason"] == "not_party"
    answered = send(room, sockets, "ana", op="reply", thread_id=tid, text="done, pushed in 5 min")
    assert answered["ok"]
    thread = answered["thread"]
    assert (thread["state"], thread["outcome"], thread["reply"]) == ("answered", "replied", "done, pushed in 5 min")
    assert sockets["ben"].of_type("negotiation_update")[-1]["thread"]["state"] == "answered"
    assert send(room, sockets, "ana", op="reply", thread_id=tid, text="again")["reason"] == "closed"
    assert send(room, sockets, "ana", op="reply", thread_id="nope", text="x")["reason"] == "not_found"


def test_yield_lets_the_asker_through_the_holder_only() -> None:
    room, sockets = make_room("ana", "ben", "cy")
    touch(room, "ana")
    now = time.time()
    assert room.evaluate_edit("ben", FILE, now).decision == "block"
    tid = ask(room, sockets)["thread"]["thread_id"]
    yielded = send(room, sockets, "ana", op="yield", thread_id=tid)
    assert yielded["ok"] and yielded["thread"]["outcome"] == "yielded"
    assert room.evaluate_edit("ben", FILE, time.time()).decision == "warn"
    # Nobody else is let through ana's touch.
    assert room.evaluate_edit("cy", FILE, time.time()).decision == "block"
    # ben was queued and, nobody else holding the file, released to it.
    assert sockets["ben"].of_type("file_released")


def test_yield_never_overrides_a_third_holder() -> None:
    room, sockets = make_room("ana", "ben", "cy")
    touch(room, "ana")
    touch(room, "cy")
    tid = ask(room, sockets, to_user_id="ana")["thread"]["thread_id"]
    send(room, sockets, "ana", op="yield", thread_id=tid)
    verdict = room.evaluate_edit("ben", FILE, time.time())
    assert verdict.decision == "block" and [t.user_id for t in verdict.peers] == ["cy"]
    assert not sockets["ben"].of_type("file_released")
    assert room.file_queues.position(("", FILE), "ben") == 1


def test_cancel_by_the_asker() -> None:
    room, sockets = make_room("ana", "ben")
    touch(room, "ana")
    tid = ask(room, sockets)["thread"]["thread_id"]
    assert send(room, sockets, "ana", op="cancel", thread_id=tid)["reason"] == "not_party"
    cancelled = send(room, sockets, "ben", op="cancel", thread_id=tid)
    assert cancelled["thread"]["state"] == "cancelled"
    assert sockets["ana"].of_type("negotiation_update")[-1]["thread"]["state"] == "cancelled"


def test_list_shows_the_senders_threads() -> None:
    room, sockets = make_room("ana", "ben", "cy")
    touch(room, "ana")
    ask(room, sockets)
    assert len(send(room, sockets, "ana", op="list")["threads"]) == 1
    assert len(send(room, sockets, "ben", op="list")["threads"]) == 1
    assert send(room, sockets, "cy", op="list")["threads"] == []


# --- state, TTL, limits -------------------------------------------------------------


def test_open_threads_expire_and_closed_ones_are_forgotten() -> None:
    board = NegotiationBoard(ttl=60)
    thread = board.ask(
        "ben", "codex", "ana", "cursor", 1000.0, repo_id="", file_path=FILE, symbols=[], text="hi", e2e=""
    )
    assert board.sweep(1059.0, lambda user: True) == []
    [expired] = board.sweep(1060.0, lambda user: True)
    assert expired.thread_id == thread.thread_id and expired.state == "expired"
    assert board.get(thread.thread_id) is not None
    board.sweep(1121.0, lambda user: True)
    assert board.get(thread.thread_id) is None


def test_a_party_leaving_expires_the_thread() -> None:
    room, sockets = make_room("ana", "ben")
    touch(room, "ana")
    tid = ask(room, sockets)["thread"]["thread_id"]
    room.remove_member("ana")
    asyncio.run(negotiation.sweep(room))
    assert room.negotiations.get(tid).state == "expired"  # type: ignore[union-attr]
    assert sockets["ben"].of_type("negotiation_update")[-1]["thread"]["state"] == "expired"


def test_rate_limits_duplicates_and_inbox_bounds() -> None:
    clock = [0.0]
    board = NegotiationBoard(asks_per_minute=3, clock=lambda: clock[0])

    def ask_(asker: str, holder: str, path: str) -> Any:
        return board.ask(asker, "codex", holder, "codex", 1.0, repo_id="", file_path=path, symbols=[], text="x", e2e="")

    ask_("ben", "ana", "a.py")
    with pytest.raises(NegotiationError, match="duplicate"):
        ask_("ben", "ana", "a.py")
    ask_("ben", "ana", "b.py")
    ask_("ben", "ana", "c.py")
    with pytest.raises(NegotiationError, match="rate_limited"):
        ask_("ben", "ana", "d.py")
    clock[0] = 60.0
    ask_("ben", "ana", "d.py")
    with pytest.raises(NegotiationError, match="limit"):  # MAX_OPEN_PER_ASKER
        ask_("ben", "ana", "e.py")
    for index in range(negotiation.MAX_OPEN_PER_HOLDER - 4):
        board.ask(f"u{index}", "codex", "ana", "codex", 1.0, repo_id="", file_path="x", symbols=[], text="x", e2e="")
    with pytest.raises(NegotiationError, match="limit"):  # MAX_OPEN_PER_HOLDER
        board.ask("zed", "codex", "ana", "codex", 1.0, repo_id="", file_path="x", symbols=[], text="x", e2e="")


def test_text_and_symbols_are_cleaned_and_capped() -> None:
    board = NegotiationBoard()
    thread = board.ask(
        "ben",
        "codex",
        "ana",
        "codex",
        1.0,
        repo_id="",
        file_path=FILE,
        symbols=[f"s{i}" for i in range(20)] + ["x" * 500],
        text="line one\n\x1b[31mred‮  " + "y" * 900,
        e2e="",
    )
    assert len(thread.symbols) == negotiation.MAX_SYMBOLS
    assert "\n" not in thread.text and "\x1b" not in thread.text and "‮" not in thread.text
    assert len(thread.text) <= negotiation.NEGOTIATION_TEXT_MAX
    with pytest.raises(NegotiationError, match="too_large"):
        board.ask("cy", "codex", "ana", "codex", 1.0, repo_id="", file_path=FILE, symbols=[], text="", e2e="x" * 9000)


def test_invalid_and_disabled_requests_are_still_answered(monkeypatch: pytest.MonkeyPatch) -> None:
    room, sockets = make_room("ana", "ben")
    assert send(room, sockets, "ben", op="bogus")["reason"] == "invalid"
    assert ask(room, sockets, text="", symbols=[])["reason"] == "invalid"
    monkeypatch.setattr(negotiation, "ENABLED", False)
    assert ask(room, sockets)["reason"] == "disabled"


# --- e2e rooms -------------------------------------------------------------------------


def test_e2e_rooms_carry_no_cleartext_text() -> None:
    hashed = "h:" + "a" * 32
    room, sockets = make_room("ana", "ben", e2e=True)
    touch(room, "ana", path=hashed)
    reply = ask(room, sockets, file_path=hashed, text="secret plan", e2e="3.blob", symbols=["h:" + "b" * 32])
    thread = reply["thread"]
    assert thread["text"] == "" and thread["e2e"] == "3.blob" and thread["file_path"] == hashed
    answered = send(room, sockets, "ana", op="reply", thread_id=thread["thread_id"], text="leak", e2e="3.reply")
    assert answered["thread"]["reply"] == "" and answered["thread"]["reply_e2e"] == "3.reply"


# --- over the wire ------------------------------------------------------------------------


def _client() -> Any:
    from fastapi.testclient import TestClient

    try:
        from server.main import app
    except ImportError:  # Render rootDir=server
        from main import app  # type: ignore[no-redef]
    return TestClient(app)


def test_round_trip_over_websockets() -> None:
    client = _client()
    room_id = client.post("/rooms").json()["room_id"]
    with client.websocket_connect(f"/ws/{room_id}") as ana, client.websocket_connect(f"/ws/{room_id}") as ben:
        ana.send_json({"type": "join", "name": "ana", "agent": "codex", "protocol_version": 3})
        ben.send_json({"type": "join", "name": "ben", "agent": "claude-code", "protocol_version": 3})
        ana.send_json({"type": "activity", "user_id": "ana", "changes": [{"file_path": FILE, "diff": "@@"}]})
        _next(ben, "activity_update")  # ana's edit is on record
        ben.send_json(
            {"type": "negotiate", "request_id": "q1", "op": "ask", "file_path": FILE, "text": "timeout please"}
        )
        reply = _next(ben, "negotiate_reply")
        assert reply["ok"], reply
        update = _next(ana, "negotiation_update")
        assert update["thread"]["text"] == "timeout please"
        ana.send_json(
            {
                "type": "negotiate",
                "request_id": "q2",
                "op": "reply",
                "thread_id": reply["thread"]["thread_id"],
                "text": "ok",
            }
        )
        assert _next(ana, "negotiate_reply")["ok"]
        assert _next(ben, "negotiation_update")["thread"]["reply"] == "ok"


def _next(socket: Any, kind: str) -> dict[str, Any]:
    for _ in range(50):
        frame = socket.receive_json()
        if frame.get("type") == kind:
            return frame
        if frame.get("type") == "hivelane_feed":
            for event in frame.get("events") or []:
                if event.get("type") == kind:
                    return event
    raise AssertionError(f"no {kind}")


# --- name binding (who per-teammate trust can be attached to) ---------------------------


def _name_binding(*args: Any, **kwargs: Any) -> bool:
    try:
        from server.join_handshake import name_binding
    except ImportError:  # Render rootDir=server
        from join_handshake import name_binding  # type: ignore[no-redef]
    return name_binding(*args, **kwargs)


def test_name_binding_rules() -> None:
    room, _ = make_room()
    grant, _token = room.remember_member("sam")
    # A token kept under the same name binds it; under a new name it does not.
    assert _name_binding(room, "sam", is_owner=False, grant=grant, approved=False)
    assert not _name_binding(room, "samuel", is_owner=False, grant=grant, approved=False)
    # Two grants claiming one name: neither binds it.
    other, _ = room.remember_member("eve")
    room.rename_member(other, "sam")
    assert not _name_binding(room, "sam", is_owner=False, grant=grant, approved=False)
    # An owner's approval binds; a code-only or first invite join does not.
    assert _name_binding(room, "priya", is_owner=False, grant=None, approved=True)
    assert not _name_binding(room, "priya", is_owner=False, grant=None, approved=False)
    # The owner token binds a name no grant uses.
    assert _name_binding(room, "owner", is_owner=True, grant=None, approved=False)
    assert not _name_binding(room, "sam", is_owner=True, grant=None, approved=False)


def test_threads_carry_whether_each_name_is_bound() -> None:
    room, sockets = make_room("ana", "ben")
    room.set_name_bound("ana", True)
    touch(room, "ana")
    thread = ask(room, sockets)["thread"]
    assert (thread["from_bound"], thread["to_bound"]) == (False, True)
    room.remove_member("ana")
    assert not room.is_name_bound("ana")


def test_decline_tells_the_sender_only_not_delivered() -> None:
    room, sockets = make_room("ana", "ben", "cy")
    touch(room, "ana")
    tid = ask(room, sockets)["thread"]["thread_id"]
    assert send(room, sockets, "cy", op="decline", thread_id=tid)["reason"] == "not_party"
    assert send(room, sockets, "ben", op="decline", thread_id=tid)["reason"] == "closed"  # asker, open ask
    declined = send(room, sockets, "ana", op="decline", thread_id=tid)
    assert declined["thread"]["state"] == "undelivered"
    update = sockets["ben"].of_type("negotiation_update")[-1]["thread"]
    assert update["state"] == "undelivered" and update["reply"] == "" and set(update) == set(declined["thread"])
    # An answer the asker's user declines.
    touch(room, "ana", path="other.py")
    tid2 = ask(room, sockets, file_path="other.py")["thread"]["thread_id"]
    send(room, sockets, "ana", op="reply", thread_id=tid2, text="sure")
    assert send(room, sockets, "ben", op="decline", thread_id=tid2)["thread"]["reply_undelivered"]
    assert sockets["ana"].of_type("negotiation_update")[-1]["thread"]["reply_undelivered"]


@pytest.mark.invite_links
def test_invite_link_then_member_token_binds_the_name_over_the_wire() -> None:
    client = _client()
    created = client.post("/rooms").json()
    room_id, invite = created["room_id"], created.get("invite_secret")
    with client.websocket_connect(f"/ws/{room_id}") as owner:
        owner.send_json(
            {
                "type": "join",
                "name": "own",
                "agent": "codex",
                "protocol_version": 3,
                "owner_token": created["owner_token"],
            }
        )
        assert _next(owner, "user_joined")["name_bound"] is True
        with client.websocket_connect(f"/ws/{room_id}") as sam:
            sam.send_json(
                {"type": "join", "name": "sam", "agent": "codex", "protocol_version": 3, "invite_secret": invite}
            )
            token = _next(sam, "member_token")["token"]
            joined = [e for e in _feed_events(owner, "user_joined") if e["user_id"] == "sam"]
            assert joined and joined[0]["name_bound"] is False  # a first claim
        with client.websocket_connect(f"/ws/{room_id}") as sam:
            sam.send_json(
                {"type": "join", "name": "sam", "agent": "codex", "protocol_version": 3, "member_token": token}
            )
            joined = [e for e in _feed_events(owner, "user_joined") if e["user_id"] == "sam"]
            assert joined and joined[0]["name_bound"] is True


def _feed_events(socket: Any, kind: str) -> list[dict[str, Any]]:
    for _ in range(50):
        frame = socket.receive_json()
        events = frame.get("events") if frame.get("type") == "hivelane_feed" else [frame]
        found = [e for e in events or [] if e.get("type") == kind]
        if found:
            return found
    return []
