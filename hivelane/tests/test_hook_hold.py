"""A blocked edit that waits for its turn inside the hook (`--hold`): refusing
it costs the agent a step of its own, waiting costs nothing. What must hold:
no wait can outlast the hook's timeout (the agent would let the edit through),
and no failure on the way turns a block into an edit."""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path
from typing import Any, Callable, Optional

import pytest

from hivelane import hook_fast
from hivelane.adapters import base, claude_code, codex, hook_install
from hivelane.protocol import RoomSettings

BLOCK = {
    "decision": "block",
    "reason": "Sam's cursor is editing store.py (3s ago)",
    "file_path": "store.py",
    "queue_position": 1,
    "scope": "symbol",
}
TURN = {
    "decision": "warn",
    "scope": "symbol",
    "file_path": "store.py",
    "reason": "Sam's cursor edited save in store.py 16s ago, the same function you are editing; "
    "store.py was released to you, it's your turn",
}


@pytest.fixture
def edit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., tuple[dict[str, Any], list[Any]]]:
    """Run one Edit through the hook with canned daemon answers; an answer may
    be a callable (something that happens while we wait) or an exception."""
    target = tmp_path / "store.py"
    target.write_text("def save():\n    return 1\n", encoding="utf-8")

    def run(*answers: Any, hold: float = 20.0, payload: Optional[dict[str, Any]] = None) -> Any:
        posts: list[Any] = []
        queue = list(answers)

        def post(event: dict[str, Any], port: int, timeout: float = 2.0) -> Any:
            posts.append((event.get("hold"), timeout))
            answer = queue.pop(0)
            if callable(answer):
                answer = answer(target)
            if isinstance(answer, Exception):
                raise answer
            return answer

        monkeypatch.setattr(hook_fast, "post_event", post)
        body = payload or {
            "hook_event_name": "PreToolUse",
            "session_id": "s",
            "cwd": str(tmp_path),
            "tool_name": "Edit",
            "tool_input": {"file_path": str(target), "old_string": "1", "new_string": "2"},
        }
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(body)))
        out = io.StringIO()
        monkeypatch.setattr(sys, "stdout", out)
        assert hook_fast.run_agent("claude-code", 1, hold) == 0
        text = out.getvalue()
        return (json.loads(text)["hookSpecificOutput"] if text else {}), posts

    return run


def test_a_blocked_edit_waits_and_then_goes_through(edit: Any) -> None:
    out, posts = edit(BLOCK, TURN)
    assert "permissionDecision" not in out
    assert "it's your turn" in out["additionalContext"]
    # "Check with them" would undo the wait.
    assert "check with them" not in out["additionalContext"]
    assert [hold for hold, _ in posts] == [0.0, 20.0]


def test_still_taken_after_the_wait_is_a_block(edit: Any) -> None:
    out, posts = edit(BLOCK, BLOCK)
    assert out["permissionDecision"] == "deny" and len(posts) == 2


@pytest.mark.parametrize(
    "failure",
    [
        hook_fast.DaemonUnreachable("gone"),
        hook_fast.BadResponse("junk"),
        OSError("reset"),
        lambda _: None,
    ],
)
def test_losing_the_daemon_while_waiting_keeps_the_block(edit: Any, failure: Any) -> None:
    out, _ = edit(BLOCK, failure)
    assert out["permissionDecision"] == "deny"


def test_a_file_that_changed_while_waiting_must_be_read_again(edit: Any) -> None:
    def teammate_saves(target: Path) -> Any:
        target.write_text("def save():\n    return 100\n", encoding="utf-8")
        return TURN

    out, _ = edit(BLOCK, teammate_saves)
    assert out["permissionDecision"] == "deny"
    assert "read it again" in out["permissionDecisionReason"]
    assert "hivelane wait" not in out["permissionDecisionReason"]


@pytest.mark.parametrize(
    "ack",
    [
        {**BLOCK, "queue_position": 0},
        {**BLOCK, "scope": "task"},
        TURN,
        {"decision": "allow"},
    ],
)
def test_nothing_to_wait_for_asks_once(edit: Any, ack: dict[str, Any]) -> None:
    _, posts = edit(ack)
    assert len(posts) == 1


def test_without_hold_the_hook_never_waits(edit: Any) -> None:
    out, posts = edit(BLOCK, hold=0.0)
    assert out["permissionDecision"] == "deny"
    assert posts == [(None, hook_fast.HOOK_POST_TIMEOUT)]


# --- installing it ---------------------------------------------------------------------


def _edit_entry(settings: dict[str, Any]) -> dict[str, Any]:
    (group,) = [g for g in settings["PreToolUse"] if g["matcher"] == claude_code.EDIT_MATCHER]
    return group["hooks"][0]


def test_the_wait_always_fits_the_timeout_installed_with_it() -> None:
    entry = _edit_entry(claude_code.ADAPTER.settings_for(base.USER_SCOPE))
    _, hold = hook_install.split_hold(entry["command"])
    # First check, then the wait and the last check, and a slow interpreter.
    worst = hook_fast.HOOK_TOTAL_BUDGET + int(hold) + hook_fast.HOOK_POST_TIMEOUT
    assert int(hold) <= hook_fast.MAX_HOLD_SECONDS
    assert worst + 4 <= entry["timeout"]


def test_the_wait_outlasts_the_default_block_window() -> None:
    assert claude_code.HOLD_SECONDS >= RoomSettings().block_window_seconds + 3


def test_only_the_users_own_edit_hook_waits() -> None:
    user = claude_code.ADAPTER.settings_for(base.USER_SCOPE)
    commands = [h["command"] for groups in user.values() for g in groups for h in g["hooks"]]
    assert sum(base.HOLD_FLAG in c for c in commands) == 1
    # A committed project file may meet an older hivelane, which knows no --hold.
    assert base.HOLD_FLAG not in json.dumps(claude_code.ADAPTER.settings_for(base.PROJECT_SCOPE))
    assert base.HOLD_FLAG not in json.dumps(codex.ADAPTER.settings_for(base.USER_SCOPE))


@pytest.mark.parametrize(
    "before, after",
    [
        ("hivelane hook claude-code", "hivelane hook claude-code --hold 25"),
        ("hivelane hook claude-code --port 4700", "hivelane hook claude-code --port 4700 --hold 25"),
        ('"/opt/x/hivelane" hook claude-code', '"/opt/x/hivelane" hook claude-code --hold 25'),
        ("hivelane hook claude-code --hold 0", "hivelane hook claude-code --hold 0"),
        # Another program's arguments: left exactly as written.
        ("hivelane hook claude-code || true", "hivelane hook claude-code || true"),
    ],
)
def test_upgrading_an_installed_hook(before: str, after: str) -> None:
    old = {"matcher": "Edit", "hooks": [{"type": "command", "command": before, "timeout": 5}]}
    settings: dict[str, Any] = {"hooks": {"PreToolUse": [old]}}
    wanted = claude_code.hook_settings(hold=True)
    hook_install.merge_hooks(settings, wanted)
    assert _edit_entry(settings["hooks"])["command"] == after
    others = [
        g["hooks"][0]["command"] for g in settings["hooks"]["PreToolUse"] if g["matcher"] != claude_code.EDIT_MATCHER
    ]
    assert not any("--hold" in c for c in others)
    # And a second `hivelane up` changes nothing.
    assert hook_install.merge_hooks(settings, wanted) == []
