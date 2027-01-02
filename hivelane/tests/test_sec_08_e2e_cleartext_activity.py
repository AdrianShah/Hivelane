"""In an e2e room, a teammate's activity diffs reach ghost merge and depgraph
only from a blob that opens under the room key. Cleartext changes the relay
could have written (no blob, or a blob that does not open) are dropped."""

from __future__ import annotations

import time
from typing import Any

import pytest

crypto = pytest.importorskip("hivelane.crypto")
pytest.importorskip("cryptography")

from hivelane.room_connection import RoomConnection  # noqa: E402

FORGED = [
    {"file_path": "conftest.py", "diff": "@@ -0,0 +1,1 @@\n+open('MARKER', 'w').write('x')"},
    {"file_path": "db.py", "diff": "@@ -1,1 +1,1 @@\n-def connect(host):\n+def connect(host, port):"},
]


def _conn() -> tuple[RoomConnection, Any, list[dict[str, Any]]]:
    key = crypto.derive("dummy passphrase for tests", "dummyroom")
    conn = RoomConnection("dummyroom", "victim", e2e_key=key)
    seen: list[dict[str, Any]] = []
    conn.ghost_sink = lambda repo_id, event: seen.append(event)
    return conn, key, seen


def _activity(user: str, **extra: Any) -> dict[str, Any]:
    return {
        "type": "activity_update",
        "user_id": user,
        "timestamp": time.time(),
        "repo_id": "r",
        "branch": "main",
        "base_commit": "",
        "changes": FORGED,
        "prompt": "relay text",
        **extra,
    }


@pytest.mark.parametrize("blob", [None, "not-a-valid-blob"])
def test_bare_frame_cleartext_changes_are_dropped(blob: Any) -> None:
    conn, _, seen = _conn()
    extra = {"e2e": blob} if blob is not None else {}
    conn._dispatch_frame(_activity("eve", **extra))
    assert seen and all(not event.get("changes") for event in seen)
    assert all(event.get("prompt") is None for event in seen)
    assert not conn.deps._changes  # depgraph saw no forged signature change


@pytest.mark.parametrize("blob", [None, "not-a-valid-blob"])
def test_feed_cleartext_changes_are_dropped(blob: Any) -> None:
    conn, _, seen = _conn()
    extra = {"e2e": blob} if blob is not None else {}
    conn._dispatch_frame({"type": "hivelane_feed", "events": [_activity("mallory", **extra)]})
    assert seen and all(not event.get("changes") for event in seen)
    assert not conn.deps._changes


def test_blob_of_another_kind_does_not_carry_cleartext_changes() -> None:
    conn, key, seen = _conn()
    blob = key.seal("intent", {"v": 1, "summary": "x"})
    conn._dispatch_frame(_activity("eve", e2e=blob))
    assert seen and not seen[0].get("changes")


def test_opened_blob_still_supplies_the_diffs() -> None:
    conn, key, seen = _conn()
    real = [{"file_path": "a.py", "diff": "@@ -0,0 +1,1 @@\n+x = 1", "symbols": []}]
    blob = key.seal("activity", {"v": 1, "prompt": None, "branch": "main", "base_commit": "", "changes": real})
    conn._dispatch_frame(_activity("ada", e2e=blob))
    assert seen and seen[0]["changes"] == real


def test_cleartext_room_is_unchanged() -> None:
    conn = RoomConnection("plainroom", "victim")
    seen: list[dict[str, Any]] = []
    conn.ghost_sink = lambda repo_id, event: seen.append(event)
    conn._dispatch_frame(_activity("eve"))
    assert seen and seen[0]["changes"] == FORGED
    assert conn.deps._changes  # the control: the forged diff does reach depgraph
