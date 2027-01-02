"""Model-visible context on hook acks (a teammate's negotiation request, see
hivelane/negotiate.py): each adapter renders it with its agent's real
mechanism, golden-checked against fixtures/context/<agent>.json, never as an
approval, and only on the event kinds it declares in context_events."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from hivelane import adapters, hook_fast
from hivelane.adapters import base

GOLDEN = Path(__file__).parent / "fixtures" / "context"
AGENTS = adapters.ids()
KINDS = ("intent", "pre_edit", "post_edit", "plan")


def golden(agent: str) -> dict[str, Any]:
    return json.loads((GOLDEN / f"{agent}.json").read_text(encoding="utf-8"))


def render(agent: str, kind: str, ack: Any) -> base.HookOutput:
    return adapters.load(agent).render({"kind": kind, "file_path": "/tmp/r/net/client.py"}, ack)


@pytest.mark.parametrize("agent", AGENTS)
@pytest.mark.parametrize("kind", KINDS)
def test_context_matches_golden(agent: str, kind: str) -> None:
    data = golden(agent)
    out = render(agent, kind, {"decision": "allow", "context": data["context"]})
    want = data["allow"][kind]
    assert out.exit_code == want["exit_code"]
    assert (json.loads(out.stdout) if out.stdout else None) == want["stdout"]


@pytest.mark.parametrize("agent", AGENTS)
@pytest.mark.parametrize("kind", KINDS)
def test_context_events_say_where_context_renders(agent: str, kind: str) -> None:
    adapter = adapters.load(agent)
    out = render(agent, kind, {"decision": "allow", "context": "Hivelane request x: hello"})
    assert bool(out.stdout) == (kind in adapter.context_events)
    if out.stdout:
        data = json.loads(out.stdout)
        hso = data.get("hookSpecificOutput") or {}
        assert hso.get("permissionDecision") is None and data.get("permission") in (None, "ask")
        assert data.get("decision") is None
        assert "hello" in out.stdout


@pytest.mark.parametrize("agent", AGENTS)
def test_context_rides_along_a_warn_and_a_block(agent: str) -> None:
    adapter = adapters.load(agent)
    if "pre_edit" not in adapter.context_events:
        pytest.skip("this agent hears no context before an edit")
    for decision in ("warn", "block"):
        out = render(agent, "pre_edit", {"decision": decision, "reason": "sam edited it", "context": "ask-xyz"})
        assert "ask-xyz" in out.stdout and "sam edited it" in out.stdout


@pytest.mark.parametrize("agent", AGENTS)
@pytest.mark.parametrize("bad", [None, 3, ["x"], {"k": 1}, "", "   "])
def test_malformed_context_is_ignored(agent: str, bad: Any) -> None:
    for kind in KINDS:
        assert render(agent, kind, {"decision": "allow", "context": bad}).stdout == ""


def test_a_shared_note_has_the_shorter_cap() -> None:
    assert len(base.context_note({"context": "x" * 5000})) == base.MAX_NOTE_CHARS < base.MAX_CONTEXT_CHARS


def test_context_is_one_clean_capped_line() -> None:
    text = base.ack_context({"context": "a\nb`c\"‮" + "x" * 5000})
    assert "\n" not in text and "`" not in text and '"' not in text and "‮" not in text
    assert len(text) <= base.MAX_CONTEXT_CHARS


def test_hook_keeps_context_from_every_event_of_one_call() -> None:
    a, b = {"file_path": "a"}, {"file_path": "b"}
    results = [(a, {"decision": "allow", "context": "first"}), (b, {"decision": "warn", "reason": "r"})]
    chosen = hook_fast._with_all_context(base.strictest(results), results)
    assert chosen[0] is b and chosen[1]["context"] == "first" and chosen[1]["decision"] == "warn"
    plain = [(a, {"decision": "allow"})]
    assert hook_fast._with_all_context(plain[0], plain) == plain[0]
