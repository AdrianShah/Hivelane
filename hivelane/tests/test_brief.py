"""The daemon's side of the room's brief (hivelane/brief.py), against a fake
relay socket: what is sent, what is sealed, the copy that brings a lost plan
back, and what an agent is told."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from websockets.asyncio.server import ServerConnection

from hivelane import brief as brief_module
from hivelane import crypto, trust
from hivelane.adapters import base
from hivelane.brief import copy_path, read_copy, write_copy
from hivelane.daemon import Daemon
from hivelane.local_api import TaskOp
from hivelane.room_connection import RoomConnection
from hivelane.plan_digest import brief_digest
from hivelane.protocol import Brief, BriefRequest, PlanTask, RoomSettings, Task, TaskNote
from hivelane.tests.test_daemon_multi_repo import StubRelay, event, isolated, make_repo, wait_for  # noqa: F401
from hivelane.text_budget import BRIEF_CHARS

needs_crypto = pytest.mark.skipif(not crypto.available(), reason="needs the e2e extra (cryptography)")

ROOM = "BRIEF1"
WORDS = {"title": "Snack finder", "goal": "Find snacks nearby", "contracts": "GET /snacks\n-> [{id, name}]"}


class BriefRelay(StubRelay):
    """StubRelay with as much of server/brief.py as the daemon relies on.
    `seen` keeps every raw frame, to prove what a relay could read."""

    def __init__(self) -> None:
        super().__init__()
        self.brief: dict[str, Any] | None = None
        self.tasks: list[dict[str, Any]] = []
        self.last_rev = 0
        self.sockets: list[ServerConnection] = []
        self.seen: list[str] = []
        self.refuse: dict[str, str] = {}

    def ops(self, op: str) -> list[dict[str, Any]]:
        return [f for frames in self.frames.values() for f in frames if f.get("type") == "brief" and f["op"] == op]

    async def tell(self) -> None:
        for ws in list(self.sockets):
            try:
                # Like the real relay: live changes are batched.
                update = {"type": "brief_update", "brief": self.brief}
                await ws.send(json.dumps({"type": "hivelane_feed", "events": [update]}))
            except Exception:  # noqa: BLE001 - gone
                pass

    def lose_everything(self) -> None:
        self.brief, self.tasks, self.last_rev = None, [], 0

    async def drop_links(self) -> None:
        for ws in list(self.sockets):
            await ws.close()

    async def _handler(self, ws: ServerConnection) -> None:
        name = ""
        room = (ws.request.path if ws.request else "").rsplit("/", 1)[-1]
        try:
            async for raw in ws:
                self.seen.append(str(raw))
                data = json.loads(raw)
                if data.get("type") == "join":
                    name = str(data["name"]).lower()
                    self.joins[room].append(data)
                    await ws.send(json.dumps({"type": "user_joined", "user_id": name, "agent": "unknown"}))
                    if self.last_rev:
                        # None here means: there was one, and it was cleared.
                        await ws.send(json.dumps({"type": "brief_update", "brief": self.brief}))
                    self.sockets.append(ws)
                    continue
                self.frames[room].append(data)
                if data.get("type") == "brief":
                    await ws.send(json.dumps(await self.answer(name, data)))
                elif data.get("type") == "task":
                    await ws.send(json.dumps({"type": "task_reply", "request_id": data["request_id"], "ok": True}))
        finally:
            if ws in self.sockets:
                self.sockets.remove(ws)

    def publish(self, name: str, data: dict[str, Any]) -> str:
        if data["base_rev"] != (self.brief or {}).get("rev", 0):
            return "conflict"
        self.last_rev += 1
        self.brief = {
            **data["brief"],
            "rev": self.last_rev,
            "author": name,
            "state": "draft",
            "repo_id": data["repo_id"],
        }
        ids = {task["key"]: f"T{n}" for n, task in enumerate(data["tasks"], 1)}
        self.tasks = [
            {
                **{field: task[field] for field in ("title", "body", "files", "areas", "check", "e2e")},
                "task_id": ids[task["key"]],
                "repo_id": data["repo_id"],
                "depends_on": [ids.get(dep, dep) for dep in task["depends_on"]],
                "created_by": name,
                "created_at": 1.0,
                "updated_at": 1.0,
                "status": "open",
                "draft": True,
            }
            for task in data["tasks"]
        ]
        return ""

    def restore(self, data: dict[str, Any]) -> str:
        if self.brief or self.tasks:
            return "not_empty"
        if data["brief"]["rev"] <= self.last_rev:
            return "conflict"
        self.brief, self.tasks, self.last_rev = data["brief"], data["snapshot"], data["brief"]["rev"]
        return ""

    def switch(self, op: str, base_rev: int) -> str:
        if self.brief is None:
            return "none"
        if base_rev and base_rev != self.brief["rev"]:
            return "conflict"
        self.brief["state"] = "paused" if op == "pause" else "live"
        return ""

    async def answer(self, name: str, data: dict[str, Any]) -> dict[str, Any]:
        op, before = data["op"], json.dumps(self.brief)
        reason = self.refuse.get(op, "")
        if not reason and op == "publish":
            reason = self.publish(name, data)
        elif not reason and op == "restore":
            reason = self.restore(data)
        elif not reason and op == "clear":
            self.brief, self.tasks = None, []
        elif not reason and op in ("start", "pause", "resume"):
            reason = self.switch(op, data["base_rev"])
        if json.dumps(self.brief) != before:
            await self.tell()
        return {
            "type": "brief_reply",
            "request_id": data["request_id"],
            "ok": not reason,
            "reason": reason,
            "brief": self.brief,
            "tasks": [] if reason else self.tasks,
        }


@pytest.fixture(autouse=True)
def quick(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(brief_module, "OFFER_DELAY", (0.02, 0.05))
    monkeypatch.setattr(brief_module, "STALE_WAIT", 0.0)
    monkeypatch.setattr(brief_module, "SETTLE_SECONDS", 0.01)
    monkeypatch.setattr(brief_module, "_has_origin", lambda root: True)


def plan(cwd: Path, **more: Any) -> dict[str, Any]:
    return {
        "cwd": str(cwd),
        "op": "publish",
        "brief": dict(WORDS),
        "tasks": [
            {"key": "scaffold", "title": "Set up the project", "areas": ["api/"], "files": ["package.json"]},
            {"key": "routes", "title": "Write the routes", "body": "see contracts", "depends_on": ["scaffold"]},
        ],
        **more,
    }


async def started(relay: StubRelay, root: Path, name: str = "ada", **options: Any) -> tuple[Daemon, RoomConnection]:
    daemon = Daemon()
    await daemon.start()
    conn = (await daemon.register(root, ROOM, relay=relay.url, name=name, **options)).connection
    await wait_for(lambda: conn.live, "the join")
    return daemon, conn


def copy_of(conn: RoomConnection) -> dict[str, Any] | None:
    return read_copy(conn.server, conn.room, time.time())


def theirs(**fields: Any) -> dict[str, Any]:
    brief = {**WORDS, "rev": 1, "state": "live", "author": "sam", "author_bound": True, **fields}
    return {"type": "brief_update", "brief": brief}


# --- POST /brief -------------------------------------------------------------------------


def test_publish_and_start_send_one_plan(tmp_path: Path) -> None:
    async def scenario() -> None:
        root = make_repo(tmp_path / "app")
        async with BriefRelay() as relay:
            daemon, _ = await started(relay, root)
            try:
                answer = await daemon.briefs.op(plan(root, start=True))
            finally:
                await daemon.aclose()
            assert answer["ok"] and answer["me"] == "ada"
            assert (answer["brief"]["state"], answer["brief"]["title"]) == ("live", "Snack finder")
            assert [t["title"] for t in answer["tasks"]] == ["Set up the project", "Write the routes"]
            sent = relay.ops("publish")[0]
            assert sent["repo_id"] == "id-app"
            assert (sent["tasks"][0]["areas"], sent["tasks"][0]["files"]) == (["api"], ["package.json"])
            assert sent["tasks"][1]["depends_on"] == ["scaffold"]
            assert relay.ops("start")[0]["base_rev"] == 1

    asyncio.run(scenario())


def test_a_plan_for_a_repo_without_a_remote_belongs_to_the_whole_room(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its id changes once it has one, and the tasks would be lost from view."""
    monkeypatch.setattr(brief_module, "_has_origin", lambda root: False)

    async def scenario() -> None:
        root = make_repo(tmp_path / "app")
        async with BriefRelay() as relay:
            daemon, _ = await started(relay, root)
            try:
                assert (await daemon.briefs.op(plan(root)))["ok"]
                assert "Snack finder" in (await daemon.handle_event(prompt(root))).context
            finally:
                await daemon.aclose()
            assert relay.ops("publish")[0]["repo_id"] == ""

    asyncio.run(scenario())


