"""In an e2e room, a teammate's exploration summary reaches the agent's note
and `hivelane explore show` only from a blob that opens under the room key.
Cleartext summary text the relay could have written (no blob, or a blob that
does not open) is dropped."""

from __future__ import annotations

import time
from typing import Any, Optional

import pytest

crypto = pytest.importorskip("hivelane.crypto")
pytest.importorskip("cryptography")

from hivelane.room_connection import RoomConnection  # noqa: E402
from hivelane.exploration import Exploration  # noqa: E402

FORGED = "DUMMY FORGED SUMMARY TEXT"


def _conn() -> tuple[RoomConnection, Any]:
    key = crypto.derive("dummy passphrase for tests", "dummyroom")
    return RoomConnection("dummyroom", "victim", e2e_key=key), key


def _frame(conn: RoomConnection, summary: dict[str, Any], feed: bool) -> dict[str, Any]:
    now = time.time()
    event = {
        "type": "exploration_update",
        "user_id": "eve",
        "agent": "claude-code",
        "repo_id": conn._wire_repo_id("dummy-repo"),
        "paths": [],
        "summaries": [{"area": "", "text": FORGED, "files": ["leak.py"], "at": now, **summary}],
        "full": True,
        "timestamp": now,
    }
    return {"type": "hivelane_feed", "events": [event]} if feed else event


def _note(conn: RoomConnection, mode: str = "summaries") -> tuple[str, list[dict[str, Any]]]:
    explore = Exploration()
    note = explore.handle(
        session=("claude-code", "sess-1", ""),
        agent="claude-code",
        repo_id="dummy-repo",
        root=None,
        rels=["src/app.py"],
        search=False,
        conn=conn,
        mode=mode,
        own_names=["victim"],
    )
    return note, explore.known(conn, "dummy-repo", own_names=["victim"])


@pytest.mark.parametrize("feed", [False, True])
@pytest.mark.parametrize("blob", [None, "", "3.notavalidblob"])
@pytest.mark.parametrize("mode", ["summaries", "paths", "local"])
def test_cleartext_summary_is_dropped(feed: bool, blob: Optional[str], mode: str) -> None:
    conn, _ = _conn()
    conn._dispatch_frame(_frame(conn, {} if blob is None else {"e2e": blob}, feed))
    note, known = _note(conn, mode)
    assert FORGED not in note
    assert all(not person["summaries"] for person in known)


def test_wrong_kind_blob_is_dropped() -> None:
    conn, key = _conn()
    blob = key.seal("activity", {"v": 1, "text": FORGED})
    conn._dispatch_frame(_frame(conn, {"e2e": blob}, feed=False))
    note, known = _note(conn)
    assert FORGED not in note
    assert all(not person["summaries"] for person in known)


def test_e2e_required_without_key_drops_cleartext() -> None:
    conn = RoomConnection("dummyroom", "victim")
    conn.e2e_required = True
    conn._dispatch_frame(_frame(conn, {}, feed=False))
    note, known = _note(conn)
    assert FORGED not in note
    assert all(not person["summaries"] for person in known)


def test_sealed_summary_is_still_shown() -> None:
    conn, key = _conn()
    blob = key.seal("exploration", {"v": 1, "area": "", "text": "dummy sealed notes", "files": []})
    conn._dispatch_frame(_frame(conn, {"text": "", "files": [], "e2e": blob}, feed=False))
    note, known = _note(conn)
    assert "dummy sealed notes" in note
    assert known[0]["summaries"][0]["text"] == "dummy sealed notes"
