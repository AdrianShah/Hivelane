"""Area reservations end to end: a claimed task's directory is closed to a
teammate's agent before any file in it exists, in clear and encrypted rooms,
and the agent is told which directory and to pick other work."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from hivelane import areas, crypto

if TYPE_CHECKING:
    from .conftest import Cluster

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git: path keys hang off the repo root")

PASSPHRASE = "a shared secret only the team has"
SEALED = {
    "settings": {"block_window_seconds": 20, "warn_window_seconds": 60, "e2e": True},
    "room_key": PASSPHRASE,
}
needs_crypto = pytest.mark.skipif(not crypto.available(), reason="needs the e2e extra (cryptography)")


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    return repo


def _pre_edit(client: Any, repo: Path, rel: str) -> dict[str, Any]:
    return client.post(
        {
            "kind": "pre_edit",
            "agent": "claude-code",
            "session_id": f"s-{client.name}",
            "cwd": str(repo),
            "file_path": str(repo / rel),
            "old_content": "",
        }
    )


def _task(client: Any, repo: Path, op: str, **fields: Any) -> dict[str, Any]:
    return client.call("/tasks", {"cwd": str(repo), "op": op, **fields})


def _start(cluster: Cluster, room: str, extra: dict[str, Any]) -> list[Any]:
    return cluster.start_daemons(
        room,
        [
            {"name": "adrian", "batch_seconds": 0.05, **extra},
            {"name": "sam", "agent": "cursor", "batch_seconds": 0.05, **extra},
        ],
    )


@pytest.mark.parametrize("sealed", [False, pytest.param(True, marks=needs_crypto)])
def test_a_claimed_area_is_closed_to_a_teammate(cluster: Cluster, tmp_path: Path, sealed: bool) -> None:
    repo = _repo(tmp_path)
    room = cluster.create_room()
    spectator = cluster.spectate(room)
    adrian, sam = _start(cluster, room, SEALED if sealed else {})

    created = _task(sam, repo, "create", title="Backend", areas=["api/**", ".."])
    assert created["ok"] and created["task"]["areas"] == ["api"], created
    assert created["ignored_areas"] == [".."]
    claimed = _task(adrian, repo, "claim", next=True)
    assert claimed["ok"] and claimed["task"]["areas"] == ["api"], claimed

    # None of these files exists yet.
    blocked = _pre_edit(sam, repo, "api/v1/users.py")
    assert (blocked["decision"], blocked["scope"]) == ("block", "task"), blocked
    assert blocked["reason"].startswith("api/v1/users.py is in api/, reserved by adrian's task T1")
    assert "pick other work outside api/" in blocked["suggestion"]
    assert _pre_edit(sam, repo, "apix/y.py")["decision"] == "allow"
    assert _pre_edit(adrian, repo, "api/v1/orders.py")["decision"] == "allow"

    # A manifest in the area: a warning, in both kinds of room.
    warned = _pre_edit(sam, repo, "api/package.json")
    assert (warned["decision"], warned["scope"]) == ("warn", "task"), warned
    assert "api/package.json is in api/, reserved by adrian's task T1" in warned["reason"]

    seen: list[dict[str, Any]] = []
    assert _task(adrian, repo, "done", task_id="T1")["ok"]
    spectator.wait_for(
        lambda e: seen.append(e) or (e.get("type") == "task_update" and e["task"]["status"] == "done"),
        what="the dashboard seeing the task done",
    )
    assert _pre_edit(sam, repo, "api/v1/accounts.py")["decision"] == "allow"
    if sealed:
        assert "users.py" not in json.dumps(seen) and '"api"' not in json.dumps(seen)


@needs_crypto
def test_an_older_client_in_an_encrypted_room_is_let_through(
    cluster: Cluster, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without the directory hashes the relay cannot tell where the file is."""
    repo = _repo(tmp_path)
    adrian, sam = _start(cluster, cluster.create_room(), SEALED)
    assert _task(adrian, repo, "create", title="Backend", areas=["api"])["ok"]
    assert _task(adrian, repo, "claim", next=True)["ok"]
    with monkeypatch.context() as older:
        older.setattr(areas, "parent_dirs", lambda rel: [])
        assert _pre_edit(sam, repo, "api/x.py")["decision"] == "allow"
    assert _pre_edit(sam, repo, "api/y.py")["decision"] == "block"
