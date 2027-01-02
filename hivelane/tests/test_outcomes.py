"""Outcome labels, calibration, the ledger and the anonymized export
(hivelane/outcomes.py, outcome_book.py, outcome_git.py, outcomes_cli.py)."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from hivelane import githook, outcome_git, outcomes, outcomes_cli
from hivelane.events import EventAck
from hivelane.outcome_book import OutcomeBook, Settings
from hivelane.outcomes import (
    HORIZON_SECONDS,
    REARM_SECONDS,
    Calibrator,
    Evidence,
    Peer,
    RepoOutcomes,
    add_evidence,
    new_record,
    resolve,
)
from hivelane.protocol import PeerTouch

NOW = 1_800_000_000.0
REPO = Path(__file__).resolve().parents[2]


def warn(
    rel: str = "web/App.tsx",
    t: float = NOW,
    scope: str = "symbol",
    mine=("render",),
    theirs=("load",),
    decision: str = "warn",
    **kw: Any,
) -> outcomes.DecisionRecord:
    return new_record(
        rel=rel,
        decision=decision,
        scope=scope,
        now=t,
        symbols=list(mine),
        peers=[Peer("raj", symbols=list(theirs), seconds_ago=5, branch="main")],
        branch="main",
        **kw,
    )


# --- labels -------------------------------------------------------------------------


def test_no_evidence_is_pending_then_unknown() -> None:
    record = warn()
    assert resolve(record, NOW + 60).label == "pending"
    assert resolve(record, NOW + HORIZON_SECONDS + 1).label == "unknown"


def test_merge_conflict_labels_conflict() -> None:
    record = warn()
    add_evidence(record, Evidence("merge_conflict", NOW + 3600, op="MERGE_HEAD:web/App.tsx:1"))
    assert resolve(record, NOW + 7200).label == "conflict"


def test_landed_same_symbol_is_conflict_other_symbol_is_false_alarm() -> None:
    same = warn()
    add_evidence(same, Evidence("landed", NOW + 60, symbols=["render"], op="a"))
    assert resolve(same, NOW + 120).label == "conflict"
    other = warn()
    add_evidence(other, Evidence("landed", NOW + 60, symbols=["footer"], op="a"))
    label = resolve(other, NOW + 120)
    assert (label.label, label.source) == ("no_conflict", "git")


def test_file_level_landing_counts_only_if_the_agent_went_ahead() -> None:
    held = warn(mine=())
    add_evidence(held, Evidence("landed", NOW + 60, symbols=None, op="a"))
    assert resolve(held, NOW + 120).label == "pending"
    ahead = warn(mine=())
    ahead.edited_at = NOW + 10
    add_evidence(ahead, Evidence("landed", NOW + 60, symbols=None, op="a"))
    assert resolve(ahead, NOW + 120).label == "no_conflict"


def test_a_vote_outranks_git_and_the_latest_vote_wins() -> None:
    record = warn()
    add_evidence(record, Evidence("merge_conflict", NOW + 60, op="x"))
    add_evidence(record, Evidence("feedback", NOW + 70, useful=False, source="cli"))
    assert resolve(record, NOW + 80).label == "no_conflict"
    add_evidence(record, Evidence("feedback", NOW + 90, useful=True, source="cli"))
    assert resolve(record, NOW + 100).label == "conflict"
    assert sum(1 for e in record.evidence if e.kind == "feedback") == 1


def test_evidence_outside_the_horizon_or_duplicated_is_dropped() -> None:
    record = warn()
    assert not add_evidence(record, Evidence("merge_conflict", NOW + HORIZON_SECONDS + 5, op="late"))
    assert not add_evidence(record, Evidence("merge_conflict", NOW - 100, op="early"))
    assert add_evidence(record, Evidence("landed", NOW + 5, symbols=["x"], op="same"))
    assert not add_evidence(record, Evidence("landed", NOW + 6, symbols=["x"], op="same"))


# --- calibration ------------------------------------------------------------------------


def harmless(n: int, t: float = NOW, **kw: Any) -> list[outcomes.DecisionRecord]:
    out = []
    for i in range(n):
        record = warn(t=t - i * 60, **kw)
        add_evidence(record, Evidence("landed", record.t + 30, symbols=["elsewhere"], op=f"op{i}"))
        out.append(record)
    return out


def test_quiet_only_after_the_minimum_sample() -> None:
    probe = warn(t=NOW + 100)
    assert not Calibrator(harmless(15), NOW + 100).verdict(probe).quiet
    verdict = Calibrator(harmless(40), NOW + 100).verdict(probe)
    assert verdict.quiet
    assert "harmless" in verdict.explanation and "web/**/*.tsx" in verdict.explanation


def test_never_quiets_blocks_overlaps_or_tasks() -> None:
    cal = Calibrator(harmless(60) + harmless(60, scope="task"), NOW + 100)
    assert not cal.verdict(warn(t=NOW + 100, decision="block")).quiet
    assert not cal.verdict(warn(t=NOW + 100, mine=("load",))).quiet  # shares raj's symbol
    assert not cal.verdict(warn(t=NOW + 100, scope="task")).quiet


def test_a_recent_conflict_rearms_the_class() -> None:
    records = harmless(60)
    bad = warn(t=NOW - 3600)
    add_evidence(bad, Evidence("merge_conflict", NOW - 3000, op="c"))
    records.append(bad)
    probe = warn(t=NOW + 100)
    assert not Calibrator(records, NOW + 100).verdict(probe).quiet
    # Long after the conflict (and with fresh harmless evidence) it may quiet again.
    later = NOW + REARM_SECONDS + 86400
    fresh = harmless(60, t=later - 3600)
    assert Calibrator(records + fresh, later).verdict(warn(t=later)).quiet


def test_decay_lets_old_noise_fade() -> None:
    old = harmless(25, t=NOW - 200 * 86400)
    assert not Calibrator(old, NOW).verdict(warn(t=NOW)).quiet


def test_high_conflict_rate_is_never_quiet() -> None:
    records = harmless(40)
    for i in range(6):
        r = warn(t=NOW - 30 * 86400 - i)
        add_evidence(r, Evidence("merge_conflict", r.t + 10, op=f"m{i}"))
        records.append(r)
    table = {row["class"]: row for row in Calibrator(records, NOW + 1).table()}
    assert table["symbol"]["quiet"] is False
    assert table["symbol"]["why"] == "conflict rate too high"


def test_min_samples_has_a_floor() -> None:
    assert Calibrator([], NOW, min_samples=1).min_samples == outcomes.MIN_SAMPLES_FLOOR


# --- ledger ----------------------------------------------------------------------------


def test_ledger_definitions() -> None:
    held = warn()
    add_evidence(held, Evidence("merge_conflict", NOW + 5, op="a"))
    ahead = warn()
    ahead.edited_at = NOW + 30
    add_evidence(ahead, Evidence("merge_conflict", NOW + 5, op="b"))
    block = warn(decision="block")
    add_evidence(block, Evidence("feedback", NOW + 5, useful=True, source="cli"))
    noise = warn()
    add_evidence(noise, Evidence("feedback", NOW + 5, useful=False, source="cli"))
    quiet = warn()
    quiet.calibrated = "quieted"
    counts = outcomes.ledger([held, ahead, block, noise, quiet], NOW + 60)
    assert counts["warnings"] == 4 and counts["blocks"] == 1
    assert counts["likely_prevented"] == 2
    assert counts["conflicts_anyway"] == 1
    assert counts["false_alarms"] == 1 and counts["false_alarms_voted"] == 1
    assert counts["unlabelled"] == 1 and counts["quieted"] == 1
    assert counts["by_scope"] == [{"scope": "symbol", "issued": 5, "conflicts": 3, "false_alarms": 1}]


def test_store_round_trip_is_private(tmp_path: Path) -> None:
    repo = RepoOutcomes(root="/x/repo")
    record = warn()
    add_evidence(record, Evidence("landed", NOW + 1, symbols=["a"], op="o"))
    repo.add(record)
    outcomes.save_repo(repo, tmp_path)
    path = outcomes.store_path("/x/repo", tmp_path)
    if os.name == "posix":
        assert path.stat().st_mode & 0o077 == 0
    loaded = outcomes.load_repo("/x/repo", tmp_path)
    assert loaded.records[0].to_json() == record.to_json()
    assert loaded.find(record.short_id) is not None
    path.write_text("{not json")
    assert outcomes.load_repo("/x/repo", tmp_path).records == []


# --- export ----------------------------------------------------------------------------


def _benchmark() -> Any:
    spec = importlib.util.spec_from_file_location("benchmark_decisions", REPO / "scripts" / "benchmark_decisions.py")
    module = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    assert spec and spec.loader
    sys.modules["benchmark_decisions"] = module
    spec.loader.exec_module(module)
    return module


def test_export_is_anonymized_and_replays_to_the_same_decision(tmp_path: Path) -> None:
    record = warn(rel="server/billing/invoice.py", mine=("Invoice.total",), theirs=("Invoice.tax",))
    add_evidence(record, Evidence("landed", NOW + 60, symbols=["Invoice.tax"], op="o"))
    # A config file a peer edited 5 s ago: the engine blocks it.
    config = warn(rel="pyproject.toml", scope="file", mine=(), theirs=(), decision="block")
    add_evidence(config, Evidence("merge_conflict", NOW + 60, op="c"))
    unlabelled = warn()
    counts = outcomes.export_sessions([record, config, unlabelled], tmp_path, now=NOW + 120)
    assert counts == {"written": 2, "skipped_unlabelled": 1, "skipped_scope": 0}
    text = "".join(p.read_text() for p in tmp_path.glob("*.json"))
    for secret in ("billing", "invoice", "Invoice", "raj", "main"):
        assert secret not in text
    assert "pyproject.toml" in text  # generic names the engine's rules need stay
    bench = _benchmark()
    for session in bench.load_sessions([tmp_path]):
        if not session.get("source"):
            continue
        rows = bench.replay(session, full=True)
        assert len(rows) == 1
        check = next(e for e in session["events"] if e["kind"] == "pre_edit")
        assert rows[0]["decision"] == check["recorded_decision"]
        assert rows[0]["scope"] == check["recorded_scope"]


def test_export_keeps_equal_names_equal() -> None:
    anon = outcomes.Anonymizer(b"k" * 32)
    assert anon.path("a/b.py") == anon.path("a/b.py") != anon.path("a/c.py")
    assert anon.path("a/b.py").endswith(".py")
    assert anon.symbol("<imports>") == "<imports>"
    assert anon.symbol("x") != outcomes.Anonymizer(b"j" * 32).symbol("x")


# --- git probes ------------------------------------------------------------------------


# CI runners have no git identity, so every git call (the failing merge too) gets one.
GIT_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@t",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@t",
}


def git(root: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True, env=GIT_ENV).stdout


def make_repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    (root / "app.py").write_text("def a():\n    return 1\n\n\ndef b():\n    return 2\n")
    git(root, "add", ".")
    git(root, "commit", "-qm", "base")
    return root


def test_reflog_and_merge_msg_parsing() -> None:
    assert outcome_git.is_integration("merge feature: Merge made by the 'ort' strategy.")
    assert outcome_git.is_integration("pull: Fast-forward")
    assert outcome_git.is_integration("rebase (start): checkout origin/main")
    assert outcome_git.is_integration("pull --rebase (start): checkout origin/main")
    assert not outcome_git.is_integration("rebase (pick): x")
    assert not outcome_git.is_integration("commit: x")
    assert not outcome_git.is_integration("checkout: moving from a to b")
    text = "Merge branch 'x'\n\n# Conflicts:\n#\tapp.py\n#\tweb/a.ts\n#\n# It looks like...\n"
    assert outcome_git.merge_msg_conflicts(text) == ["app.py", "web/a.ts"]


def test_probe_sees_a_merge_conflict_then_a_clean_landing(tmp_path: Path) -> None:
    root = make_repo(tmp_path)
    repo = RepoOutcomes(root=str(root))
    import time as _time

    t0 = _time.time() - 5
    conflicting = new_record(rel="app.py", decision="warn", scope="symbol", now=t0, symbols=["a"])
    repo.add(conflicting)
    outcome_git.probe(root, repo, _time.time())  # baseline: consume the reflog
    git(root, "checkout", "-qb", "other")
    (root / "app.py").write_text("def a():\n    return 10\n\n\ndef b():\n    return 2\n")
    git(root, "commit", "-qam", "theirs")
    git(root, "checkout", "-q", "main")
    (root / "app.py").write_text("def a():\n    return 11\n\n\ndef b():\n    return 2\n")
    git(root, "commit", "-qam", "ours")
    subprocess.run(["git", "merge", "-q", "other"], cwd=root, capture_output=True, env=GIT_ENV)
    found = outcome_git.probe(root, repo, _time.time() + 1)
    assert [e.kind for _, e in found] == ["merge_conflict"]
    assert outcome_git.attach(found) == 1
    assert resolve(conflicting).label == "conflict"
    # The same conflict is not counted twice.
    assert outcome_git.probe(root, repo, _time.time() + 2) == []
    git(root, "merge", "--abort")

    # A clean merge of a change to b() labels a warning about a() a false alarm.
    clean = new_record(rel="app.py", decision="warn", scope="symbol", now=_time.time(), symbols=["a"])
    repo.add(clean)
    outcome_git.probe(root, repo, _time.time())
    git(root, "checkout", "-qb", "third", "HEAD~1")
    (root / "app.py").write_text("def a():\n    return 1\n\n\ndef b():\n    return 20\n")
    git(root, "commit", "-qam", "b only")
    git(root, "checkout", "-q", "main")
    git(root, "reset", "-q", "--hard", "HEAD~1")
    git(root, "merge", "-q", "--no-edit", "third")
    found = outcome_git.probe(root, repo, _time.time() + 5)
    landed = [(r, e) for r, e in found if r is clean and e.kind == "landed"]
    assert landed and landed[0][1].symbols == ["b"]
    outcome_git.attach(landed)
    assert resolve(clean).label == "no_conflict"


def test_probe_without_git_or_records_is_harmless(tmp_path: Path) -> None:
    repo = RepoOutcomes(root=str(tmp_path))
    assert outcome_git.probe(tmp_path, repo, NOW) == []


# --- the daemon's book -----------------------------------------------------------------


class FakeConn:
    def __init__(self, e2e: bool = False) -> None:
        self.sent: list[Any] = []
        self.e2e_key = object() if e2e else None
        self.e2e_required = e2e
        self.live = True

    def _send(self, message: Any) -> bool:
        self.sent.append(message)
        return True


def ack(decision: str = "warn") -> EventAck:
    return EventAck(
        decision=decision,
        reason="raj is editing load in web/App.tsx",
        file_path="web/App.tsx",
        others=[PeerTouch(user_id="raj", seconds_ago=4, symbols=["load"], branch="main")],
        scope="symbol",
    )


def observe(book: OutcomeBook, root: Path, conn: FakeConn, decision: str = "warn", session: str = "s1") -> EventAck:
    return book.observe_decision(
        ack(decision),
        conn=conn,
        primary=conn,
        root=root,
        rel="web/App.tsx",
        repo_id="r1",
        branch="main",
        session_id=session,
        symbols=["render"],
        line_ranges=[[1, 2]],
        decision_id="d" * 32,
    )


def seeded_book(tmp_path: Path, mode: str) -> tuple[OutcomeBook, Path]:
    root = tmp_path / "proj"
    root.mkdir(parents=True)
    book = OutcomeBook(tmp_path / "store", enabled=True)
    book._settings[os.path.realpath(root)] = (1e18, Settings(calibration=mode))
    repo = book.repo(root)
    import time as _time

    for record in harmless(40, t=_time.time() - 600):
        repo.add(record)
    return book, root


def test_book_records_and_advises_by_default(tmp_path: Path) -> None:
    book, root = seeded_book(tmp_path, "advisory")
    out = observe(book, root, FakeConn())
    assert out.decision == "warn"
    assert "calibrated:" in out.reason and out.reason.startswith("raj is editing")
    record = book.repo(root).records[-1]
    assert record.calibrated == "advisory" and record.peers[0].user_id == "raj"


def test_book_quiets_only_in_on_mode_and_never_blocks(tmp_path: Path) -> None:
    book, root = seeded_book(tmp_path, "on")
    assert observe(book, root, FakeConn()).decision == "allow"
    assert book.repo(root).records[-1].calibrated == "quieted"
    assert observe(book, root, FakeConn(), decision="block").decision == "block"
    book_off, root_off = seeded_book(tmp_path / "off", "off")
    assert observe(book_off, root_off, FakeConn()).reason == ack().reason


def test_book_tracks_went_ahead_and_votes(tmp_path: Path) -> None:
    book, root = seeded_book(tmp_path, "off")
    conn = FakeConn()
    observe(book, root, conn)
    book.observe_edit(root, "web/App.tsx", "other-session")
    assert not book.repo(root).records[-1].edited_at
    book.observe_edit(root, "web/App.tsx", "s1")
    record = book.repo(root).records[-1]
    assert record.went_ahead()
    book.observe_feedback("d" * 32, useful_count=0, noise_count=2)
    assert resolve(record).label != "no_conflict"
    answer = book.feedback(record.short_id, True)
    assert answer["found"] and answer["sent_to_room"] and resolve(record).label == "conflict"
    assert conn.sent[-1].type == "decision_feedback" and conn.sent[-1].useful is True


def test_book_sends_ledger_counts_but_never_in_e2e(tmp_path: Path) -> None:
    book, root = seeded_book(tmp_path, "advisory")
    plain, sealed = FakeConn(), FakeConn(e2e=True)
    observe(book, root, plain)
    assert book.send_ledgers() == 1
    message = plain.sent[-1]
    assert message.type == "outcome_ledger" and message.counts.warnings == 41
    assert "web" not in message.model_dump_json()  # counts only
    assert book.send_ledgers() == 0  # rate-limited
    book2, root2 = seeded_book(tmp_path / "e2e", "advisory")
    observe(book2, root2, sealed)
    assert book2.send_ledgers() == 0 and sealed.sent == []


def test_book_fails_open(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    book = OutcomeBook(tmp_path, enabled=True)
    monkeypatch.setattr(book, "_observe_decision", lambda *a, **k: 1 / 0)
    original = ack()
    assert (
        book.observe_decision(
            original,
            conn=None,
            primary=None,
            root=tmp_path,
            rel="a",
            repo_id="",
            branch="",
            session_id="",
            symbols=[],
            line_ranges=[],
            decision_id="",
        )
        is original
    )
    assert (
        OutcomeBook(tmp_path, enabled=False).observe_decision(
            original,
            conn=None,
            primary=None,
            root=tmp_path,
            rel="a",
            repo_id="",
            branch="",
            session_id="",
            symbols=[],
            line_ranges=[],
            decision_id="",
        )
        is original
    )


# --- CLI, git hooks, config -----------------------------------------------------------


def test_stats_and_offline_feedback(tmp_path: Path) -> None:
    store = tmp_path / "store"
    import time as _time

    repo = RepoOutcomes(root=os.path.realpath(tmp_path))
    record = warn(t=_time.time() - 60)
    repo.add(record)
    outcomes.save_repo(repo, store)
    lines: list[str] = []
    assert outcomes_cli.stats(tmp_path, calibration=True, recent=5, say=lines.append, directory=store) == 0
    text = "\n".join(lines)
    assert "1 warnings, 0 blocks" in text and record.short_id in text and "calibration classes" in text
    assert outcomes_cli.feedback(record.short_id, False, Path(tmp_path), port=1, say=lines.append, directory=store) == 0
    assert resolve(outcomes.load_repo(os.path.realpath(tmp_path), store).records[0]).label == "no_conflict"
    out: list[str] = []
    outcomes_cli.stats(tmp_path, as_json=True, say=out.append, directory=store)
    assert json.loads(out[0])[0]["ledger"]["false_alarms"] == 1


def test_githook_outcomes_chain_and_restore(tmp_path: Path) -> None:
    root = make_repo(tmp_path)
    hooks = Path(git(root, "rev-parse", "--absolute-git-dir").strip()) / "hooks"
    hooks.mkdir(exist_ok=True)
    (hooks / "post-merge").write_text("#!/bin/sh\necho mine\n")
    report = githook.install(root, outcomes=True)
    assert "post-merge" in report and "post-rewrite" in report and "chains" in report
    script = (hooks / "post-merge").read_text()
    assert "githook probe" in script and "|| true" in script
    assert (hooks / "post-merge.hivelane-prev").read_text().endswith("echo mine\n")
    githook.uninstall(root)
    assert (hooks / "post-merge").read_text() == "#!/bin/sh\necho mine\n"
    assert not (hooks / "post-rewrite").exists() and not (hooks / "pre-commit").exists()


def test_githook_post_rewrite_is_shared_by_blame_and_outcomes(tmp_path: Path) -> None:
    """Git has one post-rewrite hook: it carries blame notes, probes for
    outcomes, or both, by what was installed; a reinstall with other options
    rewrites our hooks instead of calling them installed."""
    root = make_repo(tmp_path)
    hooks = Path(git(root, "rev-parse", "--absolute-git-dir").strip()) / "hooks"
    githook.install(root)
    rewrite = (hooks / "post-rewrite").read_text()
    assert "githook post-rewrite" in rewrite and "githook probe" not in rewrite
    assert not (hooks / "post-merge").exists()

    report = githook.install(root, outcomes=True)
    assert "updated" in report and "post-merge" in report
    rewrite = (hooks / "post-rewrite").read_text()
    assert "githook post-rewrite" in rewrite and "githook probe" in rewrite
    assert "already installed" in githook.install(root, outcomes=True)

    githook.install(root, blame=False, outcomes=True)
    rewrite = (hooks / "post-rewrite").read_text()
    assert "githook probe" in rewrite and "githook post-rewrite" not in rewrite
    # install only adds and rewrites; removing is uninstall's job.
    assert githook.is_ours(hooks / "post-commit")
    assert "post-commit" in githook.uninstall(root)
    assert not any((hooks / name).exists() for name in githook.ALL_HOOKS)


def test_every_hook_script_is_valid_sh() -> None:
    sh = shutil.which("sh")
    if sh is None:
        pytest.skip("no sh")
    for blame in (True, False):
        for probe in (True, False):
            for name in githook.ALL_HOOKS:
                script = githook.hook_script(name, blame=blame, outcomes=probe)
                done = subprocess.run([sh, "-n"], input=script, text=True, capture_output=True, check=False)
                assert done.returncode == 0, (name, blame, probe, done.stderr)


def test_config_validates_calibration(tmp_path: Path) -> None:
    from hivelane.config import ConfigFileError, load_config

    (tmp_path / ".git").mkdir()
    (tmp_path / ".hivelane.toml").write_text('calibration = "on"\nshare_ledger = false\n')
    config = load_config(tmp_path)
    assert config.calibration == "on" and config.share_ledger is False
    (tmp_path / ".hivelane.toml").write_text('calibration = "always"\n')
    with pytest.raises(ConfigFileError):
        load_config(tmp_path)
    (tmp_path / ".hivelane.toml").write_text("calibration_min_samples = 3\n")
    with pytest.raises(ConfigFileError):
        load_config(tmp_path)


# --- wired into the daemon (stub relay) -------------------------------------------------


def test_daemon_records_warns_edits_and_ignores_dashboard_tallies(tmp_path: Path) -> None:
    import asyncio

    from hivelane.tests.test_daemon_multi_repo import event
    from hivelane.tests.test_daemon_phase3 import SOURCE, PlanRelay, make_git_repo, started

    class WarnRelay(PlanRelay):
        async def _handler(self, ws: Any) -> None:
            self.sockets.append(ws)
            room = (ws.request.path if ws.request else "").rsplit("/", 1)[-1]
            async for raw in ws:
                data = json.loads(raw)
                if data.get("type") == "join":
                    await ws.send(json.dumps({"type": "user_joined", "user_id": "ada", "agent": "claude-code"}))
                    continue
                self.frames[room].append(data)
                if data.get("type") == "edit_check":
                    await ws.send(
                        json.dumps(
                            {
                                "type": "edit_check_response",
                                "request_id": data["request_id"],
                                "decision": "warn",
                                "file_path": data["file_path"],
                                "scope": "symbol",
                                "reason": "raj is editing other() in src/room.py",
                                "decision_id": "e" * 32,
                                "others": [{"user_id": "raj", "seconds_ago": 3, "symbols": ["other"]}],
                            }
                        )
                    )

    repo = make_git_repo(tmp_path / "repo")
    target = repo / "src" / "room.py"

    async def scenario() -> None:
        async with WarnRelay() as relay:
            daemon = await started(repo, relay)
            ack = await daemon.handle_event(
                event(
                    "pre_edit",
                    repo,
                    target,
                    old_content=SOURCE,
                    edit_hints=[{"old": "        return path", "new": "        return path.strip()"}],
                )
            )
            assert ack.decision == "warn"
            records = daemon.outcomes.repo(repo).records
            assert [(r.rel, r.scope, r.symbols, r.peers[0].user_id) for r in records] == [
                ("src/room.py", "symbol", ["Room.check_edit"], "raj")
            ]
            await daemon.handle_event(event("post_edit", repo, target, new_content=SOURCE.replace("path", "p")))
            assert records[0].went_ahead()
            await relay.push(
                {
                    "type": "hivelane_feed",
                    "events": [
                        {
                            "type": "decision_feedback_update",
                            "decision_id": "e" * 32,
                            "useful_count": 1,
                            "noise_count": 0,
                        },
                    ],
                }
            )
            # The room-wide tally is not a label for our own decision.
            await asyncio.sleep(0.3)
            assert resolve(records[0]).label == "pending"
            await daemon.aclose()
            assert outcomes.load_repo(os.path.realpath(repo)).records[0].id == records[0].id

    asyncio.run(scenario())