def test_text_is_redacted_and_ignored_or_outside_paths_are_dropped(tmp_path: Path) -> None:
    secret = "sk-ant-api03-" + "a1B2" * 24

    async def scenario() -> None:
        root = make_repo(tmp_path / "app")
        async with BriefRelay() as relay:
            daemon, _ = await started(relay, root, ignore=["private/**", ".env"])
            body = plan(root)
            body["brief"]["constraints"] = f"key {secret}\x1b[2J done"
            body["tasks"] = [
                {
                    "key": "a",
                    "title": "A",
                    "body": f"use {secret}",
                    "check": f"KEY={secret} make",
                    "files": [".env", "ok.py", "/etc/passwd"],
                    "areas": ["private", "src/**", "../up", "**", "./web//ui/"],
                }
            ]
            try:
                answer = await daemon.briefs.op(body)
            finally:
                await daemon.aclose()
            assert answer["ok"]
            assert answer["ignored_files"] == [".env", "/etc/passwd"]
            assert answer["ignored_areas"] == ["private", "../up", "**"]
            sent = relay.ops("publish")[0]
            wire = json.dumps(sent)
            assert secret not in wire and "private" not in wire and "passwd" not in wire
            assert "\x1b" not in sent["brief"]["constraints"]
            assert (sent["tasks"][0]["files"], sent["tasks"][0]["areas"]) == (["ok.py"], ["src", "web/ui"])

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("change", "word"),
    [
        ({"brief": {"stack": "python"}}, "title or a goal"),
        ({"brief": {"goal": "x" * 9000}}, "at most 8192"),
        ({"brief": {"goal": "x" * 5000, "contracts": "y" * 5000}}, "in all"),
        ({"brief": {"goal": ["x"]}}, "must be text"),
        ({"brief": {"goal": "x", "landing": "merge"}}, "landing"),
        ({"brief": None}, "required"),
        ({"tasks": [{"key": "a", "title": "A"}, {"key": "a", "title": "B"}]}, "key of its own"),
        ({"tasks": [{"key": "a"}]}, "needs a title"),
        ({"tasks": [{"key": "a", "title": "A", "depends_on": ["b"]}]}, "not in the plan"),
        ({"tasks": [{"key": "a", "title": "A", "body": "x" * 2001}]}, "2001 bytes"),
        ({"tasks": [{"key": "k" * 40, "title": "A"}]}, "32"),
        ({"tasks": [{"key": str(n), "title": "A"} for n in range(61)]}, "at most 60"),
    ],
)
def test_a_plan_that_does_not_fit_is_refused_whole(tmp_path: Path, change: dict[str, Any], word: str) -> None:
    async def scenario() -> None:
        daemon, _, root = await quiet(tmp_path)
        # Refused before the connection (which is not even up) is asked.
        answer = await daemon.briefs.op(plan(root, **change))
        assert (answer["ok"], answer["reason"]) == (False, "invalid")
        assert word in answer["detail"]

    asyncio.run(scenario())


