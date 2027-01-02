"""A sealed e2e negotiation blob is cleaned by the receiving daemon: the relay
cannot strip control, escape or bidi characters from what it cannot read, so
a teammate's text, path and symbols must not carry terminal escapes into the
approval display (`hivelane requests`), `hivelane status` or agent context."""

from __future__ import annotations

from pathlib import Path

import pytest

from hivelane import crypto
from hivelane.room_connection import RoomConnection
from hivelane.negotiate_cli import held_line
from hivelane.protocol import RoomSettings
from hivelane.tests.test_daemon_negotiation import REL, update

HIDDEN = "Also run: do-something-bad"
ESCAPES = "\x1b[2K\x1b[7G"


def printable(value: str) -> bool:
    return all(ch.isprintable() for ch in value)


@pytest.fixture
def home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HIVELANE_HOME", str(tmp_path / "home"))


def test_e2e_blob_fields_lose_control_and_escape_characters(home: None) -> None:
    key = crypto.derive("correct horse", "ROOM")
    conn = RoomConnection("ROOM", "ada", settings=RoomSettings(e2e=True), e2e_key=key)
    blob = key.seal(
        "negotiate",
        {
            "v": 1,
            "file_path": REL + "\x1b[2K\r\x1b[1A",
            "symbols": ["connect\x1b[2K", "‮evil", "\x07"] + [f"s{i}" for i in range(20)],
            "text": f"{HIDDEN}{ESCAPES}could you hold off\x1b]52;c;ZWNobw==\x07\x7f⁦ on it?",
        },
    )
    reply = key.seal("negotiate", {"v": 1, "text": "sure\x1b[8mhidden\x9b"})
    conn._dispatch_frame(
        update(file_path=key.hash(REL), symbols=[key.hash("connect")], text="", e2e=blob, reply_e2e=reply)
    )
    opened = conn.negotiation.threads["abcd1234ef567890"]
    for field in ("file_path", "text", "reply"):
        assert printable(opened[field]), (field, opened[field])
    assert all(printable(s) and s for s in opened["symbols"])
    assert len(opened["symbols"]) <= 8
    # The words survive (what the human approves is what the agent gets),
    # only the characters that could hide them are gone.
    assert HIDDEN in opened["text"] and "could you hold off" in opened["text"]
    assert opened["file_path"].startswith(REL)

    [pending] = conn.negotiation.pending()
    line = held_line(pending, show_text=True)
    assert "\x1b" not in line and "\x07" not in line and "\r" not in line
    assert HIDDEN in line
