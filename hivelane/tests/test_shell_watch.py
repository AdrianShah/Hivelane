"""Shell commands as edits, daemon side (hivelane/shell_watch.py): the
pre_shell edit checks (warn by default, `shell_edits` configurable), the
git snapshots around a command, and the post_edit activity they turn into."""

from __future__ import annotations

import asyncio
import os
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from hivelane import shell_watch
from hivelane.adapters import claude_code
from hivelane.daemon import Daemon
from hivelane.events import NormalizedEvent
from hivelane.shell_watch import Snapshot, changed_files, parse_status, take_snapshot
from hivelane.tests.test_daemon_multi_repo import StubRelay, isolated, wait_for  # noqa: F401

ROOM = "ROOM"


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@x",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@x",
        },
    ).stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = (tmp_path / "repo").resolve()
    (root / "src").mkdir(parents=True)
    git(root, "init", "-q")
    (root / "src" / "room.py").write_text("def room():\n    pass\n", encoding="utf-8")
    (root / "src" / "gone.py").write_text("x = 1\n", encoding="utf-8")
    (root / "src" / "dirty.py").write_text("a = 1\n", encoding="utf-8")
    (root / "notes.txt").write_text("hello\n", encoding="utf-8")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "init")
    # Dirty before any command: must not be blamed on one that leaves it alone.
    (root / "src" / "dirty.py").write_text("a = 2\n", encoding="utf-8")
    return root


def shell(kind: str, repo: Path, command: str, call_id: str = "toolu_1", session: str = "s1") -> NormalizedEvent:
    payload = {
        "session_id": session,
        "cwd": str(repo),
        "hook_event_name": "PreToolUse" if kind == "pre_shell" else "PostToolUse",
        "tool_name": "Bash",
        "tool_use_id": call_id,
        "tool_input": {"command": command},
    }
    (event,) = claude_code.ADAPTER.normalize(payload)
    assert event["kind"] == kind
    return NormalizedEvent(**event)


async def started(repo: Path, relay: StubRelay, **options: Any) -> Daemon:
    daemon = Daemon(batch_seconds=0.05)
    await daemon.start()
    await daemon.register(repo, ROOM, relay=relay.url, name="ada", **options)
    await wait_for(lambda: all(r["connected"] for r in daemon.status()["repos"]), "connected")
    return daemon


def changes(relay: StubRelay) -> dict[str, dict[str, Any]]:
    return {c["file_path"]: c for frame in relay.of_type(ROOM, "activity") for c in frame["changes"]}


async def run_command(daemon: Daemon, repo: Path, command: str, effect: Any, **kw: Any) -> Any:
    ack = await daemon.handle_event(shell("pre_shell", repo, command, **kw))
    effect()
    post = await daemon.handle_event(shell("post_shell", repo, command, **kw))
    assert post.decision == "allow"
    await daemon.shell.drain()
    return ack


# --- pre_shell: edit checks ---------------------------------------------------------


def test_a_shell_write_into_a_busy_file_warns_by_default(repo: Path) -> None:
    async def scenario() -> Any:
        async with StubRelay() as relay:
            relay.decision[ROOM] = "block"
            daemon = await started(repo, relay)
            ack = await daemon.handle_event(shell("pre_shell", repo, "sed -i 's/pass/return 1/' src/room.py"))
            checks = relay.of_type(ROOM, "edit_check")
            await daemon.aclose()
            return ack, checks

    ack, checks = asyncio.run(scenario())
    assert [c["file_path"] for c in checks] == ["src/room.py"]
    assert ack.decision == "warn"
    assert "sam is in src/room.py" in ack.reason and 'shell_edits = "block"' in ack.reason
    rendered = claude_code.render_ack({"kind": "pre_shell"}, ack.model_dump())
    assert "permissionDecision" not in rendered and "sam is in src/room.py" in rendered