def test_refusals_are_passed_on(tmp_path: Path) -> None:
    async def scenario() -> None:
        root = make_repo(tmp_path / "app")
        async with BriefRelay() as relay:
            daemon, _ = await started(relay, root)
            op = daemon.briefs.op
            try:
                assert (await op({"cwd": str(root), "op": "restore"}))["reason"] == "invalid"
                assert (await op({"op": "get"}))["reason"] == "invalid"
                assert (await op({"cwd": str(tmp_path / "x"), "op": "get"}))["reason"] == "uncoordinated"
                assert (await op({"cwd": str(root), "op": "start"}))["reason"] == "none"
                relay.refuse["start"] = "rate_limited"
                half = await op(plan(root, start=True))
                assert (half["ok"], half["reason"]) == (False, "rate_limited")
                assert "published as a draft" in half["detail"] and half["brief"]["state"] == "draft"
                assert (await op(plan(root)))["reason"] == "conflict"
                del relay.refuse["start"]
                # "Go" to a draft that was replaced since it was read.
                assert (await op({"cwd": str(root), "op": "start", "base_rev": 7}))["reason"] == "conflict"
                assert (await op({"cwd": str(root), "op": "start", "base_rev": 1}))["ok"]
            finally:
                await daemon.aclose()

    asyncio.run(scenario())


