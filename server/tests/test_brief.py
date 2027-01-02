"""The room's brief (server/brief.py): publishing it with its tasks, starting,
pausing, clearing and restoring it, and what the relay refuses."""

from __future__ import annotations

import contextlib
import math
import uuid
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

try:
    from server import brief as brief_module
    from server import main, task_relay
    from server.limits import TokenBucket
    from server.models import PROTOCOL_VERSION, Brief, PlanTask, RoomSettings, Task
    from server.plan_board import PlanBoard
    from server.sanitize import (
        BRIEF_TEXT_FIELDS,
        MAX_BRIEF_BYTES,
        MAX_PLAN_BLOB_CHARS,
        TRUNCATION_MARKER,
        cap_brief,
        cap_plan_task,
    )
    from server.tasks import TaskError
except ImportError:  # Render rootDir=server
    import brief as brief_module  # type: ignore[no-redef]
    import main  # type: ignore[no-redef]
    import task_relay  # type: ignore[no-redef]
    from limits import TokenBucket  # type: ignore[no-redef]
    from models import (  # type: ignore[no-redef]
        PROTOCOL_VERSION,
        Brief,
        PlanTask,
        RoomSettings,
        Task,
    )
    from plan_board import PlanBoard  # type: ignore[no-redef]
    from sanitize import (  # type: ignore[no-redef]
        BRIEF_TEXT_FIELDS,
        MAX_BRIEF_BYTES,
        MAX_PLAN_BLOB_CHARS,
        TRUNCATION_MARKER,
        cap_brief,
        cap_plan_task,
    )
    from tasks import TaskError  # type: ignore[no-redef]

T0 = 1_000_000.0


def _refused(reason: str, call: Any, *args: Any, **kwargs: Any) -> None:
    with pytest.raises(TaskError) as info:
        call(*args, **kwargs)
    assert info.value.reason == reason


def _item(key: str, *after: str, **fields: Any) -> PlanTask:
    return PlanTask(key=key, title=fields.pop("title", f"Build {key}"), depends_on=list(after), **fields)


# --- the board ---------------------------------------------------------------------


def test_a_plan_is_added_whole_with_keys_turned_into_ids() -> None:
    board = PlanBoard()
    board.create("sam", T0, title="by hand")
    # A key may be used before the task it names.
    added, removed = board.publish_plan(
        "ada",
        T0,
        [_item("ui", "api"), _item("api", areas=["api"], check="pytest api")],
        plan_rev=3,
        repo_id="r",
        landing="pr",
        created_bound=True,
    )
    assert removed == []
    ui, api = added
    assert (ui.task_id, api.task_id, ui.depends_on) == ("T2", "T3", ["T3"])
    assert (api.areas, api.check, api.landing, api.plan_rev) == (["api"], "pytest api", "pr", 3)
    assert (api.created_by, api.created_bound, api.repo_id, api.draft) == ("ada", True, "r", True)


def test_drafts_cannot_be_claimed_until_the_plan_starts() -> None:
    board = PlanBoard()
    (task,), _ = board.publish_plan("ada", T0, [_item("api")], plan_rev=1)
    _refused("not_ready", board.claim, "ada", T0, task_id=task.task_id)
    _refused("none_ready", board.claim, "ben", T0, next_ready=True)
    assert board.start_plan(T0 + 1) == [task]
    assert (task.draft, task.updated_at) == (False, T0 + 1)
    assert board.start_plan(T0 + 2) == []
    assert board.claim("ben", T0 + 2, next_ready=True) is task


@pytest.mark.parametrize(
    "items",
    [
        [_item("a", "a")],
        [_item("a", "c"), _item("b", "a"), _item("c", "b")],
        [_item("a", "nope")],
        [_item("a", "T99")],
        [_item("a"), _item("a")],
        [_item("")],
        [_item("a", title="  ")],
    ],
    ids=["self", "cycle", "unknown key", "unknown id", "same key twice", "no key", "no title"],
)
def test_a_plan_that_makes_no_sense_changes_nothing(items: list[PlanTask]) -> None:
    board = PlanBoard()
    board.publish_plan("ada", T0, [_item("old")], plan_rev=1)
    _refused("invalid", board.publish_plan, "ada", T0, [_item("ok"), *items], plan_rev=2)
    assert [(t.task_id, t.title, t.status) for t in board.all()] == [("T1", "Build old", "open")]
    # No ids were used up either.
    assert board.create("sam", T0, title="next").task_id == "T2"


