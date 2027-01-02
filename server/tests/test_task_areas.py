"""Area reservations: a claimed task's `areas` reserve whole directories, in
clear rooms by path prefix and in encrypted rooms by directory hashes."""

from __future__ import annotations

import time
from typing import Any

import pytest

try:
    from server.models import EditCheckRequest, RoomSettings, TaskRequest
    from server.room import MAX_REMEMBERED_AREAS, Room
    from server.sanitize import MAX_TASK_AREAS, cap_edit_check, cap_task, clean_area
    from server.tasks import RENEW_BROADCAST_SECONDS, TaskBoard
except ImportError:  # Render rootDir=server
    from models import EditCheckRequest, RoomSettings, TaskRequest  # type: ignore[no-redef]
    from room import MAX_REMEMBERED_AREAS, Room  # type: ignore[no-redef]
    from sanitize import MAX_TASK_AREAS, cap_edit_check, cap_task, clean_area  # type: ignore[no-redef]
    from tasks import RENEW_BROADCAST_SECONDS, TaskBoard  # type: ignore[no-redef]

from .test_tasks import _client, _join, _next, _room

T0 = 1_000_000.0


def _h(letter: str) -> str:
    return "h:" + letter * 32


def _claim(board: TaskBoard, who: str, at: float = T0, **fields: Any) -> Any:
    task = board.create("sam", at, title="Work", repo_id="r", **fields)
    return board.claim(who, at, task_id=task.task_id, lease_seconds=600)


def _holder(board: TaskBoard, path: str, who: str, *hashes: str) -> str | None:
    found = board.reservation_for("r", path, who, [], T0 + 1, hashes)
    return found.task.claimer if found else None


# --- which paths an area covers ---------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "area"),
    [
        ("api", "api"),
        ("api/", "api"),
        ("/api/", "api"),
        ("./api", "api"),
        ("api//v1/", "api/v1"),
        ("api/**", "api"),
        ("api/*", "api"),
        ("api\\v1", "api/v1"),
        (" web/[id] ", "web/[id]"),
        (_h("a"), _h("a")),
        ("", ""),
        ("/", ""),
        (".", ""),
        ("**", ""),
        ("..", ""),
        ("../x", ""),
        ("api/../web", ""),
        ("api/*/x", ""),
        ("a\x1b[2Jb", ""),
        ("x" * 2000, ""),
    ],
)
def test_areas_are_normalised_and_impossible_ones_dropped(raw: str, area: str) -> None:
    assert clean_area(raw) == area


def test_a_task_keeps_a_capped_list_of_distinct_areas() -> None:
    message = TaskRequest(request_id="r", op="create", areas=["api/", "api", "", "..", *(f"d{i}" for i in range(50))])
    cap_task(message)
    assert message.areas[:2] == ["api", "d0"] and len(message.areas) == MAX_TASK_AREAS
    absent = TaskRequest(request_id="r", op="update")
    cap_task(absent)
    assert "areas" not in absent.model_fields_set


def test_an_area_covers_what_is_under_it_and_respects_path_boundaries() -> None:
    board = TaskBoard()
    task = _claim(board, "ada", areas=["api"])
    assert board.reservation_for("r", "api/v1/users.py", "ben", [], T0) == (task, "api")
    for outside in ("apix/y.py", "api.py", "web/api/x.py", "ap"):
        assert _holder(board, outside, "ben") is None
    assert _holder(board, "api/x.py", "ada") is None
    assert board.reservation_for("r", "api/x.py", "ada-claude", ["ada"], T0) is None
    assert board.reservation_for("other", "api/x.py", "ben", [], T0) is None
    assert board.reservation_for("r", "api/x.py", "ben", [], T0 + 600) is None


def test_the_most_specific_reservation_decides_alone() -> None:
    board = TaskBoard()
    _claim(board, "ada", areas=["api"])
    _claim(board, "ben", areas=["api/auth"])
    _claim(board, "cy", files=["api/auth/token.py"])
    assert [_holder(board, "api/x.py", who) for who in ("ada", "ben", "cy")] == [None, "ada", "ada"]
    assert [_holder(board, "api/auth/x.py", who) for who in ("ada", "ben", "cy")] == ["ben", None, "ben"]
    assert [_holder(board, "api/auth/token.py", who) for who in ("ada", "ben", "cy")] == ["cy", "cy", None]


