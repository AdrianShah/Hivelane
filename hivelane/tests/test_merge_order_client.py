"""Merge order advice on the client side: base line ranges in pending
scans, the daemon's merge_order round trip (hashes revealed in e2e rooms),
and `hivelane order` (text, --json, optional gh PR mapping)."""

from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from hivelane import crypto
from hivelane import merge_order as view
from hivelane import order_cli
from hivelane import pending as pending_work
from hivelane.room_connection import RoomConnection
from hivelane.protocol import MergeOrderRequest, PendingChanges, PendingFile, RoomSettings
from hivelane.tests.test_pending_changes import PY_SOURCE, cloned, git  # noqa: F401

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
needs_crypto = pytest.mark.skipif(not crypto.available(), reason="needs the e2e extra (cryptography)")


# --- base line ranges ----------------------------------------------------------------


def test_parse_diff_base_ranges_reads_old_side_positions() -> None:
    output = (
        "diff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n"
        "@@ -2 +2,2 @@ def alpha():\n-x\n+y\n+z\n@@ -9,3 +10,0 @@\n@@ -20,0 +18,4 @@\n"
        "diff --git a/new.py b/new.py\n--- /dev/null\n+++ b/new.py\n@@ -0,0 +1,3 @@\n"
        "diff --git a/gone.py b/gone.py\n--- a/gone.py\n+++ /dev/null\n@@ -1,3 +0,0 @@\n"
    )
    assert pending_work.parse_diff_base_ranges(output) == {"app.py": [(2, 2), (9, 11), (20, 20)]}


def test_coalesce_ranges_merges_and_caps_without_dropping_lines() -> None:
    assert pending_work.coalesce_ranges([(5, 6), (1, 2), (3, 4), (10, 12)]) == [(1, 6), (10, 12)]
    many = [(i * 10, i * 10 + 1) for i in range(1, 100)]
    capped = pending_work.coalesce_ranges(many, cap=8)
    assert len(capped) == 8
    assert capped[0][0] == 10 and capped[-1][1] == 991
    covered = {line for start, end in capped for line in range(start, end + 1)}
    assert all(line in covered for start, end in many for line in range(start, end + 1))
    uneven = pending_work.coalesce_ranges([(1, 1), (3, 3), (100, 100), (102, 102)], cap=2)
    assert uneven == [(1, 3), (100, 102)]


@needs_git
def test_scan_reports_base_lines_and_the_merge_base(cloned: tuple[Path, Path]) -> None:  # noqa: F811
    _, clone = cloned
    (clone / "app.py").write_text(PY_SOURCE.replace("return 2", "return 3"))
    git(clone, "commit", "-q", "-am", "beta three")
    (clone / "README.md").write_text("hello again\n")
    (clone / "new.txt").write_text("draft\n")

    snapshot = pending_work.PendingScanner().scan(clone, branch="main")

    assert snapshot is not None
    assert snapshot.base_rev == git(clone, "rev-parse", "origin/main")
    assert snapshot.line_ranges["app.py"] == [(6, 6)]
    assert snapshot.line_ranges["README.md"] == [(1, 1)]
    assert "new.txt" not in snapshot.line_ranges  # untracked: the whole file
    # Ranges are part of what makes a report worth resending.
    moved = pending_work.PendingSnapshot(**{**snapshot.__dict__, "line_ranges": {"app.py": [(1, 1)]}})
    assert moved.signature() != snapshot.signature()


def test_the_report_carries_base_rev_and_line_ranges() -> None:
    conn = RoomConnection("TEAM42", "adrian")
    conn.connected, conn.connected_since = True, 1.0
    snapshot = pending_work.PendingSnapshot(
        branch="main", base="origin/main", base_rev="abc", files=[("a.py", 1.0, ["f"])], line_ranges={"a.py": [(3, 4)]}
    )
    assert conn.report_pending("repo", snapshot, now=0.0)
    frame = json.loads(conn.outbox.bulk.get_nowait())
    assert frame["base_rev"] == "abc"
    assert frame["files"][0]["line_ranges"] == [[3, 4]]


@needs_crypto
def test_e2e_hashes_base_rev_and_drops_detail_of_config_files() -> None:
    key = crypto.derive("correct horse battery", "ROOM")
    conn = RoomConnection("ROOM", "ada", settings=RoomSettings(e2e=True), e2e_key=key)
    sealed = conn._seal(
        PendingChanges(
            base_rev="abc",
            files=[
                PendingFile(path="a.py", symbols=["f"], line_ranges=[(3, 4)]),
                PendingFile(path="package.json", symbols=["x"], line_ranges=[(1, 2)]),
            ],
        )
    )
    assert sealed.base_rev == key.hash("abc")
    assert sealed.files[0].line_ranges == [(3, 4)]
    assert (sealed.files[1].symbols, sealed.files[1].line_ranges) == ([], [])


