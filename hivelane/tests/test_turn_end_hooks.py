"""The end-of-turn hook of Claude Code and Codex: what it may cost, that it
never keeps an agent from stopping, and who gets it installed."""

from __future__ import annotations

import asyncio
import io
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from hivelane import adapters, agent_setup, cli, hook_fast, hook_wait, turn_end_hooks
from hivelane.adapters import base, claude_code, codex, hook_install
from hivelane.events import EventAck
from hivelane.tests.cli_fakes import Machine, machine  # noqa: F401  (fixture)
from hivelane.tests.test_adapter_conformance import load_fixture

AGENTS = ["claude-code", "codex"]
FILES = {"claude-code": ".claude/settings.json", "codex": ".codex/hooks.json"}
WORK = {"decision": "allow", "continue_with": "Claimed: build the login page."}


# --- the hook ------------------------------------------------------------------


@pytest.fixture
def stop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Run one stop through the hook with a canned answer (or exception)."""
    monkeypatch.setenv("HIVELANE_HOME", str(tmp_path / "home"))
    # Recorded, not raised: the hook swallows every exception.
    side_effects: list[str] = []
    monkeypatch.setattr(hook_fast, "maybe_start_daemon", lambda *a: side_effects.append("daemon started") or True)
    monkeypatch.setattr(hook_fast, "claim_offline_notice", lambda *a: side_effects.append("notice") or True)

    def run(answer: Any, agent: str = "claude-code", hold: float = 25.0) -> tuple[str, list[tuple[Any, float]]]:
        posts: list[tuple[Any, float]] = []

        def post(event: dict[str, Any], port: int, timeout: float = 2.0) -> Any:
            posts.append((event, timeout))
            if isinstance(answer, BaseException):
                raise answer
            return answer

        monkeypatch.setattr(hook_fast, "post_event", post)
        payload, _ = load_fixture(agent, "turn_end", tmp_path)
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
        out = io.StringIO()
        monkeypatch.setattr(sys, "stdout", out)
        assert hook_fast.run_agent(agent, 1, hold) == 0
        assert side_effects == []
        return out.getvalue(), posts

    return run


@pytest.mark.parametrize("agent", AGENTS)
def test_work_keeps_the_agent_going(stop: Any, agent: str) -> None:
    out, posts = stop(WORK, agent)
    # Exactly the documented continuation, and nothing that decides on a tool.
    assert json.loads(out) == {"decision": "block", "reason": "Hivelane autopilot: Claimed: build the login page."}
    ((event, _timeout),) = posts
    assert (event["kind"], event["hold"], event["stop_active"]) == ("turn_end", 25.0, False)


@pytest.mark.parametrize("agent", AGENTS)
@pytest.mark.parametrize(
    "answer",
    [
        {"decision": "allow", "continue_with": ""},
        None,
        [],
        "work",
        7,
        {"continue_with": 3},
        hook_fast.DaemonUnreachable("down", not_running=True),
        hook_fast.DaemonUnreachable("slow"),
        hook_fast.BadResponse("junk"),
        ValueError("not json"),
        OSError("reset"),
        KeyboardInterrupt(),
    ],
)
def test_anything_else_lets_it_stop_in_silence(stop: Any, agent: str, answer: Any) -> None:
    out, posts = stop(answer, agent)
    assert out == "" and len(posts) == 1


def test_the_wait_is_bounded(stop: Any) -> None:
    ((event, timeout),) = stop(None, hold=9999)[1]
    assert event["hold"] == hook_fast.MAX_HOLD_SECONDS and timeout == event["hold"] + hook_fast.TURN_END_GRACE
    ((event, timeout),) = stop(None, hold=-5)[1]
    assert event["hold"] == 0.0 and timeout == hook_fast.TURN_END_GRACE


def test_the_payloads_text_never_leaves_the_hook(tmp_path: Path) -> None:
    payload, _ = load_fixture("claude-code", "turn_end", tmp_path)
    payload["last_assistant_message"] = "SECRET-TEXT"
    (event,) = claude_code.ADAPTER.normalize(payload)
    assert "SECRET-TEXT" not in json.dumps(event) and "npm run dev" not in json.dumps(event)


@pytest.mark.parametrize("extra", [{"cursor_version": "2.0"}, {"status": "completed"}, {"status": "aborted"}])
def test_claudes_entry_stays_out_of_cursor(tmp_path: Path, extra: dict[str, str]) -> None:
    """Cursor also runs .claude/settings.json hooks. Unverified: the fields are
    those of Cursor's own documented stop payload, never seen on this path."""
    payload, _ = load_fixture("claude-code", "turn_end", tmp_path)
    assert claude_code.ADAPTER.normalize(payload)
    assert claude_code.ADAPTER.normalize({**payload, **extra}) == []


