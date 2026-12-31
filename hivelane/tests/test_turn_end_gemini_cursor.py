"""The end-of-turn hooks of Gemini CLI (AfterAgent) and Cursor (stop): a
finished turn may be continued with the daemon's answer, and everything else
(autopilot off, a broken answer, an interrupted or failed turn, no daemon)
lets the agent stop."""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path
from typing import Any

import pytest

from hivelane import adapters, agent_setup, cli, hook_fast, turn_end_hooks
from hivelane.adapters import base, cursor, gemini_cli, hook_install
from hivelane.events import EventAck
from hivelane.tests.cli_fakes import Machine, machine  # noqa: F401  (fixture)
from hivelane.tests.test_adapter_conformance import load_fixture

GO = EventAck(continue_with="build the login page").model_dump()
STOP_ACKS: list[Any] = [
    EventAck().model_dump(),
    None,
    1,
    "go",
    [],
    {},
    {"continue_with": None},
    {"continue_with": 5},
    {"continue_with": ["go"]},
    {"continue_with": ""},
    {"continue_with": " \n"},
    # Other fields of an ack never keep an agent running.
    {"decision": "block", "reason": "Sam is in room.py"},
    {"decision": "warn", "context": "Sam asks", "status": "on"},
]
CONTINUED = {
    "gemini-cli": {"decision": "deny", "reason": "Hivelane autopilot: build the login page"},
    "cursor": {"followup_message": "Hivelane autopilot: build the login page"},
}
STOP_EVENT = {"gemini-cli": "AfterAgent", "cursor": "stop"}
AGENTS = list(STOP_EVENT)


@pytest.fixture
def run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    """One hook invocation with a canned daemon answer: (stdout, events posted)."""

    def go(agent: str, payload: Any, answer: Any) -> tuple[str, list[dict[str, Any]]]:
        posted: list[dict[str, Any]] = []

        def post(event: dict[str, Any], port: int, timeout: float = 2.0) -> Any:
            posted.append(event)
            if isinstance(answer, Exception):
                raise answer
            return answer

        monkeypatch.setenv("HIVELANE_HOME", str(tmp_path / "home"))
        monkeypatch.setattr(hook_fast, "post_event", post)
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
        out = io.StringIO()
        monkeypatch.setattr(sys, "stdout", out)
        assert hook_fast.run_agent(agent, 1) == 0, "exit 2 would continue or block by itself"
        return out.getvalue(), posted

    return go


# --- continuing, and not --------------------------------------------------------------


@pytest.mark.parametrize("agent", AGENTS)
def test_a_finished_turn_continues_with_the_daemons_answer(agent: str, run: Any, tmp_path: Path) -> None:
    payload, _ = load_fixture(agent, "turn_end", tmp_path)
    out, posted = run(agent, payload, GO)
    # The whole answer: no permission field, nothing that ends the session.
    assert json.loads(out) == CONTINUED[agent]
    assert [e["kind"] for e in posted] == ["turn_end"]


@pytest.mark.parametrize("agent", AGENTS)
@pytest.mark.parametrize("ack", STOP_ACKS)
def test_anything_else_lets_the_agent_stop_and_prints_nothing(agent: str, ack: Any, run: Any, tmp_path: Path) -> None:
    payload, _ = load_fixture(agent, "turn_end", tmp_path)
    assert run(agent, payload, ack)[0] == ""


@pytest.mark.parametrize("agent", AGENTS)
@pytest.mark.parametrize(
    "failure",
    [
        hook_fast.DaemonUnreachable("gone"),
        hook_fast.BadResponse("junk"),
        OSError("reset"),
    ],
)
def test_no_daemon_lets_the_agent_stop(agent: str, failure: Exception, run: Any, tmp_path: Path) -> None:
    payload, _ = load_fixture(agent, "turn_end", tmp_path)
    assert run(agent, payload, failure)[0] == ""


@pytest.mark.parametrize("agent", AGENTS)
def test_the_prefix_is_not_doubled(agent: str) -> None:
    ack = {"continue_with": "Hivelane autopilot: build the login page"}
    assert json.loads(adapters.load(agent).render({"kind": "turn_end"}, ack).stdout) == CONTINUED[agent]