# --- the daemon's round trip -------------------------------------------------------------


def _order_frame(**plan: Any) -> dict[str, Any]:
    return {"type": "merge_order", "request_id": "", "plans": [plan], "reason": "", "timestamp": 1.0}


def test_an_offline_connection_answers_at_once() -> None:
    conn = RoomConnection("ROOM", "ada")
    assert asyncio.run(conn.merge_order_request("repo")) == {"ok": False, "reason": "offline"}


def test_a_request_overtakes_what_nobody_waits_for() -> None:
    # `hivelane order` gives up after a few seconds; after a reconnect the
    # paced backlog alone can take longer than that.
    conn = RoomConnection("ROOM", "ada")
    conn._send(MergeOrderRequest(request_id="r1", repo_id="repo"))
    assert conn.outbox.bulk.empty()
    assert json.loads(conn.outbox.urgent.get_nowait())["type"] == "merge_order_request"


def _answer_next_request(conn: RoomConnection, frame: dict[str, Any]) -> None:
    async def reply() -> None:
        while True:
            if not conn.outbox.urgent.empty():
                request = json.loads(conn.outbox.urgent.get_nowait())
                assert request["type"] == "merge_order_request"
                conn._dispatch_frame({**frame, "request_id": request["request_id"]})
                return
            await asyncio.sleep(0.001)

    asyncio.get_running_loop().create_task(reply())


def test_a_cleartext_answer_comes_back_as_json() -> None:
    async def scenario() -> dict[str, Any]:
        conn = RoomConnection("ROOM", "ada")
        conn.connected = True
        _answer_next_request(
            conn,
            _order_frame(
                repo_id="repo", summary="Land ada's branch first.", steps=[{"user_id": "ada", "branch": "feat"}]
            ),
        )
        return await conn.merge_order_request("repo")

    answer = asyncio.run(scenario())
    assert answer["ok"] and answer["me"] == "ada" and answer["e2e"] is False
    assert answer["plans"][0]["steps"][0]["branch"] == "feat"
    assert "e2e" not in answer["plans"][0]["steps"][0]


@needs_crypto
def test_an_e2e_answer_is_revealed_from_the_steps_blobs() -> None:
    key = crypto.derive("correct horse battery", "ROOM")
    path, symbol, branch = "server/room.py", "Room.check_edit", "feat/raj"
    blob = key.seal(
        "pending", {"v": 1, "files": [{"path": path, "symbols": [symbol]}], "branch": branch, "base": "origin/main"}
    )
    hp, hs, hb = key.hash(path), key.hash(symbol), key.hash(branch)

    async def scenario() -> dict[str, Any]:
        conn = RoomConnection("ROOM", "ada", settings=RoomSettings(e2e=True), e2e_key=key)
        conn.connected = True
        _answer_next_request(
            conn,
            _order_frame(
                repo_id=key.repo_token("repo"),
                summary=f"Land raj's branch first; ada then rebases over {hp} ({hs}).",
                steps=[
                    {"user_id": "raj", "branch": hb, "e2e": blob, "reason": "Land first."},
                    {"user_id": "ada", "branch": "h:" + "9" * 32},
                ],
                pairs=[{"a": "ada", "b": "raj", "files": [{"path": hp, "scope": "symbol", "symbols": [hs]}]}],
            ),
        )
        return await conn.merge_order_request("repo")

    answer = asyncio.run(scenario())
    plan = answer["plans"][0]
    assert plan["repo_id"] == "repo"
    assert plan["summary"] == f"Land raj's branch first; ada then rebases over {path} ({symbol})."
    assert plan["steps"][0]["branch"] == branch
    assert plan["steps"][1]["branch"] == "h:" + "9" * 32  # nothing to open it with
    assert plan["pairs"][0]["files"][0] == {
        "path": path,
        "scope": "symbol",
        "symbols": [symbol],
        "lines": 0,
        "weight": 0,
    }


def test_reveal_tolerates_junk() -> None:
    out = view.reveal({"plans": [None, {"steps": [1, {"user_id": "a"}], "pairs": "x"}]}, str, str)
    assert out["plans"] == [
        {"steps": [{"user_id": "a", "branch": "", "reason": ""}], "pairs": [], "repo_id": "", "summary": ""}
    ]
    assert view.pending_names({"files": [{"path": "a", "symbols": ["s", 3]}, "junk"], "branch": "b"}) == ["a", "s", "b"]


# --- hivelane order -------------------------------------------------------------------------