def test_publishing_again_keeps_claimed_done_and_handmade_tasks() -> None:
    board = PlanBoard(max_closed=1)
    (claimed, done, free), _ = board.publish_plan("ada", T0, [_item("a"), _item("b"), _item("c")], plan_rev=1)
    board.start_plan(T0)
    by_hand = board.create("sam", T0, title="by hand")
    board.claim("ben", T0, task_id=claimed.task_id)
    board.claim("cy", T0, task_id=done.task_id)
    board.done("cy", T0 + 1, task_id=done.task_id)

    # A new task may build on one that stays, but not on one that goes.
    _refused("invalid", board.publish_plan, "ada", T0, [_item("d", free.task_id)], plan_rev=2)
    (new,), removed = board.publish_plan("ada", T0 + 2, [_item("d", "t1")], plan_rev=2)
    assert removed == [free] and free.status == "cancelled"
    assert new.depends_on == [claimed.task_id] and new.task_id == "T5"
    # The replaced task did not push the finished one out of the closed list.
    assert [t.task_id for t in board.all()] == [
        claimed.task_id,
        done.task_id,
        by_hand.task_id,
        new.task_id,
    ]
    assert claimed.plan_rev == 1 and not claimed.draft


def test_a_full_board_refuses_the_whole_plan_but_counts_what_it_replaces() -> None:
    board = PlanBoard(max_open=3)
    board.create("sam", T0, title="by hand")
    board.publish_plan("ada", T0, [_item("a"), _item("b")], plan_rev=1)
    _refused("limit", board.publish_plan, "ada", T0, [_item(k) for k in "xyz"], plan_rev=2)
    assert len(board.list()) == 3
    added, removed = board.publish_plan("ada", T0, [_item("x"), _item("y")], plan_rev=2)
    assert len(added) == len(removed) == 2


def test_finished_work_that_others_wait_for_counts_until_it_lands() -> None:
    board = PlanBoard(max_open=2)
    (first, _), _ = board.publish_plan("ada", T0, [_item("a"), _item("b", "a")], plan_rev=1, landing="pr")
    board.start_plan(T0)
    board.claim("ben", T0, task_id=first.task_id)
    board.done("ben", T0, task_id=first.task_id)
    after = [_item("x", "T1"), _item("y")]
    _refused("limit", board.publish_plan, "ada", T0, after, plan_rev=2)
    first.landed = True
    assert len(board.publish_plan("ada", T0, after, plan_rev=2)[0]) == 2


def _remembered(task_id: str, **fields: Any) -> Task:
    defaults = {"title": task_id, "plan_rev": 1, "created_by": "ada", "created_at": T0, "updated_at": T0}
    return Task(task_id=task_id, **{**defaults, **fields})


def test_restore_gives_a_snapshot_no_standing() -> None:
    board = PlanBoard()
    restored = board.restore(
        [
            _remembered(
                "T4",
                status="claimed",
                claimer="ben",
                claimed_at=T0,
                lease_until=T0 + 9e9,
                claim_tag="x",
                active=True,
                lane="ben-1",
                created_bound=True,
                depends_on=["T2", "T1"],
            ),
            _remembered("T2", status="done", claimer="cy", landing="pr", landed=True, pr=7, created_bound=True),
            _remembered("T9", source="agent_plan"),
        ],
        T0,
        draft=False,
    )
    assert [t.task_id for t in restored] == ["T2", "T4"]
    done, was_claimed = restored
    assert (was_claimed.status, was_claimed.claimer, was_claimed.lease_until) == ("open", None, None)
    assert (was_claimed.claim_tag, was_claimed.active, was_claimed.lane) == ("", False, "")
    # T1 was closed and pruned before the snapshot; it holds nothing up.
    assert was_claimed.depends_on == ["T2"]
    assert (done.status, done.claimer, done.pr, done.landed) == ("done", "cy", 7, False)
    assert not done.created_bound and not was_claimed.created_bound
    assert not board.has_claims()
    assert board.create("sam", T0, title="next").task_id == "T5"