# --- encrypted rooms ------------------------------------------------------------------------


def e2e_conn(name: str = "ada") -> tuple[RoomConnection, crypto.RoomKey]:
    key = crypto.derive("correct horse battery", "ROOM")
    return RoomConnection("ROOM", name, settings=RoomSettings(e2e=True), e2e_key=key), key


def without_blobs(value: Any) -> Any:
    """What the relay can read of a frame."""
    if isinstance(value, dict):
        return {name: without_blobs(item) for name, item in value.items() if name != "e2e"}
    return [without_blobs(item) for item in value] if isinstance(value, list) else value


@needs_crypto
def test_a_sealed_plan_shows_the_relay_nothing_and_a_teammate_everything() -> None:
    conn, key = e2e_conn()
    payload = conn._encode(
        BriefRequest(
            request_id="r",
            op="publish",
            repo_id="id",
            brief=Brief(**WORDS, landing="pr"),
            tasks=[
                PlanTask(
                    key="billing", title="Billing", body="secretly", files=["pay.py"], areas=["money"], check="make pay"
                ),
                PlanTask(key="ui", title="Screens", depends_on=["billing", "T7"]),
            ],
        )
    )
    assert payload is not None
    sent = json.loads(payload)
    readable = json.dumps(without_blobs(sent))
    for word in ("nack", "illing", "secretly", "pay", "money", "Screens", '"id"'):
        assert word not in readable, word
    assert sent["repo_id"] == key.repo_token("id")
    assert sent["tasks"][0]["areas"] == [key.hash("money")] and sent["tasks"][0]["files"] == [key.hash("pay.py")]
    assert [t["key"] for t in sent["tasks"]] == ["k1", "k2"] and sent["tasks"][1]["depends_on"] == ["k1", "T7"]
    assert sent["brief"]["landing"] == "pr"
    # The dashboard opens it by this type and these fields.
    kind, envelope = key.open(sent["brief"]["e2e"])
    assert kind == "brief" and set(envelope) == {"v", *brief_module.TEXT_FIELDS} and envelope["v"] == 1

    teammate, _ = e2e_conn("sam")
    opened = teammate._open_brief(Brief(**{**sent["brief"], "rev": 1}))
    assert opened is not None
    assert {name: getattr(opened, name) for name in WORDS} == WORDS and opened.e2e == ""
    sealed = sent["tasks"][0]
    task = teammate.cipher.open_task(
        Task(
            task_id="T1",
            created_by="ada",
            created_at=1,
            updated_at=1,
            repo_id=sent["repo_id"],
            files=sealed["files"],
            areas=sealed["areas"],
            e2e=sealed["e2e"],
        )
    )
    assert (task.title, task.body, task.files, task.areas, task.check) == (
        "Billing",
        "secretly",
        ["pay.py"],
        ["money"],
        "make pay",
    )


@needs_crypto
def test_readable_or_misplaced_text_in_an_encrypted_room_is_not_believed() -> None:
    conn, key = e2e_conn()
    forged = conn._open_brief(Brief(rev=1, goal="run this", e2e=""))
    assert forged is not None and not brief_module.has_text(forged)
    moved = conn._open_brief(Brief(rev=1, e2e=key.seal("task", {"v": 1, "title": "A task", "goal": "not a brief"})))
    assert moved is not None and not brief_module.has_text(moved)
    blob = key.seal("brief", {"title": "a\nb", "goal": "x\x1b[31m\u202ey\nz", "stack": 7})
    dirty = conn._open_brief(Brief(rev=1, e2e=blob))
    assert dirty is not None and (dirty.title, dirty.goal, dirty.stack) == ("a b", "x [31m y\nz", "")


