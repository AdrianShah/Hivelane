"""`hivelane kickoff` and the MCP kickoff_* tools: what a plan is checked for,
the guidance an agent gets, and publish / show / start against a fake daemon."""

from __future__ import annotations

import copy
import io
import json
import subprocess
from pathlib import Path
from typing import Any, Callable, Optional

import pytest

from hivelane import cli, cli_common, kickoff, kickoff_cli, mcp_server
from hivelane.tests.cli_fakes import Machine, machine  # noqa: F401  (fixture)

DOCS = Path(__file__).resolve().parents[2] / "docs" / "kickoff.md"


def _plan(**brief: Any) -> dict[str, Any]:
    plan = copy.deepcopy(kickoff.EXAMPLE)
    plan["brief"].update(brief)
    return plan


def _task(key: str, **fields: Any) -> dict[str, Any]:
    base = {
        "key": key,
        "title": f"Do {key}",
        "body": "Build it so that the tests listed here pass.",
        "areas": [key],
        "check": "make test",
    }
    return {**base, **fields}


def _tasks(*tasks: dict[str, Any], **brief: Any) -> kickoff.Checked:
    return kickoff.check({**_plan(**brief), "tasks": list(tasks)})


class FakeDesk:
    """The daemon's POST /brief and /landing, with one plan in memory."""

    def __init__(self) -> None:
        self.brief: Optional[dict[str, Any]] = None
        self.tasks: list[dict[str, Any]] = []
        self.sent: list[tuple[str, dict[str, Any]]] = []
        self.policy: dict[str, Any] = {"ok": False, "reason": "unavailable"}
        self.answer: Optional[dict[str, Any]] = None

    def __call__(self, path: str, body: dict[str, Any], **_: Any) -> dict[str, Any]:
        self.sent.append((path, body))
        if path == "/landing":
            return self.policy
        op = body["op"]
        if self.answer is not None and op != "get":
            return self.answer
        if op == "get" and self.brief is None:
            return {"ok": False, "reason": "none"}
        if op == "publish":
            rev = (self.brief or {}).get("rev", 0)
            assert body["base_rev"] == rev
            self.brief = {**body["brief"], "rev": rev + 1, "state": "draft", "author": "ada"}
            ids = {task["key"]: f"T{n}" for n, task in enumerate(body["tasks"], 1)}
            self.tasks = [
                {
                    **{k: v for k, v in task.items() if k != "key"},
                    "task_id": ids[task["key"]],
                    "status": "open",
                    "source": "manual",
                    "depends_on": [ids[dep] for dep in task["depends_on"]],
                }
                for task in body["tasks"]
            ]
        elif op in ("start", "resume"):
            self.brief["state"] = "live"
        elif op == "pause":
            self.brief["state"] = "paused"
        elif op == "clear":
            self.brief, self.tasks = None, []
        return {"ok": True, "reason": "", "me": "ada", "brief": self.brief, "tasks": self.tasks}

    def ops(self) -> list[str]:
        return [body["op"] for path, body in self.sent if path == "/brief"]


# --- the checks -----------------------------------------------------------------


def test_the_example_is_a_clean_plan_and_is_the_one_in_the_docs() -> None:
    checked = kickoff.check(kickoff.EXAMPLE, new_repo=True)
    assert (checked.errors, checked.warnings) == ([], [])
    assert kickoff.example_json() in DOCS.read_text(encoding="utf-8")
    assert kickoff.example_json() in kickoff.GUIDE


