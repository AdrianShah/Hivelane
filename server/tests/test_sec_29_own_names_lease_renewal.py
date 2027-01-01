"""An edit_check's own_names is the sender's unverified claim: naming a
teammate there must never extend that teammate's task lease."""

from __future__ import annotations

import time
from typing import Any

import pytest

try:
    from server.models import PROTOCOL_VERSION
except ImportError:  # Render rootDir=server
    from models import PROTOCOL_VERSION  # type: ignore[no-redef]

API = "server/api.py"


def _main() -> Any:
    try:
        from server import main
    except ImportError:  # Render rootDir=server
        import main  # type: ignore[no-redef]
    return main


def _task_relay() -> Any:
    try:
        from server import task_relay
    except ImportError:  # Render rootDir=server
        import task_relay  # type: ignore[no-redef]
    return task_relay


def _join(socket: Any, name: str) -> None:
    socket.send_json({"type": "join", "name": name, "agent": "cursor", "protocol_version": PROTOCOL_VERSION})


def _next(socket: Any, kind: str, limit: int = 30) -> dict[str, Any]:
    for _ in range(limit):
        frame = socket.receive_json()
        if frame.get("type") == kind:
            return frame
    raise AssertionError(f"never received {kind}")


def _lease(socket: Any, request_id: str) -> float:
    socket.send_json({"type": "task", "request_id": request_id, "op": "list"})
    (task,) = _next(socket, "task_reply")["tasks"]
    return float(task["lease_until"])


def test_own_names_cannot_renew_a_teammates_lease(monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi.testclient import TestClient

    main = _main()
    monkeypatch.setattr(_task_relay(), "TASK_MIN_INTERVAL_SECONDS", 0.0)
    client = TestClient(main.app)
    room_id = client.post("/rooms").json()["room_id"]
    with client.websocket_connect(f"/ws/{room_id}") as ada, client.websocket_connect(f"/ws/{room_id}") as ben:
        _join(ada, "ada")
        _join(ben, "ben")
        ada.send_json({"type": "task", "request_id": "c1", "op": "create", "title": "Fix login", "files": [API]})
        assert _next(ada, "task_reply")["ok"]
        ada.send_json({"type": "task", "request_id": "c2", "op": "claim", "task_id": "T1", "lease_seconds": 60})
        assert _next(ada, "task_reply")["task"]["claimer"] == "ada"
        before = _lease(ben, "l1")

        # ben may not renew explicitly...
        ben.send_json({"type": "task", "request_id": "c3", "op": "renew", "task_id": "T1"})
        assert _next(ben, "task_reply")["reason"] == "not_claimer"

        # ...nor by claiming ada's name on an edit check.
        time.sleep(0.05)
        ben.send_json({"type": "edit_check", "request_id": "e1", "file_path": API, "own_names": ["ada"]})
        assert _next(ben, "edit_check_response")["decision"] == "allow"
        assert _lease(ben, "l2") == before


def test_the_claimers_own_edit_still_renews(monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi.testclient import TestClient

    main = _main()
    monkeypatch.setattr(_task_relay(), "TASK_MIN_INTERVAL_SECONDS", 0.0)
    client = TestClient(main.app)
    room_id = client.post("/rooms").json()["room_id"]
    with client.websocket_connect(f"/ws/{room_id}") as ada:
        _join(ada, "ada")
        ada.send_json({"type": "task", "request_id": "c1", "op": "create", "title": "Fix login", "files": [API]})
        assert _next(ada, "task_reply")["ok"]
        ada.send_json({"type": "task", "request_id": "c2", "op": "claim", "task_id": "T1", "lease_seconds": 60})
        assert _next(ada, "task_reply")["task"]["claimer"] == "ada"
        before = _lease(ada, "l1")
        time.sleep(0.05)
        ada.send_json({"type": "edit_check", "request_id": "e1", "file_path": API})
        assert _next(ada, "edit_check_response")["decision"] == "allow"
        assert _lease(ada, "l2") > before