ANSWER = {
    "ok": True,
    "me": "bob",
    "root": "/repo",
    "plans": [
        {
            "repo_id": "repo",
            "summary": "Land alice's branch first; bob then rebases over server/room.py (Room.check_edit).",
            "exact": True,
            "steps": [
                {"user_id": "alice", "branch": "feat/a", "group": 0, "reason": "Land first: bob then rebases onto it."},
                {"user_id": "bob", "branch": "feat/b", "group": 0, "reason": "Then rebase onto alice, and land."},
                {"user_id": "carol", "branch": "docs", "group": -1, "online": False, "reason": "Overlaps nobody."},
            ],
            "pairs": [
                {
                    "a": "alice",
                    "b": "bob",
                    "files": [{"path": "server/room.py", "scope": "symbol", "symbols": ["Room.check_edit"]}],
                }
            ],
        }
    ],
}


def _args(**kw: Any) -> argparse.Namespace:
    return argparse.Namespace(**{"json": False, "all": False, "no_prs": False, **kw})


def test_order_prints_the_order_and_why() -> None:
    said: list[str] = []
    code = order_cli.cmd_order(
        _args(),
        call=lambda body: json.loads(json.dumps(ANSWER)),
        say=lambda t, err=False: said.append(t),
        prs=lambda root: {},
    )
    assert code == 0
    text = said[0]
    assert text.splitlines()[0] == ANSWER["plans"][0]["summary"]
    assert "1. alice" in text and "2. bob (you)" in text and "- carol" in text
    assert "(offline)" in text
    assert "alice & bob: server/room.py (Room.check_edit: same definitions)" in text


def test_order_json_maps_branches_to_open_prs(capsys: pytest.CaptureFixture[str]) -> None:
    bodies: list[dict] = []
    code = order_cli.cmd_order(
        _args(json=True, all=True),
        call=lambda body: bodies.append(body) or json.loads(json.dumps(ANSWER)),
        say=lambda t, err=False: None,
        prs=lambda root: {"feat/a": {"number": 12, "url": "u", "title": "t", "author": "alice"}},
    )
    assert code == 0 and bodies[0]["all_repos"] is True
    printed = json.loads(capsys.readouterr().out)
    assert "ok" not in printed
    steps = printed["plans"][0]["steps"]
    assert steps[0]["pr"]["number"] == 12 and "pr" not in steps[1]


def test_order_refusals_explain_themselves() -> None:
    said: list[tuple[str, bool]] = []
    code = order_cli.cmd_order(
        _args(),
        call=lambda body: {"ok": False, "reason": "rate_limited"},
        say=lambda t, err=False: said.append((t, err)),
    )
    assert code == 1 and said == [(order_cli.refusal({"reason": "rate_limited"}), True)]
    assert "try again" in said[0][0]


def test_no_prs_never_calls_gh() -> None:
    def boom(root: str) -> dict:
        raise AssertionError("gh looked up")

    assert (
        order_cli.cmd_order(
            _args(no_prs=True), call=lambda b: json.loads(json.dumps(ANSWER)), say=lambda t, err=False: None, prs=boom
        )
        == 0
    )


def test_open_prs_parses_gh_and_fails_quietly() -> None:
    rows = [
        {"number": 12, "headRefName": "feat/a", "url": "https://x/12", "title": "A", "author": {"login": "alice"}},
        {"number": 13, "headRefName": "feat/a", "url": "https://x/13", "title": "dup", "author": None},
        {"junk": True},
    ]

    def run(*args: Any, **kwargs: Any) -> Any:
        assert kwargs["cwd"] == "/repo" and kwargs["timeout"] == order_cli.GH_TIMEOUT
        return subprocess.CompletedProcess(args, 0, json.dumps(rows).encode(), b"")

    prs = order_cli.open_prs("/repo", run=run, which=lambda name: "/usr/bin/gh")
    assert prs == {"feat/a": {"number": 12, "url": "https://x/12", "title": "A", "author": "alice"}}
    assert order_cli.open_prs("/repo", run=run, which=lambda name: None) == {}

    def fails(*args: Any, **kwargs: Any) -> Any:
        raise subprocess.TimeoutExpired("gh", 5)

    assert order_cli.open_prs("/repo", run=fails, which=lambda name: "gh") == {}
    bad = lambda *a, **k: subprocess.CompletedProcess(a, 1, b"", b"not a github repo")  # noqa: E731
    assert order_cli.open_prs("/repo", run=bad, which=lambda name: "gh") == {}
    garbage = lambda *a, **k: subprocess.CompletedProcess(a, 0, b"not json", b"")  # noqa: E731
    assert order_cli.open_prs("/repo", run=garbage, which=lambda name: "gh") == {}


def test_attach_prs_and_render_show_the_pr_number() -> None:
    answer = json.loads(json.dumps(ANSWER))
    assert order_cli.attach_prs(answer, {"feat/b": {"number": 7}}) == 1
    assert "feat/b #7" in "\n".join(order_cli.render(answer))
