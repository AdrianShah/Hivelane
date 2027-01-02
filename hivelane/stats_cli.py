"""`hivelane stats` and `hivelane feedback`: what the warnings were worth. The
ledger and its wording are hivelane/outcomes_cli.py's; this parses the
arguments and finds the repo.
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any, Optional

from hivelane.cli_common import ConfigError, project_root, resolve_port, say


def _stats_root(raw: Optional[str]) -> Optional[Path]:
    try:
        return project_root(raw)
    except ConfigError:
        return None


def cmd_stats(args: argparse.Namespace) -> int:
    """`hivelane stats`: warnings issued, collisions likely prevented, false
    alarms (hivelane/outcomes_cli.py, docs/outcomes.md)."""
    from hivelane import outcomes_cli

    root = None if args.all else _stats_root(args.root)
    export = Path(args.export).expanduser().resolve() if args.export else None
    return outcomes_cli.stats(
        root,
        all_repos=args.all or root is None,
        as_json=args.json,
        calibration=args.calibration,
        recent=args.recent,
        export=export,
        say=say,
    )


def cmd_feedback(args: argparse.Namespace) -> int:
    from hivelane import outcomes_cli

    root = _stats_root(args.root) if args.root else None
    return outcomes_cli.feedback(args.ref, args.verdict == "useful", root, resolve_port(args.port), say=say)


def register(sub: Any, port_help: str, root_help: str) -> None:
    """Add `hivelane stats` and `hivelane feedback` to the CLI's parser."""
    stats_cmd = sub.add_parser(
        "stats",
        help="warnings issued, collisions likely prevented and false alarms, from real outcomes",
        description="The outcome ledger for this repo (or every repo with --all): each warn/block your "
        "agents received, labelled later from merge conflicts, landed upstream changes and votes. "
        "Definitions: docs/outcomes.md.",
    )
    stats_cmd.add_argument("--root", default=None, metavar="PATH", help=root_help)
    stats_cmd.add_argument("--all", action="store_true", help="every repo with records")
    stats_cmd.add_argument("--json", action="store_true", help="machine-readable output")
    stats_cmd.add_argument(
        "--calibration", action="store_true", help="show each warn class and whether calibration quiets it"
    )
    stats_cmd.add_argument(
        "--recent", type=int, default=0, metavar="N", help="list the N most recent decisions with their ids"
    )
    stats_cmd.add_argument(
        "--export",
        default=None,
        metavar="DIR",
        help="write labelled decisions, anonymized, as benchmarks/sessions/*.json files to DIR",
    )
    stats_cmd.set_defaults(func=cmd_stats)

    feedback_cmd = sub.add_parser("feedback", help="vote on a recorded warning: was it useful or noise?")
    feedback_cmd.add_argument("ref", help="the decision's id from `hivelane stats --recent`")
    feedback_cmd.add_argument("verdict", choices=("useful", "noise"))
    feedback_cmd.add_argument("--root", default=None, metavar="PATH", help=root_help)
    feedback_cmd.add_argument("--port", type=int, default=None, help=port_help)
    feedback_cmd.set_defaults(func=cmd_feedback)
