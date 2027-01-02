"""What a person approved for autopilot, as stored (hivelane/autopilot_approval.py),
and that nothing but the person's own command can grant it."""

from __future__ import annotations

import ast
import asyncio
import os
import stat
import sys
import time
import tomllib
from pathlib import Path
from typing import Any

import httpx
import pytest

from hivelane import autopilot_approval as approval
from hivelane import config, mcp_server
from hivelane.autopilot_approval import Approvals, Limits

RELAY = "wss://relay.example/ws"
ROOM = "K7M2PQ2X"
LIMITS = Limits(5, 60)


def digest(number: int) -> str:
    return f"{number:064x}"


BRIEF = digest(999)


def raw_table() -> dict[str, Any]:
    return config.personal_values().get("autopilot") or {}


def test_off_until_enabled_and_off_again() -> None:
    store = Approvals()
    assert not store.enabled(RELAY, ROOM)
    assert not store.brief_ok(RELAY, ROOM, BRIEF) and not store.task_ok(RELAY, ROOM, digest(1))
    assert store.limits(RELAY, ROOM) == Limits(0, 0)  # an engine that forgets to ask does nothing

    store.enable(RELAY, ROOM, BRIEF, [digest(1), digest(2)], LIMITS)
    assert store.enabled(RELAY, ROOM) and store.limits(RELAY, ROOM) == LIMITS
    assert store.brief_ok(RELAY, ROOM, BRIEF) and not store.brief_ok(RELAY, ROOM, digest(1))
    assert store.task_ok(RELAY, ROOM, digest(2)) and not store.task_ok(RELAY, ROOM, digest(3))
    assert not store.task_ok(RELAY, ROOM, "") and not store.task_ok(RELAY, ROOM, BRIEF)

    store.approve(RELAY, ROOM, [digest(3)])
    assert store.task_ok(RELAY, ROOM, digest(3)) and store.task_ok(RELAY, ROOM, digest(1))

    # A new plan replaces what the old one allowed.
    store.enable(RELAY, ROOM, digest(998), [digest(4)], LIMITS)
    assert not store.brief_ok(RELAY, ROOM, BRIEF) and not store.task_ok(RELAY, ROOM, digest(1))

    assert store.disable(RELAY, ROOM) is True
    assert not store.enabled(RELAY, ROOM) and store.disable(RELAY, ROOM) is False
    with pytest.raises(ValueError, match="not on"):
        store.approve(RELAY, ROOM, [digest(1)])


def test_an_approval_is_for_one_relay_and_room() -> None:
    store = Approvals()
    store.enable(RELAY, "k7m2-pq2x", BRIEF, [digest(1)], LIMITS)
    # The same room, however it is spelled...
    assert store.enabled("wss://RELAY.example:443/ws/", ROOM)
    # ...and no other: a relay without TLS is another relay.
    for relay, room in (
        (RELAY, "OTHER"),
        ("wss://evil.example/ws", ROOM),
        ("ws://relay.example/ws", ROOM),
        ("", ""),
        (RELAY, ""),
    ):
        assert not store.enabled(relay, room)


def test_the_daemon_sees_a_change_at_once() -> None:
    daemon, command = Approvals(), Approvals()
    assert not daemon.enabled(RELAY, ROOM)
    command.enable(RELAY, ROOM, BRIEF, [digest(1)], LIMITS)
    assert daemon.task_ok(RELAY, ROOM, digest(1))
    # Same size, quite possibly the same clock tick.
    command.enable(RELAY, ROOM, BRIEF, [digest(2)], LIMITS)
    assert daemon.task_ok(RELAY, ROOM, digest(2)) and not daemon.task_ok(RELAY, ROOM, digest(1))
    command.disable(RELAY, ROOM)
    assert not daemon.enabled(RELAY, ROOM)


def test_the_file_is_private_and_the_rest_of_it_is_kept() -> None:
    path = config.personal_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        '# mine\nname = "ada"  # me\nroom_keys = { ABC = "k" }\nfuture = 3\n\n[extra]\nx = 1\n', encoding="utf-8"
    )
    store = Approvals()
    store.enable(RELAY, ROOM, BRIEF, [digest(1)], LIMITS)
    text = path.read_text(encoding="utf-8")
    assert text.startswith('# mine\nname = "ada"  # me\n')
    data = tomllib.loads(text)
    assert data["room_keys"] == {"ABC": "k"} and data["future"] == 3 and data["extra"] == {"x": 1}
    if os.name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert [p.name for p in path.parent.iterdir()] == ["config.toml"]  # no temporary file left
    store.disable(RELAY, ROOM)
    assert config.personal_values()["name"] == "ada" and raw_table() == {}
    assert config.load_config(path.parent).name == "ada"


