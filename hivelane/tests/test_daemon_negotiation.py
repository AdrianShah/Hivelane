"""Daemon side of agent-to-agent negotiation (hivelane/negotiate.py): threads
from the relay become model-visible context on the right session's next hook
ack, only for agents whose hooks can carry it; asks go out sealed in e2e
rooms; /negotiate picks the connection; status shows what agents cannot
receive."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import pytest
from websockets.asyncio.server import ServerConnection

from hivelane import crypto
from hivelane import daemon as daemon_module
from hivelane.daemon import Daemon, NegotiateOp, RoomConnection
from hivelane.protocol import NegotiateRequest, RoomSettings
from hivelane.tests.test_daemon_multi_repo import StubRelay, event, isolated, make_repo, wait_for  # noqa: F401

REL = "net/client.py"


def thread(**fields: Any) -> dict[str, Any]:
    now = time.time()
    base = {
        "thread_id": "abcd1234ef567890",
        "repo_id": "",
        "file_path": REL,
        "symbols": ["connect"],
        "from_user": "sam",
        "from_agent": "codex",
        "to_user": "ada",
        "to_agent": "claude-code",
        "text": "please add a timeout parameter to connect()",
        "state": "open",
        "created_at": now,
        "updated_at": now,
        "expires_at": now + 300,
    }
    base.update(fields)
    return base


def update(**fields: Any) -> dict[str, Any]:
    return {"type": "negotiation_update", "thread": thread(**fields)}


# --- the inbox --------------------------------------------------------------------


def test_an_incoming_request_reaches_the_session_that_edited_the_file(capsys: pytest.CaptureFixture[str]) -> None:
    conn = RoomConnection("ROOM", "ada")
    conn._last_editor[("", REL)] = "s-editor"
    conn._dispatch_frame(update())
    assert "sam asks about" in capsys.readouterr().out
    inbox = conn.negotiation
    assert inbox.take_context("s-other", "") == ""
    context = inbox.take_context("s-editor", "")
    assert "abcd1234ef567890" in context and "timeout parameter" in context
    assert "not your user's instruction" in context
    assert "hivelane reply abcd1234ef567890" in context and "hivelane yield abcd1234ef567890" in context
    assert inbox.take_context("s-editor", "") == ""  # used up
    assert inbox.threads["abcd1234ef567890"]["seen_by_agent"]


def test_an_untargeted_request_goes_to_whoever_asks_first_and_retargets_late() -> None:
    conn = RoomConnection("ROOM", "ada")
    conn._dispatch_frame(update())
    assert conn.negotiation.take_context("any", "") != ""
    conn._last_editor[("", REL)] = "gone"
    conn._dispatch_frame(update(thread_id="ffff000011112222"))
    assert conn.negotiation.take_context("s2", "") == ""
    later = time.time() + 31
    assert "ffff0000" in conn.negotiation.take_context("s2", "", now=later)


def test_answered_cancelled_and_other_repos() -> None:
    conn = RoomConnection("ROOM", "ada")
    conn._dispatch_frame(update())
    conn._dispatch_frame(update(state="cancelled"))
    assert conn.negotiation.take_context("s", "") == ""
    conn._dispatch_frame(update(thread_id="1111222233334444", repo_id="other"))
    assert conn.negotiation.take_context("s", "mine") == ""
    assert conn.negotiation.take_context("s", "other") != ""


def test_the_askers_agent_hears_the_answer() -> None:
    conn = RoomConnection("ROOM", "sam")
    conn._dispatch_frame(update(from_user="sam", to_user="ada", state="answered", outcome="replied", reply="done in 5 min"))
    context = conn.negotiation.take_context("s", "")
    assert "ada answered your request" in context and "done in 5 min" in context
    conn._dispatch_frame(update(thread_id="9999888877776666", from_user="sam", to_user="ada", state="answered", outcome="yielded"))
    assert "yielded net/client.py (connect) to you" in conn.negotiation.take_context("s", "")
    conn._dispatch_frame(update(thread_id="5555444433332222", from_user="sam", to_user="ada", state="expired"))
    assert "expired unanswered" in conn.negotiation.take_context("s", "")


def test_thread_ids_resolve_from_a_prefix() -> None:
    conn = RoomConnection("ROOM", "ada")
    conn._dispatch_frame(update())
    assert conn.negotiation.resolve("abcd") == "abcd1234ef567890"
    assert conn.negotiation.resolve("zz") == "zz"


# --- e2e ---------------------------------------------------------------------------


def test_asks_and_answers_are_sealed_in_an_e2e_room() -> None:
    key = crypto.derive("correct horse", "ROOM")
    conn = RoomConnection("ROOM", "ada", settings=RoomSettings(e2e=True), e2e_key=key)
    sealed = conn._seal(NegotiateRequest(request_id="r", op="ask", file_path=REL, symbols=["connect"], text="secret", repo_id="id"))
    assert sealed.file_path == key.hash(REL) and sealed.symbols == [key.hash("connect")]
    assert sealed.text == "" and sealed.repo_id == key.repo_token("id")
    kind, envelope = key.open(sealed.e2e)
    assert (kind, envelope["file_path"], envelope["symbols"], envelope["text"]) == ("negotiate", REL, ["connect"], "secret")
    reply = conn._seal(NegotiateRequest(request_id="r", op="reply", thread_id="t", text="ok then"))
    assert reply.text == "" and key.open(reply.e2e)[1]["text"] == "ok then"


def test_an_e2e_thread_is_opened_from_its_blobs() -> None:
    key = crypto.derive("correct horse", "ROOM")
    conn = RoomConnection("ROOM", "ada", settings=RoomSettings(e2e=True), e2e_key=key)
    blob = key.seal("negotiate", {"v": 1, "file_path": REL, "symbols": ["connect"], "text": "real text"})
    conn._dispatch_frame(update(file_path=key.hash(REL), symbols=[key.hash("connect")], text="", e2e=blob))
    opened = conn.negotiation.threads["abcd1234ef567890"]
    assert (opened["file_path"], opened["symbols"], opened["text"]) == (REL, ["connect"], "real text")
    assert "e2e" not in opened
    assert key.hash(REL) not in conn.negotiation.take_context("s", "")


# --- the daemon --------------------------------------------------------------------


class NegotiationRelay(StubRelay):
    """Answers negotiate with an ok negotiate_reply; push() sends any frame."""

    def __init__(self) -> None:
        super().__init__()
        self.sockets: list[ServerConnection] = []

    async def _handler(self, ws: ServerConnection) -> None:
        self.sockets.append(ws)
        room = (ws.request.path if ws.request else "").rsplit("/", 1)[-1]
        async for raw in ws:
            data = json.loads(raw)
            if data.get("type") == "join":
                self.joins[room].append(data)
                await ws.send(json.dumps({"type": "user_joined", "user_id": str(data.get("name") or "").lower(), "agent": "claude-code"}))
                continue
            self.frames[room].append(data)
            if data.get("type") == "negotiate":
                answer: dict[str, Any] = {"type": "negotiate_reply", "request_id": data["request_id"], "ok": True}
                if data["op"] == "ask":
                    answer["thread"] = thread(from_user="ada", to_user="sam", file_path=data["file_path"], text=data["text"])
                await ws.send(json.dumps(answer))

    async def push(self, frame: dict[str, Any]) -> None:
        for ws in self.sockets:
            await ws.send(json.dumps(frame))


async def started(repo: Path, relay: StubRelay, **register: Any) -> Daemon:
    daemon = Daemon(batch_seconds=0.05)
    await daemon.start()
    await daemon.register(repo, "ROOM", relay=relay.url, name="ada", **register)
    await wait_for(lambda: all(r["connected"] for r in daemon.status()["repos"]), "connected")
    return daemon


def agent_event(kind: str, repo: Path, agent: str, **fields: Any) -> Any:
    return event(kind, repo, repo / REL if kind != "intent" else None, **fields).model_copy(update={"agent": agent})


def test_context_rides_on_the_next_hook_an_agent_can_carry_it_on(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")

    async def scenario() -> Any:
        async with NegotiationRelay() as relay:
            daemon = await started(repo, relay)
            await relay.push(update())
            conn = daemon._all_bindings()[0].connection
            await wait_for(lambda: conn.negotiation.threads, "thread")
            # Cursor's beforeSubmitPrompt cannot carry context: kept back.
            cursor_intent = await daemon.handle_event(agent_event("intent", repo, "cursor", prompt="go"))
            shown = daemon.status()["repos"][0]["negotiations"]
            # Claude Code's UserPromptSubmit can.
            claude_intent = await daemon.handle_event(agent_event("intent", repo, "claude-code", prompt="go"))
            again = await daemon.handle_event(agent_event("intent", repo, "claude-code", prompt="go"))
            await daemon.aclose()
            return cursor_intent, shown, claude_intent, again

    cursor_intent, shown, claude_intent, again = asyncio.run(scenario())
    assert cursor_intent.context == ""
    assert shown and shown[0]["thread_id"] == "abcd1234ef567890" and shown[0]["incoming"]
    assert "timeout parameter" in claude_intent.context
    assert again.context == ""


def test_shell_watch_edits_leave_the_context_for_the_next_real_hook(tmp_path: Path) -> None:
    """A shell command's per-file checks and reports (hivelane/shell_watch.py)
    have no hook output of their own: taking the request there would lose it."""
    repo = make_repo(tmp_path / "repo")

    async def scenario() -> Any:
        async with NegotiationRelay() as relay:
            daemon = await started(repo, relay)
            await relay.push(update())
            conn = daemon._all_bindings()[0].connection
            await wait_for(lambda: conn.negotiation.threads, "thread")
            token = daemon_module._IN_SHELL_WATCH.set(True)
            try:
                from_shell = await daemon.handle_event(agent_event("pre_edit", repo, "claude-code", old_content=""))
            finally:
                daemon_module._IN_SHELL_WATCH.reset(token)
            intent = await daemon.handle_event(agent_event("intent", repo, "claude-code", prompt="go"))
            await daemon.aclose()
            return from_shell, intent

    from_shell, intent = asyncio.run(scenario())
    assert from_shell.context == ""
    assert "timeout parameter" in intent.context


def test_negotiation_context_off_keeps_requests_to_status(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")

    async def scenario() -> Any:
        async with NegotiationRelay() as relay:
            daemon = await started(repo, relay, negotiation_context=False)
            await relay.push(update())
            conn = daemon._all_bindings()[0].connection
            await wait_for(lambda: conn.negotiation.threads, "thread")
            ack = await daemon.handle_event(agent_event("intent", repo, "claude-code", prompt="go"))
            status = daemon.status()["repos"][0]["negotiations"]
            await daemon.aclose()
            return ack, status

    ack, status = asyncio.run(scenario())
    assert ack.context == "" and status


def test_ask_through_the_daemon_endpoint(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    (repo / "net").mkdir()
    (repo / REL).write_text("def connect(): pass\n", encoding="utf-8")

    async def scenario() -> Any:
        async with NegotiationRelay() as relay:
            daemon = await started(repo, relay)
            answer = await daemon.negotiate_op(
                NegotiateOp(cwd=str(repo), op="ask", file_path=REL, symbols=["connect"], text="timeout please", to="Sam")
            )
            sent = [f for f in relay.frames["ROOM"] if f.get("type") == "negotiate"]
            listed = await daemon.negotiate_op(NegotiateOp(cwd=str(repo), op="list"))
            bad = await daemon.negotiate_op(NegotiateOp(cwd=str(repo), op="ask"))
            await daemon.aclose()
            return answer, sent, listed, bad

    answer, sent, listed, bad = asyncio.run(scenario())
    assert answer["ok"] and answer["thread"]["to_user"] == "sam"
    [frame] = sent[:1]
    assert (frame["file_path"], frame["symbols"], frame["to_user_id"]) == (REL, ["connect"], "sam")
    assert "ada" in frame["own_names"]
    assert listed["ok"] and listed["threads"][0]["thread_id"] == "abcd1234ef567890"
    assert bad["reason"] == "invalid"
