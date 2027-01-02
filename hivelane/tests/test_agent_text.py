"""What the model is given to read. Every word is paid for again on each later
step, so a warning that asks nothing of the agent is one short line, once;
whatever asks something of it stays whole, and the person's card always does."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from hivelane import adapters
from hivelane.adapters import base
from hivelane.tests.test_daemon_multi_repo import isolated, make_repo  # noqa: F401
from hivelane.tests.test_daemon_queue import REL, QueueRelay, session_event, started

SAFE: dict[str, Any] = {
    "decision": "warn",
    "scope": "symbol",
    "file_path": "store.py",
    "reason": "alice's claude-code is editing load in store.py (3s ago), different function, safe to proceed",
    "suggestion": "tests/test_store.py is free if you'd rather stay clear",
    "others": [
        {"user_id": "alice", "agent": "claude-code", "seconds_ago": 3.0, "symbols": ["load"], "prompt": "p" * 300}
    ],
}
EVENT = {"kind": "pre_edit", "file_path": "store.py"}


def _parts(agent: str, ack: dict[str, Any]) -> tuple[str, str]:
    """(what the agent reads, what the person sees)."""
    out = json.loads(adapters.load(agent).render(EVENT, ack).stdout)
    hook = out.get("hookSpecificOutput", {})
    return (
        hook.get("additionalContext") or hook.get("permissionDecisionReason") or out.get("agent_message") or "",
        out.get("systemMessage") or out.get("user_message") or "",
    )


@pytest.mark.parametrize("agent", ["claude-code", "codex", "cursor"])
def test_a_harmless_warning_is_one_short_line_and_the_person_keeps_the_details(agent: str) -> None:
    model, person = _parts(agent, SAFE)
    assert model == "Hivelane: alice's agent is in load of this file, safe to proceed"
    assert "3s ago" in person and "stay clear" in person


@pytest.mark.parametrize("agent", ["claude-code", "codex", "cursor"])
def test_an_agent_already_told_hears_nothing_new(agent: str) -> None:
    model, person = _parts(agent, {**SAFE, "told": True})
    assert model == "" and "alice" in person
    # What was added to it is still news.
    noted = {**SAFE, "told": True, "reason": SAFE["reason"] + "; bob changed save(a) to save(a, b)"}
    assert _parts(agent, noted)[0] == "Hivelane: bob changed save(a) to save(a, b)"
    assert "sam asks" in _parts(agent, {**SAFE, "told": True, "context": "sam asks"})[0]


def test_a_note_replaces_safe_to_proceed() -> None:
    model, _ = _parts("claude-code", {**SAFE, "reason": SAFE["reason"] + "; bob changed save(a) to save(a, b)"})
    assert "bob changed save" in model and "safe to proceed" not in model


@pytest.mark.parametrize(
    "ack",
    [
        {**SAFE, "scope": "branch", "reason": "alice edited store.py on branch x 3s ago, this will conflict at merge"},
        {**SAFE, "reason": "alice's claude-code edited load in store.py 22s ago, the same function you are editing"},
        {**SAFE, "decision": "block"},
    ],
)
def test_what_needs_care_is_never_cut_even_if_marked_told(ack: dict[str, Any]) -> None:
    model, _ = _parts("claude-code", {**ack, "told": True})
    assert base.ack_message(ack, ack["decision"], "store.py") in model


def test_names_from_an_encrypted_room_and_malformed_acks_still_read_well() -> None:
    hashed = {**SAFE, "others": [{"user_id": "alice", "symbols": ["h:0123abcd"]}]}
    assert "in another part of this file" in _parts("claude-code", hashed)[0]
    for others in ([], [{"symbols": 3}]):
        assert "a teammate's agent is in another part" in _parts("claude-code", {**SAFE, "others": others})[0]


def test_the_daemon_marks_repeats_per_session_and_never_a_real_warning(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")

    async def scenario() -> list[bool]:
        async with QueueRelay() as relay:
            relay.reply = {**SAFE, "file_path": REL}
            daemon = await started(repo, relay)
            told = []
            for session in ("one", "one", "two"):
                told.append((await daemon.handle_event(session_event("pre_edit", repo, session))).told)
            relay.reply = {**relay.reply, "reason": "alice edited load 22s ago, the same function you are editing"}
            told.append((await daemon.handle_event(session_event("pre_edit", repo, "one"))).told)
            await daemon.aclose()
            return told

    assert asyncio.run(scenario()) == [False, True, False, False]
