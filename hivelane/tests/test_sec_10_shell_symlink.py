"""Shell-edit reports never follow work-tree symlinks out of the repo
(hivelane/shell_watch.py): a link a command creates, or one that was there
before and is removed, must not carry its out-of-repo target's text to the
room as an in-repo diff."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any

from hivelane.shell_watch import take_snapshot
from hivelane.tests.test_daemon_multi_repo import StubRelay, isolated, wait_for  # noqa: F401
from hivelane.tests.test_shell_watch import ROOM, changes, repo, run_command, started  # noqa: F401

SECRET = "DUMMY-OUTSIDE-JOURNAL-ALPHA\nsecond private line\n"
NETRC = "machine dummy.invalid\nlogin dummy_user\npassword dummy_netrc_value_99\n"
PRIOR = "DUMMY-PREEXISTING-OUTSIDE-BETA\n"


def outside(tmp_path: Path) -> Path:
    home = tmp_path / "outside_home" / ".config" / "private"
    home.mkdir(parents=True)
    (home / "journal.txt").write_text(SECRET, encoding="utf-8")
    (home / ".netrc").write_text(NETRC, encoding="utf-8")
    (home / "prior_secret.txt").write_text(PRIOR, encoding="utf-8")
    return home


def test_symlinks_out_of_the_repo_are_never_read_or_sent(repo: Path, tmp_path: Path) -> None:
    home = outside(tmp_path)
    os.symlink(home / "prior_secret.txt", repo / "prior.md")  # untracked before the command
    (repo / "docs").mkdir()

    def effect() -> None:
        os.symlink(home / "journal.txt", repo / "notes.md")
        os.symlink(os.path.relpath(home / ".netrc", repo / "docs"), repo / "docs" / "netrc.md")
        (repo / "prior.md").unlink()
        (repo / "src" / "new.py").write_text("def fresh():\n    pass\n", encoding="utf-8")

    async def scenario() -> Any:
        async with StubRelay() as relay:
            daemon = await started(repo, relay)
            await run_command(daemon, repo, "tar xf vendor.tar", effect)
            await wait_for(lambda: "src/new.py" in changes(relay), "activity")
            await asyncio.sleep(0.2)  # let any stray batch land
            out = changes(relay)
            await daemon.aclose()
            return out

    changed = asyncio.run(scenario())
    assert "+def fresh():" in changed["src/new.py"]["diff"]  # real edits still reported
    wire = repr(changed)
    for leaked in ("DUMMY-OUTSIDE-JOURNAL-ALPHA", "dummy_netrc_value_99", "DUMMY-PREEXISTING-OUTSIDE-BETA"):
        assert leaked not in wire
    assert "notes.md" not in changed and "docs/netrc.md" not in changed


def test_a_snapshot_keeps_no_text_behind_a_symlink(repo: Path, tmp_path: Path) -> None:
    home = outside(tmp_path)
    os.symlink(home / "journal.txt", repo / "link.md")
    snap = take_snapshot(repo, ["link.md"])
    assert "link.md" not in snap.contents
    assert snap.targets["link.md"] is None
    assert "src/dirty.py" in snap.contents  # regular dirty files are still kept
