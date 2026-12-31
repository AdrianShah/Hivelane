"""The MCP negotiation tools (ask_holder, reply_request, yield_file,
list_requests) against a stub daemon: what they post to /negotiate and what
the agent reads back."""

from __future__ import annotations

import time
from pathlib import Path

from hivelane import mcp_server
from hivelane.tests.test_fallbacks import StubDaemon, call, stub  # noqa: F401


def server_for(stub: StubDaemon, tmp_path: Path) -> mcp_server.McpServer:
    return mcp_server.McpServer(mcp_server.DaemonClient(stub.port), agent="codex", cwd=str(tmp_path))


def thread(**fields: object) -> dict[str, object]:
    base = {
        "thread_id": "abcd1234ef567890",
        "file_path": "net/client.py",
        "symbols": ["connect"],
        "from_user": "ada",
        "to_user": "sam",
        "state": "open",
        "text": "timeout please",
        "expires_at": time.time() + 300,
        "incoming": False,
    }
    base.update(fields)
    return base


def test_ask_holder_posts_the_request(stub: StubDaemon, tmp_path: Path) -> None:  # noqa: F811
    server = server_for(stub, tmp_path)
    stub.ack = {"ok": True, "thread": thread()}
    text = call(
        server, "ask_holder", {"path": "net/client.py", "text": "timeout please", "symbols": ["connect"], "to": "sam"}
    )
    assert not text.get("isError") and "Asked sam" in text["content"][0]["text"]
    body = stub.events[-1]
    assert body["op"] == "ask" and body["file_path"] == str(tmp_path.resolve() / "net/client.py")
    assert body["symbols"] == ["connect"] and body["to"] == "sam" and body["session_id"] == server.session_id

    stub.ack = {"ok": False, "reason": "not_holder", "holders": ["bob"]}
    refused = call(server, "ask_holder", {"path": "net/client.py", "text": "x", "to": "sam"})["content"][0]["text"]
    assert "Sam is not holding net/client.py" in refused and "bob" in refused


def test_reply_yield_and_list(stub: StubDaemon, tmp_path: Path) -> None:  # noqa: F811
    server = server_for(stub, tmp_path)
    stub.ack = {"ok": True, "thread": thread(from_user="sam", to_user="ada", state="answered", outcome="replied")}
    assert "Answered sam" in call(server, "reply_request", {"request_id": "abcd", "text": "sure"})["content"][0]["text"]
    assert stub.events[-1] == {"cwd": server.cwd, "op": "reply", "thread_id": "abcd", "text": "sure"}

    stub.ack = {"ok": True, "thread": thread(from_user="sam", to_user="ada", outcome="yielded")}
    text = call(server, "yield_file", {"request_id": "abcd"})["content"][0]["text"]
    assert "Yielded net/client.py to sam" in text and stub.events[-1]["op"] == "yield"

    stub.ack = {"ok": False, "reason": "closed"}
    assert "already answered" in call(server, "yield_file", {"request_id": "abcd"})["content"][0]["text"]

    stub.ack = {"ok": True, "threads": [thread(incoming=True, from_user="sam")]}
    listed = call(server, "list_requests")["content"][0]["text"]
    assert "abcd1234ef567890" in listed and "from sam" in listed and "timeout please" in listed
    stub.ack = {"ok": True, "threads": []}
    assert call(server, "list_requests")["content"][0]["text"] == "No negotiation requests."


def test_check_file_shows_context(stub: StubDaemon, tmp_path: Path) -> None:  # noqa: F811
    server = server_for(stub, tmp_path)
    stub.ack = {"decision": "allow", "others": [], "context": "Hivelane request abcd from sam: timeout please"}
    text = call(server, "check_file", {"path": "a.py"})["content"][0]["text"]
    assert text.startswith("OK") and "Hivelane request abcd" in text


def test_the_mcp_server_offers_no_way_to_approve_deny_or_trust(stub: StubDaemon, tmp_path: Path) -> None:  # noqa: F811
    names = {tool["name"] for tool in mcp_server.TOOLS}
    server = server_for(stub, tmp_path)
    assert names == set(server.handlers)
    for name in names:
        assert not any(word in name for word in ("approve", "deny", "trust", "decide"))
    # Nor does any tool reach the daemon's approvals endpoint.
    source = Path(mcp_server.__file__).read_text(encoding="utf-8")
    assert "/approvals" not in source and "set_level" not in source
    # An agent asking for an approval tool by name gets nothing.
    from hivelane.tests.test_fallbacks import rpc

    [reply] = rpc(
        server,
        [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "approve_request", "arguments": {"request_id": "x"}},
            }
        ],
    )
    assert reply["error"]["code"] == -32602


def test_held_messages_show_only_as_a_count(stub: StubDaemon, tmp_path: Path) -> None:  # noqa: F811
    server = server_for(stub, tmp_path)
    stub.ack = {"ok": True, "threads": [{"thread_id": "abcd", "incoming": True, "state": "open", "held": "message"}]}
    text = call(server, "list_requests")["content"][0]["text"]
    assert (
        text
        == "1 message from teammates awaits your user's approval; ask your user to review them (hivelane requests)."
    )