def test_block_mode_blocks_and_every_target_is_checked(repo: Path) -> None:
    async def scenario() -> Any:
        async with StubRelay() as relay:
            relay.decision[ROOM] = "block"
            daemon = await started(repo, relay, shell_edits="block")
            ack = await daemon.handle_event(shell("pre_shell", repo, "mv src/room.py src/lobby.py > /dev/null"))
            checks = relay.of_type(ROOM, "edit_check")
            await daemon.aclose()
            return ack, checks

    ack, checks = asyncio.run(scenario())
    assert sorted(c["file_path"] for c in checks) == ["src/lobby.py", "src/room.py"]
    assert ack.decision == "block"
    assert '"permissionDecision": "deny"' in claude_code.render_ack({"kind": "pre_shell"}, ack.model_dump())


def test_observe_mode_checks_nothing_but_still_reports(repo: Path) -> None:
    async def scenario() -> Any:
        async with StubRelay() as relay:
            relay.decision[ROOM] = "block"
            daemon = await started(repo, relay, shell_edits="observe")
            ack = await run_command(
                daemon,
                repo,
                "sed -i s/pass/return/ src/room.py",
                lambda: (repo / "src" / "room.py").write_text("def room():\n    return\n", encoding="utf-8"),
            )
            await wait_for(lambda: changes(relay), "activity")
            out = (ack, relay.of_type(ROOM, "edit_check"), changes(relay))
            await daemon.aclose()
            return out

    ack, checks, changed = asyncio.run(scenario())
    assert ack.decision == "allow" and checks == []
    assert list(changed) == ["src/room.py"]


def test_off_mode_does_nothing(repo: Path) -> None:
    async def scenario() -> Any:
        async with StubRelay() as relay:
            relay.decision[ROOM] = "block"
            daemon = await started(repo, relay, shell_edits="off")
            ack = await run_command(daemon, repo, "rm src/gone.py", lambda: (repo / "src" / "gone.py").unlink())
            await asyncio.sleep(0.2)
            out = (ack.decision, relay.of_type(ROOM, "edit_check"), changes(relay), daemon.shell.waiting)
            await daemon.aclose()
            return out

    assert asyncio.run(scenario()) == ("allow", [], {}, 0)


def test_targets_outside_the_repo_ignored_or_directories_are_not_checked(repo: Path, tmp_path: Path) -> None:
    async def scenario() -> Any:
        async with StubRelay() as relay:
            relay.decision[ROOM] = "block"
            daemon = await started(repo, relay, ignore=["*.log"])
            ack = await daemon.handle_event(
                shell("pre_shell", repo, f"rm -rf src '{tmp_path / 'elsewhere.py'}' .git/config && echo x > out.log")
            )
            checks = relay.of_type(ROOM, "edit_check")
            await daemon.aclose()
            return ack, checks

    ack, checks = asyncio.run(scenario())
    assert checks == [] and ack.decision == "allow"


def test_the_registration_rejects_an_unknown_mode(repo: Path) -> None:
    async def scenario() -> None:
        daemon = Daemon()
        with pytest.raises(ValueError, match="shell_edits"):
            await daemon.register(repo, ROOM, relay="ws://127.0.0.1:9/ws", name="ada", shell_edits="loud")

    asyncio.run(scenario())


# --- post_shell: what changed ---------------------------------------------------------


def test_what_a_command_changed_is_reported_as_edits(repo: Path) -> None:
    def effect() -> None:
        (repo / "src" / "room.py").write_text("def room():\n    return 1\n", encoding="utf-8")
        (repo / "src" / "gone.py").unlink()
        (repo / "src" / "new.py").write_text("def fresh():\n    pass\n", encoding="utf-8")
        (repo / "notes.txt").write_text("hello\nworld\n", encoding="utf-8")

    async def scenario() -> Any:
        async with StubRelay() as relay:
            daemon = await started(repo, relay)
            # An unknown command: no targets, so only the snapshots find its edits.
            await run_command(daemon, repo, "python tools/codegen.py", effect)
            await wait_for(lambda: len(changes(relay)) >= 4, "activity")
            out = changes(relay), relay.of_type(ROOM, "activity")
            await daemon.aclose()
            return out

    changed, frames = asyncio.run(scenario())
    assert sorted(changed) == ["notes.txt", "src/gone.py", "src/new.py", "src/room.py"]
    assert "src/dirty.py" not in changed  # dirty before, untouched by the command
    assert "-    pass\n+    return 1" in changed["src/room.py"]["diff"]
    assert changed["src/room.py"]["symbols"] == ["room"]
    assert "+def fresh():" in changed["src/new.py"]["diff"]
    assert "-x = 1" in changed["src/gone.py"]["diff"]
    assert all(frame["user_id"] == "ada" and frame["agent"] == "claude-code" for frame in frames)


