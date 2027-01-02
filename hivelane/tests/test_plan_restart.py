"""An agent's plan keeps its room tasks when the daemon, the relay or both
restart (hivelane/plan_memory.py): against the relay's real task board, with
the connection, the disk and the restarts under the test's control."""

from __future__ import annotations

import asyncio
import json
import os
import re
import stat
import threading
from pathlib import Path
from typing import Any, Callable, Optional

import pytest

from hivelane import auth, plan_memory, plan_tasks
from hivelane.plan_memory import MAX_AGE_SECONDS, MAX_PLANS, PlanMemory
from hivelane.plan_tasks import PlanTasks
from server.tasks import TaskBoard, TaskError

KEY = ("claude-code", "s1", "")
LANE = "ada-claude"


class BoardRelay:
    """One member's connection to a room whose tasks a real TaskBoard keeps."""

    def __init__(self, board: Optional[TaskBoard] = None, **who: str) -> None:
        self.name = who.get("name", "ada")
        self.server = who.get("server", "ws://relay/ws")
        self.room = who.get("room", "ROOM")
        self.connected_since: Optional[float] = 1.0
        self.board = board or TaskBoard()
        self.now = 1000.0
        self.ops: list[str] = []
        # Awaited after the relay did the work and before its answer is read.
        self.before_reply: Optional[Callable[[], Any]] = None

    async def task_request(self, op: str, repo_id: str, **fields: Any) -> dict[str, Any]:
        if self.connected_since is None:
            return {"ok": False, "reason": "offline"}
        self.ops.append(op)
        self.now += 1.0
        if op == "list":
            return {"ok": True, "tasks": [t.model_dump() for t in self.board.list(repo_id, fields["include_closed"])]}
        if op == "create":
            fields["repo_id"] = repo_id
        try:
            task = getattr(self.board, op)(self.name, self.now, **fields)
        except TaskError as exc:
            return {"ok": False, "reason": exc.reason}
        if self.before_reply is not None:
            await self.before_reply()
        return {"ok": True, "task": task.model_dump()}

    def reconnect(self) -> None:
        self.connected_since = (self.connected_since or 0.0) + 1.0

    def restart(self) -> None:
        """The relay restarted: an empty room that counts from T1 again."""
        self.board = TaskBoard()
        self.now += 100.0
        self.reconnect()

    def tasks(self) -> list[tuple[str, str]]:
        return [(t.title, t.status) for t in self.board.all()]


def _todos(*items: tuple[str, str]) -> list[dict[str, str]]:
    return [{"content": c, "status": s} for c, s in items]


def _daemon() -> PlanTasks:
    """What a daemon that just started has: nothing but the files."""
    return PlanTasks(PlanMemory())


def _send(
    plans: PlanTasks,
    relay: BoardRelay,
    *lists: list[dict[str, str]],
    key: Any = KEY,
    repo: str = "repo",
    partial: bool = False,
) -> None:
    async def scenario() -> None:
        for steps in lists:
            plans.submit(relay, key, repo, LANE, steps, partial)
            await plans.idle()

    asyncio.run(scenario())


def _files() -> list[Path]:
    return sorted((Path(os.environ["HIVELANE_HOME"]) / "plans").glob("*"))


FIRST = _todos(("Read the code", "completed"), ("Add the limiter", "in_progress"), ("Write tests", "pending"))
FIRST_TASKS = [("Read the code", "done"), ("Add the limiter", "claimed"), ("Write tests", "claimed")]


# --- the daemon restarts ----------------------------------------------------------------


def test_the_same_list_after_a_restart_changes_nothing() -> None:
    relay = BoardRelay()
    _send(_daemon(), relay, FIRST)
    before = [t.model_dump() for t in relay.board.all()]
    relay.ops.clear()
    _send(_daemon(), relay, FIRST, FIRST)
    assert relay.ops == ["list"]
    assert [t.model_dump() for t in relay.board.all()] == before
    assert relay.tasks() == FIRST_TASKS


