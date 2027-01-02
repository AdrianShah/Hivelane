"""`hivelane order`: in which order should the room's unpushed work land?

Asks the local daemon (POST /order), which asks the relay for a landing
order of everyone's pending work in this repo (server/merge_order.py) and
turns e2e hashes back into names. Prints the order and why, or the answer
as JSON with --json.

Optionally, when the GitHub CLI (`gh`) is installed and signed in, each
member's branch is matched to an open pull request of this repo. That is a
nicety: without `gh`, offline, or with --no-prs, the order is the same and
just names branches.

Imports nothing from hivelane.cli: the CLI passes in how to reach the daemon
and how to print, so the two never import each other.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
from typing import Any, Callable, Optional

# The daemon waits up to 5 s for the relay's reply.
REQUEST_TIMEOUT = 10.0
GH_TIMEOUT = 5.0
GH_PR_LIMIT = 200

_REASONS = {
    "offline": "the daemon is not connected to the room right now",
    "uncoordinated": "this directory is not in a repo hivelane coordinates (run `hivelane up`)",
    "timeout": "the relay did not answer in time; try again",
    "not_sent": "the request could not be sent (an e2e room without its key?)",
    "rate_limited": "asked too often; try again in a couple of seconds",
    "disabled": "this relay has merge order advice turned off (HIVELANE_MERGE_ORDER=0)",
    "invalid": "the relay refused the request",
}

_SCOPE = {
    "symbol": "same definitions",
    "imports": "import blocks",
    "lines": "overlapping lines",
    "file": "same file",
    "disjoint": "different places",
}


def register(sub: Any, port_help: str, run: Callable[[argparse.Namespace], int]) -> None:
    """Add `hivelane order` to the CLI's parser; `run` (hivelane.cli.cmd_order)
    handles it."""
    order = sub.add_parser(
        "order",
        help="suggest the order to land everyone's unpushed work in, fewest conflicts first",
        description="Compare everyone's unpushed work in this repo's room (what each daemon "
        "reports: files, the definitions changed, the base lines replaced) and suggest a "
        "landing order that leaves the least to resolve when the others rebase. With the "
        "GitHub CLI installed, branches are matched to open pull requests.",
    )
    order.add_argument("--json", action="store_true", help="print the answer as JSON")
    order.add_argument("--all", action="store_true", help="every repo of the room, not just this one")
    order.add_argument("--no-prs", action="store_true", help="do not look up pull requests with `gh`")
    order.add_argument("--port", type=int, default=None, help=port_help)
    order.set_defaults(func=run)


def refusal(reply: dict[str, Any]) -> str:
    reason = str(reply.get("reason") or "")
    return "hivelane: " + _REASONS.get(reason, f"no merge order ({reason or 'no answer'})")


# --- GitHub pull requests (optional) ------------------------------------------


def open_prs(
    root: str,
    run: Callable[..., Any] = subprocess.run,
    which: Callable[[str], Optional[str]] = shutil.which,
) -> dict[str, dict[str, Any]]:
    """branch -> {number, url, title, author} of the repo's open pull
    requests, from `gh pr list`; {} without gh, outside GitHub, or on any
    failure (it never raises)."""
    if not root or which("gh") is None:
        return {}
    try:
        result = run(
            [
                "gh",
                "pr",
                "list",
                "--state",
                "open",
                "--limit",
                str(GH_PR_LIMIT),
                "--json",
                "number,headRefName,url,title,author",
            ],
            cwd=root,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=GH_TIMEOUT,
            check=False,
            env={**os.environ, "GH_PROMPT_DISABLED": "1", "NO_COLOR": "1"},
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return {}
    if getattr(result, "returncode", 1) != 0:
        return {}
    try:
        rows = json.loads(result.stdout or b"[]")
    except (ValueError, TypeError):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or not isinstance(row.get("headRefName"), str):
            continue
        author = row.get("author")
        out.setdefault(
            row["headRefName"],
            {
                "number": row.get("number"),
                "url": str(row.get("url") or ""),
                "title": str(row.get("title") or ""),
                "author": str(author.get("login") or "") if isinstance(author, dict) else "",
            },
        )
    return out


def attach_prs(answer: dict[str, Any], prs: dict[str, dict[str, Any]]) -> int:
    """Set step["pr"] for every step whose branch has an open PR; how many."""
    found = 0
    for plan in answer.get("plans") or []:
        for step in plan.get("steps") or []:
            pr = prs.get(str(step.get("branch") or ""))
            if pr is not None:
                step["pr"] = pr
                found += 1
    return found


# --- text ------------------------------------------------------------------------


def _printable(line: str) -> str:
    """line with every control, escape, bidi and other non-printable
    character turned into a space. Branches, names, paths and reasons come
    from teammates (in e2e rooms decrypted by this daemon, so the relay could
    not clean them) and must not drive the terminal they are printed to."""
    return "".join(ch if ch.isprintable() else " " for ch in line)


def _who(step: dict[str, Any], me: str) -> str:
    name = str(step.get("user_id") or "?")
    return f"{name} (you)" if name == me else name


def _branch(step: dict[str, Any]) -> str:
    branch = str(step.get("branch") or "")
    if branch.startswith("h:"):
        branch = "(encrypted branch)"
    pr = step.get("pr")
    if isinstance(pr, dict) and pr.get("number"):
        branch = f"{branch} #{pr['number']}" if branch else f"#{pr['number']}"
    return branch


def render(answer: dict[str, Any]) -> list[str]:
    """The answer as lines for a terminal."""
    me = str(answer.get("me") or "")
    lines: list[str] = []
    plans = [p for p in answer.get("plans") or [] if isinstance(p, dict)]
    for index, plan in enumerate(plans):
        if index:
            lines.append("")
        steps = [s for s in plan.get("steps") or [] if isinstance(s, dict)]
        if len(plans) > 1:
            lines.append(f"repo {plan.get('repo_id') or '(unnamed)'}:")
        lines.append(str(plan.get("summary") or ""))
        if not steps:
            continue
        width = max(len(_who(s, me)) for s in steps)
        bwidth = max(len(_branch(s)) for s in steps)
        number = 0
        for step in steps:
            ordered = int(step.get("group", -1)) >= 0
            if ordered:
                number += 1
            mark = f"{number}." if ordered else "-"
            state = "" if step.get("online", True) else " (offline)"
            lines.append(
                f"  {mark:>3} {_who(step, me):<{width}}  {_branch(step):<{bwidth}}  {step.get('reason') or ''}{state}"
            )
        pairs = [p for p in plan.get("pairs") or [] if isinstance(p, dict)]
        if pairs:
            lines.append("  overlaps:")
            for pair in pairs:
                files = [f for f in pair.get("files") or [] if isinstance(f, dict)]
                shown = []
                for overlap in files[:4]:
                    names = ", ".join(overlap.get("symbols") or [])
                    detail = _SCOPE.get(str(overlap.get("scope")), str(overlap.get("scope")))
                    shown.append(f"{overlap.get('path')} ({names + ': ' if names else ''}{detail})")
                more = f" +{len(files) - 4} more" if len(files) > 4 else ""
                lines.append(f"    {pair.get('a')} & {pair.get('b')}: {'; '.join(shown)}{more}")
        if plan.get("exact") is False:
            lines.append("  (a large group: ordered greedily, not exhaustively)")
    return [_printable(line) for line in lines]


def cmd_order(
    args: argparse.Namespace,
    *,
    call: Callable[[dict[str, Any]], dict[str, Any]],
    say: Callable[..., None],
    prs: Callable[[str], dict[str, dict[str, Any]]] = open_prs,
) -> int:
    """Run `hivelane order`. call(body) POSTs body to the daemon's /order and
    returns its answer; say(text, err=False) prints."""
    reply = call({"cwd": os.getcwd(), "all_repos": bool(args.all)})
    if not reply.get("ok"):
        say(refusal(reply), err=True)
        return 1
    if not args.no_prs and any(p.get("steps") for p in reply.get("plans") or []):
        attach_prs(reply, prs(str(reply.get("root") or "")))
    if args.json:
        print(json.dumps({k: v for k, v in reply.items() if k != "ok"}, indent=2))
        return 0
    say("\n".join(render(reply)))
    return 0
