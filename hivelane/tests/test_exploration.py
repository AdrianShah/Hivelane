"""Shared exploration memory, daemon side (hivelane/exploration.py): reads
recorded, notes given once and only when relevant, value measured on the low
side, reports batched (and hashed in an e2e room), summaries shared."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from hivelane import config as config_module
from hivelane import exploration as ex
from hivelane.daemon import Daemon
from hivelane.local_api import ExplorationOp
from hivelane.room_connection import RoomConnection
from hivelane.events import NormalizedEvent

AUTH = ("server/auth/session.py", "server/auth/tokens.py", "server/auth/middleware.py", "server/auth/jwt.py")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    for index, rel in enumerate(AUTH + ("server/auth/extra.py", "web/app.ts")):
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x = 1\n" * (40 * (index + 1)))  # bytes: 6 a line on Windows too
    return root


def _live(conn: RoomConnection) -> RoomConnection:
    conn.connected = True
    conn.connected_since = 1000.0
    return conn


def _sent(conn: RoomConnection) -> list[dict]:
    out = []
    while not conn.outbox.bulk.empty():
        out.append(json.loads(conn.outbox.bulk.get_nowait()))
    return out


def _read(root: Path, rel: str, session: str = "s1", agent: str = "claude-code") -> NormalizedEvent:
    return NormalizedEvent(
        kind="explore", agent=agent, session_id=session, cwd=str(root), file_path=str(root / rel), tool="Read"
    )


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _daemon(root: Path, port: int, **kwargs: Any) -> tuple[Daemon, Clock]:
    daemon = Daemon("TEAM42", "adrian", port=port, root=str(root), **kwargs)
    clock = Clock()
    daemon.exploration = ex.Exploration(clock=clock, wall=clock)
    daemon.connection.exploration_peers = ex.PeerExploration(wall=clock)
    return daemon, clock


def _peer_update(
    user: str,
    paths: tuple[str, ...],
    *,
    at: float,
    summaries: list[dict] | None = None,
    repo_id: str = "",
    now: float | None = None,
) -> dict:
    return {
        "type": "exploration_update",
        "user_id": user,
        "agent": "codex",
        "repo_id": repo_id,
        "paths": [{"path": p, "area": p.rsplit("/", 1)[0], "kind": "read", "at": at} for p in paths],
        "summaries": summaries or [],
        "timestamp": at if now is None else now,
    }


# --- notes from this machine's other agents --------------------------------------


def test_another_local_session_gets_one_note_naming_the_files(repo: Path) -> None:
    async def scenario() -> tuple[list[str], dict]:
        daemon, clock = _daemon(repo, 4681)
        for rel in AUTH:
            assert (await daemon.handle_event(_read(repo, rel, "alice"))).context == ""
        clock.now += 60
        notes = [(await daemon.handle_event(_read(repo, AUTH[0], "bob"))).context]
        clock.now += 60
        # Same area again: already told.
        notes.append((await daemon.handle_event(_read(repo, AUTH[1], "bob"))).context)
        return notes, daemon.exploration.stats_for(daemon.connection)

    (first, second), stats = asyncio.run(scenario())
    assert "another claude-code agent on this machine already read 4 files under server/auth/" in first
    assert "1 min ago" in first
    assert "session.py" in first
    assert second == ""
    assert stats["notes"] == 1
    assert stats["duplicate_reads"] == 2  # bob read two files alice had read


def test_no_note_below_the_threshold_nor_about_your_own_reads(repo: Path) -> None:
    async def scenario() -> list[str]:
        daemon, _ = _daemon(repo, 4682)
        notes = []
        for rel in AUTH:
            notes.append((await daemon.handle_event(_read(repo, rel, "alice"))).context)
        notes.append((await daemon.handle_event(_read(repo, "web/app.ts", "bob"))).context)
        await daemon.handle_event(_read(repo, AUTH[0], "carol"))
        await daemon.handle_event(_read(repo, AUTH[1], "carol"))
        # dave: carol's 2 files are under NOTE_MIN_FILES, and alice's are known
        # to dave only after dave read them all himself.
        for rel in AUTH:
            await daemon.handle_event(_read(repo, rel, "dave"))
        return notes

    notes = asyncio.run(scenario())
    assert notes == ["", "", "", "", ""]


def test_notes_are_rate_limited_per_session(repo: Path) -> None:
    async def scenario() -> list[str]:
        daemon, clock = _daemon(repo, 4683)
        for rel in AUTH:
            await daemon.handle_event(_read(repo, rel, "alice"))
        for rel in ("web/a.ts", "web/b.ts", "web/c.ts", "web/d.ts"):
            (repo / rel).write_text("y\n")
            await daemon.handle_event(_read(repo, rel, "alice"))
        out = [(await daemon.handle_event(_read(repo, AUTH[0], "bob"))).context]
        clock.now += 1
        out.append((await daemon.handle_event(_read(repo, "web/a.ts", "bob"))).context)
        clock.now += ex.NOTE_MIN_INTERVAL
        out.append((await daemon.handle_event(_read(repo, "web/b.ts", "bob"))).context)
        return out

    first, too_soon, later = asyncio.run(scenario())
    assert "server/auth/" in first
    assert too_soon == ""
    assert "web/" in later


def test_off_records_nothing_and_ignored_files_are_skipped(repo: Path) -> None:
    async def scenario() -> tuple[str, dict]:
        daemon, _ = _daemon(repo, 4684, ignore=["server/auth/*"])
        for rel in AUTH:
            await daemon.handle_event(_read(repo, rel, "alice"))
        ack = await daemon.handle_event(_read(repo, AUTH[0], "bob"))
        return ack.context, daemon.exploration.stats_for(daemon.connection)

    note, stats = asyncio.run(scenario())
    assert note == "" and stats["reads"] == 0

    async def off() -> dict:
        daemon, _ = _daemon(repo, 4685)
        daemon._default.exploration = "off"  # type: ignore[union-attr]
        for rel in AUTH:
            await daemon.handle_event(_read(repo, rel, "alice"))
        return daemon.exploration.stats_for(daemon.connection)

    assert asyncio.run(off())["reads"] == 0


def test_files_outside_the_repo_are_not_recorded(repo: Path, tmp_path: Path) -> None:
    outside = tmp_path / "elsewhere.py"
    outside.write_text("z\n")
    assert ex.repo_relative([str(outside), str(repo / ".git" / "HEAD"), "server/auth/jwt.py"], str(repo), repo) == [
        "server/auth/jwt.py"
    ]


# --- notes from teammates (the relay's exploration_update) -------------------------


def test_a_teammates_reads_and_summary_become_a_note(repo: Path) -> None:
    async def scenario() -> str:
        daemon, clock = _daemon(repo, 4686)
        conn = daemon.connection
        repo_id = await conn.repo_id_for_cwd(str(repo), daemon._default)  # type: ignore[arg-type]
        conn._dispatch_frame(
            {
                "type": "hivelane_feed",
                "events": [
                    _peer_update(
                        "bob",
                        AUTH[:3],
                        at=clock.now - 540,
                        repo_id=repo_id,
                        now=clock.now,
                        summaries=[
                            {
                                "area": "server/auth",
                                "text": 'Sessions: session.py; "tokens" rotate hourly',
                                "at": clock.now - 500,
                            }
                        ],
                    )
                ],
            }
        )
        return (await daemon.handle_event(_read(repo, AUTH[3], "me"))).context

    note = asyncio.run(scenario())
    assert note.startswith("bob's agent already read 3 files under server/auth/")
    assert "9 min ago" in note
    assert "in its own words: 'Sessions: session.py; 'tokens' rotate hourly'" in note
    assert '"' not in note
    assert len(note) <= ex.NOTE_MAX_CHARS


def test_our_own_echo_from_the_relay_is_ignored(repo: Path) -> None:
    async def scenario() -> str:
        daemon, clock = _daemon(repo, 4687)
        conn = daemon.connection
        repo_id = await conn.repo_id_for_cwd(str(repo), daemon._default)  # type: ignore[arg-type]
        conn._dispatch_frame(_peer_update("adrian", AUTH, at=clock.now, repo_id=repo_id))
        return (await daemon.handle_event(_read(repo, AUTH[0], "me"))).context

    assert asyncio.run(scenario()) == ""


def test_a_newer_summary_is_worth_a_second_note(repo: Path) -> None:
    async def scenario() -> list[str]:
        daemon, clock = _daemon(repo, 4688)
        conn = daemon.connection
        repo_id = await conn.repo_id_for_cwd(str(repo), daemon._default)  # type: ignore[arg-type]
        conn._dispatch_frame(_peer_update("bob", AUTH, at=clock.now, repo_id=repo_id))
        notes = [(await daemon.handle_event(_read(repo, "server/auth/extra.py", "me"))).context]
        clock.now += 120
        conn._dispatch_frame(
            _peer_update(
                "bob",
                (),
                at=clock.now,
                repo_id=repo_id,
                summaries=[{"area": "server/auth", "text": "jwt.py signs, middleware.py checks", "at": clock.now}],
            )
        )
        notes.append((await daemon.handle_event(_read(repo, AUTH[0], "me"))).context)
        clock.now += 120
        notes.append((await daemon.handle_event(_read(repo, AUTH[1], "me"))).context)
        return notes

    first, updated, again = asyncio.run(scenario())
    assert "4 files" in first
    assert "jwt.py signs" in updated
    assert again == ""


def test_e2e_teammate_paths_are_matched_by_hash_and_named_from_disk(repo: Path) -> None:
    crypto = pytest.importorskip("hivelane.crypto")
    pytest.importorskip("cryptography")
    key = crypto.derive("correct horse battery staple explore", "TEAM42")

    async def scenario() -> tuple[str, list[dict]]:
        daemon, clock = _daemon(repo, 4689, settings={"e2e": True}, room_key="correct horse battery staple explore")
        conn = _live(daemon.connection)
        assert conn.e2e_key is not None
        repo_id = await conn.repo_id_for_cwd(str(repo), daemon._default)  # type: ignore[arg-type]
        blob = key.seal("exploration", {"v": 1, "area": "server/auth", "text": "secret design notes", "files": []})
        conn._dispatch_frame(
            {
                "type": "exploration_update",
                "user_id": "bob",
                "repo_id": conn._wire_repo_id(repo_id),
                "paths": [{"path": key.hash(p), "area": key.hash("server/auth"), "at": clock.now} for p in AUTH],
                "summaries": [{"area": key.hash("server/auth"), "text": "", "files": [], "e2e": blob, "at": clock.now}],
                "timestamp": clock.now,
            }
        )
        note = (await daemon.handle_event(_read(repo, "server/auth/extra.py", "me"))).context
        daemon.exploration.flush()
        return note, _sent(conn)

    note, frames = asyncio.run(scenario())
    assert "bob's agent already read 4 files under server/auth/" in note
    assert "session.py" in note and "secret design notes" in note
    (report,) = [f for f in frames if f["type"] == "exploration"]
    assert report["paths"] == [
        {"path": key.hash("server/auth/extra.py"), "area": key.hash("server/auth"), "kind": "read", "at": 0}
    ]
    assert "server/auth" not in json.dumps(report)


# --- measurement --------------------------------------------------------------------


def test_reads_avoided_counted_only_when_the_agent_stays_and_capped(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ex, "AVOIDED_CAP_PER_NOTE", 2)

    async def scenario(stay: bool) -> dict:
        daemon, clock = _daemon(repo, 4690 + int(stay))
        for rel in AUTH:
            await daemon.handle_event(_read(repo, rel, "alice"))
        assert (await daemon.handle_event(_read(repo, "server/auth/extra.py", "bob"))).context
        clock.now += 30
        if stay:
            # bob keeps working in server/auth/ (an edit there), reading one of
            # the four files alice read; three stay unread, two are counted.
            await daemon.handle_event(_read(repo, AUTH[0], "bob"))
            await daemon.handle_event(
                NormalizedEvent(
                    kind="post_edit",
                    agent="claude-code",
                    session_id="bob",
                    cwd=str(repo),
                    file_path=str(repo / "server/auth/extra.py"),
                    new_content="x\n",
                )
            )
        else:
            await daemon.handle_event(_read(repo, "web/app.ts", "bob"))
        before = daemon.exploration.stats_for(daemon.connection)
        assert before["reads_avoided"] == 0 and before["open_windows"] == 1
        clock.now += ex.MEASURE_WINDOW_SECONDS
        return daemon.exploration.stats_for(daemon.connection)

    stayed = asyncio.run(scenario(True))
    assert stayed["reads_avoided"] == 2
    # The two smallest unread files: tokens.py (80 lines) and middleware.py (120), 6 bytes a line.
    gross = (80 * 6) // 4 + (120 * 6) // 4
    assert stayed["tokens_saved"] == gross - stayed["note_tokens"]
    assert stayed["note_tokens"] > 0

    left = asyncio.run(scenario(False))
    assert left["reads_avoided"] == 0 and left["tokens_saved"] == 0


# --- reports to the relay ----------------------------------------------------------------


def test_reads_are_batched_into_one_report_with_stats(repo: Path) -> None:
    async def scenario() -> list[dict]:
        daemon, _ = _daemon(repo, 4692)
        conn = _live(daemon.connection)
        for rel in AUTH[:2]:
            await daemon.handle_event(_read(repo, rel, "alice"))
        await daemon.handle_event(
            NormalizedEvent(
                kind="explore",
                agent="claude-code",
                session_id="alice",
                cwd=str(repo),
                file_path=str(repo / "server"),
                search="def login",
                tool="Grep",
            )
        )
        assert daemon.exploration.flush() is False
        return _sent(conn)

    (report,) = asyncio.run(scenario())
    assert report["type"] == "exploration"
    assert report["paths"] == [
        {"path": AUTH[0], "area": "server/auth", "kind": "read", "at": 0},
        {"path": AUTH[1], "area": "server/auth", "kind": "read", "at": 0},
        {"path": "server", "area": "server", "kind": "search", "at": 0},
    ]
    # The search pattern never leaves the machine.
    assert "def login" not in json.dumps(report)
    assert report["stats"]["duplicate_reads"] == 0


def test_local_mode_sends_nothing_but_still_shares_between_local_agents(repo: Path) -> None:
    async def scenario() -> tuple[str, list[dict]]:
        daemon, _ = _daemon(repo, 4693)
        daemon._default.exploration = "local"  # type: ignore[union-attr]
        conn = _live(daemon.connection)
        for rel in AUTH:
            await daemon.handle_event(_read(repo, rel, "alice"))
        note = (await daemon.handle_event(_read(repo, "server/auth/extra.py", "bob"))).context
        daemon.exploration.flush()
        return note, _sent(conn)

    note, frames = asyncio.run(scenario())
    assert "another claude-code agent on this machine" in note
    assert frames == []


def test_an_e2e_room_without_its_key_never_sends_cleartext(repo: Path) -> None:
    async def scenario() -> list[dict]:
        daemon, _ = _daemon(repo, 4694)
        conn = _live(daemon.connection)
        conn.e2e_required = True
        await daemon.handle_event(_read(repo, AUTH[0], "alice"))
        daemon.exploration.flush()
        return _sent(conn)

    assert asyncio.run(scenario()) == []


# --- summaries ----------------------------------------------------------------------


def test_share_sends_a_summary_and_paths_mode_keeps_it_local(repo: Path) -> None:
    async def scenario(mode: str) -> tuple[dict, list[dict], str]:
        daemon, clock = _daemon(repo, 4695 if mode == "summaries" else 4696)
        daemon._default.exploration = mode  # type: ignore[union-attr]
        conn = _live(daemon.connection)
        reply = await daemon.exploration_op(
            ExplorationOp(
                cwd=str(repo / "server"),
                op="share",
                area="auth",
                text="Sessions in session.py, AKIAABCDEFGHIJKLMNOP is the test key",
                files=["auth/session.py"],
                session_id="alice",
                agent="claude-code",
            )
        )
        daemon.exploration.flush()
        frames = _sent(conn)
        # Another local agent reading there gets it.
        clock.now += 60
        note = (await daemon.handle_event(_read(repo, AUTH[0], "bob"))).context
        return reply, frames, note

    reply, frames, note = asyncio.run(scenario("summaries"))
    assert reply["ok"] and reply["shared"] and reply["area"] == "server/auth"
    assert reply["files"] == ["server/auth/session.py"]
    assert "AKIAABCDEFGHIJKLMNOP" not in reply["text"]  # redacted before it is kept
    (report,) = frames
    assert report["summaries"][0]["area"] == "server/auth"
    assert "Sessions in session.py" in report["summaries"][0]["text"]
    assert "Sessions in session.py" in note

    reply, frames, note = asyncio.run(scenario("paths"))
    assert reply["ok"] and not reply["shared"]
    assert all(not f.get("summaries") for f in frames)
    assert "Sessions in session.py" in note


def test_share_refuses_a_useless_summary_and_show_lists_teammates(repo: Path) -> None:
    async def scenario() -> tuple[dict, dict]:
        daemon, clock = _daemon(repo, 4697)
        conn = daemon.connection
        repo_id = await conn.repo_id_for_cwd(str(repo), daemon._default)  # type: ignore[arg-type]
        short = await daemon.exploration_op(ExplorationOp(cwd=str(repo), op="share", area="server", text="ok"))
        conn._dispatch_frame(
            _peer_update(
                "bob",
                AUTH,
                at=clock.now - 120,
                repo_id=repo_id,
                summaries=[{"area": "server/auth", "text": "the auth layer, mapped", "at": clock.now - 100}],
            )
        )
        shown = await daemon.exploration_op(ExplorationOp(cwd=str(repo), op="show"))
        return short, shown

    short, shown = asyncio.run(scenario())
    assert short == {"ok": False, "reason": "too_short"}
    (bob,) = shown["teammates"]
    assert bob["user_id"] == "bob" and bob["areas"] == {"server/auth": 4}
    assert bob["summaries"][0]["text"] == "the auth layer, mapped"


def test_status_carries_the_mode_and_counters(repo: Path) -> None:
    async def scenario() -> dict:
        daemon, _ = _daemon(repo, 4698)
        await daemon.handle_event(_read(repo, AUTH[0], "alice"))
        return daemon.status()["repos"][0]["exploration"]

    status = asyncio.run(scenario())
    assert status["mode"] == "summaries"
    assert status["reads"] == 1
    assert {"notes", "duplicate_reads", "reads_avoided", "tokens_saved"} <= set(status)


def test_status_lines_print_the_value() -> None:
    from hivelane import status_cli

    lines = status_cli._format_repo(
        {
            "root": "/r",
            "room": "R",
            "relay": "x",
            "name": "n",
            "agent": "claude-code",
            "connected": True,
            "exploration": {
                "mode": "summaries",
                "notes": 3,
                "reads_avoided": 2,
                "tokens_saved": 1234,
                "duplicate_reads": 9,
            },
        }
    )
    text = "\n".join(lines)
    assert "shared exploration (summaries): 3 notes to your agents; ~2 re-reads avoided (~1,234 tokens" in text


# --- config ------------------------------------------------------------------------------


def test_config_modes_and_the_strictest_wins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HIVELANE_CONFIG_DIR", str(tmp_path / "personal"))
    monkeypatch.setenv("HIVELANE_HOME", str(tmp_path / "home"))
    root = tmp_path / "proj"
    root.mkdir()
    assert config_module.load_config(root).exploration == "summaries"
    (root / ".hivelane.toml").write_text('room = "TEAM42"\nexploration = "paths"\n')
    assert config_module.load_config(root).exploration == "paths"
    (root / ".hivelane.toml").write_text('room = "TEAM42"\nexploration = false\n')
    assert config_module.load_config(root).exploration == "off"
    (root / ".hivelane.toml").write_text('room = "TEAM42"\nexploration = "everything"\n')
    with pytest.raises(config_module.ConfigFileError, match="exploration must be one of"):
        config_module.load_config(root)

    base: dict[str, Any] = {}
    config_module._apply(base, {"exploration": "local"}, root / ".hivelane.toml", project=True)
    config_module._apply(base, {"exploration": "summaries"}, tmp_path / "config.toml", project=False)
    assert base["exploration"] == "local"


def test_peer_records_are_bounded_and_expire() -> None:
    peers = ex.PeerExploration()
    for index in range(ex.MAX_PEER_RECORDS + 5):
        peers.apply(_peer_update(f"u{index}", ("a/b.py",), at=100.0), now=100.0)
    assert len(peers.records) == ex.MAX_PEER_RECORDS
    peers.apply(_peer_update("big", tuple(f"a/{i}.py" for i in range(ex.MAX_PEER_PATHS + 10)), at=100.0), now=100.0)
    assert len(peers.records[("big", "")].paths) == ex.MAX_PEER_PATHS
    peers.prune(100.0 + ex.READ_TTL_SECONDS + 1)
    assert peers.records == {}


def test_no_note_once_the_session_spent_its_text_budget(repo: Path) -> None:
    daemon, clock = _daemon(repo, 0)
    conn = _live(daemon.connection)

    async def scenario() -> tuple[str, str]:
        repo_id = await conn.repo_id_for_cwd(str(repo), daemon._default)
        for rel in AUTH:
            await daemon.handle_event(_read(repo, rel, session="other"))
        spent = (("claude-code", "poor"), [1.0, 1.0])
        daemon.text_budget._chats[spent[0]] = spent[1]
        assert repo_id is not None
        poor = await daemon.handle_event(_read(repo, "server/auth/extra.py", session="poor"))
        rich = await daemon.handle_event(_read(repo, "server/auth/extra.py", session="rich"))
        return poor.context, rich.context

    poor, rich = asyncio.run(scenario())
    assert poor == "" and "already read 5 files" in rich  # the poor session read one too
