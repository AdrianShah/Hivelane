"""How much of an agent's money Hivelane's own words may cost.

Text a hook adds stays in the agent's context: it is written to the prompt
cache once and read again on every later step. A refused edit costs more, a
step of its own. This keeps an estimate per session, and shared notes
(hivelane/exploration.py), the one kind of text that is a convenience, get
shorter and then stop as it nears the budget. Blocks, warnings and the team's
brief (hivelane/brief.py, once per session and capped at BRIEF_CHARS) only
count towards it: they are never cut or held back for cost.

The daemon cannot see which model an agent runs or what it is charged, so the
prices are a frontier model's list prices and the estimate is meant to be high
rather than exact.
"""

from __future__ import annotations

from collections import OrderedDict

from hivelane.adapters import base
from hivelane.events import EventAck, NormalizedEvent

# US dollars per million tokens: a one-hour cache write, a cache read.
WRITE_PRICE = 8.0
READ_PRICE = 0.2
# Prose and paths come to fewer characters per token than the usual 4.
CHARS_PER_TOKEN = 2.5
# Steps a session still has ahead of it when a text arrives (a long one's half).
STEPS_AHEAD = 60
CHAR_COST = (WRITE_PRICE + READ_PRICE * STEPS_AHEAD) / CHARS_PER_TOKEN / 1e6
# One more model step in a context of about 100,000 tokens.
STEP_COST = 0.03

SESSION_BUDGET = 0.05
# A session longer than usual earns more, at the same share of its own cost.
BUDGET_PER_EVENT = SESSION_BUDGET / 100
# Notes are written short from here on, and not at all once the next one would
# pass the budget.
SHORT_FROM = 0.5
FULL_NOTE_CHARS = 700
SHORT_NOTE_CHARS = 260
# The team's brief, given to a session once, and the note that it changed. Both
# leave room in the one line of context a hook may add
# (adapters.base.MAX_CONTEXT_CHARS): past that limit the line is cut.
BRIEF_CHARS = 1300
BRIEF_CHANGE_CHARS = 320

MAX_SESSIONS = 512

ChatKey = tuple[str, str]  # (agent, session_id): subagents spend from their chat's budget


class TextBudget:
    """What Hivelane has cost each chat so far, by estimate."""

    def __init__(self) -> None:
        self._chats: "OrderedDict[ChatKey, list[float]]" = OrderedDict()  # [spent, events]

    def _chat(self, key: ChatKey) -> list[float]:
        chat = self._chats.pop(key, None) or [0.0, 0.0]
        self._chats[key] = chat
        while len(self._chats) > MAX_SESSIONS:
            self._chats.popitem(last=False)
        return chat

    def spent(self, key: ChatKey) -> float:
        chat = self._chats.get(key)
        return chat[0] if chat else 0.0

    def charge(self, event: NormalizedEvent, ack: EventAck) -> None:
        """Count one answered hook event."""
        chat = self._chat((event.agent, event.session_id))
        chat[1] += 1
        chars = len(ack.status) + len(ack.context)
        if ack.decision != "allow":
            chars += len(base.agent_message(ack.model_dump(), ack.decision, event.file_path))
        chat[0] += chars * CHAR_COST
        if ack.decision == "block":
            chat[0] += STEP_COST

    def note_chars(self, key: ChatKey) -> int:
        """How long a shared note for this chat may be now (0: none)."""
        spent, events = self._chats.get(key) or (0.0, 0.0)
        budget = max(SESSION_BUDGET, events * BUDGET_PER_EVENT)
        size = FULL_NOTE_CHARS if spent < budget * SHORT_FROM else SHORT_NOTE_CHARS
        return size if spent + size * CHAR_COST <= budget else 0