def test_a_failed_write_changes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    store = Approvals()
    store.enable(RELAY, ROOM, BRIEF, [digest(1)], LIMITS)
    before = config.personal_config_path().read_bytes()

    def broken(*args: Any) -> None:
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", broken)
        with pytest.raises(OSError):
            store.approve(RELAY, ROOM, [digest(2)])
    assert config.personal_config_path().read_bytes() == before
    assert len(list(config.personal_config_path().parent.iterdir())) == 1


def test_the_table_stays_small() -> None:
    store = Approvals()
    with pytest.raises(ValueError, match="at most"):
        store.enable(RELAY, ROOM, BRIEF, map(digest, range(approval.MAX_TASK_DIGESTS + 1)), LIMITS)
    store.enable(RELAY, ROOM, BRIEF, map(digest, range(approval.MAX_TASK_DIGESTS)), LIMITS)
    store.approve(RELAY, ROOM, [digest(5000)])
    entry = store.get(RELAY, ROOM)
    assert entry is not None and len(entry.tasks) == approval.MAX_TASK_DIGESTS
    assert store.task_ok(RELAY, ROOM, digest(5000)) and not store.task_ok(RELAY, ROOM, digest(0))
    for number in range(approval.MAX_ROOMS + 2):
        store.enable(RELAY, f"ROOM{number}", BRIEF, [], LIMITS)
    assert len(raw_table()) == approval.MAX_ROOMS


def test_old_approvals_end_and_are_pruned(monkeypatch: pytest.MonkeyPatch) -> None:
    store = Approvals()
    store.enable(RELAY, "OLD", BRIEF, [digest(1)], LIMITS)
    later = time.time() + approval.MAX_AGE_SECONDS + 60
    monkeypatch.setattr(approval.time, "time", lambda: later)
    # The file did not change; the approval ended all the same.
    assert not store.enabled(RELAY, "OLD")
    store.enable(RELAY, ROOM, BRIEF, [], LIMITS)
    assert [name.split("|")[1] for name in raw_table()] == [ROOM]


@pytest.mark.parametrize(
    "change",
    [
        {"brief": "x"},
        {"brief": None},
        {"tasks": "all"},
        {"tasks": None},
        {"at": "now"},
        {"at": True},
        {"max_tasks": 0},
        {"max_tasks": True},
        {"max_tasks": 10**9},
        {"max_minutes": -1},
        {"max_minutes": 1.5},
    ],
)
def test_a_malformed_entry_approves_nothing(change: dict[str, Any]) -> None:
    good = {"brief": BRIEF, "tasks": [digest(1)], "max_tasks": 5, "max_minutes": 60, "at": int(time.time())}
    name = approval.key(RELAY, ROOM)
    assert approval.parse_table({name: good})
    assert approval.parse_table({name: {**good, **change}}) == {}
    assert approval.parse_table({name: {**good, "tasks": ["*", 1, digest(1).upper() + "A"]}})[name].tasks == ()
    assert approval.parse_table({"ROOM": good, "|": good, "": good}) == {} == approval.parse_table([good])


def test_an_unreadable_file_means_off_and_is_never_rewritten() -> None:
    store = Approvals()
    store.enable(RELAY, ROOM, BRIEF, [digest(1)], LIMITS)
    path = config.personal_config_path()
    path.write_text(path.read_text(encoding="utf-8") + "broken = [\n", encoding="utf-8")
    broken = path.read_bytes()
    assert not store.enabled(RELAY, ROOM)
    with pytest.raises(config.ConfigFileError):
        store.enable(RELAY, ROOM, BRIEF, [], LIMITS)
    assert path.read_bytes() == broken


@pytest.mark.parametrize("bad", [Limits(0, 60), Limits(5, 0), Limits(approval.MAX_RUN_TASKS + 1, 60)])
def test_enable_wants_real_limits_and_digests(bad: Limits) -> None:
    store = Approvals()
    with pytest.raises(ValueError):
        store.enable(RELAY, ROOM, BRIEF, [], bad)
    with pytest.raises(ValueError):
        store.enable(RELAY, ROOM, BRIEF, ["T1"], LIMITS)
    with pytest.raises(ValueError):
        store.enable(RELAY, "", BRIEF, [], LIMITS)
    assert raw_table() == {}


