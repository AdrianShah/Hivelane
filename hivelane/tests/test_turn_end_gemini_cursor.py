"""The end-of-turn hooks of Gemini CLI (AfterAgent) and Cursor (stop): a
finished turn may be continued with the daemon's answer, and everything else
(autopilot off, a broken answer, an interrupted or failed turn, no daemon)
lets the agent stop."""

from __future__ import annotations

import ast
import io
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from hivelane import adapters, detect, hook_fast
from hivelane.adapters import base, cursor, gemini_cli
from hivelane.events import EventAck
from hivelane.tests.test_adapter_conformance import load_fixture
from hivelane.tests.test_adapter_hook_path import PROBE
from hivelane.tests.test_hook_fast import HEAVY, SLOW_STDLIB, stub_daemon  # noqa: F401

GO = EventAck(continue_with="build the login page").model_dump()
STOP_ACKS: list[Any] = [
    EventAck().model_dump(), None, 1, "go", [], {}, {"continue_with": None}, {"continue_with": 5},
    {"continue_with": ["go"]}, {"continue_with": ""}, {"continue_with": " \n"},
    # Other fields of an ack never keep an agent running.
    {"decision": "block", "reason": "Sam is in room.py"}, {"decision": "warn", "context": "Sam asks", "status": "on"},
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
@pytest.mark.parametrize("failure", [
    hook_fast.DaemonUnreachable("gone"), hook_fast.BadResponse("junk"), OSError("reset"),
])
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


@pytest.mark.parametrize("change", [
    {"prompt_response": ""}, {"prompt_response": None}, {"prompt_response": gemini_cli.NO_RESPONSE},
])
def test_gemini_turn_without_an_answer_is_left_alone(change: dict[str, Any], run: Any, tmp_path: Path) -> None:
    payload, _ = load_fixture("gemini-cli", "turn_end", tmp_path)
    assert run("gemini-cli", {**payload, **change}, GO) == ("", [])


@pytest.mark.parametrize("flag, active", [(False, False), (True, True), (None, True), ("false", True)])
def test_gemini_unclear_retry_flag_counts_as_continuing(flag: Any, active: bool, tmp_path: Path) -> None:
    payload, _ = load_fixture("gemini-cli", "turn_end", tmp_path)
    payload["stop_hook_active"] = flag
    (event,) = gemini_cli.ADAPTER.normalize(payload)
    assert event["stop_active"] is active


@pytest.mark.parametrize("change", [
    {"status": "aborted"}, {"status": "error"}, {"status": "Completed"}, {"status": None}, {"status": ["completed"]},
    {"loop_count": None}, {"loop_count": "0"}, {"loop_count": True}, {"loop_count": -1},
])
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


@pytest.mark.parametrize("agent", AGENTS)
@pytest.mark.parametrize("ack", [GO, EventAck().model_dump()])
def test_the_real_hook_process_stays_light(
    agent: str, ack: dict[str, Any], stub_daemon: tuple[int, dict[str, Any]], tmp_path: Path  # noqa: F811
) -> None:
    """The whole command against a stub daemon: the right output, and none of
    the imports the hook path has no budget for."""
    port, state = stub_daemon
    state["ack"], state["proof_token"] = ack, "t" * 43
    home = tmp_path / "home"
    home.mkdir()
    (home / "token").write_text("t" * 43, encoding="ascii")
    payload, _ = load_fixture(agent, "turn_end", tmp_path)
    result = subprocess.run(
        [sys.executable, "-c", PROBE, agent], input=json.dumps(payload).encode(), capture_output=True, timeout=30,
        env=dict(os.environ, HIVELANE_PORT=str(port), HIVELANE_HOME=str(home)),
    )
    stderr = result.stderr.decode(errors="replace")
    assert result.returncode == 0 and "CODE=0" in stderr, stderr
    assert [e["kind"] for e in state["events"]] == ["turn_end"]
    out = result.stdout.decode()
    assert json.loads(out) == CONTINUED[agent] if ack is GO else out == ""
    line = next(x for x in stderr.splitlines() if x.startswith("LOADED="))
    roots = {name.split(".")[0] for name in ast.literal_eval(line.removeprefix("LOADED="))}
    assert not roots & (HEAVY | SLOW_STDLIB)


# --- installing it --------------------------------------------------------------------


@pytest.fixture
def home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setattr(detect, "home", lambda: tmp_path / "home")
    return tmp_path / "home"


def _stop_entry(agent: str, settings: dict[str, Any]) -> dict[str, Any]:
    """The one end-of-turn entry, whichever shape the agent's file has."""
    (entry,) = settings[STOP_EVENT[agent]]
    return entry["hooks"][0] if "hooks" in entry else entry


@pytest.mark.parametrize("agent", AGENTS)
def test_the_wait_fits_the_timeout_installed_with_it(agent: str) -> None:
    entry = _stop_entry(agent, adapters.load(agent).settings_for(base.USER_SCOPE))
    _, hold = base.split_hold(entry["command"])
    seconds = entry["timeout"] / (1000 if agent == "gemini-cli" else 1)
    assert 0 < int(hold) <= hook_fast.MAX_HOLD_SECONDS
    assert hook_fast.HOOK_TOTAL_BUDGET + int(hold) + hook_fast.HOOK_POST_TIMEOUT + 4 <= seconds <= 120


@pytest.mark.parametrize("agent", AGENTS)
def test_only_the_users_own_turn_end_hook_waits(agent: str) -> None:
    adapter = adapters.load(agent)
    assert json.dumps(adapter.settings_for(base.USER_SCOPE)).count(base.HOLD_FLAG) == 1
    # A committed project file may meet an older hivelane, which knows no --hold.
    assert base.HOLD_FLAG not in json.dumps(adapter.settings_for(base.PROJECT_SCOPE))


@pytest.mark.parametrize("agent", AGENTS)
@pytest.mark.parametrize("scope", [base.USER_SCOPE, base.PROJECT_SCOPE])
def test_upgrade_adds_it_beside_the_users_own_and_uninstall_takes_only_ours(
    agent: str, scope: str, home: Path, tmp_path: Path
) -> None:
    adapter = adapters.load(agent)
    stop = STOP_EVENT[agent]
    theirs: dict[str, Any] = {"command": "./audit.sh", "type": "command", "timeout": 30}
    if agent == "gemini-cli":
        theirs = {"hooks": [theirs]}
    path = adapter.settings_path(scope, tmp_path)
    path.parent.mkdir(parents=True)
    # An install from before the end-of-turn hook, next to the person's own.
    older = {k: v for k, v in adapter.settings_for(scope).items() if k != stop}
    path.write_text(json.dumps({"version": 1, "hooks": {**older, stop: [theirs]}}), encoding="utf-8")

    assert not adapter.is_installed(scope, tmp_path), "so that `hivelane up` upgrades it"
    assert adapter.install(scope, tmp_path) == [stop]
    text = path.read_text(encoding="utf-8")
    assert json.loads(text)["hooks"][stop] == [theirs, *adapter.settings_for(scope)[stop]]
    assert adapter.is_installed(scope, tmp_path)
    assert adapter.install(scope, tmp_path) == []
    assert path.read_text(encoding="utf-8") == text

    assert stop in adapter.uninstall(scope, tmp_path)
    assert json.loads(path.read_text(encoding="utf-8"))["hooks"] == {stop: [theirs]}
    assert adapter.uninstall(scope, tmp_path) == []


@pytest.mark.parametrize("agent", AGENTS)
def test_a_wait_the_person_turned_off_stays_off(agent: str, home: Path) -> None:
    adapter = adapters.load(agent)
    adapter.install(base.USER_SCOPE)
    path = adapter.settings_path(base.USER_SCOPE)
    path.write_text(path.read_text(encoding="utf-8").replace("--hold 25", "--hold 0"), encoding="utf-8")
    adapter.install(base.USER_SCOPE)
    entry = _stop_entry(agent, json.loads(path.read_text(encoding="utf-8"))["hooks"])
    assert entry["command"].endswith("--hold 0")


@pytest.mark.parametrize("agent", AGENTS)
def test_the_hook_can_be_left_out(agent: str) -> None:
    module = {"gemini-cli": gemini_cli, "cursor": cursor}[agent]
    assert STOP_EVENT[agent] not in module.hook_settings(turn_end=False)
    assert STOP_EVENT[agent] in module.hook_settings(turn_end=True)


def test_cursor_loop_limit_is_finite_and_the_persons_own_is_kept(home: Path) -> None:
    (entry,) = cursor.hook_settings()["stop"]
    assert isinstance(entry["loop_limit"], int) and entry["loop_limit"] > 0, "null would remove the cap"

    cursor.ADAPTER.install(base.USER_SCOPE)
    path = cursor.ADAPTER.settings_path(base.USER_SCOPE)
    data = json.loads(path.read_text(encoding="utf-8"))
    # Their limit, on an entry old enough to be upgraded.
    data["hooks"]["stop"][0].update(loop_limit=2, timeout=1)
    path.write_text(json.dumps(data), encoding="utf-8")
    assert cursor.ADAPTER.install(base.USER_SCOPE) == ["stop"]
    (entry,) = json.loads(path.read_text(encoding="utf-8"))["hooks"]["stop"]
    assert (entry["loop_limit"], entry["timeout"]) == (2, cursor.TURN_HOLD_TIMEOUT)
    assert cursor.ADAPTER.install(base.USER_SCOPE) == []