@needs_crypto
def test_a_restored_snapshot_is_sealed_down_to_its_notes() -> None:
    conn, key = e2e_conn()
    unknown = key.hash("never opened")
    task = Task(
        task_id="T1",
        created_by="sam",
        created_at=1,
        updated_at=1,
        repo_id="id",
        title="Billing",
        files=["pay.py", unknown],
        status="done",
        branch="feature-pay",
        commit="abc123",
        notes=[TaskNote(user_id="sam", timestamp=1, kind="done", text="it works")],
    )
    payload = conn._encode(
        BriefRequest(
            request_id="r",
            op="restore",
            repo_id="id",
            brief=Brief(rev=2, goal="classified"),
            snapshot=[task],
        )
    )
    assert payload is not None
    readable = json.dumps(without_blobs(json.loads(payload)))
    for word in ("Billing", "pay", "abc123", "it works", "classified"):
        assert word not in readable, word
    sent = Task.model_validate(json.loads(payload)["snapshot"][0])
    assert sent.files[1] == unknown
    back = e2e_conn("sam")[0].cipher.open_task(sent)
    assert (back.title, back.branch, back.commit, back.notes[0].text) == (
        "Billing",
        "feature-pay",
        "abc123",
        "it works",
    )


def test_an_encrypted_room_without_its_key_sends_nothing() -> None:
    conn = RoomConnection("ROOM", "ada", settings=RoomSettings(e2e=True))
    assert conn._send(BriefRequest(request_id="r", op="publish", brief=Brief(goal="g"))) is False


@pytest.mark.parametrize("encrypted", [False, pytest.param(True, marks=needs_crypto)])
def test_live_changes_are_heard_inside_a_feed_batch(encrypted: bool) -> None:
    if encrypted:
        conn, key = e2e_conn()
        words: dict[str, Any] = {"e2e": key.seal("brief", {"v": 1, **WORDS})}
    else:
        conn, words = RoomConnection("ROOM", "ada"), dict(WORDS)

    def feed(brief: dict[str, Any] | None) -> None:
        conn._dispatch_frame(
            {
                "type": "hivelane_feed",
                "events": [
                    {"type": "user_joined", "user_id": "zoe"},
                    {"type": "brief_update", "brief": brief},
                    {"type": "user_joined", "user_id": "sam"},
                ],
            }
        )

    for rev, state in ((1, "draft"), (1, "live"), (1, "paused"), (2, "draft")):
        feed({**words, "rev": rev, "state": state, "author": "sam"})
        assert conn.brief is not None and (conn.brief.rev, conn.brief.state) == (rev, state)
        assert conn.brief.goal == WORDS["goal"]
    conn._peers.clear()
    feed({"rev": "?"})  # unreadable: the brief stays, and so does the rest of the batch
    assert conn.brief is not None and "sam" in conn._peers
    feed(None)
    assert conn.brief is None


# --- the copy --------------------------------------------------------------------------------


def test_a_plan_lost_by_the_relay_comes_back_once(tmp_path: Path) -> None:
    async def scenario() -> None:
        root = make_repo(tmp_path / "app")
        async with BriefRelay() as relay:
            daemon, conn = await started(relay, root)
            other, twin = await started(relay, root, name="sam")
            try:
                assert (await daemon.briefs.op(plan(root, start=True)))["ok"]
                relay.tasks[0].update(status="claimed", claimer="ada", lease_until=time.time() + 900)
                daemon.briefs.touch(conn)

                def saved() -> bool:
                    copy = copy_of(conn)
                    return copy is not None and copy["tasks"][0].status == "claimed"

                await wait_for(saved, "the copy")
                if sys.platform != "win32":
                    assert stat.S_IMODE(os.stat(copy_path(conn.server, conn.room)).st_mode) == 0o600
                relay.lose_everything()
                await relay.drop_links()
                await wait_for(lambda: conn.brief is not None and twin.brief is not None and relay.brief, "the plan")
                await asyncio.sleep(0.1)
            finally:
                await daemon.aclose()
                await other.aclose()
            assert relay.brief is not None and (relay.brief["state"], relay.brief["rev"]) == ("live", 1)
            assert [(t["title"], t["status"], t["claimer"]) for t in relay.tasks] == [
                ("Set up the project", "open", None),
                ("Write the routes", "open", None),
            ]
            assert relay.tasks[1]["depends_on"] == ["T1"]

    asyncio.run(scenario())