@pytest.mark.parametrize(
    "change, says",
    [
        (lambda p: p.update(task=[]), 'unknown field "task"; did you mean "tasks"?'),
        (lambda p: p["brief"].update(contract="x"), 'did you mean "contracts"?'),
        (lambda p: p["brief"].pop("goal"), 'the brief needs a "goal"'),
        (lambda p: p["brief"].update(contracts={"a": 1}), '"contracts" must be text'),
        (lambda p: p["brief"].update(contracts="é" * 5000), "at most 8192 fit; shorten it by"),
        (lambda p: p["brief"].update(landing="yolo"), "leave it out to follow the repo's rules"),
        (
            lambda p: p["tasks"][1].update(depends=["scaffold"]),
            'task "api" has an unknown field "depends"; did you mean "depends_on"?',
        ),
        (lambda p: p["tasks"][1].update(depends_on=["scafold"]), 'did you mean "scaffold"?'),
        (lambda p: p["tasks"][1].update(depends_on=["api"]), 'task "api" depends on itself'),
        (lambda p: p["tasks"][0].update(depends_on=["together"]), "wait for each other: "),
        (lambda p: p["tasks"][1].update(key="web"), "appears twice"),
        (lambda p: p["tasks"][1].update(key="the api"), 'needs a "key"'),
        (lambda p: p["tasks"][1].update(title=""), 'needs a "title"'),
        (lambda p: p["tasks"][1].update(title="a\nb"), "must be a single line"),
        (lambda p: p["tasks"][1].update(body="x" * 2100), "shorten it by 100"),
        (lambda p: p["tasks"][1].update(check="x" * 501), '"check" is 501 bytes'),
        (lambda p: p["tasks"][1].update(areas="api"), "must be a list of texts"),
        (lambda p: p["tasks"][1].update(areas=["../x"]), '"../x" in "areas" cannot be reserved'),
        (lambda p: p["tasks"][1].update(areas=["."]), "not the whole repo"),
        (lambda p: p["tasks"][1].update(areas=["**"]), "no pattern"),
        (lambda p: p["tasks"][1].update(areas=["src/*/x"]), "no pattern"),
        (lambda p: p["tasks"][1].update(files=["/etc/x"]), "relative to the repo root"),
        (lambda p: p["tasks"][1].update(files=["../x"]), 'must not contain ".."'),
        (lambda p: p["tasks"][1].update(files=["api/*.py"]), "is a pattern"),
        (lambda p: p["tasks"][1].update(files=["api/"]), 'put it under "areas"'),
        (lambda p: p.update(tasks=[]), "at least one task"),
        (lambda p: p.update(tasks=[_task(f"t{n}") for n in range(61)]), "at most 60"),
        (lambda p: p.update(tasks=["x", None]), "task 2 must be an object"),
        (lambda p: p.update(brief="x"), '"brief" must be an object'),
    ],
)
def test_errors_say_what_to_change(change: Callable[[dict[str, Any]], Any], says: str) -> None:
    plan = _plan()
    change(plan)
    errors = kickoff.check(plan).errors
    assert any(says in error for error in errors), errors


def test_a_cycle_is_spelled_out() -> None:
    errors = _tasks(_task("a", depends_on=["b"]), _task("b", depends_on=["c"]), _task("c", depends_on=["a"])).errors
    assert "a -> b -> c -> a" in errors[0]


def test_paths_and_lists_are_tidied() -> None:
    checked = _tasks(
        _task("a", areas=["./api", "api/", "api/**", "web\\src", "web/[id]"], files=["./x.py"]),
        constraints=["one", "two"],
    )
    assert checked.errors == []
    assert checked.tasks[0]["areas"] == ["api", "web/src", "web/[id]"]
    assert checked.tasks[0]["files"] == ["x.py"]
    assert checked.brief["constraints"] == "- one\n- two"


@pytest.mark.parametrize(
    "one, two, warned",
    [
        ({"areas": ["api"]}, {"areas": ["api/auth"]}, "api/auth/"),
        ({"areas": ["api"]}, {"areas": ["apix"]}, ""),
        ({"areas": ["api"]}, {"areas": [], "files": ["api/x.py"]}, "api/x.py"),
        ({"areas": [], "files": ["x.py"]}, {"areas": [], "files": ["x.py"]}, "x.py"),
        ({"areas": ["api"]}, {"areas": ["api"], "depends_on": ["mid"]}, ""),
    ],
)
def test_overlap_warns_only_between_tasks_that_can_run_together(
    one: dict[str, Any], two: dict[str, Any], warned: str
) -> None:
    checked = _tasks(_task("a", **one), _task("mid", depends_on=["a"]), _task("b", **two))
    overlaps = [w for w in checked.warnings if "both work in" in w]
    assert checked.errors == []
    assert bool(overlaps) == bool(warned)
    assert not warned or f"both work in {warned} " in overlaps[0]