def test_where_a_task_came_from() -> None:
    assert approval.outside_source({"title": "Build it"}) == ""
    assert approval.outside_source({"title": "Build it", "dashboard_tag": "ab"}) == "dashboard"
    assert approval.outside_source({"title": "#12 Fix it"}) == "import"
    assert approval.outside_source({"title": "x", "body": "https://github.com/a/b/issues/12\n\nPlease"}) == "import"
    # A plan's own task that the GitHub mirror linked to an issue is not an import.
    assert approval.outside_source({"title": "Build it", "issue": 12, "plan_rev": 1}) == ""


# --- ways around it ------------------------------------------------------------------------


@pytest.mark.parametrize("text", ["autopilot = true\n", '[autopilot]\n"wss://relay.example|ROOM" = {}\n'])
def test_a_repository_cannot_turn_it_on(tmp_path: Path, text: str) -> None:
    (tmp_path / ".hivelane.toml").write_text(text, encoding="utf-8")
    with pytest.raises(config.ConfigFileError, match="autopilot must never be in the committed project file"):
        config.load_config(tmp_path)
    with pytest.raises(ValueError):
        config.write_project_config(tmp_path, autopilot={})


GRANTS = {"enable", "approve", "_save"}


def _modules() -> list[Path]:
    root = Path(approval.__file__).parent
    return [p for p in root.rglob("*.py") if "tests" not in p.relative_to(root).parts]


def test_only_the_terminal_command_can_grant() -> None:
    """The daemon and the MCP server may read approvals, never add one."""
    readers = set()
    for path in _modules():
        source = path.read_text(encoding="utf-8")
        if path.name in ("autopilot_approval.py", "autopilot_cli.py") or "autopilot_approval" not in source:
            continue
        readers.add(path.name)
        used = {n.attr for n in ast.walk(ast.parse(source)) if isinstance(n, ast.Attribute)}
        # daemon.py has an unrelated conn.negotiation.approve: it must reach
        # approvals through the engine, not by itself.
        assert not used & GRANTS, f"{path.name} could approve a plan"
    assert "mcp_server.py" not in readers and "daemon.py" not in readers
    for path in _modules():
        if path.name != "cli.py" and path.name != "autopilot_cli.py":
            assert "autopilot_cli" not in path.read_text(encoding="utf-8").replace("hivelane/autopilot_cli.py", ""), (
                path.name
            )


def test_no_mcp_tool_approves(tmp_path: Path) -> None:
    server = mcp_server.McpServer(mcp_server.DaemonClient(1), agent="codex", cwd=str(tmp_path))
    names = {tool["name"] for tool in mcp_server.TOOLS}
    assert names == set(server.handlers)
    assert not [n for n in names if any(word in n for word in ("approve", "enable", "autopilot", "trust"))]


def test_no_daemon_endpoint_approves(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every POST route, asked in every way we could think of."""
    from hivelane.auth import auth_headers, ensure_token
    from hivelane.daemon import Daemon

    ensure_token()
    before = sorted(p.name for p in config.hivelane_home().iterdir())
    assert "config.toml" not in before
    grant = {
        "cwd": str(tmp_path),
        "root": str(tmp_path),
        "relay": RELAY,
        "room": ROOM,
        "brief_digest": BRIEF,
        "task_digests": [digest(1)],
        "tasks": [],
        "task_id": "T1",
        "thread_id": "abcd",
        "approve": True,
        "limits": {"max_tasks": 5, "max_minutes": 60},
        "autopilot": True,
        "enabled": True,
    }

    async def scenario() -> set[str]:
        daemon = Daemon()
        app = daemon.app
        reached = set()
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:4600", headers=auth_headers()
        ) as http:
            for route in app.routes:
                if "POST" not in (getattr(route, "methods", None) or ()) or route.path == "/shutdown":
                    continue
                assert "approve" not in route.path or route.path == "/approvals"
                for op in ("on", "enable", "approve", "start"):
                    answer = await http.post(route.path, json={**grant, "op": op, "kind": op})
                    assert answer.status_code != 401, route.path
                reached.add(route.path)
        return reached

    reached = asyncio.run(scenario())
    assert {"/autopilot", "/brief", "/tasks", "/approvals", "/events"} <= reached
    assert raw_table() == {} and not Approvals().enabled(RELAY, ROOM)


def test_the_hook_path_does_not_load_it() -> None:
    import subprocess

    code = "import sys, hivelane.cli; print([m for m in sys.modules if 'autopilot' in m])"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60, check=True)
    assert out.stdout.strip() == "[]"
