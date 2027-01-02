"""The per-session estimate of what Hivelane's own text costs, and what it
may and may not hold back."""

from __future__ import annotations

from hivelane import exploration as ex
from hivelane.events import EventAck, NormalizedEvent
from hivelane.text_budget import (
    CHAR_COST,
    FULL_NOTE_CHARS,
    SESSION_BUDGET,
    SHORT_NOTE_CHARS,
    STEP_COST,
    TextBudget,
)

KEY = ("claude-code", "s1")


def _event(kind: str = "explore", session: str = "s1") -> NormalizedEvent:
    return NormalizedEvent(kind=kind, agent="claude-code", session_id=session, cwd="/r", file_path="a.py")


def test_notes_get_shorter_then_stop_and_never_pass_the_budget() -> None:
    budget = TextBudget()
    sizes = []
    while size := budget.note_chars(KEY):
        budget.charge(_event(), EventAck(context="x" * size))
        sizes.append(size)
        assert len(sizes) < 100
    assert sizes[0] == FULL_NOTE_CHARS and sizes[-1] == SHORT_NOTE_CHARS
    assert sizes == sorted(sizes, reverse=True)
    assert SESSION_BUDGET * 0.8 < budget.spent(KEY) <= SESSION_BUDGET
    # Another chat has its own.
    assert budget.note_chars(("claude-code", "s2")) == FULL_NOTE_CHARS


def test_a_block_counts_as_a_step_and_is_not_held_back() -> None:
    budget = TextBudget()
    ack = EventAck(decision="block", reason="sam is editing a.py", file_path="a.py")
    for _ in range(3):
        budget.charge(_event("pre_edit"), ack)
    assert budget.spent(KEY) > 3 * STEP_COST
    assert budget.note_chars(KEY) == 0  # only the notes give way


def test_text_the_agent_never_reads_costs_nothing() -> None:
    budget = TextBudget()
    safe = EventAck(
        decision="warn", scope="symbol", reason="sam is in f, different function, safe to proceed", told=True
    )
    budget.charge(_event("pre_edit"), safe)
    budget.charge(_event("post_edit"), EventAck())
    assert budget.spent(KEY) == 0


def test_a_long_session_earns_more() -> None:
    budget = TextBudget()
    budget.charge(_event(), EventAck(context="x" * int(SESSION_BUDGET / CHAR_COST)))
    assert budget.note_chars(KEY) == 0
    for _ in range(300):
        budget.charge(_event(), EventAck())
    assert budget.note_chars(KEY) > 0


def test_a_short_note_still_says_who_what_and_where() -> None:
    peer = ex.Peer(
        label="bob's agent",
        agent="codex",
        count=12,
        last_at=100.0,
        files=[f"server/auth/{n}.py" for n in ("session", "tokens", "middleware", "jwt", "keys")],
        summary=("server/auth", "Sessions are created in session.py. " * 20, 100.0),
    )
    short = ex._compose(peer, "server/auth", 160.0, SHORT_NOTE_CHARS)
    assert len(short) <= SHORT_NOTE_CHARS
    assert "bob's agent already read 12 files under server/auth" in short and "Sessions are created" in short