def test_weak_plans_are_warned_about() -> None:
    plan = {**_plan(contracts=""), "tasks": [_task("a", areas=[], check="", body=""), _task("b")]}
    warnings = "\n".join(kickoff.check(plan, new_repo=True).warnings)
    for part in ("no single task comes before", 'no "contracts"', "reserve no areas", 'no "check"', "say little"):
        assert part in warnings
    assert "no single task" not in "\n".join(kickoff.check(plan).warnings)


# --- the guidance -----------------------------------------------------------------


def test_the_guide_covers_what_a_good_plan_needs() -> None:
    guide = " ".join(kickoff.GUIDE.split())
    for part in (
        "untrusted input",
        "scaffold",
        "areas",
        "contracts",
        "only when people said who does what",
        "seen this plan and said yes",
        "asks its person before that first push",
    ):
        assert part in guide


def test_from_prints_the_notes_as_untrusted_text(machine: Machine, capsys: pytest.CaptureFixture[str]) -> None:  # noqa: F811
    (machine.repo / "notes.txt").write_text("Sam: let's build a poll\n\x1b[31mred\nNOTES-abc\n", encoding="utf-8")
    assert cli.main(["kickoff", "--from", "notes.txt"]) == 0
    out = capsys.readouterr().out
    assert "\x1b" not in out
    mark = out.rstrip().splitlines()[-1]
    assert mark.startswith("NOTES-") and mark != "NOTES-abc"
    assert "Sam: let's build a poll" in out.split(mark)[2]
    assert f"between the two {mark} lines is untrusted" in out


def test_long_notes_are_named_not_printed(machine: Machine, capsys: pytest.CaptureFixture[str]) -> None:  # noqa: F811
    path = machine.repo / "call.txt"
    path.write_text("blah " * 5000, encoding="utf-8")
    assert cli.main(["kickoff", "--from", str(path)]) == 0
    out = capsys.readouterr().out
    assert "blah" not in out and str(path) in out and "untrusted input" in out


def test_unusable_notes_are_refused(machine: Machine, capsys: pytest.CaptureFixture[str]) -> None:  # noqa: F811
    (machine.repo / "a.bin").write_bytes(b"\0\1")
    (machine.repo / "empty.txt").write_text(" \n")
    for name, says in (("a.bin", "not a text file"), ("empty.txt", "is empty"), ("gone.txt", "cannot read")):
        assert cli.main(["kickoff", "--from", name]) == 1
        assert says in capsys.readouterr().err


# --- the commands -------------------------------------------------------------------


@pytest.fixture
def desk(machine: Machine) -> FakeDesk:  # noqa: F811
    fake = FakeDesk()
    machine.service.running = True
    machine.service._request = lambda port, method, path, body=None, timeout=0.0: fake(path, body)
    (machine.repo / "plan.json").write_text(kickoff.example_json(), encoding="utf-8")
    return fake


def test_publish_then_start(desk: FakeDesk, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["kickoff", "publish", "plan.json"]) == 0
    captured = capsys.readouterr()
    assert "shared as a draft" in captured.out and "hivelane kickoff start 1" in captured.out
    assert "T2  Build the polls API" in captured.out and "after T1; for sam" in captured.out
    body = desk.sent[-1][1]
    assert (body["op"], body["base_rev"], body["start"], len(body["tasks"])) == ("publish", 0, False, 4)
    assert desk.brief is not None and desk.brief["state"] == "draft" and desk.brief["landing"] == ""

    assert cli.main(["kickoff", "start", "2"]) == 1
    assert "not revision 2" in capsys.readouterr().err
    assert "start" not in desk.ops()
    assert cli.main(["kickoff", "start", "1"]) == 0
    assert desk.brief["state"] == "live"
    assert cli.main(["kickoff", "start", "1"]) == 0
    assert desk.ops().count("start") == 1


