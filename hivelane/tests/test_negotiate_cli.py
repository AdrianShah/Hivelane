"""`hivelane ask` / `reply` / `yield` / `requests` (hivelane/negotiate_cli.py)."""

from __future__ import annotations

import time
from typing import Any

import pytest

from hivelane import cli, cli_common


@pytest.fixture
def daemon(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"bodies": [], "reply": {"ok": True}}

    state["approvals"] = []
    state["held"] = []
    state["senders"] = {"ok": True, "relay": "wss://relay.example/ws", "room": "ROOM", "senders": {}}

    def fake_call(port: int, path: str, body: dict[str, Any], timeout: Any = None) -> dict[str, Any]:
        if path == "/approvals":
            state["approvals"].append(body)
            if body["op"] == "list":
                return {"ok": True, "held": state["held"]}
            if body["op"] == "senders":
                return state["senders"]
            return {"ok": True, "sender_told": True}
        assert path == "/negotiate"
        state["bodies"].append(body)
        return state["reply"]

    monkeypatch.setattr(cli_common, "daemon_call", fake_call)
    return state


def thread(**fields: Any) -> dict[str, Any]:
    base = {
        "thread_id": "abcd1234",
        "file_path": "net/client.py",
        "symbols": ["connect"],
        "from_user": "ada",
        "to_user": "sam",
        "to_agent": "codex",
        "state": "open",
        "text": "timeout",
        "expires_at": time.time() + 120,
    }
    base.update(fields)
    return base


def test_ask(daemon: dict[str, Any], capsys: pytest.CaptureFixture[str]) -> None:
    daemon["reply"] = {"ok": True, "thread": thread()}
    assert cli.main(["ask", "net/client.py", "add a timeout", "-s", "connect", "--to", "sam"]) == 0
    body = daemon["bodies"][-1]
    assert (body["op"], body["file_path"], body["symbols"], body["text"], body["to"]) == (
        "ask",
        "net/client.py",
        ["connect"],
        "add a timeout",
        "sam",
    )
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


HELD = {
    "thread_id": "abcd1234",
    "kind": "ask",
    "sender": "sam",
    "level": "approve",
    "file_path": "net/client.py",
    "symbols": [],
    "text": "secret text",
}


def test_approving_needs_a_person_at_a_terminal(
    daemon: dict[str, Any], capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from hivelane import negotiate_cli

    daemon["held"] = [HELD]
    # An agent's shell tool: no terminal. Refused, and the content never printed.
    monkeypatch.setattr(negotiate_cli, "is_terminal", lambda: False)
    assert cli.main(["requests", "approve", "abcd"]) == 1
    out = capsys.readouterr()
    assert "needs you at a terminal" in out.err and "secret text" not in out.out + out.err
    assert not [b for b in daemon["approvals"] if b["op"] == "approve"]
    assert cli.main(["requests"]) == 0
    listed = capsys.readouterr().out
    assert "1 teammate message held" in listed and "secret text" not in listed

    # A person: sees the text, types the code back, approves.
    monkeypatch.setattr(negotiate_cli, "is_terminal", lambda: True)
    monkeypatch.setattr(negotiate_cli.secrets, "choice", lambda alphabet: "K")
    monkeypatch.setattr(negotiate_cli, "read_line", lambda prompt: "wrong")
    assert cli.main(["requests", "approve", "abcd"]) == 1
    monkeypatch.setattr(negotiate_cli, "read_line", lambda prompt: "kkkk")
    assert cli.main(["requests", "approve", "abcd"]) == 0
    assert "secret text" in capsys.readouterr().out
    assert daemon["approvals"][-1] == {"cwd": daemon["approvals"][-1]["cwd"], "op": "approve", "thread_id": "abcd1234"}


def test_deny_needs_no_terminal_and_says_only_not_delivered(
    daemon: dict[str, Any], capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from hivelane import negotiate_cli

    monkeypatch.setattr(negotiate_cli, "is_terminal", lambda: False)
    daemon["held"] = [HELD]
    assert cli.main(["requests", "deny", "abcd"]) == 0
    assert "not delivered" in capsys.readouterr().out
    assert daemon["approvals"][-1]["op"] == "deny"


def test_trust_levels_are_personal_and_raising_needs_a_person(
    daemon: dict[str, Any],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    from hivelane import config, negotiate_cli, trust

    monkeypatch.setenv("HIVELANE_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(negotiate_cli, "is_terminal", lambda: False)
    assert cli.main(["trust", "sam", "full"]) == 1
    assert trust.load() == {}
    monkeypatch.setattr(negotiate_cli, "is_terminal", lambda: True)
    monkeypatch.setattr(negotiate_cli.secrets, "choice", lambda alphabet: "Q")
    monkeypatch.setattr(negotiate_cli, "read_line", lambda prompt: "QQQQ")
    assert cli.main(["trust", "Sam", "full"]) == 0
    assert "applied as approve" in capsys.readouterr().out  # the relay has not bound sam
    assert trust.load() == {"wss://relay.example/ws|ROOM|sam": "full"}
    assert "trust" in config.personal_values()
    # Lowering is always allowed, terminal or not.
    monkeypatch.setattr(negotiate_cli, "is_terminal", lambda: False)
    assert cli.main(["trust", "sam", "partial"]) == 0

    daemon["senders"]["senders"] = {"sam": True, "eve": False}
    trust.set_level("wss://relay.example/ws", "ROOM", "eve", "full")
    capsys.readouterr()
    assert cli.main(["trust", "--list"]) == 0
    out = capsys.readouterr().out
    assert "sam                  partial" in out and "applied as approve" not in out.split("eve")[0]
    assert "eve                  full  -> applied as approve: the relay does not bind this name" in out