def test_a_changed_list_after_a_restart_updates_the_same_tasks() -> None:
    relay = BoardRelay()
    _send(_daemon(), relay, [*FIRST, *_todos(("Drop me", "pending"))])
    _send(
        _daemon(),
        relay,
        _todos(
            ("Read the code", "completed"),
            ("Add the limiter", "completed"),
            ("Write more tests", "in_progress"),
            ("Update docs", "pending"),
        ),
    )
    # Reworded in place, as without a restart. "Update docs" stands where
    # "Drop me" was, and so takes over its task.
    assert relay.tasks() == [
        ("Read the code", "done"),
        ("Add the limiter", "done"),
        ("Write more tests", "claimed"),
        ("Update docs", "claimed"),
    ]
    assert relay.board.get("T3").active and not relay.board.get("T4").active
    # Shorter again, in yet another daemon.
    _send(_daemon(), relay, _todos(("Write more tests", "completed")))
    assert [status for _, status in relay.tasks()] == ["done", "done", "done", "cancelled"]


def test_single_step_updates_after_a_restart_find_their_task() -> None:
    relay, first = BoardRelay(), _daemon()
    _send(
        first,
        relay,
        [{"content": "Add the limiter", "status": "in_progress", "id": "4"}],
        [{"content": "Write tests", "status": "pending", "id": "5"}],
        partial=True,
    )

    async def edit() -> None:
        first.note_edit(relay, KEY, "server/limits.py")
        await first.idle()

    asyncio.run(edit())
    # Claude Code sends only the id and the new status: the words and the
    # files must come back from the relay, not be wiped.
    _send(_daemon(), relay, [{"content": "", "status": "in_progress", "id": "5"}], partial=True)
    limiter, tests = relay.board.all()
    assert (limiter.title, limiter.files, limiter.active) == ("Add the limiter", ["server/limits.py"], True)
    assert (tests.title, tests.active) == ("Write tests", True)
    _send(
        _daemon(),
        relay,
        [{"content": "", "status": "completed", "id": "4"}],
        [{"content": "", "status": "removed", "id": "5"}],
        partial=True,
    )
    assert relay.tasks() == [("Add the limiter", "done"), ("Write tests", "cancelled")]


def test_edits_after_a_restart_add_to_the_files_the_step_had() -> None:
    relay, first, second = BoardRelay(), _daemon(), _daemon

    async def edit(plans: PlanTasks, rel: str) -> None:
        plans.note_edit(relay, KEY, rel)
        await plans.idle()

    _send(first, relay, FIRST)
    asyncio.run(edit(first, "a.py"))
    plans = second()
    _send(plans, relay, FIRST)
    asyncio.run(edit(plans, "b.py"))
    assert relay.board.get("T2").files == ["a.py", "b.py"]


def test_a_claim_that_lapsed_while_the_daemon_was_down_is_taken_back() -> None:
    relay = BoardRelay()
    _send(_daemon(), relay, FIRST)
    relay.now += 9 * 3600
    assert len(relay.board.sweep(relay.now)) == 2
    _send(_daemon(), relay, FIRST)
    assert relay.tasks() == FIRST_TASKS
    assert relay.board.get("T2").active and not relay.board.get("T3").active


def test_a_task_a_teammate_took_over_meanwhile_is_left_alone() -> None:
    relay = BoardRelay()
    _send(_daemon(), relay, FIRST)
    relay.now += 9 * 3600
    relay.board.sweep(relay.now)
    relay.board.claim("bob", relay.now, task_id="T3")
    bobs = relay.board.get("T3").model_dump()
    plans = _daemon()
    _send(plans, relay, FIRST)
    # Not added a second time while nothing changed...
    assert len(relay.board.all()) == 3
    # ...and dropping the step does not cancel bob's work.
    _send(plans, relay, _todos(("Read the code", "completed"), ("Add the limiter", "in_progress")))
    assert relay.board.get("T3").model_dump() == bobs


def test_a_restarted_daemon_waits_for_its_link(monkeypatch: pytest.MonkeyPatch) -> None:
    relay = BoardRelay()
    _send(_daemon(), relay, FIRST)
    monkeypatch.setattr(plan_tasks, "LINK_POLL_SECONDS", 0.01)

    async def scenario(plans: PlanTasks, joins: bool) -> None:
        relay.connected_since = None
        plans.submit(relay, KEY, "repo", LANE, _todos(("Read the code", "completed"), ("Add the limiter", "completed")))
        await asyncio.sleep(0.05)
        if joins:
            relay.connected_since = 7.0
        await plans.idle()

    monkeypatch.setattr(plan_tasks, "LINK_WAIT_SECONDS", 0.05)
    asyncio.run(scenario(_daemon(), joins=False))
    assert relay.tasks() == FIRST_TASKS  # no relay: given up, nothing guessed
    monkeypatch.setattr(plan_tasks, "LINK_WAIT_SECONDS", 30.0)
    asyncio.run(scenario(_daemon(), joins=True))
    assert [status for _, status in relay.tasks()] == ["done", "done", "cancelled"]


