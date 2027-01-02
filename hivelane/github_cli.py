"""`hivelane github mirror ...`: the room's tasks as GitHub issues.

The local daemon does the work through the person's own `gh` login
(hivelane/github_mirror.py). This is where the person decides: `on` looks at
the repo, says who will be able to read the plan, and needs them at a terminal
typing a code, the way `hivelane trust` does, because it publishes teammates'
words under their name. The choice is written to the personal config here; the
daemon only ever reads it.

Imports nothing from hivelane.cli: the CLI passes in what this needs.
"""

from __future__ import annotations

import argparse
import json
import os
import time
from typing import Any, Callable

from hivelane.negotiate_cli import confirm_by_person, is_terminal

# Checking a repo takes a handful of `gh` calls, and `sync` waits for a while.
REQUEST_TIMEOUT = 120.0

Call = Callable[[dict[str, Any]], dict[str, Any]]
Say = Callable[..., None]

_REASONS = {
    "uncoordinated": "this directory is not in a repo hivelane coordinates (run `hivelane up`)",
    "no_remote": "this directory is not the root repo of a GitHub remote hivelane knows",
    "encrypted": "this room is end-to-end encrypted. Issues would put its plan on GitHub in plain "
    "text, so it cannot be mirrored",
    "off": "the GitHub mirror is off for this repo (`hivelane github mirror on`)",
    "unavailable": "the running daemon is too old for this; run `hivelane down` and `hivelane up`",
}

_WHO_READS = {
    "public": "{repo} is PUBLIC. Turning this on makes this room's plan public: anyone on the "
    "internet can read it, search engines included",
    "internal": "{repo} is internal: everyone in the organisation's enterprise can read what is mirrored",
    "private": "{repo} is private: everyone with access to it can read what is mirrored",
}


def register(sub: Any, port_help: str, run: Callable[[argparse.Namespace], int]) -> None:
    """Add `hivelane github` to the CLI's parser; `run`
    (hivelane.cli.cmd_github) handles it."""
    github = sub.add_parser("github", help="show the room's tasks as GitHub issues")
    kinds = github.add_subparsers(dest="github_command", metavar="COMMAND", required=True)
    mirror = kinds.add_parser(
        "mirror",
        help="mirror this room's tasks to labelled issues, one way, through your own gh login",
        description="Keep one GitHub issue per task: title, description, areas, status and pull "
        "request. One way only; Hivelane stays the source of truth. One machine per repo does "
        "it, with the GitHub CLI (gh) signed in. `on` needs you at a terminal; on a public "
        "repo it makes the plan public. Encrypted rooms are never mirrored.",
    )
    mirror.add_argument(
        "action", choices=("on", "off", "status", "sync"), help="turn it on or off, look, or publish now"
    )
    mirror.add_argument(
        "--take-over", action="store_true", help="with `on`: replace the machine that mirrors this repo now"
    )
    mirror.add_argument("--json", action="store_true", help="with `status`: print JSON")
    mirror.add_argument("--port", type=int, default=None, help=port_help)
    mirror.set_defaults(func=run)


def _printable(text: Any) -> str:
    """Safe to print: names and messages here come from GitHub and gh."""
    return "".join(ch if ch.isprintable() else " " for ch in str(text or ""))[:400]


def refusal(reply: dict[str, Any]) -> str:
    reason = str(reply.get("reason") or "")
    detail = _printable(reply.get("detail"))
    return "hivelane: " + (detail or _REASONS.get(reason, f"that did not work ({reason or 'no answer'})"))


def cmd_github(args: argparse.Namespace, *, call: Call, say: Say) -> int:
    """Run one `hivelane github mirror` command. call(body) POSTs body to the
    daemon's /github and returns its answer; say(text, err=False) prints."""
    cwd = os.getcwd()
    if args.take_over and args.action != "on":
        say("hivelane: --take-over goes with `hivelane github mirror on`", err=True)
        return 2
    if args.action == "on":
        return _on(cwd, args.take_over, call=call, say=say)
    if args.action == "off":
        return _off(cwd, call=call, say=say)
    reply = call({"cwd": cwd, "op": args.action})
    if args.action == "status" and args.json:
        print(json.dumps(reply, indent=2))
        return 0 if reply.get("ok") else 1
    if not reply.get("ok"):
        say(refusal(reply), err=True)
        return 1
    return _report(reply, say)


