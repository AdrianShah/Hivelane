"""`hivelane stats` and `hivelane feedback`: the outcome ledger, calibration
table and anonymized export (hivelane/outcomes.py, docs/outcomes.md).

Reads the daemon's store files directly, so it works with the daemon down;
a vote goes through the daemon when it runs (so the room's tally hears it
too) and straight into the store otherwise.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Callable, Optional

from hivelane import outcomes

Say = Callable[[str], None]

ROWS = (
    ("likely_prevented", "likely prevented", "labelled conflict, and the agent held off"),
    ("conflicts_anyway", "conflicts anyway", "labelled conflict, but the agent edited the file anyway"),
    ("false_alarms", "false alarms", "labelled no_conflict"),
    ("unlabelled", "unlabelled", "no merge, pull or vote yet (or none within 7 days)"),
)


def _repos(root: Optional[Path], all_repos: bool, directory: Optional[Path] = None) -> list[outcomes.RepoOutcomes]:
    if all_repos or root is None:
        return [r for r in outcomes.all_repos(directory) if r.records]
    return [outcomes.load_repo(os.path.realpath(str(root)), directory)]


def _when(t: float) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(t)) if t else "-"


def render_ledger(repo: outcomes.RepoOutcomes, mode: str, say: Say, now: Optional[float] = None) -> dict[str, Any]:
    counts = outcomes.ledger(repo.records, now)
    say(f"{repo.root} (calibration: {mode})")
    if not repo.records:
        say("  no warnings or blocks recorded yet")
        return counts
    say(f"  since {_when(counts['since'])}: {counts['warnings']} warnings, {counts['blocks']} blocks")
    for key, label, meaning in ROWS:
        extra = ""
        if key == "false_alarms" and counts["false_alarms"]:
            extra = f" ({counts['false_alarms_voted']} voted noise)"
        say(f"  {label:18} {counts[key]:5}  {meaning}{extra}")
    if counts["quieted"]:
        say(f"  {'quieted':18} {counts['quieted']:5}  warnings calibration turned into allow")
    if counts["by_scope"]:
        parts = [
            f"{row['scope']} {row['issued']} ({row['conflicts']} conflict, {row['false_alarms']} false alarm)"
            for row in counts["by_scope"]
        ]
        say("  by scope: " + "; ".join(parts))
    return counts


def render_calibration(repo: outcomes.RepoOutcomes, min_samples: float, say: Say) -> list[dict[str, Any]]:
    table = outcomes.Calibrator(repo.records, min_samples=min_samples).table()
    say(
        f"  calibration classes (quiet needs >= {max(outcomes.MIN_SAMPLES_FLOOR, min_samples):g} labelled, "
        f"conflict rate <= {outcomes.HARM_CEILING:.0%} at 95%, no conflict in "
        f"{outcomes.REARM_SECONDS // 86400} days; blocks never):"
    )
    if not table:
        say("    none yet (only warnings without a shared definition count)")
    for row in table:
        say(
            f"    {row['class']:40} issued {row['issued']:4}  conflicts {row['conflicts']:3}  "
            f"false alarms {row['false_alarms']:3}  -> {'QUIET' if row['quiet'] else 'shown'} ({row['why']})"
        )
    return table


def render_recent(repo: outcomes.RepoOutcomes, count: int, say: Say, now: Optional[float] = None) -> None:
    say("  recent (vote with `hivelane feedback <id> useful|noise`):")
    for record in list(reversed(repo.records))[:count]:
        label = outcomes.resolve(record, now)
        peers = ", ".join(p.user_id for p in record.peers) or "?"
        tag = f" [{record.calibrated}]" if record.calibrated else ""
        say(
            f"    {record.short_id}  {time.strftime('%m-%d %H:%M', time.localtime(record.t))}  "
            f"{record.decision:5} {record.scope:7} {record.rel} ({peers}) -> {label.label}: {label.reason}{tag}"
        )


def stats(
    root: Optional[Path],
    *,
    all_repos: bool = False,
    as_json: bool = False,
    calibration: bool = False,
    recent: int = 0,
    export: Optional[Path] = None,
    say: Say = print,
    directory: Optional[Path] = None,
) -> int:
    from hivelane.outcome_book import settings_for

    repos = _repos(root, all_repos, directory)
    if not repos:
        say("hivelane: no outcome records yet (they start with the first warning or block)")
        return 0
    report: list[dict[str, Any]] = []
    for repo in repos:
        settings = settings_for(Path(repo.root))
        sink: Say = (lambda _t: None) if as_json else say
        entry: dict[str, Any] = {"root": repo.root, "calibration": settings.calibration}
        entry["ledger"] = render_ledger(repo, settings.calibration, sink)
        if calibration:
            entry["classes"] = render_calibration(repo, settings.min_samples, sink)
        if recent:
            render_recent(repo, recent, sink)
        if export is not None:
            entry["export"] = outcomes.export_sessions(repo.records, export)
            sink(
                f"  exported {entry['export']['written']} labelled session(s) to {export} "
                f"(skipped {entry['export']['skipped_unlabelled']} unlabelled, "
                f"{entry['export']['skipped_scope']} not replayable); paths, symbols and branches are "
                "keyed hashes, names are peer1/peer2/me. Review before sharing."
            )
        report.append(entry)
    if as_json:
        say(json.dumps(report, indent=1))
    return 0


def feedback(
    ref: str, useful: bool, root: Optional[Path], port: int, say: Say = print, directory: Optional[Path] = None
) -> int:
    """Vote through the daemon, or straight into the store when it is down."""
    from hivelane.mcp_server import DaemonClient, DaemonDown

    verdict = "useful" if useful else "noise"
    try:
        answer = DaemonClient(port, timeout=3.0).outcome_feedback(ref, useful, str(root) if root else "")
    except DaemonDown:
        answer = None
    if answer is None:
        for repo in _repos(root, root is None, directory):
            record = repo.find(ref)
            if record is None:
                continue
            outcomes.add_evidence(record, outcomes.Evidence("feedback", time.time(), useful=useful, source="cli"))
            outcomes.save_repo(repo, directory)
            say(f"hivelane: marked {record.short_id} ({record.rel}) {verdict} (daemon not running: local only)")
            return 0
        answer = {"found": False}
    if not answer.get("found"):
        say(f"hivelane: no recorded warning or block {ref!r}; `hivelane stats --recent 20` lists them")
        return 1
    room = " and told the room" if answer.get("sent_to_room") else ""
    say(f"hivelane: marked {answer.get('id')} ({answer.get('file')}) {verdict}{room}")
    return 0