def _reconnected(plans: PlanTasks, relay: BoardRelay) -> None:
    """The relay admitted the connection (again), and the plans caught up."""

    async def scenario() -> None:
        relay.reconnect()
        plans.joined(relay)
        await plans.idle()

    asyncio.run(scenario())


def test_a_plan_sent_without_a_relay_becomes_tasks_once_there_is_one() -> None:
    relay, plans = BoardRelay(), _daemon()
    relay.connected_since = None
    _send(plans, relay, FIRST)
    assert relay.tasks() == []
    _reconnected(plans, relay)
    assert relay.tasks() == FIRST_TASKS
    # Once: later links find nothing left to send.
    relay.ops.clear()
    _reconnected(plans, relay)
    assert relay.ops == []
    # And a daemon after this one knows the tasks.
    _send(_daemon(), relay, FIRST)
    assert relay.tasks() == FIRST_TASKS


def test_what_changed_while_the_link_was_down_is_sent_once_it_is_back(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(plan_tasks, "LINK_WAIT_SECONDS", 0.0)
    relay, plans = BoardRelay(), _daemon()
    _send(plans, relay, FIRST)
    link, relay.connected_since = relay.connected_since, None
    done = _todos(("Read the code", "completed"), ("Add the limiter", "completed"), ("Write tests", "in_progress"))
    _send(plans, relay, done)
    assert relay.tasks() == FIRST_TASKS
    relay.connected_since = link
    _reconnected(plans, relay)
    assert relay.tasks() == [("Read the code", "done"), ("Add the limiter", "done"), ("Write tests", "claimed")]
    assert relay.board.get("T3").active


def test_a_link_that_drops_halfway_through_a_plan_loses_no_step(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(plan_tasks, "LINK_WAIT_SECONDS", 0.0)
    relay, plans = BoardRelay(), _daemon()

    async def drop() -> None:
        relay.connected_since, relay.before_reply = None, None

    relay.before_reply = drop
    _send(plans, relay, FIRST[1:])
    assert relay.tasks() == [("Add the limiter", "claimed")]
    _reconnected(plans, relay)
    assert relay.tasks() == FIRST_TASKS[1:]


def test_a_new_link_wakes_only_the_plans_of_its_own_room_that_missed_something() -> None:
    plans, here, there = _daemon(), BoardRelay(), BoardRelay(room="OTHER")
    _send(plans, here, FIRST)
    there.connected_since = None
    _send(plans, there, FIRST)
    here.ops.clear()
    _reconnected(plans, here)
    # Tasks whose agent may be long gone are not made again for a new room.
    assert here.ops == [] and there.tasks() == []


def test_closing_remembers_the_task_being_made() -> None:
    relay, plans = BoardRelay(), _daemon()

    async def scenario() -> None:
        asked = asyncio.Event()

        async def slow() -> None:
            asked.set()
            await asyncio.sleep(0.05)

        relay.before_reply = slow
        plans.submit(relay, KEY, "repo", LANE, _todos(("One", "pending"), ("Two", "pending")))
        await asked.wait()
        await plans.aclose()

    asyncio.run(scenario())
    assert relay.tasks() == [("One", "claimed")]
    relay.before_reply = None
    _send(_daemon(), relay, _todos(("One", "pending"), ("Two", "pending")))
    assert relay.tasks() == [("One", "claimed"), ("Two", "claimed")]


# --- the relay restarts --------------------------------------------------------------------


@pytest.mark.parametrize("daemon_too", [False, True])
def test_a_relay_restart_makes_the_open_tasks_again_once(daemon_too: bool) -> None:
    relay, plans = BoardRelay(), _daemon()
    _send(plans, relay, FIRST)
    relay.restart()
    if daemon_too:
        plans = _daemon()
    # Only the last step changed; the unchanged one is missing there as well.
    changed = _todos(
        ("Read the code", "completed"), ("Add the limiter", "in_progress"), ("Write more tests", "pending")
    )
    _send(plans, relay, changed, changed)
    assert relay.tasks() == [("Add the limiter", "claimed"), ("Write more tests", "claimed")]
    # The new ids are the ones remembered.
    _send(_daemon(), relay, _todos(("Read the code", "completed"), ("Add the limiter", "completed")))
    assert relay.tasks() == [("Add the limiter", "done"), ("Write more tests", "cancelled")]


@pytest.mark.parametrize("daemon_too", [False, True])
def test_an_id_that_names_another_task_now_is_not_touched(daemon_too: bool) -> None:
    relay, plans = BoardRelay(), _daemon()
    _send(plans, relay, FIRST)
    relay.restart()
    # The new room's T1 to T3: ada's own by hand, a teammate's, and a step of
    # another chat of ada's.
    relay.board.create("ada", relay.now, title="By hand", repo_id="repo", claim=True)
    relay.board.create("bob", relay.now, title="Bob's", repo_id="repo", claim=True)
    relay.board.create("ada", relay.now, title="Write tests", repo_id="repo", claim=True, source="agent_plan")
    others = [t.model_dump() for t in relay.board.all()]
    if daemon_too:
        plans = _daemon()
    _send(plans, relay, _todos(("Add the limiter", "completed")))
    assert [t.model_dump() for t in relay.board.all()][:3] == others
    assert relay.tasks()[3:] == [("Add the limiter", "done")]


def test_a_relay_restart_halfway_through_a_list_loses_no_step() -> None:
    relay, plans = BoardRelay(), _daemon()
    _send(plans, relay, _todos(("One", "pending"), ("Two", "pending")))

    async def restart() -> None:
        relay.before_reply = None
        relay.restart()

    # "One" was found in order before the relay went away.
    relay.before_reply = restart
    _send(plans, relay, _todos(("One", "pending"), ("Two", "in_progress"), ("Three", "pending")))
    assert sorted(relay.tasks()) == [("One", "claimed"), ("Three", "claimed"), ("Two", "claimed")]


def test_a_dropped_link_alone_keeps_the_tasks() -> None:
    relay, plans = BoardRelay(), _daemon()
    _send(plans, relay, FIRST)
    relay.reconnect()
    relay.ops.clear()
    _send(plans, relay, FIRST, FIRST)
    assert relay.ops == ["list"] and relay.tasks() == FIRST_TASKS


# --- whose plan it is -----------------------------------------------------------------------


def test_two_sessions_with_the_same_steps_keep_their_own_tasks() -> None:
    relay, plans = BoardRelay(), _daemon()
    other = ("claude-code", "s2", "")
    _send(plans, relay, FIRST)
    _send(plans, relay, FIRST, key=other)
    assert len(relay.board.all()) == 6
    plans = _daemon()
    # The second session speaks first after the restart.
    _send(plans, relay, _todos(("Read the code", "completed"), ("Add the limiter", "completed")), key=other)
    assert relay.tasks() == [
        *FIRST_TASKS,
        ("Read the code", "done"),
        ("Add the limiter", "done"),
        ("Write tests", "cancelled"),
    ]
    _send(plans, relay, FIRST)
    assert relay.tasks()[:3] == FIRST_TASKS and len(relay.board.all()) == 6


@pytest.mark.parametrize(
    "change",
    [
        {"key": ("claude-code", "s2", "")},
        {"key": ("codex", "s1", "")},
        {"key": ("claude-code", "s1", "sub-1")},
        {"repo": "another"},
        {"room": "OTHER"},
        {"server": "wss://elsewhere/ws"},
        {"name": "bob"},
    ],
)
def test_another_plan_never_matches(change: dict[str, Any]) -> None:
    relay = BoardRelay()
    _send(_daemon(), relay, FIRST)
    before = [t.model_dump() for t in relay.board.all()]
    # The same board on purpose: only the identity can tell them apart.
    other = BoardRelay(relay.board, **{k: v for k, v in change.items() if k in ("room", "server", "name")})
    where = {k: v for k, v in change.items() if k in ("key", "repo")}
    _send(_daemon(), other, _todos(("Add the limiter", "completed")), **where)
    assert [t.model_dump() for t in relay.board.all()][:3] == before
    assert len(relay.board.all()) == 4


# --- the files -----------------------------------------------------------------------------


def test_the_file_is_private_and_holds_no_text(monkeypatch: pytest.MonkeyPatch) -> None:
    writers = []
    write = auth.write_private
    monkeypatch.setattr(auth, "write_private", lambda *a: (writers.append(threading.current_thread()), write(*a)))
    _send(_daemon(), BoardRelay(), [{"content": "Add the limiter", "status": "in_progress", "id": "limiter-step"}])
    (path,) = _files()
    assert re.fullmatch(r"[0-9a-f]{32}\.json", path.name)
    text = path.read_text(encoding="utf-8")
    for word in ("limiter", "ada", "ROOM", "repo", "s1", "claude"):
        assert word not in text
    assert json.loads(text)["steps"][0]["task_id"] == "T1"
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    # Never on the event loop, which the hooks share.
    assert writers and threading.main_thread() not in writers


GOOD = {"task_id": "T1", "created_at": 1002.0, "status": "pending", "closed": False, "title": "0" * 16, "agent_id": ""}


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"{",
        b"\xff\xfe\x00",
        b"null",
        b"[]",
        b"{}",
        b'{"v":1,"steps":7}',
        b'{"v":1,"steps":[7]}',
        b"[" * 50_000,
        *(
            json.dumps({"v": 1, "steps": [{**GOOD, **bad}]}).encode()
            for bad in (
                {"task_id": "T1; rm"},
                {"task_id": 1},
                {"created_at": "1"},
                {"created_at": True},
                {"created_at": float("nan")},
                {"status": "odd"},
                {"status": []},
                {"closed": 1},
                {"title": "Add the limiter"},
                {"agent_id": None},
                {"extra": 1},
            )
        ),
    ],
)
def test_a_damaged_file_costs_only_the_memory(content: bytes) -> None:
    relay = BoardRelay()
    _send(_daemon(), relay, FIRST)
    (path,) = _files()
    path.write_bytes(content)
    plans = _daemon()
    assert not path.exists()
    _send(plans, relay, FIRST)
    assert len(relay.board.all()) == 6  # as before there was a memory
    _send(_daemon(), relay, FIRST)
    assert len(relay.board.all()) == 6  # and it works again


