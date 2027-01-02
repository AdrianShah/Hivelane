"""`hivelane task ...`: the room's shared task list from a shell.

People and agents create tasks, claim them under a lease, post notes and
complete them. A claimed task's files are reserved: teammates' agents are
blocked from editing them until the task is done, released, or its lease
lapses (server/tasks.py). Every command talks to the local daemon (POST
/tasks), which sends it to the room of the repo the current directory is in.

Imports nothing from hivelane.cli: the CLI passes in what this needs (how
to reach the daemon, how to print), so the two never import each other. What
a claimed task says to the agent doing it is hivelane/task_text.py's.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import time
from typing import Any, Callable

from hivelane import task_text

# How often `claim --wait` asks again while nothing is ready.
CLAIM_RETRY_SECONDS = 5.0
# The daemon waits up to 5 s for the relay's reply.
REQUEST_TIMEOUT = 10.0

_REASONS = {
    "not_found": "there is no task {id} in this room",
    "not_ready": "{id} is waiting on tasks it depends on",
    "not_landed": "{id} is waiting for finished work it depends on to land on the shared branch",
    "draft": "{id} is part of a draft plan; it can be claimed once someone starts the plan",
    "claimed": "{id} is already claimed by someone else",
    "not_claimer": "only the agent that claimed {id} can do that",
    "not_owner": "only whoever created or claimed {id} can do that",
    "closed": "{id} is already done or cancelled",
    "not_done": "{id} is not done yet, so it cannot have landed",
    "none_ready": "no task is ready to claim in this repo",
    "limit": "the room's task list is full; finish or cancel some tasks first",
    "rate_limited": "too many task changes at once; try again in a moment",
    "invalid": "the relay refused that request (is the title empty?)",
    "offline": "the daemon is not connected to the room right now",
    "uncoordinated": "this directory is not in a repo hivelane coordinates (run `hivelane up`)",
    "timeout": "the relay did not answer in time; try again",
    "not_sent": "the request could not be sent (an e2e room without its key?)",
}

_DURATION = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([smhd]?)\s*$", re.IGNORECASE)
_UNITS = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}


def duration(raw: str) -> float:
    """'90', '90s', '30m', '1.5h' -> seconds."""
    match = _DURATION.match(raw or "")
    if match is None:
        raise argparse.ArgumentTypeError(f"{raw!r} is not a duration like 90s, 30m or 2h")
    return float(match.group(1)) * _UNITS[match.group(2).lower()]


def _csv(raw: str) -> list[str]:
    return [part.strip() for part in (raw or "").split(",") if part.strip()]


def areas(raw: Any) -> list[str]:
    """Directories as people and agents write them ("api", "api/", "api/**";
    a list, or one comma-separated string) as plain names. Raises ValueError
    for anything else: an area is a prefix, so a pattern such as "a*" would
    reserve nothing while looking as if it did."""
    names = []
    for item in _csv(raw) if isinstance(raw, str) else raw or []:
        given = str(item).strip()
        name = given.rstrip("/\\*")
        if name in ("", ".") or "*" in name or given[len(name) :].startswith("*"):
            raise ValueError(f"{given!r} is not a directory to reserve; name one such as api or web/src")
        names.append(name)
    return names


def _areas(raw: str) -> list[str]:
    try:
        return areas(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


def register(sub: Any, port_help: str, run: Callable[[argparse.Namespace], int]) -> None:
    """Add `hivelane task` and its subcommands to the CLI's parser; `run`
    (hivelane.cli.cmd_task) handles them."""
    task = sub.add_parser(
        "task",
        help="the room's shared task list: add, claim, finish (claimed files are reserved)",
        description="A shared task list for the repo's room. Claiming a task reserves its "
        "files: teammates' agents are blocked from editing them until the task is done, "
        "released, or its lease runs out. Your own agents (any chat or subagent) are not.",
    )
    task.add_argument("--port", type=int, default=None, help=port_help)
    # --port after the subcommand too (`hivelane task list --port 4601`).
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--port", type=int, default=argparse.SUPPRESS, help=port_help)
    actions = task.add_subparsers(dest="task_command", metavar="COMMAND", required=True)

    add = actions.add_parser("add", parents=[common], help="create a task")
    add.add_argument("title", help="what needs doing, in one line")
    add.add_argument("--body", default="", help="more detail")
    add.add_argument(
        "--files", type=_csv, default=[], metavar="A,B", help="files the task covers (reserved while claimed)"
    )
    add.add_argument(
        "--areas",
        type=_areas,
        default=[],
        metavar="A,B",
        help="directories the task covers, for files that do not exist yet (e.g. api)",
    )
    add.add_argument(
        "--check",
        default="",
        metavar="COMMAND",
        help="a command to run before calling it done (whoever claims it is told; Hivelane never runs it)",
    )
    add.add_argument(
        "--landing",
        choices=("pr", "push"),
        default="",
        help="tasks after this one wait until its work lands on the shared branch, by pull request or by push",
    )
    add.add_argument("--after", type=_csv, default=[], metavar="T1,T2", help="tasks that must be done first")
    add.add_argument(
        "--for",
        dest="suggested_for",
        default="",
        metavar="NAME",
        help="suggest it for a teammate (`claim --next` offers it to them first)",
    )

    gh = actions.add_parser(
        "import-github",
        parents=[common],
        help="add the repo's open GitHub issues with a label as tasks (needs the gh CLI)",
    )
    gh.add_argument("--label", required=True, help="the issue label to import")
    gh.add_argument("--limit", type=int, default=30, help="at most this many issues (default 30)")

    listing = actions.add_parser("list", parents=[common], help="list open and claimed tasks")
    listing.add_argument("--all", action="store_true", help="include done and cancelled tasks")
    listing.add_argument("--mine", action="store_true", help="only tasks you claimed")
    listing.add_argument("--json", action="store_true", help="print JSON")

    show = actions.add_parser("show", parents=[common], help="show one task with its notes")
    show.add_argument("task_id", metavar="ID")
    show.add_argument("--json", action="store_true", help="print JSON")

    claim = actions.add_parser("claim", parents=[common], help="claim a task (or --next: the oldest ready one)")
    claim.add_argument("task_id", nargs="?", default="", metavar="ID")
    claim.add_argument("--next", action="store_true", help="claim the oldest task that is ready")
    claim.add_argument(
        "--wait",
        type=duration,
        default=0.0,
        metavar="DURATION",
        help="keep trying this long while nothing is ready (e.g. 10m)",
    )
    claim.add_argument(
        "--lease",
        type=duration,
        default=1800.0,
        metavar="DURATION",
        help="how long the claim lasts unless renewed (default 30m; your edits to its files renew it)",
    )

    renew = actions.add_parser("renew", parents=[common], help="extend your claim's lease")
    renew.add_argument("task_id", metavar="ID")
    renew.add_argument(
        "--lease", type=duration, default=1800.0, metavar="DURATION", help="new lease from now (default 30m)"
    )

    note = actions.add_parser("note", parents=[common], help="post a progress note on a task")
    note.add_argument("task_id", metavar="ID")
    note.add_argument("text")

    done = actions.add_parser("done", parents=[common], help="mark your claimed task done (frees its files)")
    done.add_argument("task_id", metavar="ID")
    done.add_argument("result", nargs="?", default="", help="what came of it, e.g. a PR link")
    done.add_argument(
        "--pr",
        type=int,
        default=None,
        metavar="N",
        help="its pull request (found by itself when `gh` can read the repo)",
    )

    release = actions.add_parser("release", parents=[common], help="give up your claim (the task is open again)")
    release.add_argument("task_id", metavar="ID")

    cancel = actions.add_parser("cancel", parents=[common], help="cancel a task you created or claimed")
    cancel.add_argument("task_id", metavar="ID")
    cancel.add_argument("reason", nargs="?", default="")

    task.set_defaults(func=run)


def refusal(reply: dict[str, Any], task_id: str) -> str:
    reason = str(reply.get("reason") or "error")
    text = _REASONS.get(reason, reason).format(id=task_id.upper() or "that task")
    return f"hivelane: {text}"


Listing = Callable[[], list[dict[str, Any]]]


def listing(call: Callable[[dict[str, Any]], dict[str, Any]], cwd: str) -> Listing:
    """The room's whole list, asked for only when something needs it. It adds
    detail to an answer we already have (a claim that went through, a
    refusal), so a daemon that cannot give it now leaves that answer as it is."""

    def ask() -> list[dict[str, Any]]:
        try:
            reply = call({"cwd": cwd, "op": "list", "include_closed": True})
        except Exception:
            return []
        return list(reply.get("tasks") or []) if reply.get("ok") else []

    return ask


def claim_refusal(reply: dict[str, Any], task_id: str, ask: Listing) -> str:
    """refusal(), naming what holds the task (or every task) up. Worked out
    from the list: a relay may say only that a task is not ready."""
    plain = refusal(reply, task_id)
    reason = reply.get("reason")
    if reason == "none_ready":
        why = task_text.nothing_ready(ask())
        return f"{plain}: {why}" if why else plain
    if reason in ("not_ready", "not_landed", "draft") and task_id:
        tasks = ask()
        found = find(tasks, task_id)
        why = task_text.waiting_on(found, tasks) if found else ""
        return f"hivelane: {why}" if why else plain
    return plain


def full_text(task: dict[str, Any], me: str, ask: Listing) -> str:
    """The whole task for the agent doing it; the list is fetched only when
    the task builds on others."""
    return task_text.describe(task, ask() if task.get("depends_on") else (), me)


def not_kept(asked: dict[str, Any], reply: dict[str, Any]) -> list[str]:
    """Which of the newer fields we sent are missing from the created task: a
    daemon or relay from before them drops them without a word. Areas the
    daemon refused by name (ignored_areas) are not among them."""
    task = reply["task"]
    names = ("check", "landing") if reply.get("ignored_areas") else ("areas", "check", "landing")
    return [name for name in names if asked.get(name) and not task.get(name)]


def reserves(task: dict[str, Any]) -> list[str]:
    """What claiming task reserves: its areas (as "api/"), then its files."""
    return [*task_text.area_names(task), *(task.get("files") or [])]


def find(tasks: list[dict[str, Any]], task_id: str) -> dict[str, Any] | None:
    """The task called task_id ("t3" and "3" mean T3), or None."""
    wanted = task_id.strip().upper()
    wanted = wanted if wanted.startswith("T") else f"T{wanted}"
    return next((t for t in tasks if t.get("task_id") == wanted), None)


def _printable(line: str) -> str:
    """line with every control, escape, bidi and other non-printable
    character turned into a space. Titles, bodies, notes, files and names come
    from teammates (in e2e rooms decrypted by this daemon, so the relay could
    not clean them) and must not drive the terminal they are printed to."""
    return "".join(ch if ch.isprintable() else " " for ch in str(line))


def time_left(task: dict[str, Any]) -> str:
    lease = task.get("lease_until")
    if not lease:
        return ""
    minutes = max(0, int((float(lease) - time.time()) // 60))
    return f"{minutes} min left" if minutes < 120 else f"{minutes // 60} h left"


def _landing(task: dict[str, Any]) -> str:
    """ " [not landed yet, PR #12]": how the task's work reaches the shared
    branch, or whether it has ("" when nobody tracks that)."""
    parts = []
    if task.get("landed"):
        parts.append("landed")
    elif task.get("landing"):
        parts.append("not landed yet" if task.get("status") == "done" else f"lands by {task['landing']}")
    if task_text.number(task.get("pr")):
        parts.append(f"PR #{task['pr']}")
    if task_text.number(task.get("issue")):
        parts.append(f"issue #{task['issue']}")
    return f" [{', '.join(parts)}]" if parts else ""


def task_line(task: dict[str, Any]) -> str:
    status = task.get("status", "?")
    who = " [draft]" if task.get("draft") else ""
    if status == "claimed":
        who += f" [{task.get('claimer')}, {time_left(task)}]"
    elif status == "open" and task.get("depends_on"):
        who += f" [after {', '.join(task['depends_on'])}]"
    if task.get("source") == "agent_plan":
        current = ", current step" if task.get("active") else ""
        who += f" [step of {task.get('lane') or task.get('created_by')}'s plan{current}]"
    elif status == "open" and task.get("suggested_for"):
        who += f" [for {task['suggested_for']}]"
    who += _landing(task)
    files = reserves(task)
    shown = f"  ({', '.join(files[:3])}{', …' if len(files) > 3 else ''})" if files else ""
    return _printable(f"{task.get('task_id', '?'):>4}  {status:<9} {task.get('title') or '(encrypted)'}{who}{shown}")


def _details(task: dict[str, Any]) -> list[str]:
    lines = [task_line(task)]
    if task.get("body"):
        lines.extend(f"      {_printable(line)}" for line in str(task["body"]).split("\n"))
    if task.get("check"):
        lines.extend(f"      check before done: {_printable(line)}" for line in str(task["check"]).split("\n"))
    unverified = " (from a dashboard; nobody checked the name)" if task.get("dashboard_tag") else ""
    lines.append(_printable(f"      created by {task.get('created_by')}{unverified}"))
    done_in = [part for part in task_text.where(task) if not part.startswith("PR ")]
    if done_in:
        lines.append(_printable(f"      work is on {', '.join(done_in)}"))
    for note in task.get("notes") or []:
        label = {"done": "result", "cancel": "cancelled"}.get(note.get("kind"), "note")
        lines.append(_printable(f"      {label} from {note.get('user_id')}: {note.get('text')}"))
    return lines


def cmd_task(
    args: argparse.Namespace,
    *,
    call: Callable[[dict[str, Any]], dict[str, Any]],
    say: Callable[..., None],
) -> int:
    """Run one `hivelane task` command. call(body) POSTs body to the daemon's
    /tasks and returns its answer; say(text, err=False) prints."""
    action = args.task_command
    cwd = os.getcwd()
    task_id = getattr(args, "task_id", "") or ""

    if action in ("list", "show"):
        reply = call({"cwd": cwd, "op": "list", "include_closed": action == "show" or args.all})
        if not reply.get("ok"):
            say(refusal(reply, task_id), err=True)
            return 1
        tasks = list(reply.get("tasks") or [])
        if action == "show":
            found = find(tasks, task_id)
            if found is None:
                say(refusal({"reason": "not_found"}, task_id), err=True)
                return 1
            tasks = [found]
        if getattr(args, "mine", False):
            tasks = [t for t in tasks if t.get("claimer") == reply.get("me")]
        if args.json:
            print(json.dumps(tasks[0] if action == "show" else tasks, indent=2))
            return 0
        if action == "show":
            say("\n".join(_details(tasks[0])))
            return 0
        if not tasks:
            say("hivelane: no tasks" + ("" if args.all else " open (--all shows finished ones)"))
            return 0
        say("\n".join(task_line(t) for t in tasks))
        return 0

    if action == "import-github":
        return _import_github(args, cwd, call=call, say=say)

    body: dict[str, Any] = {"cwd": cwd, "op": action, "task_id": task_id}
    if action == "add":
        body.update(
            op="create",
            title=args.title,
            body=args.body,
            files=args.files,
            depends_on=args.after,
            suggested_for=args.suggested_for,
            areas=args.areas,
            check=args.check,
            landing=args.landing,
        )
    elif action == "claim":
        if not task_id and not args.next:
            say("hivelane: name a task to claim, or use --next", err=True)
            return 2
        body.update(next=bool(args.next and not task_id), lease_seconds=args.lease)
    elif action == "renew":
        body.update(lease_seconds=args.lease)
    elif action == "note":
        body.update(text=args.text)
    elif action == "done":
        body.update(text=args.result)
        if args.pr is not None:
            body.update(pr=args.pr)
    elif action == "cancel":
        body.update(text=args.reason)

    deadline = time.monotonic() + (args.wait if action == "claim" else 0.0)
    announced = False
    while True:
        reply = call(body)
        retry = action == "claim" and reply.get("reason") in (
            "none_ready",
            "not_ready",
            "not_landed",
            "draft",
            "claimed",
        )
        if reply.get("ok") or not retry or time.monotonic() >= deadline:
            break
        if not announced:
            say("hivelane: nothing ready yet, waiting…")
            announced = True
        time.sleep(min(CLAIM_RETRY_SECONDS, max(0.0, deadline - time.monotonic())))

    ask = listing(call, cwd)
    if not reply.get("ok"):
        say(claim_refusal(reply, task_id, ask) if action == "claim" else refusal(reply, task_id), err=True)
        return 1
    task = reply.get("task") or {}
    tid = task.get("task_id", task_id.upper())
    if action == "add":
        say(_printable(f"hivelane: created {tid}: {task.get('title') or args.title}"))
        if reply.get("ignored_files"):
            say(f"hivelane: not reserving ignored files: {', '.join(reply['ignored_files'])}", err=True)
        if reply.get("ignored_areas"):
            say(
                _printable(
                    f"hivelane: cannot reserve as an area: {', '.join(reply['ignored_areas'])} "
                    "(name a directory inside the repo that is not ignored)"
                ),
                err=True,
            )
        lost = not_kept(body, reply)
        if lost:
            say(
                f"hivelane: the daemon or relay is too old for {', '.join(lost)}; the task was created without",
                err=True,
            )
    elif action == "claim":
        reserved = task_text.reserved(task)
        reserved = f"; reserved for you: {reserved}" if reserved else ""
        say(_printable(f"hivelane: claimed {tid}: {task.get('title') or ''} ({time_left(task)}{reserved})"))
        # An agent often claims from a shell: this output is all it gets.
        say(full_text(task, str(reply.get("me") or ""), ask))
    elif action == "renew":
        say(f"hivelane: renewed {tid} ({time_left(task)})")
    elif action == "note":
        say(f"hivelane: noted on {tid}")
    elif action == "done":
        say(f"hivelane: {tid} is done; its files are free")
        if reply.get("landing_note"):
            say(_printable(f"hivelane: {reply['landing_note']}"))
    elif action == "release":
        say(f"hivelane: released {tid}; it is open again")
    elif action == "cancel":
        say(f"hivelane: cancelled {tid}")
    return 0


GH_TIMEOUT = 30.0


def _import_github(
    args: argparse.Namespace,
    cwd: str,
    *,
    call: Callable[[dict[str, Any]], dict[str, Any]],
    say: Callable[..., None],
) -> int:
    """Open issues labelled args.label (from `gh issue list`) become tasks
    titled "#123 <issue title>". An issue that already has a task, open or
    finished, by that title prefix is skipped, so running it again only adds
    new issues."""
    gh = shutil.which("gh")
    if gh is None:
        say("hivelane: import-github needs the GitHub CLI (gh), signed in with `gh auth login`", err=True)
        return 1
    command = [
        gh,
        "issue",
        "list",
        "--label",
        args.label,
        "--state",
        "open",
        "--limit",
        str(max(1, min(args.limit, 200))),
        "--json",
        "number,title,body,url",
    ]
    try:
        out = subprocess.run(command, cwd=cwd, capture_output=True, text=True, timeout=GH_TIMEOUT, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        say(f"hivelane: gh failed: {exc}", err=True)
        return 1
    if out.returncode != 0:
        say(f"hivelane: gh failed: {(out.stderr or out.stdout or '').strip()[:300]}", err=True)
        return 1
    try:
        issues = json.loads(out.stdout or "[]")
    except ValueError:
        say("hivelane: gh printed something that is not JSON", err=True)
        return 1
    listed = call({"cwd": cwd, "op": "list", "include_closed": True})
    if not listed.get("ok"):
        say(refusal(listed, ""), err=True)
        return 1
    titles = [str(t.get("title") or "") for t in listed.get("tasks") or []]
    # Issues the GitHub mirror made from tasks are not new work.
    mirrored = {t.get("issue") for t in listed.get("tasks") or [] if t.get("issue")}
    added = skipped = 0
    for issue in issues if isinstance(issues, list) else []:
        if not isinstance(issue, dict) or issue.get("number") is None:
            continue
        prefix = f"#{issue['number']} "
        if issue["number"] in mirrored or any(title.startswith(prefix) for title in titles):
            skipped += 1
            continue
        parts = (str(issue.get("url") or ""), str(issue.get("body") or "")[:1500])
        reply = call(
            {
                "cwd": cwd,
                "op": "create",
                "title": prefix + str(issue.get("title") or "").strip(),
                "body": "\n\n".join(part for part in parts if part),
            }
        )
        if not reply.get("ok"):
            say(refusal(reply, ""), err=True)
            return 1
        added += 1
        say(f"hivelane: created {(reply.get('task') or {}).get('task_id', '?')}: {prefix}{issue.get('title')}")
    tail = f" ({skipped} already on the list)" if skipped else ""
    say(f"hivelane: imported {added} issue{'' if added == 1 else 's'} labelled {args.label}{tail}")
    return 0