def test_restore_needs_a_board_without_team_tasks_and_steps_around_agent_steps() -> None:
    board = PlanBoard()
    step = board.create("ada", T0, title="ada's step", source="agent_plan", claim=True)
    first, second = board.restore([_remembered("T1"), _remembered("T2", depends_on=["T1"])], T0, draft=True)
    assert step.task_id == "T1" and board.get("T1") is step
    assert (first.task_id, second.task_id, second.depends_on) == ("T3", "T2", ["T3"])
    assert first.draft and second.draft
    _refused("not_empty", board.restore, [_remembered("T8")], T0, draft=False)


@pytest.mark.parametrize(
    ("snapshot", "reason"),
    [
        ([_remembered("T1", depends_on=["T2"]), _remembered("T2", depends_on=["T1"])], "invalid"),
        ([_remembered("T1"), _remembered("1")], "invalid"),
        ([_remembered("T0")], "invalid"),
        ([_remembered("T99999999999")], "invalid"),
        ([_remembered("T1; rm")], "invalid"),
        ([_remembered("T1", title=" ")], "invalid"),
        ([_remembered("T1"), _remembered("T2"), _remembered("T3")], "limit"),
    ],
)
def test_a_bad_snapshot_restores_nothing(snapshot: list[Task], reason: str) -> None:
    board = PlanBoard(max_open=2)
    _refused(reason, board.restore, snapshot, T0, draft=False)
    assert board.all() == []


# --- caps ----------------------------------------------------------------------------


def test_a_brief_is_cut_to_its_budget_as_a_whole() -> None:
    brief = Brief(title="t" * 500, goal="g" * 5000, stack="é" * 4000, contracts="c" * 5000)
    cap_brief(brief)
    texts = [brief.title, *(getattr(brief, name) for name in BRIEF_TEXT_FIELDS)]
    assert sum(len(text.encode()) for text in texts) <= MAX_BRIEF_BYTES
    assert brief.goal == "g" * 5000 and brief.stack.endswith(TRUNCATION_MARKER)
    # Nothing left for it: empty, not (as a limit of 0 would mean) unlimited.
    assert brief.contracts == ""


def test_brief_and_task_text_loses_control_characters() -> None:
    brief = Brief(title="a\x1b[2J\nb", goal="one\r\ntwo\x07\u202e")
    cap_brief(brief)
    assert (brief.title, brief.goal) == ("a [2J b", "one\ntwo")

    task = PlanTask(
        key="k",
        title="x\x1b",
        body="1\n\t2\x9b",
        files=["a.py", "a.py", "b\n.py", "z" * 2000],
        areas=["/api/", "web/**", "..", "a/../b", "", "/", "*.py"],
        check="pytest\nrm -rf /",
    )
    cap_plan_task(task)
    assert (task.title, task.body, task.files, task.areas) == ("x", "1\n\t2", ["a.py"], ["api", "web"])
    # A command is dropped, never patched into another one.
    assert task.check == ""
    task.check = "make " + "x" * 600
    cap_plan_task(task)
    assert task.check == ""
    task.check = " make test "
    cap_plan_task(task)
    assert task.check == "make test"


# --- over the wire ---------------------------------------------------------------------

BRIEF = {"title": "Snack tracker", "goal": "Know who ate what", "landing": "pr"}
HASH = "h:" + "a" * 32