def test_a_file_too_big_or_from_a_newer_version_is_ignored() -> None:
    _send(_daemon(), BoardRelay(), FIRST)
    (path,) = _files()
    good = path.read_text(encoding="utf-8")
    for text in (good + " " * plan_memory.MAX_FILE_BYTES, good.replace('"v":1', '"v":2')):
        path.write_text(text, encoding="utf-8")
        assert PlanMemory().recall(path.stem) == ()
    path.write_text(good, encoding="utf-8")
    assert len(PlanMemory().recall(path.stem)) == 3


def test_stale_and_surplus_files_are_deleted(monkeypatch: pytest.MonkeyPatch) -> None:
    relay, plans = BoardRelay(), _daemon()
    monkeypatch.setattr(relay.board, "max_open", 10_000)
    for number in range(MAX_PLANS + 3):
        _send(plans, relay, _todos(("One", "pending")), key=("claude-code", f"s{number}", ""))
        for path in _files():  # every earlier file a second older
            os.utime(path, (path.stat().st_atime, path.stat().st_mtime - 1))
    assert len(_files()) == MAX_PLANS
    folder = _files()[0].parent
    for path in [*_files()[:5], folder / "left.json.1.ab.tmp"]:
        path.touch()
        os.utime(path, (1.0, path.stat().st_mtime - MAX_AGE_SECONDS - 60))
    _daemon()
    assert len(_files()) == MAX_PLANS - 5 and not list(folder.glob("*.tmp"))


def test_a_finished_or_dropped_plan(monkeypatch: pytest.MonkeyPatch) -> None:
    relay = BoardRelay()
    done = _todos(("One", "completed"), ("Two", "completed"))
    _send(_daemon(), relay, done)
    # Kept: the agent may send the finished list once more, with another step.
    _send(_daemon(), relay, [*done, *_todos(("Three", "pending"))])
    assert relay.tasks() == [("One", "done"), ("Two", "done"), ("Three", "claimed")]
    # Nothing left on the list: nothing to remember.
    plans = _daemon()
    _send(plans, relay, [])
    assert relay.tasks()[2] == ("Three", "cancelled") and _files() == []


def test_a_disk_that_cannot_be_written_does_not_stop_the_tasks(monkeypatch: pytest.MonkeyPatch) -> None:
    def full(*_: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(auth, "write_private", full)
    relay = BoardRelay()
    _send(_daemon(), relay, FIRST)
    assert relay.tasks() == FIRST_TASKS and _files() == []