def test_two_claims_on_one_area_do_not_lock_both_out() -> None:
    board = TaskBoard()
    late = board.create("sam", T0, title="b", repo_id="r", areas=["api"])
    _claim(board, "ada", areas=["api"])
    board.claim("ben", T0 + 0.5, task_id=late.task_id)
    assert _holder(board, "api/x.py", "ada") is None
    assert _holder(board, "api/x.py", "ben") == "ada"


def test_hashed_areas_match_on_the_directories_sent_with_the_check() -> None:
    board = TaskBoard()
    api, auth, path = _h("a"), _h("b"), _h("c")
    _claim(board, "ada", areas=[api])
    _claim(board, "ben", areas=[auth])
    assert _holder(board, path, "cy", auth, api) == "ben"
    assert _holder(board, path, "cy", api) == "ada"
    # An older client sends none: it is not blocked.
    assert _holder(board, path, "cy") is None
    # A clear path is judged by what it says, not by what is claimed about it.
    assert _holder(board, "api/x.py", "cy", api) is None


def test_edits_in_an_area_renew_its_claim() -> None:
    board = TaskBoard()
    task = _claim(board, "ada", areas=["api", _h("a")])
    later = T0 + RENEW_BROADCAST_SECONDS
    assert board.renew_on_edit(["ada"], "r", "apix/x.py", later) == []
    assert board.renew_on_edit(["ben"], "r", "api/x.py", later) == []
    assert board.renew_on_edit(["ada"], "r", "api/x.py", later) == [task]
    assert board.renew_on_edit(["ada"], "r", _h("c"), later + 60, [_h("a")]) == [task]


def test_an_update_without_areas_leaves_them() -> None:
    board = TaskBoard()
    task = board.create("sam", T0, title="x", areas=["api", "api"])
    assert board.update("sam", T0, task_id=task.task_id, title="y").areas == ["api"]
    assert board.update("sam", T0, task_id=task.task_id, title="y", areas=[]).areas == []


# --- the decision ------------------------------------------------------------------


def test_a_block_names_the_area_and_nobody_is_queued() -> None:
    room = _room("ada", "ben")
    _claim(room.tasks, "ada", areas=["api"])
    verdict = room.evaluate_edit("ben", "api/new.py", T0 + 60, "r")
    outcome = room.queue_edit_check("ben", "cursor", "r", "api/new.py", verdict, T0 + 60)
    assert (outcome.decision, outcome.scope, outcome.queue_position) == ("block", "task", 0)
    assert outcome.reason == 'api/new.py is in api/, reserved by ada\'s task T1 "Work" (9 min left on its lease)'


def test_a_manifest_inside_an_area_warns_but_one_named_by_a_task_blocks() -> None:
    room = _room("ada", "ben")
    _claim(room.tasks, "ada", areas=["web"], files=["web/tsconfig.json"])
    warned = room.evaluate_edit("ben", "web/package.json", T0, "r")
    assert (warned.decision, warned.scope, warned.peers[0].user_id) == ("warn", "task", "ada")
    assert "is in web/, reserved by ada's task T1" in warned.reason
    assert room.evaluate_edit("ben", "web/tsconfig.json", T0, "r").decision == "block"


def test_queue_and_negotiation_lookups_know_a_hashed_files_area() -> None:
    room = _room("ada", "ada-claude", "ben")
    path, api = _h("c"), _h("a")
    _claim(room.tasks, "ada", areas=[api])
    # Nothing known about the file yet, then ben's blocked check says where it is.
    assert room.file_holders("r", path, "ben", T0) == []
    room.note_requester("ben", "r", path, ["ben"], [api])
    assert room.file_holders("r", path, "ben", T0) == ["ada"]
    notices = room.queue_file_request("ben", "cursor", "r", path, T0)
    assert [(n.kind, n.to_user) for n in notices] == [("requested", "ada")]
    # ada's own second chat is not held off by ada's task.
    room.note_requester("ada-claude", "r", _h("d"), ["ada", "ada-claude"], [api])
    notices = room.queue_file_request("ada-claude", "cursor", "r", _h("d"), T0)
    assert [n.kind for n in notices] == ["released"]


