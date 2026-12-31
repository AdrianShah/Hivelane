"""`hivelane landing`: which finished tasks have not reached the shared branch.

`status` (the default) prints how this repo lands work and what each finished
task still waits for: a commit, a push, a pull request, checks, a review or the
merge. `mark ID` says by hand that a task landed, for when GitHub cannot be
reached. Both ask the local daemon (POST /landing, hivelane/landing.py).

Imports nothing from hivelane.cli: the CLI passes in how to reach the daemon
and how to print, so the two never import each other.
"""

from __future__ import annotations

import argparse
import json
import os
from typing import Any, Callable

# The daemon may ask GitHub about several pull requests first.
REQUEST_TIMEOUT = 45.0

_WAITS = {
    "commit": "waits for a commit",
    "push": "waits for a push",
    "pull_request": "waits for a pull request",
    "checks": "waits for checks",
    "review": "waits for a review",
    "merge": "waits for the merge",
    "unknown": "unknown",
    "": "landed; the list catches up in a moment",
}

_REASONS = {
    "offline": "the daemon is not connected to the room right now",
    "uncoordinated": "this directory is not in a git repo hivelane coordinates (run `hivelane up`)",
    "timeout": "the relay did not answer in time; try again",
    "not_sent": "the request could not be sent (an e2e room without its key?)",
    "rate_limited": "too many task changes at once; try again in a moment",
    "not_found": "there is no task {id} in this room",
    "not_done": "{id} is not done yet, so it cannot have landed",
    "closed": "{id} was cancelled",
    "not_owner": "only whoever finished or created {id} can say that it landed",
    "not_tracked": "{id} does not track landing; being done is enough",
    "pr_open": "GitHub says pull request #{pr} of {id} is not merged, so its code is not there yet "
    "(--force marks it anyway)",
    "unavailable": "the daemon cannot track landing; update hivelane and restart it",
}


def register(sub: Any, port_help: str, run: Callable[[argparse.Namespace], int]) -> None:
    """Add `hivelane landing` to the CLI's parser; `run`
    (hivelane.cli.cmd_landing) handles it."""
    landing = sub.add_parser(
        "landing",
        help="finished tasks whose code is not on the shared branch yet, and what they wait for",
        description="A task that tracks its landing opens the tasks after it only once its code is on "
        "the shared branch. This shows how the repo lands work and what each finished task waits for.",
    )
    landing.add_argument("--port", type=int, default=None, help=port_help)
    landing.add_argument("--json", action="store_true", help="print JSON")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--port", type=int, default=argparse.SUPPRESS, help=port_help)
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="print JSON")
    actions = landing.add_subparsers(dest="landing_command", metavar="COMMAND")
    actions.add_parser("status", parents=[common], help="what each finished task waits for (the default)")
    mark = actions.add_parser(
        "mark",
        parents=[common],
        help="say by hand that a task landed (when GitHub cannot be reached)",
    )
    mark.add_argument("task_id", metavar="ID")
    mark.add_argument("--undo", action="store_true", help="take it back: the task has not landed")
    mark.add_argument("--force", action="store_true", help="even though its pull request is not merged")
    landing.set_defaults(func=run)


def _printable(line: str) -> str:
    """line without control, escape or bidi characters: titles, names and
    branches come from teammates and must not drive the terminal."""
    return "".join(ch if ch.isprintable() else " " for ch in line)


def refusal(reply: dict[str, Any], task_id: str = "") -> str:
    reason = str(reply.get("reason") or "no answer")
    return "hivelane: " + _REASONS.get(reason, reason).format(id=task_id.upper() or "that task", pr=reply.get("pr"))


def render(reply: dict[str, Any]) -> list[str]:
    way = "direct pushes" if reply.get("landing") == "push" else "pull requests"
    branch = f" into {reply['branch']}" if reply.get("branch") else ""
    lines = [f"Work lands through {way}{branch}. {reply.get('reason') or ''}".rstrip()]
    tasks = reply.get("tasks") or []
    if not tasks:
        lines.append("No finished task is waiting to land.")
    for task in tasks:
        pr = f"  #{task['pr']}" if task.get("pr") else ""
        who = f"{task.get('claimer') or '?'}{' (you)' if task.get('mine') else ''}"
        lines.append(f"{task.get('task_id', '?'):>4}  {task.get('title') or '(encrypted)'} [{who}]{pr}")
        state = _WAITS.get(str(task.get("waits_for") or ""), "unknown")
        lines.append(f"      {state}{': ' + task['detail'] if task.get('detail') else ''}")
        if task.get("holds_up"):
            lines.append(f"      holding up {', '.join(task['holds_up'])}")
    return [_printable(line) for line in lines]


def cmd_landing(
    args: argparse.Namespace,
    *,
    call: Callable[[dict[str, Any]], dict[str, Any]],
    say: Callable[..., None],
) -> int:
    """Run one `hivelane landing` command. call(body) POSTs body to the
    daemon's /landing; say(text, err=False) prints."""
    marking = args.landing_command == "mark"
    task_id = args.task_id if marking else ""
    body: dict[str, Any] = {"cwd": os.getcwd(), "op": args.landing_command or "status"}
    if marking:
        body.update(task_id=task_id, landed=not args.undo, force=bool(args.force))
    reply = call(body)
    if not reply.get("ok"):
        say(refusal(reply, task_id), err=True)
        return 1
    if args.json:
        print(json.dumps({k: v for k, v in reply.items() if k != "ok"}, indent=2))
        return 0
    if marking:
        tid = (reply.get("task") or {}).get("task_id") or task_id.upper()
        said = (
            "has not landed; tasks after it wait again"
            if args.undo
            else "is marked as landed; tasks after it can start"
        )
        say(_printable(f"hivelane: {tid} {said}"))
        return 0
    say("\n".join(render(reply)))
    return 0
