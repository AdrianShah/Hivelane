"""`hivelane doctor`: run the checks (hivelane/doctor.py) and print them."""

from __future__ import annotations

import argparse
from typing import Any

from hivelane.cli_common import mark, resolve_port, say


def cmd_doctor(args: argparse.Namespace) -> int:
    from hivelane import doctor

    port = resolve_port(args.port)
    checks = doctor.run_doctor_checks(args.root, port)
    say("Hivelane doctor")
    width = max(len(c.label) for c in checks)
    for check in checks:
        line = f"  {mark(check.status)} {check.label.ljust(width)}"
        if check.detail:
            line += f"  {check.detail}"
        say(line.rstrip())
        if check.failed and check.fix:
            say(f"      fix: {check.fix}")
    for check in checks:
        if check.status == "warn" and check.fix:
            say(f"      note: {check.fix}")
    failed = sum(1 for c in checks if c.failed)
    say()
    if failed:
        say(f"{failed} check{'s' if failed != 1 else ''} failed.")
        return 1
    say("All checks passed.")
    return 0


def register(sub: Any, port_help: str, root_help: str) -> None:
    """Add `hivelane doctor` to the CLI's parser."""
    doctor = sub.add_parser("doctor", help="check the setup and say how to fix what is wrong")
    doctor.add_argument("--root", default=None, metavar="PATH", help=root_help)
    doctor.add_argument("--port", type=int, default=None, help=port_help)
    doctor.set_defaults(func=cmd_doctor)