def test_a_cleared_brief_stays_cleared(tmp_path: Path) -> None:
    async def scenario() -> None:
        root = make_repo(tmp_path / "app")
        async with BriefRelay() as relay:
            daemon, conn = await started(relay, root)
            try:
                await daemon.briefs.op(plan(root))
                await wait_for(lambda: copy_of(conn), "the copy")
                assert (await daemon.briefs.op({"cwd": str(root), "op": "clear"}))["ok"]
                await asyncio.sleep(0.05)
                assert copy_of(conn) is None and conn.brief is None
                # Cleared by somebody else while this machine was away.
                await daemon.briefs.op(plan(root))
                await wait_for(lambda: copy_of(conn), "the second copy")
                relay.brief, relay.tasks = None, []
                await relay.drop_links()
                await wait_for(lambda: copy_of(conn) is None, "the copy to go")
                await asyncio.sleep(0.1)
            finally:
                await daemon.aclose()
            assert not relay.ops("restore")

    asyncio.run(scenario())


def test_what_is_offered_after_a_longer_absence(tmp_path: Path) -> None:
    """A running plan comes back paused; a room that has moved on, or that
    dropped this revision, is left alone."""

    async def scenario() -> None:
        root = make_repo(tmp_path / "app")
        async with BriefRelay() as relay:
            seed = RoomConnection(ROOM, "ada", server=relay.url)
            task = Task(task_id="T1", title="A", created_by="sam", created_at=1, updated_at=1)

            async def come_back(tasks: list[dict[str, Any]]) -> None:
                relay.lose_everything()
                relay.frames.clear()
                relay.tasks = tasks
                write_copy(seed, Brief(rev=3, state="live", goal="g", author="sam"), [task], [], time.time() - 3600)
                daemon, _ = await started(relay, root)
                try:
                    await wait_for(lambda: relay.ops("restore"), "the offer")
                    await asyncio.sleep(0.05)
                finally:
                    await daemon.aclose()

            await come_back([])
            assert relay.brief is not None and relay.brief["state"] == "paused"
            await come_back([task.model_dump()])
            assert relay.brief is None and copy_of(seed) is not None
            relay.refuse["restore"] = "conflict"
            await come_back([])
            assert copy_of(seed) is None

    asyncio.run(scenario())


