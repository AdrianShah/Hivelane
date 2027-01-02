"""Negotiation and task free text is redacted before it is framed or sealed,
like intents, plans and exploration summaries."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from hivelane.daemon import Daemon
from hivelane.local_api import NegotiateOp, TaskOp
from hivelane.events import NormalizedEvent

SECRET = "AKIAABCDEFGHIJKLMNOP"
TEXT = f"use key {SECRET} for the staging bucket"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    (root / "app.py").write_text("x = 1\n")
    return root


def _daemon(root: Path, port: int) -> Daemon:
    return Daemon("TEAM42", "adrian", port=port, root=str(root))


def test_task_text_is_redacted_before_the_request(repo: Path) -> None:
    async def scenario() -> list[dict[str, Any]]:
        daemon = _daemon(repo, 4791)
        conn = daemon.connection
        calls: list[dict[str, Any]] = []

        async def capture(op: str, repo_id: str, **kwargs: Any) -> dict[str, Any]:
            calls.append({"op": op, **kwargs})
            return {"ok": True}

        conn.task_request = capture  # type: ignore[method-assign]
        await daemon.task_op(TaskOp(cwd=str(repo), op="create", title=TEXT, body=TEXT))
        for op in ("note", "done", "cancel"):
            await daemon.task_op(TaskOp(cwd=str(repo), op=op, task_id="t1", text=TEXT))
        return calls

    calls = asyncio.run(scenario())
    assert SECRET not in repr(calls)
    # `done` first reads the list, to say where the work is.
    calls = [c for c in calls if c["op"] != "list"]
    assert [c["op"] for c in calls] == ["create", "note", "done", "cancel"]
    for call in calls:
        for field in ("title", "body", "text"):
            assert SECRET not in call[field]
    assert "[REDACTED:aws-access-key]" in calls[0]["title"]
    assert "[REDACTED:aws-access-key]" in calls[0]["body"]
    assert all("[REDACTED:aws-access-key]" in c["text"] for c in calls[1:])


def test_negotiation_text_is_redacted_before_the_request(repo: Path) -> None:
    async def scenario() -> list[dict[str, Any]]:
        daemon = _daemon(repo, 4792)
        conn = daemon.connection
        calls: list[dict[str, Any]] = []

        async def capture(op: str, **kwargs: Any) -> dict[str, Any]:
            calls.append({"op": op, **kwargs})
            return {"ok": True}

        conn.negotiation.request = capture  # type: ignore[method-assign]
        await daemon.negotiate_op(NegotiateOp(cwd=str(repo), op="ask", file_path="app.py", text=TEXT, to="Sam"))
        for op in ("reply", "yield"):
            await daemon.negotiate_op(NegotiateOp(cwd=str(repo), op=op, thread_id="n1", text=TEXT))
        return calls

    calls = asyncio.run(scenario())
    assert [c["op"] for c in calls] == ["ask", "reply", "yield"]
    for call in calls:
        assert SECRET not in call["text"]
        assert "[REDACTED:aws-access-key]" in call["text"]


def test_plan_step_titles_are_redacted_before_they_become_tasks(repo: Path) -> None:
    async def scenario() -> list[Any]:
        daemon = _daemon(repo, 4793)
        submitted: list[Any] = []
        daemon.plan_tasks.submit = lambda *args: submitted.append(args)  # type: ignore[method-assign]
        event = NormalizedEvent(
            kind="plan",
            agent="claude-code",
            session_id="s1",
            cwd=str(repo),
            steps=[{"content": TEXT, "status": "pending"}],
        )
        await daemon._mirror_plan(daemon._default, daemon.connection, event)  # type: ignore[arg-type]
        return submitted

    (args,) = asyncio.run(scenario())
    (step,) = args[4]
    assert SECRET not in step["content"]
    assert "[REDACTED:aws-access-key]" in step["content"]
    assert step["status"] == "pending"