@pytest.fixture
def hung_daemon() -> Iterator[int]:
    """Accepts every connection and never says a word."""
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen(8)
        yield int(server.getsockname()[1])


def test_a_hung_daemon_costs_seconds_not_the_whole_wait(hung_daemon: int, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hook_fast, "HOOK_POST_TIMEOUT", 0.3)
    started = time.monotonic()
    assert hook_fast.ask_next({"kind": "turn_end"}, hung_daemon, 25.0) is None
    assert time.monotonic() - started < 5


@pytest.mark.skipif(os.name == "nt", reason="POSIX signals")
@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
def test_interrupting_the_wait_ends_the_hook_without_output(hung_daemon: int, tmp_path: Path, sig: int) -> None:
    payload, _ = load_fixture("claude-code", "turn_end", tmp_path)
    # The daemon's 2 s proof limit is lifted, so only the signal can end it.
    code = (
        "import sys; from hivelane import cli, hook_fast; hook_fast.HOOK_POST_TIMEOUT = 60; "
        "sys.stderr.write('up'); sys.stderr.flush(); "
        "sys.exit(cli.main(['hook', 'claude-code', '--hold', '60']))"
    )
    process = subprocess.Popen(
        [sys.executable, "-c", code],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=dict(os.environ, HIVELANE_PORT=str(hung_daemon), HIVELANE_HOME=str(tmp_path / "home")),
    )
    try:
        assert process.stderr is not None and process.stderr.read(2) == b"up"
        process.stdin.write(json.dumps(payload).encode())  # type: ignore[union-attr]
        process.stdin.close()  # type: ignore[union-attr]
        time.sleep(0.7)
        assert process.poll() is None, "the hook should still be waiting"
        process.send_signal(sig)
        process.wait(timeout=10)
        assert process.stdout is not None and process.stdout.read() == b""
    finally:
        process.kill()
        process.wait()


# --- the daemon stops looking once the hook is gone ---------------------------------


def test_work_is_dropped_when_the_hook_hangs_up() -> None:
    async def scenario() -> None:
        ended: list[str] = []

        async def engine() -> str:
            try:
                await asyncio.sleep(30)
            finally:
                ended.append("cancelled")
            return "claimed"

        async def gone() -> bool:
            return True

        async def here() -> bool:
            return False

        async def quick() -> str:
            await asyncio.sleep(0.03)
            return "claimed"

        assert await hook_wait.while_connected(gone, engine(), poll=0.01) is None
        assert ended == ["cancelled"]
        assert await hook_wait.while_connected(here, quick(), poll=0.01) == "claimed"

    asyncio.run(scenario())