@pytest.mark.parametrize("agent", AGENTS)
@pytest.mark.parametrize("kind", ["intent", "pre_edit", "post_edit", "pre_shell", "explore"])
def test_only_a_turn_end_continues(agent: str, kind: str) -> None:
    assert "login page" not in adapters.load(agent).render({"kind": kind}, GO).stdout


@pytest.mark.parametrize("agent", AGENTS)
def test_a_continuation_does_not_read_as_the_persons_prompt(agent: str, tmp_path: Path) -> None:
    adapter = adapters.load(agent)
    payload, _ = load_fixture(agent, "prompt", tmp_path)
    assert adapter.normalize(payload)[0]["stop_active"] is None
    payload["prompt"] = next(iter(v for k, v in CONTINUED[agent].items() if k in ("reason", "followup_message")))
    assert adapter.normalize(payload)[0]["stop_active"] is True


@pytest.mark.parametrize("agent", AGENTS)
def test_a_chat_without_an_id_is_never_given_work(agent: str, run: Any, tmp_path: Path) -> None:
    payload, _ = load_fixture(agent, "turn_end", tmp_path)
    payload = {k: v for k, v in payload.items() if k not in ("session_id", "conversation_id")}
    assert run(agent, payload, GO) == ("", [])


@pytest.mark.parametrize(
    "change",
    [
        {"prompt_response": ""},
        {"prompt_response": None},
        {"prompt_response": gemini_cli.NO_RESPONSE},
    ],
)
def test_gemini_turn_without_an_answer_is_left_alone(change: dict[str, Any], run: Any, tmp_path: Path) -> None:
    payload, _ = load_fixture("gemini-cli", "turn_end", tmp_path)
    assert run("gemini-cli", {**payload, **change}, GO) == ("", [])


@pytest.mark.parametrize("flag, active", [(False, False), (True, True), (None, True), ("false", True)])
def test_gemini_unclear_retry_flag_counts_as_continuing(flag: Any, active: bool, tmp_path: Path) -> None:
    payload, _ = load_fixture("gemini-cli", "turn_end", tmp_path)
    payload["stop_hook_active"] = flag
    (event,) = gemini_cli.ADAPTER.normalize(payload)
    assert event["stop_active"] is active


@pytest.mark.parametrize(
    "change",
    [
        {"status": "aborted"},
        {"status": "error"},
        {"status": "Completed"},
        {"status": None},
        {"status": ["completed"]},
        {"loop_count": None},
        {"loop_count": "0"},
        {"loop_count": True},
        {"loop_count": -1},
    ],
)
def test_cursor_only_a_plainly_completed_turn_continues(change: dict[str, Any], run: Any, tmp_path: Path) -> None:
    """An interrupted agent must never be started again: the daemon is not
    even asked, so no task can be claimed for it either."""
    payload, _ = load_fixture("cursor", "turn_end", tmp_path)
    assert run("cursor", {**payload, **change}, GO) == ("", [])


@pytest.mark.parametrize("missing", ["status", "loop_count"])
def test_cursor_stop_without_its_fields_is_left_alone(missing: str, run: Any, tmp_path: Path) -> None:
    payload, _ = load_fixture("cursor", "turn_end", tmp_path)
    del payload[missing]
    assert run("cursor", payload, GO) == ("", [])


@pytest.mark.parametrize("active", [False, True])
def test_gemini_retry_flag_decides_nothing_by_itself(active: bool, run: Any, tmp_path: Path) -> None:
    """It is false again once a continued turn used a tool, so whether to go
    on is the daemon's answer every time, whatever the flag says."""
    payload, _ = load_fixture("gemini-cli", "turn_end", tmp_path)
    payload["stop_hook_active"] = active
    out, posted = run("gemini-cli", payload, GO)
    assert json.loads(out) == CONTINUED["gemini-cli"] and len(posted) == 1
    out, posted = run("gemini-cli", payload, EventAck().model_dump())
    assert out == "" and len(posted) == 1


def test_gemini_waits_less_since_esc_does_not_end_its_hook() -> None:
    assert 0 < gemini_cli.TURN_END_HOLD <= 10 < base.TURN_END_HOLD


