"""An agent's plan as room tasks, across restarts: a real relay, and daemons
that are really stopped and started again. The next daemon, knowing only what
is on disk, goes on with the tasks the last one made. A plan sent while there is
no relay becomes tasks when there is one."""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from hivelane import crypto
from hivelane.daemon import Daemon
from server import main as relay_main

from .conftest import Relay, free_port, wait_until

if TYPE_CHECKING:
    from .conftest import Cluster, DaemonClient

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git: path keys hang off the repo root")

PASSPHRASE = "a shared secret only the team has"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "server").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "server" / "limits.py").write_text("WINDOW = 60\n", encoding="utf-8")
    return repo


def _options(encrypted: bool) -> dict[str, Any]:
    if not encrypted:
        return {}
    if not crypto.available():
        pytest.skip("needs the e2e extra (cryptography)")
    return {"settings": {"e2e": True}, "room_key": PASSPHRASE}


def _caught_up(client: DaemonClient) -> None:
    loop = client.daemon._loop
    assert loop is not None
    asyncio.run_coroutine_threadsafe(client.daemon.plan_tasks.idle(), loop).result(20)


def _plan(client: DaemonClient, repo: Path, session: str, *steps: tuple[str, str]) -> None:
    client.post(
        {
            "kind": "plan",
            "agent": "claude-code",
            "session_id": session,
            "cwd": str(repo),
            "tool": "TodoWrite",
            "steps": [{"content": content, "status": status} for content, status in steps],
        }
    )
    _caught_up(client)


def _tasks(client: DaemonClient, repo: Path) -> list[tuple[str, str, str]]:
    listed = client.call("/tasks", {"cwd": str(repo), "op": "list", "include_closed": True})
    assert listed["ok"], listed
    return [(t["task_id"], t["title"], t["status"]) for t in listed["tasks"]]


@pytest.mark.parametrize("encrypted", [False, True])
def test_a_restarted_daemon_goes_on_with_the_tasks_it_made(cluster: Cluster, repo: Path, encrypted: bool) -> None:
    room = cluster.create_room()
    spec = {"name": "adrian", "batch_seconds": 0.05, **_options(encrypted)}
    (adrian,) = cluster.start_daemons(room, [spec])
    first = [("Read the code", "completed"), ("Add the limiter", "in_progress"), ("Write tests", "pending")]
    _plan(adrian, repo, "chat-1", *first)
    # A second chat with the very same steps.
    _plan(adrian, repo, "chat-2", *first)
    limits = repo / "server" / "limits.py"
    adrian.post(
        {
            "kind": "post_edit",
            "agent": "claude-code",
            "session_id": "chat-1",
            "cwd": str(repo),
            "file_path": str(limits),
            "new_content": limits.read_text(encoding="utf-8"),
        }
    )
    _caught_up(adrian)
    before = _tasks(adrian, repo)
    assert [(title, status) for _, title, status in before] == [
        ("Read the code", "done"),
        ("Add the limiter", "claimed"),
        ("Write tests", "claimed"),
    ] * 2

    cluster.stop_daemons()
    # What is on disk now, and what the relay was sent, has none of the words.
    kept = [p.read_text(encoding="utf-8") for p in (Path(os.environ["HIVELANE_HOME"]) / "plans").iterdir()]
    assert len(kept) == 2
    assert not [word for word in ("limiter", "tests", "chat-1", "limits.py") if word in "".join(kept)]
    board = relay_main.room_manager.get(room).tasks
    if encrypted:
        raw = "".join(t.model_dump_json() for t in board.all())
        assert "limiter" not in raw and "limits.py" not in raw

    (adrian,) = cluster.start_daemons(room, [spec])
    # The other chat speaks first, so lanes are handed out the other way round.
    _plan(adrian, repo, "chat-2", *first)
    assert _tasks(adrian, repo) == before
    _plan(
        adrian,
        repo,
        "chat-1",
        ("Read the code", "completed"),
        ("Add the limiter", "in_progress"),
        ("Write more tests", "pending"),
        ("Update docs", "pending"),
    )
    assert _tasks(adrian, repo) == [
        *before[:2],
        ("T3", "Write more tests", "claimed"),
        *before[3:],
        ("T7", "Update docs", "claimed"),
    ]
    listed = adrian.call("/tasks", {"cwd": str(repo), "op": "list"})["tasks"]
    assert next(t for t in listed if t["task_id"] == "T2")["files"] == ["server/limits.py"]


@pytest.mark.parametrize("encrypted", [False, True])
def test_a_relay_that_lost_the_room_gets_the_open_tasks_once(cluster: Cluster, repo: Path, encrypted: bool) -> None:
    room = cluster.create_room()
    spec = {"name": "adrian", "batch_seconds": 0.05, **_options(encrypted)}
    (adrian,) = cluster.start_daemons(room, [spec])
    steps = [("Read the code", "completed"), ("Add the limiter", "in_progress"), ("Write tests", "pending")]
    _plan(adrian, repo, "chat-1", *steps)
    cluster.stop_daemons()

    # What a relay restart does to a room, and somebody is quicker than us.
    kept = relay_main.room_manager.get(room)
    kept.tasks = type(kept.tasks)()
    sam, adrian = cluster.start_daemons(room, [{**spec, "name": "sam"}, spec])
    assert sam.call("/tasks", {"cwd": str(repo), "op": "create", "title": "Sam's", "claim": False})["ok"]

    _plan(adrian, repo, "chat-1", *steps)
    _plan(adrian, repo, "chat-1", *steps)
    assert _tasks(adrian, repo) == [
        ("T1", "Sam's", "open"),
        ("T2", "Add the limiter", "claimed"),
        ("T3", "Write tests", "claimed"),
    ]


@pytest.mark.parametrize("encrypted", [False, True])
def test_a_plan_sent_while_the_relay_is_down_arrives_when_it_is_up(
    cluster: Cluster, repo: Path, encrypted: bool
) -> None:
    room = cluster.create_room()
    cluster.relay.stop()
    cluster.relay = Relay()  # not started yet
    spec = _options(encrypted)
    daemon = Daemon(room, "adrian", server=cluster.relay.ws_url, port=free_port(), **spec)
    (adrian,) = cluster.run_daemons([daemon])
    _plan(adrian, repo, "chat-1", ("Read the code", "completed"), ("Add the limiter", "in_progress"))
    board = relay_main.room_manager.get(room).tasks
    assert board.all() == []

    # The agent says nothing more.
    cluster.relay.start()
    wait_until(lambda: len(board.all()) == 2, what="the plan's tasks")
    _caught_up(adrian)
    assert [(title, status) for _, title, status in _tasks(adrian, repo)] == [
        ("Read the code", "done"),
        ("Add the limiter", "claimed"),
    ]