def test_remembered_areas_are_bounded_and_only_hashes_are_accepted() -> None:
    room = _room("ben")
    for i in range(MAX_REMEMBERED_AREAS + 5):
        room.note_requester("ben", "r", f"h:{i:032x}", [], [_h("a")])
    room.note_requester("ben", "r", "api/x.py", [], [_h("a")])
    assert len(room._area_hashes) == MAX_REMEMBERED_AREAS and ("r", "api/x.py") not in room._area_hashes
    check = EditCheckRequest(request_id="1", file_path=_h("c"), area_hashes=["api", _h("a"), "h:" + "x" * 99])
    cap_edit_check(check)
    assert check.area_hashes == [_h("a")]


def test_a_suggestion_never_points_into_a_reserved_area() -> None:
    room = _room("ada", "ben")
    for path in ("api/a.py", "api/b.py", "tests/test_a.py"):
        room.remember_path("r", path)
    now = T0 + 1
    assert "tests/test_a.py" in room.edit_suggestion("block", "ben", "r", "api/a.py", now)
    _claim(room.tasks, "ada", areas=["tests"])
    assert "api/b.py" in room.edit_suggestion("block", "ben", "r", "api/a.py", now)
    _claim(room.tasks, "ada", areas=["api"])
    assert room.edit_suggestion("block", "ben", "r", "api/a.py", now) == ""


# --- over the wire -----------------------------------------------------------------


def test_areas_travel_from_create_to_a_block_and_a_renewed_lease() -> None:
    client = _client()
    room_id = client.post("/rooms").json()["room_id"]
    with client.websocket_connect(f"/ws/{room_id}") as ada, client.websocket_connect(f"/ws/{room_id}") as ben:
        _join(ada, "ada")
        _join(ben, "ben")
        ada.send_json(
            {
                "type": "task",
                "request_id": "c1",
                "op": "create",
                "title": "Backend",
                "areas": ["api/**", "..", ""],
                "claim": True,
            }
        )
        task = _next(ada, "task_reply")["task"]
        assert task["areas"] == ["api"]

        time.sleep(0.25)  # one task change per 0.2 s
        # An older client's update says nothing about areas: they stay.
        ada.send_json({"type": "task", "request_id": "c2", "op": "update", "task_id": "T1", "title": "Backend"})
        assert _next(ada, "task_reply")["task"]["areas"] == ["api"]

        ben.send_json({"type": "edit_check", "request_id": "e1", "file_path": "api/new.py"})
        blocked = _next(ben, "edit_check_response")
        assert (blocked["decision"], blocked["scope"]) == ("block", "task")
        assert blocked["reason"].startswith("api/new.py is in api/, reserved by ada's task T1")

        ben.send_json({"type": "edit_check", "request_id": "e2", "file_path": "api/package.json"})
        warned = _next(ben, "edit_check_response")
        assert (warned["decision"], warned["scope"]) == ("warn", "task")
        assert "is in api/, reserved by ada's task T1" in warned["reason"]


def test_a_dashboard_may_not_send_readable_areas_to_an_encrypted_room() -> None:
    import asyncio

    try:
        from server.task_relay import handle_dashboard_task
    except ImportError:  # Render rootDir=server
        from task_relay import handle_dashboard_task  # type: ignore[no-redef]

    room = Room(RoomSettings(e2e=True))
    sent: list[dict] = []

    async def send(_socket: Any, message: Any) -> None:
        sent.append(message.model_dump())

    room.send = send  # type: ignore[method-assign, assignment]
    room.is_activity_rate_limited = lambda *a, **k: False  # type: ignore[method-assign]
    base = {
        "type": "task",
        "request_id": "x",
        "op": "create",
        "e2e": "blob",
        "as_name": "viewer",
        "dashboard_key": "k" * 32,
    }
    for areas, ok in (["api"], False), ([_h("a")], True):
        asyncio.run(handle_dashboard_task(room, object(), {**base, "areas": areas}))  # type: ignore[arg-type]
        assert sent[-1]["ok"] is ok
    assert sent[-1]["task"]["areas"] == [_h("a")]