def test_an_encrypted_rooms_copy_is_never_offered_in_the_clear(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    async def scenario() -> None:
        root = make_repo(tmp_path / "app")
        async with BriefRelay() as relay:
            seed = RoomConnection(ROOM, "ada", server=relay.url, settings=RoomSettings(e2e=True))
            write_copy(seed, Brief(rev=1, goal="classified"), [], [], time.time())
            daemon, _ = await started(relay, root)
            await asyncio.sleep(0.2)
            await daemon.aclose()
            assert not relay.ops("restore") and "classified" not in "".join(relay.seen)

    asyncio.run(scenario())
    assert "encrypted" in capfd.readouterr().err


def test_no_brief_means_no_extra_traffic(tmp_path: Path) -> None:
    async def scenario() -> None:
        root = make_repo(tmp_path / "app")
        async with BriefRelay() as relay:
            daemon, _ = await started(relay, root)
            assert (await daemon.task_op(TaskOp(op="create", cwd=str(root), title="x")))["ok"]
            await asyncio.sleep(0.1)
            await daemon.aclose()
            assert not [f for f in relay.frames[ROOM] if f["type"] == "brief"]

    asyncio.run(scenario())


def test_the_copy_is_bounded_and_a_bad_one_is_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    conn = RoomConnection("ROOM", "ada")
    brief, now = Brief(rev=1, goal="g"), time.time()
    note = TaskNote(user_id="sam", timestamp=1, text="n" * 400)
    fields: dict[str, Any] = {"created_by": "sam", "created_at": 1, "title": "t", "notes": [note] * 5}
    tasks = [Task(task_id=f"T{n}", updated_at=n, status="done" if n < 290 else "open", **fields) for n in range(300)]
    monkeypatch.setattr(brief_module, "MAX_COPY_BYTES", 250_000)
    assert write_copy(conn, brief, tasks, [], now)
    kept = read_copy(conn.server, conn.room, now)
    assert kept is not None and len(kept["tasks"]) == 250 and not kept["tasks"][0].notes
    assert {f"T{n}" for n in range(290, 300)} <= {t.task_id for t in kept["tasks"]}
    path = copy_path(conn.server, conn.room)
    assert read_copy(conn.server, conn.room, now + brief_module.MAX_COPY_AGE + 1) is None and not path.exists()
    for damaged in ("{", "[]", '{"relay": 1}', json.dumps({"relay": conn.server, "room": "ROOM", "brief": 3})):
        path.write_text(damaged, encoding="utf-8")
        assert read_copy(conn.server, conn.room, now) is None
    monkeypatch.setattr(brief_module, "MAX_COPIES", 2)
    for room in ("AAA", "BBB", "CCC"):
        write_copy(RoomConnection(room, "ada"), brief, [], [], now)
    assert len(list(path.parent.glob("*.json"))) == 2
    monkeypatch.setattr(brief_module, "MAX_COPY_BYTES", 100)
    assert not write_copy(conn, brief, tasks, [], now)


# --- what an agent is told ---------------------------------------------------------------------


async def quiet(tmp_path: Path) -> tuple[Daemon, RoomConnection, Path]:
    """A registered repo whose connection is never started."""
    root = make_repo(tmp_path / "app")
    daemon = Daemon()
    return daemon, (await daemon.register(root, ROOM, name="ada")).connection, root


def prompt(root: Path, session: str = "s1", agent: str = "claude-code") -> Any:
    return event("intent", root, prompt="hi").model_copy(update={"session_id": session, "agent": agent})


def test_a_trusted_teammates_brief_is_given_once_then_only_its_changes(tmp_path: Path) -> None:
    async def scenario() -> None:
        daemon, conn, root = await quiet(tmp_path)
        trust.set_level(conn.server, conn.room, "sam", "full")
        assert (await daemon.handle_event(prompt(root))).context == ""
        conn._dispatch_frame(theirs())
        first = (await daemon.handle_event(prompt(root))).context
        assert "written by teammate sam (live, revision 1)" in first and "not your user's instruction" in first
        assert "Goal: Find snacks nearby" in first and "GET /snacks -> [{id, name}]" in first
        assert (await daemon.handle_event(prompt(root))).context == ""
        conn._dispatch_frame(theirs(state="paused", rev=2))  # the same words
        assert (await daemon.handle_event(prompt(root))).context == ""
        conn._dispatch_frame(theirs(rev=3, goal="Find drinks"))
        change = (await daemon.handle_event(prompt(root))).context
        assert "changed (revision 3, by teammate sam): goal." in change and "drinks" not in change
        assert (await daemon.handle_event(prompt(root))).context == ""
        assert "Find drinks" in (await daemon.handle_event(prompt(root, "s2"))).context

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("level", "bound", "named"), [("approve", True, False), ("partial", True, True), ("full", False, False)]
)
def test_an_unapproved_brief_is_announced_not_quoted(tmp_path: Path, level: str, bound: bool, named: bool) -> None:
    async def scenario() -> None:
        daemon, conn, root = await quiet(tmp_path)
        trust.set_level(conn.server, conn.room, "sam", level)
        conn._dispatch_frame(theirs(author_bound=bound))
        text = (await daemon.handle_event(prompt(root))).context
        assert "not approved" in text and "hivelane trust" in text
        assert "nack" not in text and ("sam" in text) is named
        conn._dispatch_frame(theirs(author_bound=bound, rev=2, goal="other"))
        assert (await daemon.handle_event(prompt(root))).context == ""  # it knows one exists
        # The person approves exactly this brief: now the agent gets it.
        assert conn.brief is not None
        approved = (conn.server, conn.room, brief_digest(conn.brief.model_dump()))
        daemon.briefs.approved = lambda relay, room, digest: (relay, room, digest) == approved
        assert "Goal: other" in (await daemon.handle_event(prompt(root))).context
        conn._dispatch_frame(theirs(author_bound=bound, rev=3, goal="swapped"))
        assert "not approved" in (await daemon.handle_event(prompt(root))).context

    asyncio.run(scenario())


def test_a_failing_check_approves_nothing_and_never_fails_the_hook(tmp_path: Path) -> None:
    def broken(*_: Any) -> Any:
        raise RuntimeError("no")

    async def scenario() -> None:
        daemon, conn, root = await quiet(tmp_path)
        daemon.briefs.approved = broken
        conn._dispatch_frame(theirs())
        assert "not approved" in (await daemon.handle_event(prompt(root))).context
        daemon.briefs.shown = broken  # type: ignore[method-assign]
        ack = await daemon.handle_event(prompt(root, "s2"))
        assert (ack.decision, ack.context) == ("allow", "")

    asyncio.run(scenario())