@pytest.fixture
def live(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """A room and a way into it: live.join(name) and live.watch(owner=...)."""
    monkeypatch.setattr(task_relay, "TASK_MIN_INTERVAL_SECONDS", 0.0)
    with contextlib.ExitStack() as sockets:
        client = TestClient(main.app)
        created = client.post("/rooms").json()
        code = created["room_id"]

        def join(name: str, wait: bool = True, **extra: Any) -> Any:
            socket = sockets.enter_context(client.websocket_connect(f"/ws/{code}"))
            socket.send_json(
                {"type": "join", "name": name, "agent": "cursor", "protocol_version": PROTOCOL_VERSION, **extra}
            )
            if wait:
                _until(socket, "user_joined", lambda e: e["user_id"] == name)
            return socket

        def watch(owner: bool = False) -> Any:
            socket = sockets.enter_context(client.websocket_connect(f"/ws/{code}"))
            token = {"owner_token": created["owner_token"]} if owner else {}
            socket.send_json({"type": "join", "name": None, "role": "spectator", **token})
            return socket

        yield SimpleNamespace(join=join, watch=watch, owner=created["owner_token"], room=main.room_manager.get(code))


def _until(socket: Any, kind: str, matches: Any = lambda event: True, seen: list[dict] | None = None) -> dict:
    """The next matching event, bare or in a feed; ones before it are skipped
    (and noted in seen), ones after it in the same feed wait for the next call."""
    waiting: list[dict] = socket.__dict__.setdefault("unread_events", [])
    for _ in range(200):
        if not waiting:
            frame = socket.receive_json()
            waiting.extend(frame["events"] if frame.get("type") == "hivelane_feed" else [frame])
        event = waiting.pop(0)
        if seen is not None:
            seen.append(event)
        if event.get("type") == kind and matches(event):
            return event
    raise AssertionError(f"never received {kind}")


def _ask(socket: Any, op: str, **fields: Any) -> dict:
    request_id = uuid.uuid4().hex
    socket.send_json({"type": "brief", "request_id": request_id, "op": op, **fields})
    return _until(socket, "brief_reply", lambda e: e["request_id"] == request_id)


def _publish(socket: Any, *keys: str, base_rev: int = 0, **fields: Any) -> dict:
    tasks = [{"key": key, "title": f"Build {key}"} for key in keys]
    return _ask(socket, "publish", **{"base_rev": base_rev, "brief": BRIEF, "tasks": tasks, **fields})


def _task(socket: Any, op: str, **fields: Any) -> dict:
    request_id = uuid.uuid4().hex
    socket.send_json({"type": "task", "request_id": request_id, "op": op, **fields})
    return _until(socket, "task_reply", lambda e: e["request_id"] == request_id)


def test_from_draft_to_live_for_everyone(live: Any) -> None:
    ada, ben, dash = live.join("ada"), live.join("ben"), live.watch()
    published = _publish(ada, "api", "ui", repo_id="r")
    assert published["ok"], published
    assert [t["task_id"] for t in published["tasks"]] == ["T1", "T2"]
    assert all(t["draft"] and t["landing"] == "pr" and t["repo_id"] == "r" for t in published["tasks"])

    seen: list[dict] = []
    heard = _until(ben, "brief_update", seen=seen)["brief"]
    assert (heard["rev"], heard["state"], heard["author"], heard["goal"]) == (1, "draft", "ada", BRIEF["goal"])
    # A member's daemon never gets task_update (it asks with `list`).
    assert "task_update" not in {event["type"] for event in seen}
    assert _until(dash, "brief_update")["brief"]["rev"] == 1
    assert _until(dash, "task_update")["task"]["draft"]
    assert _task(ben, "claim", task_id="T1")["reason"] == "not_ready"

    started = _ask(ben, "start", base_rev=1)
    assert (started["brief"]["state"], started["tasks"][0]["draft"]) == ("live", False)
    assert started["brief"]["started_at"] > 0
    assert not _until(dash, "task_update", lambda e: not e["task"]["draft"])["task"]["draft"]
    assert _task(ben, "claim", task_id="T1")["ok"]


def test_joiners_catch_up_on_the_brief_and_on_its_removal(live: Any) -> None:
    ada = live.join("ada")
    assert _ask(ada, "get") | {"request_id": ""} == {
        "type": "brief_reply",
        "request_id": "",
        "ok": True,
        "reason": "",
        "brief": None,
        "tasks": [],
    }
    _publish(ada, "api")
    for socket in (live.join("ben", wait=False), live.watch()):
        assert _until(socket, "brief_update")["brief"]["title"] == BRIEF["title"]
    assert _ask(ada, "clear")["tasks"] == []
    assert _until(live.watch(), "brief_update", lambda e: e["brief"] is None)


def test_two_people_cannot_overwrite_each_other_unseen(live: Any) -> None:
    ada, ben = live.join("ada"), live.join("ben")
    _publish(ada, "api")
    late = _publish(ben, "other")
    assert (late["ok"], late["reason"], late["brief"]["rev"]) == (False, "conflict", 1)
    # Having seen it, ben may improve the draft; ada's "go" is then for the old one.
    assert _publish(ben, "other", base_rev=1)["brief"]["rev"] == 2
    assert _ask(ada, "start", base_rev=1)["reason"] == "conflict"
    assert _ask(ada, "clear", base_rev=1)["reason"] == "conflict"
    assert [t["title"] for t in _ask(ada, "get")["tasks"]] == ["Build other"]


@pytest.mark.parametrize("state", ["live", "paused"])
def test_a_started_plan_belongs_to_its_author_while_they_are_here(live: Any, state: str) -> None:
    ada, ben = live.join("ada"), live.join("ben")
    _publish(ada, "api")
    _ask(ada, "start")
    if state == "paused":
        # Anyone may pause, but that is no way around the rule.
        assert _ask(ben, "pause")["brief"]["state"] == "paused"
    assert _publish(ben, "mine", base_rev=1)["reason"] == "not_allowed"
    assert _ask(ben, "clear")["reason"] == "not_allowed"
    assert [t["title"] for t in _ask(ben, "get")["tasks"]] == ["Build api"]

    owner = live.join("olga", owner_token=live.owner)
    assert _publish(owner, "theirs", base_rev=1)["ok"]
    _ask(owner, "start")
    assert _publish(ada, "back", base_rev=2)["reason"] == "not_allowed"
    owner.close()
    _until(ada, "user_left", lambda e: e["user_id"] == "olga")
    assert _publish(ada, "back", base_rev=2)["brief"]["state"] == "draft"


def test_a_name_alone_does_not_make_someone_a_bound_author(live: Any) -> None:
    ada = live.join("ada")
    live.room.set_name_bound("ada", True)
    assert _publish(ada, "api")["brief"]["author_bound"]
    _ask(ada, "start")
    live.room.set_name_bound("ada", False)
    assert _publish(ada, "api", base_rev=1)["reason"] == "not_allowed"


def test_what_the_message_claims_about_itself_is_ignored(live: Any) -> None:
    ada = live.join("ada")
    forged = {
        **BRIEF,
        "author": "ben",
        "author_bound": True,
        "rev": 77,
        "state": "live",
        "started_at": 5,
        "updated_at": 5,
    }
    reply = _publish(ada, "api", brief=forged)
    brief, task = reply["brief"], reply["tasks"][0]
    assert (brief["author"], brief["author_bound"], brief["rev"]) == ("ada", False, 1)
    assert (brief["state"], brief["started_at"]) == ("draft", 0)
    assert (task["created_by"], task["created_bound"], task["plan_rev"]) == ("ada", False, 1)


def test_pause_and_resume(live: Any) -> None:
    ada, ben = live.join("ada"), live.join("ben")
    assert _ask(ada, "pause")["reason"] == "none"
    _publish(ada, "api")
    # A draft has nothing to pause, and resuming must not start it.
    assert _ask(ada, "pause")["reason"] == _ask(ada, "resume")["reason"] == "invalid"
    _ask(ada, "start")
    paused = _ask(ben, "pause")
    assert paused["brief"]["state"] == "paused"
    # Paused stops agents that work on their own; a person still claims.
    assert _task(ben, "claim", task_id="T1")["ok"]
    resumed = _ask(ada, "resume")
    assert resumed["brief"]["state"] == "live"
    assert resumed["brief"]["started_at"] == paused["brief"]["started_at"]


def test_a_refused_plan_leaves_nothing_behind(live: Any) -> None:
    ada = live.join("ada")
    cycle = [{"key": "a", "title": "a", "depends_on": ["b"]}, {"key": "b", "title": "b", "depends_on": ["a"]}]
    assert _publish(ada, tasks=cycle)["reason"] == "invalid"
    assert _publish(ada, *(f"k{n}" for n in range(61)))["reason"] == "limit"
    assert _publish(ada, "a", brief={"stack": "python"})["reason"] == "invalid"
    many = [{"key": "a", "title": "a", "depends_on": [str(n) for n in range(11)]}]
    assert _publish(ada, tasks=many)["reason"] == "limit"
    assert _ask(ada, "explode")["reason"] == "invalid"
    now = _ask(ada, "get")
    assert now["brief"] is None and now["tasks"] == []


def test_changes_are_rate_limited_per_member_and_per_room(live: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    ada, ben, cy = live.join("ada"), live.join("ben"), live.join("cy")
    monkeypatch.setattr(live.room.brief, "_room_changes", TokenBucket(0.001, capacity=8))
    reasons = [_publish(ada, "x", base_rev=9)["reason"] for _ in range(7)]
    assert reasons == ["conflict"] * 6 + ["rate_limited"]
    assert [_publish(ben, "x", base_rev=9)["reason"] for _ in range(3)] == ["conflict"] * 2 + ["rate_limited"]
    # Nobody is kept from reading, or from stopping a running plan.
    assert _ask(cy, "get")["ok"]
    assert _ask(cy, "pause")["reason"] == "none"


def test_over_the_room_quota_there_is_still_an_answer(live: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    ada = live.join("ada")
    monkeypatch.setattr(live.room, "allow_message", lambda: False)
    assert _ask(ada, "get")["reason"] == "rate_limited"


def test_a_dashboard_reads_and_pauses_and_only_an_owner_starts(live: Any) -> None:
    ada, viewer, owner = live.join("ada"), live.watch(), live.watch(owner=True)
    _publish(ada, "api")
    for op in ("start", "publish", "clear", "restore"):
        assert _ask(viewer, op, brief=BRIEF)["reason"] == "not_allowed"
    assert _ask(owner, "publish", base_rev=1, brief=BRIEF)["reason"] == "not_allowed"
    assert _ask(owner, "start")["brief"]["state"] == "live"
    assert _ask(viewer, "get")["brief"]["rev"] == 1
    assert _ask(viewer, "pause")["brief"]["state"] == "paused"
    assert _ask(viewer, "resume")["reason"] == "not_allowed"
    assert _ask(owner, "resume")["brief"]["state"] == "live"


def test_a_go_for_a_plan_that_was_replaced_starts_nothing(live: Any) -> None:
    ada, ben = live.join("ada"), live.join("ben")
    _publish(ada, "api")
    _publish(ben, "other", base_rev=1)
    refused = _ask(ada, "start", base_rev=1)
    # The reply shows what there is instead, still a draft.
    assert (refused["reason"], refused["brief"]["rev"], refused["brief"]["state"]) == ("conflict", 2, "draft")
    assert _task(ada, "claim", next=True)["reason"] == "none_ready"
    assert _ask(ada, "start", base_rev=2)["brief"]["state"] == "live"
    # Older clients name no revision.
    assert _ask(ada, "pause")["ok"] and _ask(ada, "start")["ok"]


def test_a_plan_without_a_repo_belongs_to_every_repo(live: Any) -> None:
    ada, ben = live.join("ada", repo_id="web"), live.join("ben", repo_id="api")
    published = _publish(ada, "one", "two")
    assert published["brief"]["repo_id"] == "" and {t["repo_id"] for t in published["tasks"]} == {""}
    _ask(ada, "start")
    assert len(_task(ben, "list", repo_id="api")["tasks"]) == 2
    assert _task(ben, "claim", next=True, repo_id="api")["task"]["task_id"] == "T1"
    assert _task(ada, "claim", next=True, repo_id="web")["task"]["task_id"] == "T2"


def test_a_dashboard_can_order_every_change(live: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    ada = live.join("ada")
    # A clock that stands still, then steps back.
    clock = iter([T0, T0, T0])
    monkeypatch.setattr(brief_module, "time", SimpleNamespace(time=lambda: next(clock, T0 - 50)))
    replies = [
        _publish(ada, "api"),
        _ask(ada, "start"),
        _ask(ada, "pause"),
        _ask(ada, "resume"),
        _publish(ada, "ui", base_rev=1),
    ]
    _ask(ada, "clear")
    replies.append(_publish(ada, "again"))
    stamps = [reply["brief"]["updated_at"] for reply in replies]
    assert stamps == sorted(set(stamps)) and len(stamps) == 6


def test_a_dashboard_gets_the_brief_after_the_settings_on_every_connection(live: Any) -> None:
    ada = live.join("ada")
    _publish(ada, "api")
    for state in ("draft", "live"):
        dash, seen = live.watch(), []
        assert _until(dash, "brief_update", seen=seen)["brief"]["state"] == state
        assert "room_settings" in [event["type"] for event in seen]
        dash.close()
        _ask(ada, "start")


def test_dashboards_hear_that_replaced_tasks_are_gone(live: Any) -> None:
    ada, dash = live.join("ada"), live.watch()
    _publish(ada, "api", "ui")
    _until(dash, "task_update", lambda e: e["task"]["task_id"] == "T2")
    _publish(ada, "db", base_rev=1)
    gone = [_until(dash, "task_update")["task"] for _ in range(2)]
    assert [(t["task_id"], t["status"]) for t in gone] == [("T1", "cancelled"), ("T2", "cancelled")]
    assert _until(dash, "task_update")["task"]["task_id"] == "T3"
    _ask(ada, "clear")
    cleared = _until(dash, "task_update")["task"]
    assert (cleared["task_id"], cleared["status"]) == ("T3", "cancelled")


# --- restore ------------------------------------------------------------------------------


def _snapshot(task_id: str, **fields: Any) -> dict:
    return _remembered(task_id, **fields).model_dump()


def test_a_room_that_lost_its_plan_gets_it_back_without_its_standing(live: Any) -> None:
    ada = live.join("ada")
    remembered = {
        **BRIEF,
        "rev": 4,
        "state": "live",
        "author": "Sam",
        "author_bound": True,
        "started_at": 50.0,
        "updated_at": 9e15,
    }
    snapshot = [
        _snapshot("T3", status="claimed", claimer="ben", lease_until=9e15, plan_rev=99, created_bound=True),
        _snapshot(
            "T1",
            status="done",
            claimer="cy",
            landing="push",
            landed=True,
            title="x\x1b[2J",
            dashboard_tag="me",
            created_by="<script>",
            pr=-4,
            issue=2**40,
            created_at=9e15,
            branch="--upload-pack=x",
            commit="abc123",
            notes=[{"user_id": "!!", "text": "ok\nfake", "timestamp": -1}],
        ),
    ]
    reply = _ask(ada, "restore", brief=remembered, snapshot=snapshot)
    assert reply["ok"], reply
    brief = reply["brief"]
    assert (brief["rev"], brief["state"], brief["author"], brief["author_bound"]) == (4, "live", "sam", False)
    assert brief["started_at"] == 50.0 and brief["updated_at"] < 9e14
    done, claimed = reply["tasks"]
    assert (claimed["status"], claimed["claimer"], claimed["plan_rev"]) == ("open", None, 4)
    assert not claimed["created_bound"] and not claimed["draft"]
    assert (done["status"], done["landed"], done["title"]) == ("done", False, "x [2J")
    assert (done["pr"], done["issue"], done["dashboard_tag"]) == (0, 0, "0" * 16)
    assert (done["branch"], done["commit"]) == ("", "abc123")
    assert done["created_at"] < 9e14 and done["notes"][0]["user_id"] == "ada"
    assert done["notes"][0]["text"] == "ok fake"

    # The count goes on from there.
    assert _publish(ada, "next", base_rev=4)["brief"]["rev"] == 5


def test_restore_never_replaces_anything_or_revives_a_cleared_plan(live: Any) -> None:
    ada, ben = live.join("ada"), live.join("ben")
    _publish(ada, "api")
    again = {"brief": {**BRIEF, "rev": 9}, "snapshot": [_snapshot("T1")]}
    refused = _ask(ben, "restore", **again)
    assert (refused["reason"], refused["brief"]["rev"]) == ("not_empty", 1)
    _ask(ada, "clear")
    assert _ask(ben, "restore", brief={**BRIEF, "rev": 1})["reason"] == "conflict"
    assert _ask(ben, "restore", brief=BRIEF)["reason"] == "invalid"
    _task(ada, "create", title="by hand")
    assert _ask(ben, "restore", **again)["reason"] == "not_empty"


def test_a_restored_draft_is_still_a_draft(live: Any) -> None:
    ada = live.join("ada")
    snapshot = [_snapshot("T1", draft=False), _snapshot("T2", plan_rev=0, draft=True)]
    reply = _ask(ada, "restore", brief={**BRIEF, "rev": 2, "started_at": 5}, snapshot=snapshot)
    assert reply["brief"]["started_at"] == 0
    # A task added by hand never belonged to the draft.
    assert [t["draft"] for t in reply["tasks"]] == [True, False]


def test_times_that_are_not_numbers_do_not_reach_the_room(live: Any) -> None:
    ada = live.join("ada")
    task = _snapshot("T1")
    task["created_at"] = float("nan")
    brief = {**BRIEF, "rev": 1, "state": "live", "started_at": float("inf")}
    reply = _ask(ada, "restore", brief=brief, snapshot=[task])
    assert math.isfinite(reply["brief"]["started_at"]) and math.isfinite(reply["tasks"][0]["created_at"])


# --- encrypted rooms -----------------------------------------------------------------------


@pytest.fixture
def sealed(live: Any) -> Any:
    live.room.apply_settings(RoomSettings(e2e=True))
    return live


SEALED_TASK = {"key": "1", "e2e": "3.blob", "files": [HASH], "areas": [HASH]}


def test_an_encrypted_room_takes_a_sealed_plan(sealed: Any) -> None:
    ada = sealed.join("ada")
    second = {"key": "k2", "e2e": "3.blob", "depends_on": ["1"]}
    reply = _ask(ada, "publish", repo_id=HASH, brief={"e2e": "3.b"}, tasks=[SEALED_TASK, second])
    assert reply["ok"], reply
    assert reply["brief"]["e2e"] == "3.b" and reply["tasks"][0]["areas"] == [HASH]
    assert reply["tasks"][1]["depends_on"] == ["T1"]


@pytest.mark.parametrize(
    ("brief", "task"),
    [
        ({"e2e": "3.b", "title": "Snacks"}, {}),
        ({"e2e": "3.b", "contracts": "GET /snacks"}, {}),
        ({"goal": ""}, {}),
        ({"e2e": "3.b"}, {"title": "Build it"}),
        ({"e2e": "3.b"}, {"body": "Build it"}),
        ({"e2e": "3.b"}, {"check": "pytest"}),
        ({"e2e": "3.b"}, {"files": ["api/x.py"]}),
        ({"e2e": "3.b"}, {"areas": ["api"]}),
        ({"e2e": "3.b"}, {"areas": ["h:api"]}),
        ({"e2e": "3.b"}, {"e2e": ""}),
        ({"e2e": "3.b"}, {"key": "login-page"}),
        ({"e2e": "3.b"}, {"depends_on": ["login-page"]}),
    ],
)
def test_an_encrypted_room_refuses_readable_text(sealed: Any, brief: dict, task: dict) -> None:
    ada = sealed.join("ada")
    reply = _ask(ada, "publish", brief=brief, tasks=[{**SEALED_TASK, **task}])
    assert (reply["ok"], reply["reason"], reply["tasks"]) == (False, "invalid", [])
    assert sealed.room.brief.current is None and sealed.room.tasks.all() == []


@pytest.mark.parametrize(
    "readable",
    [
        {"title": "Build it"},
        {"branch": "feature/snacks"},
        {"repo_id": "github.com/x/y"},
        {"notes": [{"user_id": "ada", "text": "done", "timestamp": 1}]},
    ],
)
def test_an_encrypted_room_refuses_a_readable_snapshot(sealed: Any, readable: dict) -> None:
    ada = sealed.join("ada")
    task = _snapshot("T1", **{"title": "", "e2e": "3.blob", **readable})
    assert _ask(ada, "restore", brief={"e2e": "3.b", "rev": 1}, snapshot=[task])["reason"] == "invalid"
    assert sealed.room.tasks.all() == []


def test_an_oversized_blob_is_refused(sealed: Any) -> None:
    ada = sealed.join("ada")
    big = "x" * (MAX_PLAN_BLOB_CHARS + 1)
    assert _ask(ada, "publish", brief={"e2e": big})["reason"] == "limit"
    assert _ask(ada, "publish", brief={"e2e": "3.b"}, tasks=[{"key": "1", "e2e": big}])["reason"] == "limit"


def test_a_reply_stays_within_what_a_daemon_accepts(monkeypatch: pytest.MonkeyPatch) -> None:
    tasks = [_remembered(f"T{n}", status="done", updated_at=T0 + n) for n in range(1, 6)]
    tasks.append(_remembered("T6"))
    size = len(tasks[0].model_dump_json())
    monkeypatch.setattr(brief_module, "REPLY_TASK_BYTES", size * 3)
    assert [t.task_id for t in brief_module._within_budget(tasks)] == ["T4", "T5", "T6"]
