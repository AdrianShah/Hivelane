"""Backticked symbols parsed from an agent's plan leave the daemon in the
PlanMessage; one that looks like a secret is dropped, like the plan summary
it came from is redacted."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from hivelane.adapters import claude_code
from hivelane.daemon import Daemon
from hivelane.protocol import PlanMessage
from hivelane.events import NormalizedEvent

SECRET = "ghp_" + "X1" * 18


def test_secret_plan_symbol_is_not_sent(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    (root / "app.py").write_text("x = 1\n")
    payload = {
        "hook_event_name": "PostToolUse",
        "session_id": "s1",
        "cwd": str(root),
        "tool_name": "ExitPlanMode",
        "tool_input": {"plan": f"1. Export `{SECRET}` as GITHUB_TOKEN and call `load_config`"},
    }
    event = NormalizedEvent.model_validate(claude_code.normalize_payload(payload))
    assert SECRET in (event.symbols or [])  # the adapter hands the raw text over

    async def scenario() -> list[Any]:
        daemon = Daemon("TEAM42", "adrian", port=4825, root=str(root))
        conn = daemon.connection
        conn.connected = True
        conn.edit_check_timeout = 0.01
        sent: list[Any] = []
        conn._send = lambda message: sent.append(message) or True  # type: ignore[method-assign]
        await conn._handle_plan(event, root, daemon._default, "r1")  # type: ignore[arg-type]
        return sent

    (message,) = asyncio.run(scenario())
    assert isinstance(message, PlanMessage)
    assert "load_config" in message.symbols
    assert all(SECRET not in s for s in message.symbols)
    assert SECRET not in message.summary