def test_the_real_daemon_notices_an_interrupted_hook(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Over real HTTP: whether the server reports a hang-up at all depends on
    its middleware, which a fake request would not show."""
    from hivelane.daemon import Daemon

    monkeypatch.setenv("HIVELANE_HOME", str(tmp_path / "home"))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = int(sock.getsockname()[1])
    daemon = Daemon(port=port)
    daemon.ensure_token()
    asked, dropped = threading.Event(), threading.Event()

    async def slow(event: Any) -> EventAck:
        asked.set()
        try:
            await asyncio.sleep(20)
        except asyncio.CancelledError:
            dropped.set()
            raise
        return EventAck(continue_with="too late")

    monkeypatch.setattr(daemon, "handle_event", slow)
    thread = threading.Thread(target=lambda: asyncio.run(daemon.run()), daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 15
        while True:
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
                break
            except OSError:
                assert time.monotonic() < deadline, "the daemon did not come up"
                time.sleep(0.05)
        event = base.turn_end_event("codex", "c1", str(tmp_path), False)
        with pytest.raises(hook_fast.DaemonUnreachable):
            hook_fast.post_event({**event, "hold": 1.0}, port, timeout=1.0)  # type: ignore[dict-item]
        assert asked.is_set()
        assert dropped.wait(5)
    finally:
        daemon.stop()
        thread.join(10)


# --- installing it -------------------------------------------------------------------


def stop_hooks(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    groups = json.loads(path.read_text(encoding="utf-8")).get("hooks", {}).get("Stop", [])
    return [h for g in groups for h in g["hooks"]]


@pytest.mark.parametrize("module", [claude_code, codex])
def test_the_wait_fits_the_timeout_installed_with_it(module: Any) -> None:
    entry = module.ADAPTER.turn_end_settings()["Stop"][0]["hooks"][0]
    _, hold = hook_install.split_hold(entry["command"])
    assert 0 < int(hold) <= hook_fast.MAX_HOLD_SECONDS
    assert int(hold) + hook_fast.TURN_END_GRACE + 4 <= entry["timeout"]


@pytest.mark.parametrize("agent", AGENTS)
def test_nobody_gets_it_without_asking(agent: str, machine: Machine) -> None:  # noqa: F811
    assert cli.main(["hook", "install", agent]) == 0
    assert cli.main(["hook", "install", agent, "--global"]) == 0
    for root in (machine.repo, machine.home):
        text = (root / FILES[agent]).read_text(encoding="utf-8")
        assert '"Stop"' not in text and base.TURN_END_STATUS not in text


@pytest.mark.parametrize("agent", AGENTS)
def test_asked_for_it_goes_in_the_users_settings_once(
    agent: str,
    machine: Machine,
    capsys: pytest.CaptureFixture[str],  # noqa: F811
) -> None:
    mine = {"hooks": [{"type": "command", "command": "./notify.sh"}]}
    path = machine.home / FILES[agent]
    path.parent.mkdir()
    path.write_text(json.dumps({"model": "x", "hooks": {"Stop": [mine]}}), encoding="utf-8")

    assert cli.main(["hook", "install", agent, "--autopilot"]) == 0
    assert ("/hooks" in capsys.readouterr().out) == (agent == "codex")
    assert not stop_hooks(machine.repo / FILES[agent])  # a team may commit that file
    assert [h["command"] for h in stop_hooks(path)] == ["./notify.sh", f"hivelane hook {agent} --hold 25"]
    before = path.read_text(encoding="utf-8")
    assert cli.main(["hook", "install", agent, "--autopilot"]) == 0
    assert "nothing to do" in capsys.readouterr().out
    assert path.read_text(encoding="utf-8") == before

    # Uninstalling the project's hooks leaves it, and says so; --global removes it.
    assert cli.main(["hook", "uninstall", agent]) == 0
    assert "--global" in capsys.readouterr().out
    assert len(stop_hooks(path)) == 2
    assert cli.main(["hook", "uninstall", agent, "--global"]) == 0
    assert json.loads(path.read_text(encoding="utf-8")) == {"model": "x", "hooks": {"Stop": [mine]}}


def test_remove_takes_only_the_stop_entry(machine: Machine) -> None:  # noqa: F811
    assert cli.main(["hook", "install", "claude-code", "--global", "--autopilot"]) == 0
    assert turn_end_hooks.states() == {"claude-code": "ok"}
    removed = turn_end_hooks.remove()
    assert [(c.agent, c.events) for c in removed] == [("claude-code", ("Stop",))]
    assert turn_end_hooks.states() == {}
    removed_again = turn_end_hooks.remove()
    assert removed_again == []
    assert adapters.load("claude-code").is_installed(base.USER_SCOPE)


@pytest.mark.parametrize(
    "before, after",
    [
        ("hivelane hook claude-code", "hivelane hook claude-code --hold 25"),
        ("hivelane hook claude-code --hold 90", "hivelane hook claude-code --hold 25"),
        ("hivelane hook claude-code --port 4700", "hivelane hook claude-code --port 4700 --hold 25"),
        ("hivelane hook claude-code --hold 0", "hivelane hook claude-code --hold 0"),
    ],
)
def test_up_upgrades_an_older_entry_in_place(
    before: str,
    after: str,
    machine: Machine,
    capsys: pytest.CaptureFixture[str],  # noqa: F811
) -> None:
    path = machine.home / FILES["claude-code"]
    path.parent.mkdir()
    old = {"hooks": [{"type": "command", "command": before, "timeout": 5}]}
    path.write_text(json.dumps({"hooks": {"Stop": [old]}}), encoding="utf-8")
    assert turn_end_hooks.states() == {"claude-code": "old"}

    agent_setup.setup_hooks(machine.repo, skip=False, assume_yes=False)
    assert "end-of-turn hook" in capsys.readouterr().out
    (entry,) = stop_hooks(path)
    assert (entry["command"], entry["timeout"]) == (after, base.TURN_END_TIMEOUT)
    agent_setup.setup_hooks(machine.repo, skip=False, assume_yes=False)
    assert "end-of-turn hook" not in capsys.readouterr().out
    assert len(stop_hooks(path)) == 1


def test_up_gives_it_to_an_agent_added_later(machine: Machine) -> None:  # noqa: F811
    (machine.home / ".codex").mkdir()
    agent_setup.setup_hooks(machine.repo, skip=False, assume_yes=True)
    assert not stop_hooks(machine.home / FILES["codex"])
    turn_end_hooks.install(["claude-code"])
    agent_setup.setup_hooks(machine.repo, skip=True, assume_yes=True)  # --no-hooks
    assert not stop_hooks(machine.home / FILES["codex"])
    agent_setup.setup_hooks(machine.repo, skip=False, assume_yes=True)
    assert len(stop_hooks(machine.home / FILES["codex"])) == 1


def test_a_file_we_cannot_read_is_reported_and_kept(machine: Machine) -> None:  # noqa: F811
    path = machine.home / FILES["codex"]
    path.parent.mkdir()
    path.write_text("{not json", encoding="utf-8")
    (change,) = turn_end_hooks.install(["codex"])
    assert "not valid JSON" in change.error and path.read_text(encoding="utf-8") == "{not json"
    assert turn_end_hooks.states() == {}


def doctor_line(capsys: pytest.CaptureFixture[str]) -> str:
    cli.main(["doctor"])
    return next((x for x in capsys.readouterr().out.splitlines() if "Autopilot hook installed" in x), "")


def test_doctor_knows_the_entry(machine: Machine, capsys: pytest.CaptureFixture[str]) -> None:  # noqa: F811
    assert doctor_line(capsys) == ""  # never asked for: nothing is missing
    turn_end_hooks.install(["claude-code"])
    assert "✔" in doctor_line(capsys)
    # It is no substitute for the hooks that check edits.
    assert not adapters.load("claude-code").is_installed(base.USER_SCOPE)
    path = machine.home / FILES["claude-code"]
    path.write_text(
        path.read_text(encoding="utf-8").replace(f'"timeout": {base.TURN_END_TIMEOUT}', '"timeout": 5'),
        encoding="utf-8",
    )
    line = doctor_line(capsys)
    assert "✖" in line and "Claude Code" in line