def _on(cwd: str, take_over: bool, *, call: Call, say: Say) -> int:
    from hivelane import github_mirror

    if not is_terminal():
        say(
            "hivelane: mirroring publishes your team's tasks with your GitHub login, so it needs you "
            "at a terminal; run `hivelane github mirror on` yourself, not through an agent",
            err=True,
        )
        return 1
    found = call({"cwd": cwd, "op": "check"})
    if not found.get("ok"):
        say(refusal(found), err=True)
        return 1
    repo, visibility = _printable(found.get("repo")), str(found.get("visibility") or "public")
    if found.get("held") and not take_over:
        holder = _printable(found.get("holder"))
        who = f"{holder}'s" if holder else "another"
        say(
            f"hivelane: {who} machine already mirrors "
            f"{repo}, and two would make every issue twice. If that one no longer runs: "
            "`hivelane github mirror on --take-over`",
            err=True,
        )
        return 1
    say(f"hivelane: {_WHO_READS.get(visibility, _WHO_READS['public']).format(repo=repo)}.")
    say(
        "  Published, as issues opened by " + _printable(found.get("login")) + ": the title, description, "
        "areas, status and pull request\n  of every task on the room's list, now and later, whoever adds "
        "it (dashboard viewers too).\n"
        "  Not published: drafts, agents' own plan steps, names, notes, files, prompts. Secrets and\n"
        "  invite links are removed where they are recognised.\n"
        "  Turning it off later leaves the issues where they are."
    )
    what = f"making this plan public on {repo}" if visibility == "public" else f"mirroring this room's tasks to {repo}"
    if not confirm_by_person(what, say):
        return 1
    key = str(found.get("key") or "")
    github_mirror.turn_on(key, github_mirror.Setting(str(found["repo"]), int(found["id"]), visibility))
    reply = call({"cwd": cwd, "op": "sync", "take_over": take_over})
    if reply.get("held"):
        # Someone else was a moment faster. Left on, this machine would start
        # writing by itself the day the other one stops.
        github_mirror.turn_off(key.rsplit("|", 1)[-1])
        say(f"hivelane: not turned on: {_printable(reply.get('problem'))}", err=True)
        return 1
    if not reply.get("ok"):
        say(
            f"hivelane: the mirror is on, but could not start yet: {refusal(reply).removeprefix('hivelane: ')}",
            err=True,
        )
        return 1
    return _report(reply, say)


def _off(cwd: str, *, call: Call, say: Say) -> int:
    from hivelane import github_mirror
    from hivelane.repos import repo_id_for, repo_root

    # The choice first, without the daemon: whatever else fails, it is off.
    repo_id = repo_id_for(repo_root(cwd))
    was_on = bool(repo_id) and github_mirror.turn_off(repo_id)
    try:
        reply = call({"cwd": cwd, "op": "off"})
    except Exception as exc:  # noqa: BLE001 - no daemon: off all the same
        reply = {"ok": False, "detail": str(exc)}
    if not was_on and not reply.get("released"):
        say("hivelane: the GitHub mirror was not on for this repo")
        return 0
    say("hivelane: the GitHub mirror is off; the issues stay as they are")
    if not reply.get("released"):
        why = _printable(reply.get("detail"))
        say(
            f"hivelane: the `{github_mirror.LOCK_LABEL}` label may still be on the repo"
            + (f" ({why})" if why else "")
            + "; delete it there, or the next machine needs `on --take-over`",
            err=True,
        )
    return 0


def _report(reply: dict[str, Any], say: Say) -> int:
    if not reply.get("on"):
        say(
            "hivelane: the GitHub mirror is off for this repo"
            + (" (this room is encrypted, so it cannot be turned on)" if reply.get("encrypted") else "")
        )
        return 0
    repo = _printable(reply.get("repo"))
    say(f"hivelane: mirroring this room's tasks to {repo} ({_printable(reply.get('visibility'))})")
    counts = [f"{int(reply.get('mirrored') or 0)} issues made here"]
    if reply.get("imported"):
        counts.append(f"{int(reply['imported'])} existing issues followed")
    if reply.get("waiting"):
        counts.append(f"{int(reply['waiting'])} still to publish")
    if reply.get("synced_at"):
        counts.append(f"last looked {max(0, int(time.time() - float(reply['synced_at'])))} s ago")
    say("  " + ", ".join(counts))
    if reply.get("problem"):
        wait = int(reply.get("retry_in") or 0)
        say(
            f"  not publishing now: {_printable(reply['problem'])}" + (f" (tries again in {wait} s)" if wait else ""),
            err=True,
        )
        return 1
    return 0