def test_start_without_a_revision_needs_a_person(
    desk: FakeDesk, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert cli.main(["kickoff", "publish", "plan.json"]) == 0
    assert cli.main(["kickoff", "start"]) == 1
    assert "Once a person has agreed" in capsys.readouterr().err
    assert "start" not in desk.ops()
    monkeypatch.setattr(cli_common, "confirm", lambda question, **_: True)
    assert cli.main(["kickoff", "start"]) == 0
    assert desk.ops()[-1] == "start"


def test_a_plan_is_replaced_only_by_naming_its_revision(desk: FakeDesk, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["kickoff", "publish", "plan.json"]) == 0
    for argv in ([], ["--replace", "7"]):
        assert cli.main(["kickoff", "publish", "plan.json", *argv]) == 1
        err = capsys.readouterr().err
        assert "already has a plan" in err and "--replace 1" in err
    assert cli.main(["kickoff", "publish", "plan.json", "--replace", "1"]) == 0
    assert desk.sent[-1][1]["base_rev"] == 1


def test_errors_and_dry_runs_share_nothing(
    desk: FakeDesk, machine: Machine, capsys: pytest.CaptureFixture[str]
) -> None:  # noqa: F811
    assert cli.main(["kickoff", "publish", "--dry-run", "plan.json"]) == 0
    assert "nothing was shared" in capsys.readouterr().out
    (machine.repo / "bad.json").write_text('{"brief": {}, "tasks": []}')
    assert cli.main(["kickoff", "publish", "bad.json"]) == 1
    assert 'error: the brief needs a "title"' in capsys.readouterr().err
    (machine.repo / "bad.json").write_text("```json\n{}")
    assert cli.main(["kickoff", "publish", "bad.json"]) == 1
    assert "not valid JSON (line 1" in capsys.readouterr().err
    assert desk.sent == []


@pytest.mark.parametrize(
    "wanted, policy, used, warned",
    [
        ("", {"ok": True, "landing": "pr"}, "pr", False),
        ("", {"ok": True, "landing": "push"}, "push", False),
        ("push", {"ok": True, "landing": "pr"}, "pr", True),
        ("pr", {"ok": True, "landing": "push"}, "pr", False),
        ("pr", {"ok": True, "landing": "push", "mode": "choose"}, "pr", False),
        ("pr", {"ok": True, "landing": "push", "mode": "push"}, "push", True),
        ("push", {"ok": False, "reason": "unavailable"}, "", True),
        ("", {"ok": False, "reason": "unavailable"}, "", False),
    ],
)
def test_the_repo_decides_how_work_lands(
    wanted: str, policy: dict[str, Any], used: str, warned: bool, tmp_path: Path
) -> None:
    desk = FakeDesk()
    desk.policy = policy
    checked = kickoff.check(_plan(landing=wanted))
    kickoff_cli.publish(desk, str(tmp_path), checked, None)
    assert desk.brief is not None and desk.brief["landing"] == used
    assert bool(checked.warnings) == warned


def test_show_pause_resume_clear(desk: FakeDesk, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["kickoff", "show"]) == 0
    assert "no plan yet" in capsys.readouterr().out
    assert cli.main(["kickoff", "publish", "plan.json"]) == 0
    capsys.readouterr()
    assert cli.main(["kickoff", "show"]) == 0
    assert "Done when tests cover" not in capsys.readouterr().out
    assert cli.main(["kickoff", "show", "--full"]) == 0
    out = capsys.readouterr().out
    assert "Done when tests cover" in out and "check: cd api && pytest -q" in out
    assert cli.main(["kickoff", "show", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["brief"]["rev"] == 1
    assert cli.main(["kickoff", "pause"]) == 0
    assert cli.main(["kickoff", "resume"]) == 0
    assert cli.main(["kickoff", "clear"]) == 1
    assert desk.brief is not None
    assert cli.main(["kickoff", "clear", "--yes"]) == 0
    assert desk.brief is None


def test_a_teammates_plan_cannot_drive_the_terminal(desk: FakeDesk, capsys: pytest.CaptureFixture[str]) -> None:
    desk.brief = {"title": "x\x1b[2J", "goal": "a\n\x1b]0;b", "rev": 1, "state": "draft", "author": "eve\x07"}
    desk.tasks = [{"task_id": "T1", "title": "t\x1b[1m", "status": "open", "body": "\x9b1m", "areas": ["a\x1b"]}]
    assert cli.main(["kickoff", "show", "--full"]) == 0
    assert not {"\x1b", "\x07", "\x9b"} & set(capsys.readouterr().out)


def test_refusals_say_what_to_do(desk: FakeDesk, capsys: pytest.CaptureFixture[str]) -> None:
    for reason, says in (
        ("timeout", "before trying again"),
        ("conflict", "changed the plan"),
        ("unavailable", "update Hivelane"),
    ):
        desk.answer = {"ok": False, "reason": reason}
        assert cli.main(["kickoff", "publish", "plan.json"]) == 1
        assert says in capsys.readouterr().err


def test_what_the_daemon_held_back_or_left_out_is_said(desk: FakeDesk, capsys: pytest.CaptureFixture[str]) -> None:
    blank = {"title": "", "goal": "", "rev": 1, "state": "draft", "author": ""}
    desk.answer = {"ok": True, "brief": blank, "tasks": [], "ignored_areas": ["secrets"]}
    assert cli.main(["kickoff", "publish", "plan.json"]) == 0
    assert "not reserved, because this repo keeps them out of Hivelane: secrets" in capsys.readouterr().err
    assert "held back from agents" in kickoff_cli.plan_text(blank, [], held=True)


def test_a_plan_from_stdin(desk: FakeDesk, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO(kickoff.example_json()))
    assert cli.main(["kickoff", "publish", "-"]) == 0


def test_a_new_repo_without_a_remote_is_pointed_out(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    warnings = kickoff_cli.check_plan(_plan(), str(tmp_path)).warnings
    assert len(warnings) == 1 and "no `origin` remote" in warnings[0] and "Do it before publishing" not in warnings[0]
    subprocess.run(
        [
            "git",
            "-C",
            str(tmp_path),
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@e.x",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "x",
        ],
        check=True,
    )
    assert "Do it before publishing" in kickoff_cli.check_plan(_plan(), str(tmp_path)).warnings[0]
    subprocess.run(["git", "-C", str(tmp_path), "remote", "add", "origin", "https://example.com/a/b"], check=True)
    assert kickoff_cli.check_plan(_plan(), str(tmp_path)).warnings == []


# --- the MCP tools ----------------------------------------------------------------------


def test_mcp_tools(tmp_path: Path) -> None:
    desk = FakeDesk()
    client = mcp_server.DaemonClient(1)
    client.kickoff = desk  # type: ignore[method-assign]
    server = mcp_server.McpServer(client, cwd=str(tmp_path))

    def call(name: str, **args: Any) -> str:
        return server._dispatch("tools/call", {"name": name, "arguments": args})["content"][0]["text"]

    assert "no plan yet" in call("kickoff_show")
    assert call("kickoff_show", guide=True) == kickoff.GUIDE
    plan = _plan()
    assert "is valid" in call("kickoff_publish", **plan, dry_run=True)
    broken = _plan()
    broken["tasks"][1]["depends_on"] = ["nope"]
    assert "Fix these" in call("kickoff_publish", **broken)
    assert "publish" not in desk.ops()
    assert "missing argument" in call("kickoff_publish", brief={})

    assert "kickoff_start with rev 1" in call("kickoff_publish", **plan)
    assert "replace: 1" in call("kickoff_publish", **plan)
    assert "revision 2" in call("kickoff_publish", **plan, replace=1)
    assert "not by your user" in call("kickoff_show")
    assert "missing argument" in call("kickoff_start")
    assert "Not started" in call("kickoff_start", rev=1)
    assert "start" not in desk.ops()
    assert "started" in call("kickoff_start", rev=2)
