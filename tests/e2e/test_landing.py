"""Landing end to end: a real relay, two daemons and real git clones. A task
that depends on another opens only once the other's commit has been pushed,
which its finisher's daemon notices by itself."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from hivelane import crypto, landing
from hivelane.protocol import RoomSettings
from server.tasks import TaskBoard

from .conftest import wait_until

if TYPE_CHECKING:
    from .conftest import Cluster

pytestmark = [
    pytest.mark.skipif(shutil.which("git") is None, reason="needs git"),
    pytest.mark.skipif(not hasattr(TaskBoard, "land"), reason="needs a relay that tracks landing"),
]


def _git(root: Path, *args: str) -> None:
    identity = ("-c", "user.name=t", "-c", "user.email=t@x")
    subprocess.run(["git", "-C", str(root), *identity, *args], check=True, capture_output=True)


def _task(client: Any, repo: Path, op: str, **fields: Any) -> dict[str, Any]:
    return client.call("/tasks", {"cwd": str(repo), "op": op, **fields})


@pytest.mark.parametrize("encrypted", [False, True])
def test_the_next_task_opens_when_the_push_arrives(
    cluster: Cluster, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, encrypted: bool
) -> None:
    if encrypted and not crypto.available():
        pytest.skip("needs the e2e extra (cryptography)")
    monkeypatch.setattr(landing, "TICK_SECONDS", 0.05)
    monkeypatch.setattr(landing, "FIRST_CHECK_SECONDS", 0.0)
    monkeypatch.setattr(landing.LandingWatch, "start", _start_anyway)
    remote, repo = tmp_path / "origin.git", tmp_path / "repo"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(remote))
    _git(tmp_path, "clone", "-q", str(remote), str(repo))
    _git(repo, "switch", "-q", "-C", "main")
    _git(repo, "config", "user.email", "t@x")
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "one")
    _git(repo, "push", "-q", "origin", "main")

    room = cluster.create_room()
    common: dict[str, Any] = {"batch_seconds": 0.05}
    if encrypted:
        common.update(settings=RoomSettings(e2e=True), room_key="correct horse battery")
    adrian, sam = cluster.start_daemons(room, [{"name": "adrian", **common}, {"name": "sam", **common}])
    first = _task(sam, repo, "create", title="API", areas=["api"], landing="push")["task"]["task_id"]
    second = _task(sam, repo, "create", title="Page", depends_on=[first])["task"]["task_id"]
    assert _task(adrian, repo, "claim", task_id=first)["ok"]
    (repo / "api").mkdir()
    (repo / "api" / "app.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "api")

    done = _task(adrian, repo, "done", task_id=first)
    assert done["ok"] and done["task"]["branch"] == "main" and len(done["task"]["commit"]) == 40, done
    assert f"{second} can only start once it has landed" in done["landing_note"]
    assert _task(sam, repo, "claim", task_id=second)["reason"] == "not_ready"

    _git(repo, "push", "-q", "origin", "main")

    def landed() -> bool:
        listed = _task(sam, repo, "list", include_closed=True)["tasks"]
        return any(t["task_id"] == first and t["landed"] for t in listed)

    wait_until(landed, what="the pushed task to land")
    assert _task(sam, repo, "claim", task_id=second)["ok"]


def _start_anyway(self: landing.LandingWatch) -> None:
    """The suite turns background git scans off (tests/e2e/conftest.py); this
    test is about one, in a repo of its own."""
    if self._task is None:
        self._task = landing.asyncio.create_task(self._watch())