# --- installing it: only when asked, only in the user's own settings -----------------


FILES = {"gemini-cli": ".gemini/settings.json", "cursor": ".cursor/hooks.json"}
HOLD = {"gemini-cli": gemini_cli.TURN_END_HOLD, "cursor": base.TURN_END_HOLD}
TIMEOUT = {"gemini-cli": gemini_cli.TURN_END_TIMEOUT_MS, "cursor": base.TURN_END_TIMEOUT}


def stop_entries(agent: str, path: Path) -> list[dict[str, Any]]:
    """The end-of-turn entries in a config file, whichever shape it has."""
    if not path.exists():
        return []
    groups = json.loads(path.read_text(encoding="utf-8")).get("hooks", {}).get(STOP_EVENT[agent], [])
    return [h for g in groups for h in g.get("hooks", [g])]


def theirs(agent: str) -> dict[str, Any]:
    mine = {"command": "./audit.sh", "type": "command", "timeout": 30}
    return {"hooks": [mine]} if agent == "gemini-cli" else mine


@pytest.mark.parametrize("agent", AGENTS)
def test_the_wait_fits_the_timeout_installed_with_it(agent: str) -> None:
    (entry,) = adapters.load(agent).turn_end_settings()[STOP_EVENT[agent]]
    entry = entry["hooks"][0] if "hooks" in entry else entry
    _, hold = hook_install.split_hold(entry["command"])
    seconds = entry["timeout"] / (1000 if agent == "gemini-cli" else 1)
    assert 0 < int(hold) <= hook_fast.MAX_HOLD_SECONDS
    assert int(hold) + hook_fast.TURN_END_GRACE + 4 <= seconds <= 120


@pytest.mark.parametrize("agent", AGENTS)
def test_nobody_gets_it_without_asking(agent: str, machine: Machine) -> None:  # noqa: F811
    assert cli.main(["hook", "install", agent]) == 0
    assert cli.main(["hook", "install", agent, "--global"]) == 0
    (machine.home / Path(FILES[agent]).parent).mkdir(exist_ok=True)
    agent_setup.setup_hooks(machine.repo, skip=False, assume_yes=True)
    for root in (machine.repo, machine.home):
        assert (root / FILES[agent]).is_file() and not stop_entries(agent, root / FILES[agent])
    assert turn_end_hooks.states() == {}


@pytest.mark.parametrize("agent", AGENTS)
def test_asked_for_it_goes_in_the_users_settings_once(
    agent: str,
    machine: Machine,
    capsys: pytest.CaptureFixture[str],  # noqa: F811
) -> None:
    path = machine.home / FILES[agent]
    path.parent.mkdir()
    original = {"version": 1, "hooks": {STOP_EVENT[agent]: [theirs(agent)]}}
    path.write_text(json.dumps(original), encoding="utf-8")

    assert cli.main(["hook", "install", agent, "--autopilot"]) == 0
    # One stop asking twice could claim two tasks, and a team may commit that file.
    assert not stop_entries(agent, machine.repo / FILES[agent])
    assert [e["command"] for e in stop_entries(agent, path)] == [
        "./audit.sh",
        f"hivelane hook {agent} --hold {HOLD[agent]}",
    ]
    before = path.read_text(encoding="utf-8")
    capsys.readouterr()
    assert cli.main(["hook", "install", agent, "--autopilot"]) == 0
    assert "nothing to do" in capsys.readouterr().out
    assert path.read_text(encoding="utf-8") == before

    # Uninstalling the project's hooks leaves it; --global removes it.
    assert cli.main(["hook", "uninstall", agent]) == 0
    assert path.read_text(encoding="utf-8") == before
    assert cli.main(["hook", "uninstall", agent, "--global"]) == 0
    assert json.loads(path.read_text(encoding="utf-8")) == original


