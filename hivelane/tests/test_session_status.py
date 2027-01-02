"""The one line on a session's first prompt that says its repo is coordinated:
it replaces an agent step (`hivelane status`), so it must appear when, and
only when, the hooks really reach a room or are about to."""

from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path
from typing import Any

import pytest

from hivelane import adapters, agent_docs, hook_fast
from hivelane.adapters import base
from hivelane.daemon import Daemon
from hivelane.events import NormalizedEvent
from hivelane.tests.test_daemon_multi_repo import StubRelay, isolated, make_repo, wait_for  # noqa: F401

PROMPTS = {
    "claude-code": "UserPromptSubmit",
    "codex": "UserPromptSubmit",
    "gemini-cli": "BeforeAgent",
}


@pytest.mark.parametrize("agent, hook_event", PROMPTS.items())
def test_status_is_for_the_agent_only(agent: str, hook_event: str) -> None:
    event = {"kind": "intent", "agent": agent}
    adapter = adapters.load(agent)
    out = json.loads(adapter.render(event, {"decision": "allow", "status": "Hivelane is on for this repo"}).stdout)
    # No systemMessage: "a teammate's agent sent a request" would be untrue.
    assert out == {
        "hookSpecificOutput": {"hookEventName": hook_event, "additionalContext": "Hivelane is on for this repo"}
    }
    both = json.loads(
        adapter.render(event, {"decision": "allow", "status": "Hivelane is on", "context": "sam asks"}).stdout
    )
    assert both["hookSpecificOutput"]["additionalContext"] == "Hivelane is on | sam asks"
    assert "systemMessage" in both


def test_the_instructions_name_the_words_the_hook_says() -> None:
    assert base.STATUS_ON in agent_docs.block()
    assert base.STATUS_STARTING.startswith(base.STATUS_ON)


def test_the_instructions_stay_short() -> None:
    # Carried by every session from start to end.
    assert len(agent_docs.block()) <= 1000


def test_a_first_prompt_that_starts_the_daemon_says_so(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def down(*_: Any, **__: Any) -> Any:
        raise hook_fast.DaemonUnreachable(hook_fast.OFFLINE_NOT_RUNNING, not_running=True)

    monkeypatch.setattr(hook_fast, "post_event", down)
    monkeypatch.setattr(hook_fast, "maybe_start_daemon", lambda *_: True)
    for name, extra, says in (
        ("UserPromptSubmit", {"prompt": "add a cache"}, True),
        ("PreToolUse", {"tool_name": "Edit", "tool_input": {"file_path": str(tmp_path / "a.py")}}, False),
    ):
        payload = {"hook_event_name": name, "session_id": "s", "cwd": str(tmp_path), **extra}
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
        out = io.StringIO()
        monkeypatch.setattr("sys.stdout", out)
        assert hook_fast.run_agent("claude-code", 1) == 0
        assert (base.STATUS_ON in out.getvalue()) is says


def test_the_daemon_says_it_once_per_session(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")

    async def scenario() -> list[str]:
        async with StubRelay() as relay:
            daemon = Daemon(batch_seconds=0.05)
            await daemon.start()
            await daemon.register(repo, "ROOM", relay=relay.url, name="ada")
            await wait_for(lambda: all(r["connected"] for r in daemon.status()["repos"]), "connected")
            said = []
            for cwd, session in ((repo, "one"), (repo, "one"), (repo, "two"), (tmp_path, "elsewhere")):
                prompt = NormalizedEvent(
                    kind="intent", agent="claude-code", session_id=session, cwd=str(cwd), prompt="p"
                )
                said.append((await daemon.handle_event(prompt)).status)
            await daemon.aclose()
            return said

    on = f"{base.STATUS_ON} for this repo"
    # Nothing for a folder no room coordinates: the agent then follows the
    # repo's instructions and connects it.
    assert asyncio.run(scenario()) == [on, "", on, ""]


def test_an_unreachable_room_is_not_reported_as_working(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")

    async def scenario() -> str:
        daemon = Daemon(batch_seconds=0.05)
        await daemon.start()
        await daemon.register(repo, "ROOM", relay="ws://127.0.0.1:9", name="ada")
        prompt = NormalizedEvent(kind="intent", agent="claude-code", session_id="s", cwd=str(repo), prompt="p")
        said = (await daemon.handle_event(prompt)).status
        await daemon.aclose()
        return said

    assert "not connected yet" in asyncio.run(scenario())
