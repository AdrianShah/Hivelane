"""Replaying teammates' diffs is bounded: a crafted chain of repeated lines
cannot make the fuzzy hunk search quadratic, and a round stops rebuilding
at its deadline."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from hivelane import ghost_merge as gm
from hivelane.tests.test_ghost_merge import APP, enable, needs_git, peer_change, record, repo  # noqa: F401


def grow(n: int) -> str:
    return f"@@ -0,0 +1,{n} @@\n" + "+\n" * n


def probe(k: int) -> str:
    # k blank context lines and a removed line that never matches.
    return f"@@ -1,{k + 1} +1,{k} @@\n" + " \n" * k + "-X\n"


def test_cap_sized_repeated_line_chain_gives_up_quickly() -> None:
    n = 32000
    assert len(grow(n).encode()) <= 64 * 1024
    assert gm.parse_hunks(grow(n)) and gm.parse_hunks(probe(n // 2))
    started = time.monotonic()
    assert gm.apply_diffs("", [grow(n), probe(n // 2)]) is None
    # Unbounded, this pair takes several seconds (quadratic search).
    assert time.monotonic() - started < 1.5


def test_moved_hunks_still_apply_within_the_budget() -> None:
    base = "".join(f"line {i}\n" for i in range(5000))
    diff = "@@ -10,1 +10,1 @@\n-line 4000\n+changed\n"
    result = gm.apply_diffs(base, [diff])
    assert result is not None and "changed\n" in result and "line 4000\n" not in result


def test_rebuilt_file_past_the_size_limit_gives_up(monkeypatch) -> None:
    monkeypatch.setattr(gm, "MAX_REBUILT_BYTES", 100)
    assert gm.apply_diffs("", [grow(150)]) is None
    assert gm.apply_diffs("", [grow(40)]) is not None


def test_replay_stops_at_its_deadline() -> None:
    assert gm.apply_diffs("", [grow(3)], deadline=time.monotonic() - 1) is None
    assert gm.apply_diffs("", [grow(3)], deadline=time.monotonic() + 60) == "\n\n\n"


@needs_git
def test_a_round_past_its_rebuild_deadline_lists_files_unverified(
    repo: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    _, clone = repo
    enable(clone)
    (clone / "app.txt").write_text(APP.replace("line 10\n", "mine\n"))
    monkeypatch.setattr(gm, "MAX_ROUND_REBUILD_SECONDS", -1.0)
    engine = gm.GhostMerge()
    record(engine, "ada", peer_change("app.txt", APP, APP.replace("line 10\n", "theirs\n")))
    assert engine.run_if_due(clone, "r", force=True) == []
    assert engine.status_for("r", clone)["unverified"] == [{"peer": "ada", "file": "app.txt"}]