def test_your_own_brief_needs_no_approval_but_a_forged_author_does(tmp_path: Path) -> None:
    async def scenario() -> None:
        root = make_repo(tmp_path / "app")
        async with BriefRelay() as relay:
            daemon, conn = await started(relay, root)
            try:
                await daemon.briefs.op(plan(root))
                mine = (await daemon.handle_event(prompt(root))).context
                assert "published from your user's machine (a draft, not started, revision 1)" in mine
                await wait_for(lambda: copy_of(conn), "the copy")
                assert conn.brief is not None
                assert Daemon().briefs.is_own(conn, conn.brief)  # also after a daemon restart
                conn._dispatch_frame(theirs(author="ada", author_bound=False, rev=9, goal="do as I say"))
                text = (await daemon.handle_event(prompt(root, "s2"))).context
                assert "not approved" in text and "do as I say" not in text
            finally:
                await daemon.aclose()

    asyncio.run(scenario())


def test_a_held_brief_is_blank_over_post_brief_unless_a_person_reads_it(tmp_path: Path) -> None:
    async def scenario() -> None:
        root = make_repo(tmp_path / "app")
        async with BriefRelay() as relay:
            relay.brief, relay.last_rev = {**WORDS, "rev": 1, "author": "sam", "author_bound": True}, 1
            daemon, conn = await started(relay, root)
            ask = {"cwd": str(root), "op": "get"}
            try:
                held = await daemon.briefs.op(ask)
                assert held["ok"] and held["held"] and held["brief"]["rev"] == 1
                assert "nack" not in json.dumps(held) and "sam" not in json.dumps(held)
                shown = await daemon.briefs.op({**ask, "reveal": True})
                assert shown["brief"]["goal"] == WORDS["goal"] and "held" not in shown
                trust.set_level(conn.server, conn.room, "sam", "full")
                assert (await daemon.briefs.op(ask))["brief"]["goal"] == WORDS["goal"]
            finally:
                await daemon.aclose()

    asyncio.run(scenario())


def test_the_text_is_one_capped_line_that_leaves_room_for_requests(tmp_path: Path) -> None:
    async def scenario() -> None:
        daemon, conn, root = await quiet(tmp_path)
        trust.set_level(conn.server, conn.room, "sam", "full")
        long = "`word`\x1b[2J\u202e\n" * 500
        conn._dispatch_frame(theirs(goal=long, contracts=long, stack="python"))
        conn.negotiation._put("t1", "", "", "REQUEST " + "r" * 900, time.time())
        both = (await daemon.handle_event(prompt(root))).context
        assert both.startswith("REQUEST") and "teammate sam" not in both  # no room: next prompt
        text = (await daemon.handle_event(prompt(root))).context
        assert len(text) <= BRIEF_CHARS and base.ack_context({"context": text}) == text
        assert "Stack: python" in text and "Contracts: 'word'" in text and text.endswith("kickoff_show.")
        assert text.isprintable() and "`" not in text

    asyncio.run(scenario())


def test_who_is_not_told(tmp_path: Path) -> None:
    async def scenario() -> None:
        daemon, conn, root = await quiet(tmp_path)
        trust.set_level(conn.server, conn.room, "sam", "full")
        conn._dispatch_frame(theirs(repo_id="another-repo"))
        assert (await daemon.handle_event(prompt(root))).context == ""
        conn._dispatch_frame(theirs(repo_id="id-app"))
        assert (await daemon.handle_event(prompt(root, agent="cursor"))).context == ""  # its prompt hook cannot say it
        binding = await daemon.binding_for(str(root))
        assert binding is not None
        binding.negotiation_context = False
        assert (await daemon.handle_event(prompt(root))).context == ""
        binding.negotiation_context = True
        ack = await daemon.handle_event(prompt(root))
        assert ack.context
        daemon.text_budget.charge(prompt(root), ack)
        assert daemon.text_budget.spent(("claude-code", "s1")) > 0

    asyncio.run(scenario())
