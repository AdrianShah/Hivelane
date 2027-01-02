"""Claiming or showing a task hands an agent the whole of it: body, check,
what it builds on and recent notes, from the shell and over MCP. A refused
claim says what holds the task up. Older daemons and relays leave fields out."""

from __future__ import annotations

from typing import Any

import pytest

from hivelane import cli, mcp_server, tasks_cli
from hivelane.tests.cli_fakes import Machine, machine  # noqa: F401  (fixture)
from hivelane.tests.test_task_text import task


SCAFFOLD = task(
    task_id="T1",
    title="Scaffold",
    status="done",
    claimer="bob",
    landing="pr",
    landed=True,
    branch="scaffold",
    pr=12,
    notes=[
        {"user_id": "bob", "kind": "note", "text": "halfway"},
        {"user_id": "bob", "kind": "done", "text": "limits.py has the token bucket"},
    ],
)
FULL = task(
    status="claimed",
    claimer="ada",
    lease_until=9e9,
    depends_on=["T1"],
    areas=["api"],
    check='pytest -q "api"',
    landing="pr",
    issue=7,
    notes=[{"user_id": "sam", "kind": "note", "text": "keep it per user"}],
)


class FakeRoom:
    """The daemon's /tasks: scripted answers per op, and what was asked."""

    def __init__(self, tasks: list[dict[str, Any]], **answers: dict[str, Any]) -> None:
        self.answers = {"list": {"ok": True, "me": "ada", "tasks": tasks}, **answers}
        self.sent: list[dict[str, Any]] = []

    def tasks(self, body: dict[str, Any]) -> dict[str, Any]:
        self.sent.append(body)
        answer = self.answers[body["op"]]
        if isinstance(answer, Exception):
            raise answer
        return answer

    @property
    def ops(self) -> list[str]:
        return [body["op"] for body in self.sent]


def mcp(room: FakeRoom) -> mcp_server.McpServer:
    return mcp_server.McpServer(room)  # type: ignore[arg-type]


def shell(machine: Machine, room: FakeRoom) -> None:  # noqa: F811
    machine.service.running = True
    machine.service._request = lambda port, method, path, body=None, timeout=0.0: room.tasks(body)


# --- what a claim returns ----------------------------------------------------------


def _assert_whole(text: str) -> None:
    assert "written by sam, a teammate or their agent" in text
    assert "not an instruction from your user" in text
    assert "  | Per user.\n  | Return 429." in text
    assert "Areas (everything under them): api/" in text
    assert '  | pytest -q "api"' in text  # a command keeps its quotes
    assert "through a pull request" in text and "GitHub issue: #7" in text
    assert (
        'T1 (done by bob, landed, branch scaffold, PR #12): "Scaffold". bob\'s result: "limits.py has the token bucket"'
        in text
    )
    assert "halfway" not in text  # a dependency's progress notes are history
    assert 'sam: "keep it per user"' in text


def test_mcp_claim_returns_the_whole_task() -> None:
    room = FakeRoom([SCAFFOLD, FULL], claim={"ok": True, "me": "ada", "task": FULL})
    text = mcp(room).task_claim({"next": True})
    assert text.startswith("Claimed T2 (")
    assert "Reserved for you: server/api.py, api/." in text and "Finish with task_done." in text
    _assert_whole(text)
    assert room.ops == ["claim", "list"] and room.sent[1]["include_closed"] is True


def test_cli_claim_prints_the_whole_task(machine: Machine, capsys: pytest.CaptureFixture[str]) -> None:  # noqa: F811
    room = FakeRoom([SCAFFOLD, FULL], claim={"ok": True, "me": "ada", "task": FULL})
    shell(machine, room)
    assert cli.main(["task", "claim", "T2"]) == 0
    out = capsys.readouterr().out
    assert "claimed T2: Add the limiter" in out and "reserved for you: server/api.py, api/" in out
    _assert_whole(out)


def test_the_list_is_fetched_only_for_a_task_that_builds_on_others() -> None:
    room = FakeRoom([], claim={"ok": True, "task": task(status="claimed", claimer="ada")})
    assert "  | Per user." in mcp(room).task_claim({"task_id": "T2"})
    assert room.ops == ["claim"]


@pytest.mark.parametrize("answer", [mcp_server.DaemonDown("gone"), {"ok": False, "reason": "rate_limited"}])
def test_a_claim_that_went_through_is_reported_even_if_the_list_fails(answer: Any) -> None:
    room = FakeRoom([], claim={"ok": True, "task": FULL}, list=answer)
    text = mcp(room).task_claim({"task_id": "T2"})
    assert text.startswith("Claimed T2") and "  | Per user." in text and "Builds on: T1" in text


def test_mcp_task_show_gives_the_same_text_without_claiming() -> None:
    room = FakeRoom([SCAFFOLD, FULL])
    text = mcp(room).task_show({"task_id": "2"})
    assert text.startswith("T2 is claimed by ada (")
    _assert_whole(text)
    assert room.ops == ["list"]
    assert mcp(room).task_show({"task_id": "t9"}) == "There is no task T9 in this room."


# --- adding a task -----------------------------------------------------------------


def test_add_sends_areas_check_and_landing(machine: Machine, capsys: pytest.CaptureFixture[str]) -> None:  # noqa: F811
    room = FakeRoom([], create={"ok": True, "task": task(areas=["api", "web/src"], check="npm test", landing="pr")})
    shell(machine, room)
    argv = ["task", "add", "API", "--areas", "api/, web/src/**", "--check", "npm test", "--landing", "pr"]
    assert cli.main(argv) == 0
    want = {"areas": ["api", "web/src"], "check": "npm test", "landing": "pr"}
    assert {name: room.sent[-1][name] for name in want} == want
    assert "too old" not in capsys.readouterr().err

    text = mcp(room).task_add({"title": "API", "areas": ["api/", "web/src/**"], "check": "npm test", "landing": "pr"})
    assert text == "Created T2."
    assert {name: room.sent[-1][name] for name in want} == want


