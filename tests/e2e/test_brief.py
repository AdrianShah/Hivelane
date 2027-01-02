"""The team's brief end to end: a real relay and two daemons. One publishes a
plan, the other hears it started and paused while connected, and a relay that
lost the room gets the plan back, in clear and in encrypted rooms."""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from hivelane import brief as brief_module
from hivelane import crypto
from server import main as relay_main

from .conftest import wait_until

if TYPE_CHECKING:
    from .conftest import Cluster, DaemonClient

server_brief = pytest.importorskip("server.brief", reason="needs a relay that keeps briefs")

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git: path keys hang off the repo root")

KEY = "a shared secret only the team has"
WORDS = ("Snack finder", "Find snacks nearby", "Write the routes", "GET /snacks", '"api"')


def _lose_the_room(room: str, clients: list[DaemonClient]) -> None:
    """What a relay restart does to a room: its plan is gone, every link drops."""
    kept = relay_main.room_manager.get(room)
    assert kept is not None
    kept.brief = server_brief.BriefBoard()
    kept.tasks = type(kept.tasks)()
    for client in clients:
        conn, loop = client.daemon.connection, client.daemon._loop
        assert conn._socket is not None and loop is not None
        asyncio.run_coroutine_threadsafe(conn._socket.close(), loop).result(5)


@pytest.mark.parametrize("encrypted", [False, True])
def test_a_plan_is_shared_paused_and_survives_a_relay_restart(
    cluster: Cluster, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, encrypted: bool
) -> None:
    if encrypted and not crypto.available():
        pytest.skip("needs the e2e extra (cryptography)")
    monkeypatch.setattr(brief_module, "OFFER_DELAY", (0.1, 0.4))
    monkeypatch.setattr(brief_module, "SETTLE_SECONDS", 0.05)
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    room = cluster.create_room()
    spectator = cluster.spectate(room)
    options: dict[str, Any] = {"settings": {"e2e": True}, "room_key": KEY} if encrypted else {}
    adrian, sam = cluster.start_daemons(room, [{"name": "adrian", **options}, {"name": "sam", **options}])

    def brief(client: DaemonClient, op: str, **fields: Any) -> dict[str, Any]:
        return client.call("/brief", {"cwd": str(repo), "op": op, **fields})

    def heard(client: DaemonClient, state: str) -> bool:
        known = client.daemon.connection.brief
        return known is not None and (known.state, known.goal) == (state, "Find snacks nearby")

    assert brief(sam, "get")["brief"] is None
    published = brief(
        adrian,
        "publish",
        start=True,
        brief={"title": "Snack finder", "goal": "Find snacks nearby", "contracts": "GET /snacks"},
        tasks=[
            {"key": "scaffold", "title": "Set up", "files": ["package.json"]},
            {"key": "routes", "title": "Write the routes", "areas": ["api/"], "depends_on": ["scaffold"]},
        ],
    )
    assert published["ok"], published
    wait_until(lambda: heard(sam, "live"), what="sam hearing that it started")
    update = spectator.wait_for(
        lambda e: e.get("type") == "brief_update" and e["brief"]["state"] == "live", what="the brief"
    )
    raw = json.dumps([update, *(t.model_dump() for t in relay_main.room_manager.get(room).tasks.all())])
    assert [word for word in WORDS if word in raw] == ([] if encrypted else list(WORDS))

    assert brief(sam, "pause", base_rev=1)["ok"]
    wait_until(lambda: heard(adrian, "paused"), what="adrian hearing the pause")
    copy = brief_module.copy_path(adrian.daemon.connection.server, room)
    wait_until(lambda: copy.exists() and '"paused"' in copy.read_text(encoding="utf-8"), what="the copy")

    _lose_the_room(room, [adrian, sam])
    # A daemon goes on knowing the brief while it is offline: ask the relay first.
    wait_until(
        lambda: (
            relay_main.room_manager.get(room).brief.current is not None
            and all(c.daemon.connection.live and heard(c, "paused") for c in (adrian, sam))
        ),
        what="the plan to come back",
    )
    back = brief(sam, "get", reveal=True)
    assert (back["brief"]["rev"], back["brief"]["author_bound"]) == (1, False)
    assert [(t["title"], t["areas"], len(t["depends_on"])) for t in back["tasks"]] == [
        ("Set up", [], 0),
        ("Write the routes", ["api"], 1),
    ]

    assert brief(adrian, "clear")["ok"]
    wait_until(lambda: sam.daemon.connection.brief is None and not copy.exists(), what="sam hearing it was cleared")
