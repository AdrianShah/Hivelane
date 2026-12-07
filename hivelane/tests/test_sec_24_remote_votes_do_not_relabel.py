"""Room-wide dashboard vote tallies must not relabel this machine's outcome
records: any room participant can vote on any decision id at the relay, so
the tally must not override local git conflict evidence or the user's own
`hivelane feedback` votes, nor quiet warnings through calibration."""

from __future__ import annotations

import os
import time
from pathlib import Path

from hivelane.events import EventAck
from hivelane.outcome_book import OutcomeBook, Settings
from hivelane.outcomes import Calibrator, Evidence, Peer, add_evidence, new_record, resolve
from hivelane.protocol import PeerTouch


def _record(t: float, decision_id: str):
    return new_record(
        rel="src/a.py",
        decision="warn",
        scope="symbol",
        now=t,
        symbols=["my_fn"],
        peers=[Peer("bob", symbols=["other_fn"], seconds_ago=5, branch="main")],
        branch="main",
        session_id="s1",
        decision_id=decision_id,
    )


def test_resolve_ignores_dashboard_tally_over_git_and_cli() -> None:
    t = 1_800_000_000.0
    record = _record(t, "a" * 32)
    add_evidence(record, Evidence("merge_conflict", t + 10, op="m"))
    add_evidence(record, Evidence("feedback", t + 20, useful=True, source="cli"))
    add_evidence(record, Evidence("feedback", t + 30, useful=False, source="dashboard"))
    assert resolve(record, t + 60).label == "conflict"

    pending = _record(t, "b" * 32)
    add_evidence(pending, Evidence("feedback", t + 30, useful=False, source="dashboard"))
    assert resolve(pending, t + 60).label == "pending"

    # The user's own CLI vote still outranks git evidence.
    own = _record(t, "c" * 32)
    add_evidence(own, Evidence("merge_conflict", t + 10, op="m"))
    add_evidence(own, Evidence("feedback", t + 20, useful=False, source="cli"))
    assert resolve(own, t + 60).label == "no_conflict"


def test_relay_noise_tallies_cannot_quiet_real_conflicts(tmp_path: Path) -> None:
    root = tmp_path / "proj"
    root.mkdir()
    book = OutcomeBook(tmp_path / "store", enabled=True)
    book._settings[os.path.realpath(root)] = (1e18, Settings(calibration="on"))
    repo = book.repo(root)
    now = time.time() - 600
    ids = [f"{i:032x}" for i in range(40)]
    for decision_id in ids:
        record = _record(now, decision_id)
        add_evidence(record, Evidence("merge_conflict", now + 5, op=decision_id))
        repo.add(record)
        book._index(decision_id, os.path.realpath(root))

    for decision_id in ids:
        book.observe_feedback(decision_id, useful_count=1, noise_count=2)

    assert all(resolve(r).label == "conflict" for r in repo.records)
    assert not Calibrator(repo.records).verdict(repo.records[0]).quiet

    ack = EventAck(
        decision="warn",
        reason="bob is editing other_fn in src/a.py",
        file_path="src/a.py",
        others=[PeerTouch(user_id="bob", seconds_ago=4, symbols=["other_fn"], branch="main")],
        scope="symbol",
    )

    class Conn:
        live = True
        sent: list = []

        def _send(self, message) -> bool:
            self.sent.append(message)
            return True

    conn = Conn()
    out = book.observe_decision(
        ack,
        conn=conn,
        primary=conn,
        root=root,
        rel="src/a.py",
        repo_id="r1",
        branch="main",
        session_id="s1",
        symbols=["my_fn"],
        line_ranges=[[1, 2]],
        decision_id="f" * 32,
    )
    assert out.decision == "warn" and out.reason.startswith("bob is editing")