def test_a_dirty_file_changed_again_diffs_against_its_dirty_text(repo: Path) -> None:
    async def scenario() -> Any:
        async with StubRelay() as relay:
            daemon = await started(repo, relay)
            await run_command(
                daemon,
                repo,
                "make",
                lambda: (repo / "src" / "dirty.py").write_text("a = 3\n", encoding="utf-8"),
            )
            await wait_for(lambda: changes(relay), "activity")
            out = changes(relay)
            await daemon.aclose()
            return out

    changed = asyncio.run(scenario())
    assert list(changed) == ["src/dirty.py"]
    assert "-a = 2\n+a = 3" in changed["src/dirty.py"]["diff"]


def test_edits_an_edit_tool_reported_meanwhile_are_left_out(repo: Path) -> None:
    async def scenario() -> Any:
        async with StubRelay() as relay:
            daemon = await started(repo, relay)
            await daemon.handle_event(shell("pre_shell", repo, "npm run build"))
            (repo / "src" / "room.py").write_text("def room():\n    return 2\n", encoding="utf-8")
            (repo / "notes.txt").write_text("changed by the build\n", encoding="utf-8")
            # A parallel Edit tool call reported room.py itself.
            await daemon.handle_event(
                NormalizedEvent(
                    kind="post_edit",
                    agent="claude-code",
                    session_id="s1",
                    cwd=str(repo),
                    file_path=str(repo / "src" / "room.py"),
                    tool="Edit",
                    old_content="def room():\n    pass\n",
                    new_content="def room():\n    return 2\n",
                )
            )
            await daemon.handle_event(shell("post_shell", repo, "npm run build"))
            await daemon.shell.drain()
            await wait_for(lambda: "notes.txt" in changes(relay), "activity")
            out = relay.of_type(ROOM, "activity")
            await daemon.aclose()
            return out

    frames = asyncio.run(scenario())
    reported = [c["file_path"] for f in frames for c in f["changes"]]
    assert sorted(reported) == ["notes.txt", "src/room.py"]
    assert reported.count("src/room.py") == 1


def test_a_post_without_its_pre_reports_nothing(repo: Path) -> None:
    async def scenario() -> Any:
        async with StubRelay() as relay:
            daemon = await started(repo, relay)
            (repo / "notes.txt").write_text("changed\n", encoding="utf-8")
            await daemon.handle_event(shell("post_shell", repo, "make", call_id="never-seen"))
            await daemon.shell.drain()
            await asyncio.sleep(0.2)
            out = changes(relay)
            await daemon.aclose()
            return out

    assert asyncio.run(scenario()) == {}


def test_pre_and_post_pair_by_call_id(repo: Path) -> None:
    async def scenario() -> Any:
        async with StubRelay() as relay:
            daemon = await started(repo, relay)
            await daemon.handle_event(shell("pre_shell", repo, "make a", call_id="one"))
            await daemon.handle_event(shell("pre_shell", repo, "make b", call_id="two"))
            assert daemon.shell.waiting == 2
            (repo / "notes.txt").write_text("changed\n", encoding="utf-8")
            await daemon.handle_event(shell("post_shell", repo, "make b", call_id="two"))
            await daemon.shell.drain()
            await wait_for(lambda: changes(relay), "activity")
            out = daemon.shell.waiting, list(changes(relay))
            await daemon.aclose()
            return out

    assert asyncio.run(scenario()) == (1, ["notes.txt"])


def test_read_only_commands_never_reach_the_daemon() -> None:
    payload = {
        "session_id": "s",
        "cwd": "/r",
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": "git status && ls -la | head"},
    }
    assert claude_code.ADAPTER.normalize(payload) == []


# --- snapshots ----------------------------------------------------------------------


