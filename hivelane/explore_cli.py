"""`hivelane explore ...`: shared exploration memory from a shell.

    hivelane explore share --area server/auth "Session tokens live in ..."
    hivelane explore show

`share` publishes a short summary of an area an agent explored, so
teammates' agents that start reading there get it as context instead of
re-reading everything; `show` lists what teammates' agents read and
summarised in this repo, and what the notes saved (hivelane/exploration.py).
Both talk to the local daemon (POST /exploration).

Imports nothing from hivelane.cli: the CLI passes in what this needs.
"""

from __future__ import annotations

import argparse
import json
import os
from typing import Any, Callable

REQUEST_TIMEOUT = 5.0

_REASONS = {
    "uncoordinated": "this directory is not in a repo hivelane coordinates (run `hivelane up`)",
    "off": "shared exploration is off for this repo (`exploration` in .hivelane.toml)",
    "too_short": "the summary is too short to help anyone; say what is where and how it fits",
}


def _csv(raw: str) -> list[str]:
    return [part.strip() for part in (raw or "").split(",") if part.strip()]


def register(sub: Any, port_help: str, run: Callable[[argparse.Namespace], int]) -> None:
    explore = sub.add_parser(
        "explore",
        help="shared exploration memory: share what your agent learned about an area, see teammates'",
        description="Agents in a room record what they read; when one starts reading where a teammate's "
        "agent already did, it gets a short note instead of re-reading everything. `share` adds a summary.",
    )
    explore.add_argument("--port", type=int, default=None, help=port_help)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--port", type=int, default=argparse.SUPPRESS, help=port_help)
    actions = explore.add_subparsers(dest="explore_command", metavar="COMMAND", required=True)

    share = actions.add_parser("share", parents=[common], help="publish a short summary of an explored area")
    share.add_argument("text", help="the summary: what lives where, how it fits, what to watch out for")
    share.add_argument("--area", default="", metavar="DIR", help="the directory (or file) it covers (default: here)")
    share.add_argument("--files", type=_csv, default=[], metavar="A,B", help="the key files it is about")

    show = actions.add_parser("show", parents=[common], help="what teammates' agents explored here, and what it saved")
    show.add_argument("--json", action="store_true", help="print the daemon's answer as JSON")
    explore.set_defaults(func=run)


def refusal(reply: dict[str, Any]) -> str:
    reason = str(reply.get("reason") or "")
    return "hivelane: " + _REASONS.get(reason, f"could not do that ({reason or 'no answer'})")


def stats_line(stats: Any) -> str:
    """One line of the value counters, as `hivelane status` prints it."""
    if not isinstance(stats, dict):
        return ""
    avoided = int(stats.get("reads_avoided") or 0)
    tokens = int(stats.get("tokens_saved") or 0)
    notes = int(stats.get("notes") or 0)
    dupes = int(stats.get("duplicate_reads") or 0)
    parts = [
        f"{notes} note{'s' if notes != 1 else ''} to your agents",
        f"~{avoided} re-read{'s' if avoided != 1 else ''} avoided (~{tokens:,} tokens, net of the notes)",
        f"{dupes} duplicate read{'s' if dupes != 1 else ''} seen",
    ]
    team = stats.get("team_reads_avoided")
    if isinstance(team, int) and team > avoided:
        parts.append(f"room total ~{team} avoided")
    return "; ".join(parts)


def cmd_explore(
    args: argparse.Namespace,
    *,
    call: Callable[[dict[str, Any]], dict[str, Any]],
    say: Callable[..., None],
) -> int:
    cwd = os.getcwd()
    if args.explore_command == "share":
        area = args.area or "."
        reply = call(
            {"cwd": cwd, "op": "share", "area": area, "text": args.text, "files": args.files, "agent": "unknown"}
        )
        if not reply.get("ok"):
            say(refusal(reply), err=True)
            return 1
        where = f"{reply.get('area')}/" if reply.get("area") else "the repo root"
        if reply.get("shared"):
            say(f"hivelane: shared your summary of {where} with the room")
        else:
            say(f"hivelane: kept your summary of {where} on this machine (exploration = {reply.get('mode')!r})")
        return 0
    reply = call({"cwd": cwd, "op": "show"})
    if not reply.get("ok"):
        say(refusal(reply), err=True)
        return 1
    if getattr(args, "json", False):
        print(json.dumps(reply, indent=2))
        return 0
    say(f"hivelane: shared exploration is {reply.get('mode')!r} here; {stats_line(reply.get('stats'))}")
    teammates = reply.get("teammates") or []
    if not teammates:
        say("  no teammate has explored this repo in the last hour")
    for mate in teammates:
        areas = mate.get("areas") or {}
        top = sorted(areas.items(), key=lambda item: -item[1])[:5]
        listed = ", ".join(f"{area or '.'}/ ({count})" for area, count in top)
        say(f"  {mate.get('user_id')} ({mate.get('agent')}), {mate.get('ago')}: {listed or 'no reads'}")
        for summary in mate.get("summaries") or []:
            say(f"    {summary.get('area') or '.'}/: {summary.get('text')}")
    return 0
