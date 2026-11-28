"""`hivelane ask` / `reply` / `yield` / `requests` (hivelane/negotiate_cli.py)."""

from __future__ import annotations

import time
from typing import Any

import pytest

from hivelane import cli


@pytest.fixture
def daemon(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"bodies": [], "reply": {"ok": True}}

    def fake_call(port: int, path: str, body: dict[str, Any], timeout: Any = None) -> dict[str, Any]:
        assert path == "/negotiate"
        state["bodies"].append(body)
        return state["reply"]

    monkeypatch.setattr(cli, "_daemon_call", fake_call)
    return state


def thread(**fields: Any) -> dict[str, Any]:
    base = {"thread_id": "abcd1234", "file_path": "net/client.py", "symbols": ["connect"], "from_user": "ada",
            "to_user": "sam", "to_agent": "codex", "state": "open", "text": "timeout", "expires_at": time.time() + 120}
    base.update(fields)
    return base


def test_ask(daemon: dict[str, Any], capsys: pytest.CaptureFixture[str]) -> None:
    daemon["reply"] = {"ok": True, "thread": thread()}
    assert cli.main(["ask", "net/client.py", "add a timeout", "-s", "connect", "--to", "sam"]) == 0
    body = daemon["bodies"][-1]
    assert (body["op"], body["file_path"], body["symbols"], body["text"], body["to"]) == (
        "ask", "net/client.py", ["connect"], "add a timeout", "sam")
    assert "asked sam about net/client.py (connect)" in capsys.readouterr().out

    daemon["reply"] = {"ok": False, "reason": "no_holder"}
    assert cli.main(["ask", "net/client.py", "x"]) == 1
    assert "nobody is holding net/client.py" in capsys.readouterr().err


def test_reply_yield_cancel_and_list(daemon: dict[str, Any], capsys: pytest.CaptureFixture[str]) -> None:
    daemon["reply"] = {"ok": True, "thread": thread(from_user="sam", to_user="ada")}
    assert cli.main(["reply", "abcd", "done"]) == 0
    assert daemon["bodies"][-1]["op"] == "reply" and daemon["bodies"][-1]["thread_id"] == "abcd"
    assert cli.main(["yield", "abcd"]) == 0
    assert "stop editing it" in capsys.readouterr().out
    assert cli.main(["requests", "--cancel", "abcd"]) == 0
    assert daemon["bodies"][-1]["op"] == "cancel"
    daemon["reply"] = {"ok": True, "threads": [thread(incoming=True, from_user="sam", from_agent="codex")]}
    assert cli.main(["requests"]) == 0
    out = capsys.readouterr().out
    assert "abcd1234" in out and "from sam (codex)" in out and "asked: timeout" in out