def test_snapshot_sees_dirty_untracked_and_targets(repo: Path) -> None:
    (repo / "untracked.md").write_text("u\n", encoding="utf-8")
    snap = take_snapshot(repo, ["src/room.py", "missing.py"])
    assert snap.complete and len(snap.head) == 40
    assert set(snap.entries) == {"src/dirty.py", "untracked.md"}
    assert snap.targets["src/room.py"] is not None and snap.targets["missing.py"] is None
    assert snap.contents["src/dirty.py"] == "a = 2\n"
    assert snap.contents["src/room.py"] == "def room():\n    pass\n"


def test_a_cut_short_status_never_reads_as_everything_changed(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for i in range(10):
        (repo / f"u{i}.txt").write_text("x", encoding="utf-8")
    monkeypatch.setattr(shell_watch, "MAX_STATUS_ENTRIES", 3)
    before = take_snapshot(repo, [])
    assert not before.complete and len(before.entries) == 3
    after = take_snapshot(repo, list(shell_watch.known_paths(before)))
    # Old untracked files the before list missed are older than the snapshot.
    assert changed_files(before, after) == []


def test_git_failing_or_slow_fails_open(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", "")  # no git at all
    snap = take_snapshot(repo, ["src/room.py"])
    assert not snap.complete and snap.entries == {} and snap.targets["src/room.py"] is not None
    monkeypatch.undo()

    out, complete = shell_watch._bounded_output(["sleep", "5"], 0.2, 1024)
    assert (out, complete) == (b"", False)
    out, complete = shell_watch._bounded_output(["yes"], 5.0, 10_000)
    assert not complete and 10_000 < len(out) <= 10_000 + 65536


def test_changed_files_rules() -> None:
    now = time.time()
    before = Snapshot(root=Path("/r"), taken_at=now, complete=True)
    before.entries = {"dirty.py": (".M", (5, 1)), "gone.py": (".M", (3, 1))}
    before.targets = {"t.py": (1, 1), "new.py": None}
    after = Snapshot(root=Path("/r"), taken_at=now + 1, complete=True)
    after.targets = {"dirty.py": (5, 1), "gone.py": None, "t.py": (2, 2), "new.py": None}
    after.entries = {
        "dirty.py": (".M", (5, 1)),
        "fresh.py": ("??", (1, int((now + 0.5) * 1e9))),
        "stale.py": ("??", (1, int((now - 60) * 1e9))),  # `git reset`: index moved, file did not
        "deleted.py": (".D", None),
    }
    assert changed_files(before, after) == ["deleted.py", "fresh.py", "gone.py", "t.py"]
    before.complete = False
    assert "deleted.py" not in changed_files(before, after)


def test_parse_status_v2() -> None:
    raw = (
        b"# branch.oid 0123456789abcdef0123456789abcdef01234567\0# branch.head main\0"
        b"1 .M N... 100644 100644 100644 aaa bbb src/a b.py\0"
        b"? new file.txt\0u UU N... 100644 100644 100644 100644 a b c conflict.py\0"
    )
    head, entries, complete = parse_status(raw)
    assert head.startswith("0123") and complete
    assert entries == {"src/a b.py": ".M", "new file.txt": "??", "conflict.py": "UU"}
    assert parse_status(b"# branch.oid (initial)\0")[0] == ""


def test_head_contents_for_clean_and_new_files(repo: Path) -> None:
    head = git(repo, "rev-parse", "HEAD").strip()
    found = shell_watch.head_contents(repo, head, ["src/room.py", "brand_new.py"])
    assert found == {"src/room.py": "def room():\n    pass\n", "brand_new.py": ""}


def test_snapshots_are_bounded() -> None:
    watch = shell_watch.ShellWatch()
    for i in range(shell_watch.MAX_SNAPSHOTS + 10):
        watch._store(("a", "s", "", str(i)), shell_watch._Pending(Snapshot(Path("/r"), 0.0), None, time.monotonic()))
    assert watch.waiting == shell_watch.MAX_SNAPSHOTS
    for i in range(shell_watch.MAX_NOTED_EDITS + 5):
        watch.note_edit(Path("/r"), f"/r/f{i}.py")
    assert len(watch._edits) == shell_watch.MAX_NOTED_EDITS