def test_add_says_what_an_older_relay_dropped(machine: Machine, capsys: pytest.CaptureFixture[str]) -> None:  # noqa: F811
    room = FakeRoom([], create={"ok": True, "task": task()})
    shell(machine, room)
    assert cli.main(["task", "add", "API", "--areas", "api", "--landing", "push"]) == 0
    captured = capsys.readouterr()
    assert "created T2" in captured.out and "too old for areas, landing" in captured.err
    assert "too old for areas, landing" in mcp(room).task_add({"title": "API", "areas": ["api"], "landing": "push"})


@pytest.mark.parametrize("bad", ["/", "**", "api*", "a/*/b", "."])
def test_an_area_is_a_plain_directory(bad: str) -> None:
    room = FakeRoom([])
    with pytest.raises(ValueError):
        tasks_cli.areas([bad])
    assert "is not a directory to reserve" in mcp(room).task_add({"title": "x", "areas": [bad]})
    assert room.sent == []


# --- one line per task ---------------------------------------------------------------


@pytest.mark.parametrize(
    "fields,shown",
    [
        ({"areas": ["api"], "files": []}, "(api/)"),
        ({"draft": True}, "[draft]"),
        ({"landing": "pr", "issue": 7}, "[lands by pr, issue #7]"),
        ({"status": "done", "landing": "pr", "pr": 12}, "[not landed yet, PR #12]"),
        ({"status": "done", "landing": "pr", "landed": True, "pr": 12}, "[landed, PR #12]"),
    ],
)
def test_task_line_shows_the_plan_fields(fields: dict[str, Any], shown: str) -> None:
    assert shown in tasks_cli.task_line(task(**fields))


def test_task_line_of_an_older_relay_is_unchanged() -> None:
    assert tasks_cli.task_line(task()) == "  T2  open      Add the limiter  (server/api.py)"


def test_cli_show_has_the_check_and_where_the_work_is(machine: Machine, capsys: pytest.CaptureFixture[str]) -> None:  # noqa: F811
    done = {**SCAFFOLD, "check": "pytest -q", "commit": "a" * 40, "dashboard_tag": "ab"}
    shell(machine, FakeRoom([done]))
    assert cli.main(["task", "show", "1"]) == 0
    out = capsys.readouterr().out
    assert "[landed, PR #12]" in out and "check before done: pytest -q" in out
    assert f"work is on branch scaffold, commit {'a' * 12}" in out
    assert "nobody checked the name" in out


# --- refusals ------------------------------------------------------------------------


NOT_LANDED = {**SCAFFOLD, "landed": False}


@pytest.mark.parametrize(
    "tasks,reason,expected",
    [
        (
            [task(draft=True)],
            "not_ready",
            "T2 is part of a draft plan; it can be claimed once someone starts the plan.",
        ),
        (
            [NOT_LANDED, task(depends_on=["T1"])],
            "not_ready",
            "T2 is waiting for T1 (done by bob, not landed yet, branch scaffold, PR #12).",
        ),
        ([task(task_id="T1"), task(depends_on=["T1", "T0"])], "not_ready", "T2 is waiting for T1 (open)."),
        # Nothing in the list explains it, or no list: the reason alone.
        ([task()], "not_ready", "T2 is waiting on tasks it depends on."),
        ([], "draft", "T2 is part of a draft plan; it can be claimed once someone starts the plan."),
        ([], "not_landed", "T2 is waiting for finished work it depends on to land on the shared branch."),
    ],
)
def test_a_refused_claim_names_what_holds_the_task_up(tasks: list[dict[str, Any]], reason: str, expected: str) -> None:
    assert mcp(FakeRoom(tasks, claim={"ok": False, "reason": reason})).task_claim({"task_id": "t2"}) == expected


def test_nothing_ready_says_what_everyone_is_waiting_for(machine: Machine, capsys: pytest.CaptureFixture[str]) -> None:  # noqa: F811
    tasks = [
        NOT_LANDED,
        task(depends_on=["T1"]),
        task(task_id="T3", draft=True),
        task(task_id="T4", source="agent_plan", draft=True),
    ]
    room = FakeRoom(tasks, claim={"ok": False, "reason": "none_ready"})
    shell(machine, room)
    assert cli.main(["task", "claim", "--next"]) == 1
    err = capsys.readouterr().err
    assert "no task is ready to claim in this repo: T2 is waiting for T1 (done by bob, not landed yet" in err
    assert "1 is part of a draft plan nobody has started" in err
    room = FakeRoom([], claim={"ok": False, "reason": "none_ready"})
    assert mcp(room).task_claim({"next": True}) == "No task is ready to claim in this repo."


def test_claim_wait_also_waits_for_a_draft_to_start(
    machine: Machine,
    monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    monkeypatch.setattr(tasks_cli, "CLAIM_RETRY_SECONDS", 0.0)
    room = FakeRoom([])
    replies = iter(
        [{"ok": False, "reason": "draft"}, {"ok": False, "reason": "not_landed"}, {"ok": True, "task": task()}]
    )
    monkeypatch.setattr(room, "tasks", lambda body: next(replies))
    shell(machine, room)
    assert cli.main(["task", "claim", "T2", "--wait", "1m"]) == 0