@pytest.mark.parametrize("agent", AGENTS)
def test_remove_takes_only_the_end_of_turn_entry(agent: str, machine: Machine) -> None:  # noqa: F811
    adapter = adapters.load(agent)
    adapter.install(base.USER_SCOPE)
    path = machine.home / FILES[agent]
    without = json.loads(path.read_text(encoding="utf-8"))

    (change,) = turn_end_hooks.install([agent])
    assert (change.agent, change.path, change.events, change.error) == (agent, path, (STOP_EVENT[agent],), "")
    assert turn_end_hooks.install([agent]) == []
    assert turn_end_hooks.states() == {agent: "ok"}
    removed = turn_end_hooks.remove()
    assert [(c.agent, c.events) for c in removed] == [(agent, (STOP_EVENT[agent],))]
    assert turn_end_hooks.states() == {}
    removed_again = turn_end_hooks.remove()
    assert removed_again == []
    assert json.loads(path.read_text(encoding="utf-8")) == without
    assert adapter.is_installed(base.USER_SCOPE)


@pytest.mark.parametrize("agent", AGENTS)
@pytest.mark.parametrize(
    "before, after",
    [
        ("hivelane hook {}", "hivelane hook {} --hold {}"),
        ("hivelane hook {} --hold 90", "hivelane hook {} --hold {}"),
        ("hivelane hook {} --port 4700", "hivelane hook {} --port 4700 --hold {}"),
        ("hivelane hook {} --hold 0", "hivelane hook {} --hold 0"),
    ],
)
def test_up_upgrades_an_older_entry_in_place(
    agent: str,
    before: str,
    after: str,
    machine: Machine,  # noqa: F811
) -> None:
    path = machine.home / FILES[agent]
    path.parent.mkdir()
    old: dict[str, Any] = {"type": "command", "command": before.format(agent), "timeout": 5}
    if agent == "gemini-cli":
        old = {"hooks": [old]}
    path.write_text(json.dumps({"version": 1, "hooks": {STOP_EVENT[agent]: [theirs(agent), old]}}), encoding="utf-8")
    assert turn_end_hooks.states() == {agent: "old"}

    agent_setup.setup_hooks(machine.repo, skip=False, assume_yes=False)
    assert turn_end_hooks.states()[agent] == "ok"
    mine, ours = stop_entries(agent, path)
    assert mine["command"] == "./audit.sh"
    assert ours["command"] == after.format(agent, HOLD[agent])
    assert ours["timeout"] == TIMEOUT[agent]
    text = path.read_text(encoding="utf-8")
    agent_setup.setup_hooks(machine.repo, skip=False, assume_yes=False)
    assert path.read_text(encoding="utf-8") == text


@pytest.mark.parametrize("agent", AGENTS)
def test_a_file_we_cannot_rewrite_is_reported_and_kept(agent: str, machine: Machine) -> None:  # noqa: F811
    path = machine.home / FILES[agent]
    path.parent.mkdir()
    for text in ("{not json", '{ // mine\n"hooks": {}}', '{"hooks": []}'):
        path.write_text(text, encoding="utf-8")
        (change,) = turn_end_hooks.install([agent])
        assert change.error and not change.events
        assert path.read_text(encoding="utf-8") == text
        assert turn_end_hooks.states() == {}


def test_cursor_loop_limit_is_finite_and_the_persons_own_is_kept(machine: Machine) -> None:  # noqa: F811
    (entry,) = cursor.turn_end_settings()["stop"]
    assert isinstance(entry["loop_limit"], int) and entry["loop_limit"] > 0, "null would remove the cap"

    turn_end_hooks.install(["cursor"])
    path = machine.home / FILES["cursor"]
    data = json.loads(path.read_text(encoding="utf-8"))
    data["hooks"]["stop"][0]["loop_limit"] = 2
    path.write_text(json.dumps(data), encoding="utf-8")
    assert turn_end_hooks.states() == {"cursor": "ok"}, "a lower limit is a choice, not an old entry"
    # Still theirs when something else about the entry is out of date.
    data["hooks"]["stop"][0]["timeout"] = 1
    path.write_text(json.dumps(data), encoding="utf-8")
    assert [c.events for c in turn_end_hooks.install(["cursor"])] == [("stop",)]
    (entry,) = stop_entries("cursor", path)
    assert (entry["loop_limit"], entry["timeout"]) == (2, base.TURN_END_TIMEOUT)
