"""`hivelane autopilot on | off | status | approve [ID]`: a person decides
which plan their agents may work through on their own.

`on` and `approve` print the whole text being approved, then ask for a code
at a terminal, the way `hivelane trust` does (hivelane/negotiate_cli.py). The
digests that are stored come from the same objects that were printed: nothing
is fetched again in between, and text that cannot be shown faithfully (hidden
characters, or an encrypted task this machine cannot open) is refused rather
than approved unseen. `off` and `status` need no terminal.

Nothing here is reachable through the MCP server, a hook or the daemon.
Imports nothing from hivelane.cli: the CLI passes in what this needs.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import sys
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

from hivelane import autopilot_approval as approval
from hivelane import config, negotiate_cli, plan_digest, trust

# The daemon waits up to 5 s for the relay's reply.
REQUEST_TIMEOUT = 10.0

Call = Callable[[str, dict[str, Any]], dict[str, Any]]
Say = Callable[..., None]

# Set by agents in the shells they run commands in. Some give those shells a
# terminal (Codex, Gemini CLI), so a TTY alone does not mean a person. An
# agent can unset these; it then has to work around a refusal it was given.
AGENT_ENV = ("AI_AGENT", "CLAUDECODE", "CODEX_CI", "CODEX_SANDBOX", "CURSOR_AGENT", "GEMINI_CLI")

_REASONS = {
    "none": "there is no plan in this room yet (publish one with `hivelane kickoff`)",
    "offline": "the daemon is not connected to the room right now",
    "uncoordinated": "this directory is not in a repo hivelane coordinates (run `hivelane up`)",
    "timeout": "the relay did not answer in time; try again",
    "rate_limited": "too many requests at once; try again in a moment",
    "not_sent": "the request could not be sent (an e2e room without its key?)",
    "unavailable": "the running daemon is too old for this (restart it: `hivelane down`, `hivelane up`)",
}


def register(sub: Any, port_help: str, run: Callable[[argparse.Namespace], int]) -> None:
    """Add `hivelane autopilot` and its subcommands to the CLI's parser."""
    parser = sub.add_parser(
        "autopilot",
        help="let your agents work through the room's plan on their own (off by default)",
        description="With autopilot on, an agent that finishes its turn claims the next ready "
        "task of the plan you approved and carries on. It covers only the text you were shown: "
        "a plan or task that changes needs your approval again. Turning it on and approving "
        "need you at a terminal; agents cannot do it for you.",
    )
    parser.add_argument("--port", type=int, default=None, help=port_help)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--port", type=int, default=argparse.SUPPRESS, help=port_help)
    actions = parser.add_subparsers(dest="autopilot_command", metavar="COMMAND", required=True)

    on = actions.add_parser("on", parents=[common], help="read the plan, approve it and turn autopilot on")
    on.add_argument(
        "--tasks",
        type=_bounded(approval.MAX_RUN_TASKS),
        default=None,
        metavar="N",
        help=f"stop a run after N tasks (asked if not given; default {approval.DEFAULT_MAX_TASKS})",
    )
    on.add_argument(
        "--minutes",
        type=_bounded(approval.MAX_RUN_MINUTES),
        default=None,
        metavar="N",
        help=f"stop a run after N minutes (asked if not given; default {approval.DEFAULT_MAX_MINUTES})",
    )
    approve = actions.add_parser(
        "approve", parents=[common], help="approve tasks added since (all that wait, or one by its ID)"
    )
    approve.add_argument("task_id", nargs="?", default="", metavar="ID")
    off = actions.add_parser("off", parents=[common], help="turn autopilot off in this repo's room")
    off.add_argument("--all", action="store_true", help="in every room (works without the daemon)")
    actions.add_parser("status", parents=[common], help="whether it is on, its limits, and what waits for you")
    parser.set_defaults(func=run)


def _bounded(most: int) -> Callable[[str], int]:
    def number(raw: str) -> int:
        text = raw.strip()
        if not re.fullmatch(r"[0-9]{1,6}", text) or not 1 <= int(text) <= most:
            raise argparse.ArgumentTypeError(f"{raw!r} is not a whole number from 1 to {most}")
        return int(text)

    return number


# --- showing text exactly -------------------------------------------------------------
#
# The text comes from teammates, or from a relay pretending to be one. It must
# not drive the terminal, look like Hivelane's own words, or hold anything an
# agent would read but a person would not see.

# Fields where a line break is ordinary. In any other it could pass one value
# off as two.
_MULTILINE = frozenset({"body", "check", "goal", "stack", "constraints", "out_of_scope", "contracts"})
_ENCRYPTED = re.compile(r"h:[0-9a-f]{32}")
# Drawn as nothing (or as a blank), though Unicode does not call them format
# characters: letters can be hidden in the variation selectors.
_BLANK = frozenset(
    [0x034F, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x2065, 0x2800, 0x3164, 0xFFA0]
    + [*range(0x180B, 0x1810), *range(0xFE00, 0xFE0E), *range(0xFFF0, 0xFFF9)]
)
_MAX_MARKS = 4  # accents stacked on one letter; more would paint over other lines
_LABEL_WIDTH = max(len(f) for f in (*plan_digest.TASK_FIELDS, *plan_digest.BRIEF_FIELDS)) + 1


def _visible_joiner(text: str, index: int) -> bool:
    """Emoji and some scripts need a joiner or a variation selector between
    characters; anywhere else one is only a place to hide something."""
    before = text[index - 1] if index else ""
    if text[index] in "\ufe0e\ufe0f":
        return bool(before) and (before in "0123456789#*" or unicodedata.category(before)[0] in "SP")
    after = text[index + 1 : index + 2]
    return ord(before or "a") > 0x7F and before not in "\u200c\u200d" and ord(after or "a") > 0x7F


def _show_line(text: str, encoding: str) -> tuple[str, bool]:
    """text for one terminal line, and whether it holds hidden characters.
    Every character that would not be seen as itself becomes <U+XXXX>."""
    out: list[str] = []
    hidden = False
    marks = 0
    for index, char in enumerate(text):
        code = ord(char)
        category = unicodedata.category(char)
        marks = marks + 1 if category in ("Mn", "Me") else 0
        if char == "\t":
            out.append("    ")
            continue
        if category == "Zs":
            out.append(" ")
            continue
        if char in "\u200c\u200d\ufe0e\ufe0f":
            bad = not _visible_joiner(text, index)
        else:
            bad = (
                category in ("Cc", "Cf", "Cs", "Zl", "Zp")
                or code in _BLANK
                or 0xE0000 <= code <= 0xE0FFF
                or marks > _MAX_MARKS
            )
        hidden = hidden or bad
        if not bad and category not in ("Cn", "Co"):
            try:
                # say() would print "?" for what this console cannot encode.
                char.encode(encoding)
                out.append(char)
                continue
            except (UnicodeError, LookupError):
                pass  # shown by its number below
        out.append(f"<U+{code:04X}>")
    return "".join(out), hidden


def _encoding() -> str:
    return getattr(sys.stdout, "encoding", None) or "ascii"


def label(value: Any, limit: int = 80) -> str:
    """A name, id or title in Hivelane's own sentences (never the text being
    approved, which is not shortened)."""
    text = _show_line(" ".join(str(value or "").split()), _encoding())[0]
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _cells(char: str) -> int:
    if unicodedata.category(char) in ("Mn", "Me") and char != "\ufe0f":
        return 0
    return 2 if unicodedata.east_asian_width(char) in "WF" else 1


def _wrap(line: str, width: int) -> list[str]:
    """line cut into rows of at most width cells, at a space where there is
    one. Left to the terminal, a long line would continue at the left edge,
    where only Hivelane's own words belong."""
    rows: list[str] = []
    while line:
        used, end = 0, 0
        while end < len(line) and used + _cells(line[end]) <= width:
            used += _cells(line[end])
            end += 1
        end = max(end, 1)
        if end < len(line):
            space = line.rfind(" ", 0, end)
            if space > end // 2:
                end = space + 1
        rows.append(line[:end])
        line = line[end:]
    return rows or [""]


def _width() -> int:
    return max(12, shutil.get_terminal_size((80, 24)).columns - 1)


def render(content: Mapping[str, Any], fields: tuple[str, ...]) -> list[str]:
    """Every digested field that is not empty, in full. Lines of the text
    start with "|", their wrapped remainder with ":"; list items have a dash."""
    rows: list[str] = []
    encoding, width = _encoding(), max(8, _width() - _LABEL_WIDTH - 6)
    for name in fields:
        value = content.get(name) or ""
        if not value:
            continue
        items = [f"- {item}" for item in value] if isinstance(value, (list, tuple)) else None
        if items is None:
            text = str(value).replace("\r\n", "\n")
            items = text.split("\n") if name in _MULTILINE else [text]
        title = name.replace("_", " ")
        for item in items:
            for number, part in enumerate(_wrap(_show_line(item, encoding)[0], width)):
                rows.append(f"  {title:<{_LABEL_WIDTH}} {':' if number else '|'} {part}")
                title = ""
    return rows


def problem(content: Mapping[str, Any], fields: tuple[str, ...]) -> str:
    """Why a person cannot approve this by reading it, or ""."""
    for name in fields:
        value = content.get(name) or ""
        listed = isinstance(value, (list, tuple))
        parts = list(value) if listed else [value]
        if not all(isinstance(part, str) for part in parts):
            return f"its {name.replace('_', ' ')} is not text"
        if any(_ENCRYPTED.fullmatch(part) for part in parts):
            return "it is encrypted and this machine cannot read all of it"
        for part in parts:
            lines = part.replace("\r\n", "\n").split("\n") if name in _MULTILINE else [part]
            if any(_show_line(line, "utf-8")[1] for line in lines):
                return (
                    f"its {name.replace('_', ' ')} has hidden characters; "
                    "whoever wrote it needs to add it again without them"
                )
    if not str(content.get("title") or content.get("goal") or "").strip():
        return "it has no text this machine can read"
    return ""


# --- what the daemon knows --------------------------------------------------------------


@dataclass(frozen=True)
class Item:
    """One task, with the digest of exactly the fields render() prints."""

    task: Mapping[str, Any]
    digest: str
    problem: str
    source: str  # approval.outside_source

    @property
    def id(self) -> str:
        return label(self.task.get("task_id") or "?", 16)

    @property
    def title(self) -> str:
        return label(self.task.get("title") or "(cannot be read)")

    def heading(self) -> str:
        author = label(self.task.get("created_by") or "someone", 64)
        origin = {
            "dashboard": f"added from a dashboard as '{author}', a name nobody checked",
            "import": f"imported from a GitHub issue by {author}",
        }.get(self.source, f"from {author}")
        return f"{self.id}, {origin}"


@dataclass(frozen=True)
class Plan:
    brief: Optional[Mapping[str, Any]]
    digest: str
    items: list[Item]


class _Stop(Exception):
    """Nothing to do or not possible; the message says why."""


def _refused(reply: Mapping[str, Any]) -> _Stop:
    reason = str(reply.get("reason") or "no reason given")
    return _Stop(_REASONS.get(reason, f"the relay refused that ({label(reason)})"))


def _task_order(item: Item) -> tuple[int, str]:
    digits = re.sub(r"[^0-9]", "", item.id)
    return int(digits or 0), item.id


def _plan(call: Call, cwd: str) -> Plan:
    """The brief and the tasks an agent could still take, fetched once.

    reveal: the daemon blanks a brief its person has not approved, because
    agents read this program's output too. `on` prints it only to a person at
    a terminal; `status` only compares its digest."""
    answer = call("/brief", {"cwd": cwd, "op": "get", "reveal": True})
    brief = answer.get("brief")
    if not answer.get("ok") and answer.get("reason") != "none":
        raise _refused(answer)
    listed = call("/tasks", {"cwd": cwd, "op": "list"})
    if not listed.get("ok"):
        raise _refused(listed)
    items = []
    for task in listed.get("tasks") or []:
        # Steps of an agent's own plan are that agent's, never up for grabs.
        if (
            not isinstance(task, dict)
            or task.get("status") not in ("open", "claimed")
            or task.get("source") == "agent_plan"
        ):
            continue
        why = problem(task, plan_digest.TASK_FIELDS)
        items.append(
            Item(
                task=task,
                digest="" if why else plan_digest.task_digest(task),
                problem=why,
                source=approval.outside_source(task),
            )
        )
    if not isinstance(brief, dict):
        return Plan(None, "", sorted(items, key=_task_order))
    return Plan(brief, plan_digest.brief_digest(brief), sorted(items, key=_task_order))


def _room(call: Call, cwd: str, *, need_daemon: bool) -> tuple[str, str, dict[str, bool]]:
    """(relay, room, teammates and whether the relay binds their names) as
    the daemon has them; without a daemon, what the config files say."""
    info: dict[str, Any] = {}
    try:
        info = call("/approvals", {"cwd": cwd, "op": "senders"})
    except Exception:  # noqa: BLE001 - `off` has to work with the daemon down
        if need_daemon:
            raise
    relay, room = str(info.get("relay") or ""), str(info.get("room") or "")
    if not (relay and room):
        if need_daemon:
            raise _refused(info if info.get("reason") else {"reason": "uncoordinated"})
        try:
            loaded = config.load_config(cwd)
            relay, room = loaded.relay, loaded.room or ""
        except config.ConfigFileError:
            relay, room = "", ""
    senders = info.get("senders")
    return relay, room, dict(senders) if isinstance(senders, dict) else {}


# --- the agents' end-of-turn hook ----------------------------------------------------------
#
# Without it an agent never asks for its next task (hivelane/turn_end_hooks.py).
# It goes into the person's own agent settings, so `on` names those files
# before it asks for the code, and adds it to exactly the ones it named.


def _missing_hooks() -> list[tuple[str, str, Path]]:
    """(agent id, name, settings file) for each agent on this machine that has
    such a hook to add and does not have it, or has an outdated one."""
    from hivelane import adapters, detect, turn_end_hooks
    from hivelane.adapters import base

    have = turn_end_hooks.states()
    found = []
    for agent in detect.detect_agents():
        if not agent.has_adapter or have.get(agent.spec.id) == "ok":
            continue
        adapter = adapters.load(agent.spec.id)
        if adapter.turn_end_settings():
            found.append((adapter.id, adapter.label, adapter.settings_path(base.USER_SCOPE)))
    return found


def _add_hooks(missing: list[tuple[str, str, Path]], say: Say) -> bool:
    """False when an agent's settings could not be changed."""
    if not missing:
        return True
    from hivelane import turn_end_hooks

    changes = turn_end_hooks.install([agent for agent, _, _ in missing])
    for change in changes:
        if change.error:
            say(
                f"hivelane: {change.label} will not carry on by itself; its end-of-turn hook was not added: "
                f"{change.error}",
                err=True,
            )
            continue
        say(f"hivelane: added the end-of-turn hook to {change.label} in {change.path}")
        if change.agent == "codex":
            say("  Codex asks you to review and trust new hooks (`/hooks`) before they run.")
    return not any(change.error for change in changes)


def _remove_hooks(store: approval.Approvals, say: Say) -> None:
    """Once autopilot is on nowhere, nothing needs the hook. Autopilot is off
    by now whatever happens here, so a failure is only reported."""
    if store.on_anywhere():
        return
    try:
        from hivelane import turn_end_hooks

        changes = turn_end_hooks.remove()
    except Exception as exc:  # noqa: BLE001 - `off` must not fail on this
        say(f"hivelane: the agents' end-of-turn hook could not be removed ({exc}); it does nothing now", err=True)
        return
    for change in changes:
        if change.error:
            say(
                f"hivelane: {change.label}'s end-of-turn hook was not removed ({change.error}); it does nothing now",
                err=True,
            )
        else:
            say(f"hivelane: removed the end-of-turn hook from {change.label} in {change.path}")


# --- a person, at a terminal --------------------------------------------------------------


def _person_present(what: str, say: Say) -> bool:
    """Checked before anything is fetched or printed."""
    marker = next((name for name in AGENT_ENV if os.environ.get(name, "").strip()), "")
    if marker:
        say(
            f"hivelane: {what} needs you, and this shell belongs to an agent ({marker} is set). "
            "Run it yourself in a terminal of your own; agents cannot approve a plan",
            err=True,
        )
        return False
    if not negotiate_cli.is_terminal():
        say(
            f"hivelane: {what} needs you at a terminal; run it yourself, not through an agent "
            "(agents cannot approve a plan)",
            err=True,
        )
        return False
    return True


def _ask_number(question: str, default: int, most: int, say: Say) -> int:
    for _ in range(3):
        try:
            typed = negotiate_cli.read_line(f"hivelane: {question} [{default}] ").strip()
        except (EOFError, KeyboardInterrupt):
            break
        if not typed:
            return default
        try:
            return _bounded(most)(typed)
        except argparse.ArgumentTypeError:
            say(f"hivelane: a whole number from 1 to {most}, please", err=True)
    raise _Stop("no run limit given; nothing changed")


def _count(number: int, word: str) -> str:
    return f"{number} {word}{'' if number == 1 else 's'}"


def _show_items(items: list[Item], say: Say) -> int:
    lines = 0
    for item in items:
        rows = render(item.task, plan_digest.TASK_FIELDS)
        say(f"\n{item.heading()}")
        say("\n".join(rows))
        lines += len(rows) + 2
    return lines


def _show_left_out(items: list[Item], say: Say) -> None:
    if not items:
        return
    say("\nhivelane: not part of this approval:")
    for item in items:
        why = item.problem or (
            f"{'added from a dashboard' if item.source == 'dashboard' else 'imported from GitHub'}, "
            f"so not written by a member; read and approve it by itself: "
            f"hivelane autopilot approve {item.id}"
        )
        say(f"  {item.id}  {item.title}\n      {why}")


def _cmd_on(args: argparse.Namespace, cwd: str, *, call: Call, say: Say) -> int:
    if not _person_present("turning autopilot on", say):
        return 1
    relay, room, senders = _room(call, cwd, need_daemon=True)
    if not approval.key(relay, room):
        raise _Stop("autopilot needs a room on a relay (run `hivelane up`)")
    plan = _plan(call, cwd)
    if plan.brief is None:
        raise _refused({"reason": "none"})
    why = problem(plan.brief, plan_digest.BRIEF_FIELDS)
    if why:
        raise _Stop(f"this plan cannot be approved: {why}")
    store = approval.Approvals()
    shown: list[Item] = []
    left_out: list[Item] = []
    for item in plan.items:
        # An outside task you already approved by its ID stays approved.
        fits = not item.problem and (not item.source or store.task_ok(relay, room, item.digest))
        (shown if fits else left_out).append(item)
    if len(shown) > approval.MAX_TASK_DIGESTS:
        raise _Stop(f"more than {approval.MAX_TASK_DIGESTS} open tasks; finish or cancel some first")

    code = label(config.canonical_room(room), 64)
    say(
        f"hivelane: the plan in room {code}, by {label(plan.brief.get('author') or 'someone', 64)}. "
        "Text after | was written by your team, not by Hivelane.\n"
    )
    rows = render(plan.brief, plan_digest.BRIEF_FIELDS)
    say("\n".join(rows))
    lines = len(rows) + _show_items(shown, say)
    _show_left_out(left_out, say)

    trusted = _fully_trusted(relay, room, senders)
    say(f"\nhivelane: that was the plan and {_count(len(shown), 'task')} ({lines} lines); scroll up to read all of it.")
    say(
        "  With autopilot on, your agents claim these tasks and work through them without asking you.\n"
        "  A plan or task that changes needs your approval again. Your agents' own permission prompts still apply.\n"
        "  Tasks added later wait for `hivelane autopilot approve`, except from teammates you trust at full: "
        + (", ".join(trusted) if trusted else "nobody")
        + "."
    )
    for item in shown:
        if item.source:
            say(f"  Careful: {item.heading()}. You approved it before.")
    if plan.brief.get("state") == "draft":
        say("  The plan is still a draft: nothing starts until someone starts it.")
    missing = _missing_hooks()
    if missing:
        say(
            "  Turning it on also adds a hook to your own agent settings, for every repo, so that an agent "
            "asks for\n  its next task when it finishes a turn:"
        )
        for _, name, path in missing:
            say(f"    {name}: {path}")
    limits = approval.Limits(
        args.tasks
        or _ask_number("stop a run after how many tasks?", approval.DEFAULT_MAX_TASKS, approval.MAX_RUN_TASKS, say),
        args.minutes
        or _ask_number(
            "stop a run after how many minutes?", approval.DEFAULT_MAX_MINUTES, approval.MAX_RUN_MINUTES, say
        ),
    )
    bounds = f"{_count(limits.max_tasks, 'task')} or {_count(limits.max_minutes, 'minute')} a run"
    if not negotiate_cli.confirm_by_person(
        f"autopilot for this plan and {_count(len(shown), 'task')}, up to {bounds}", say
    ):
        return 1
    digests = [item.digest for item in shown]
    before = store.get(relay, room)
    if before is not None and before.brief == plan.digest:
        # The same plan again, perhaps from another repo in this room, whose
        # tasks are not listed here: what you approved there still stands.
        digests = [d for d in before.tasks if d not in digests] + digests
    store.enable(relay, room, plan.digest, digests[-approval.MAX_TASK_DIGESTS :], limits)
    say(f"hivelane: autopilot is on in room {code}, up to {bounds}. Turn it off any time: hivelane autopilot off")
    return 0 if _add_hooks(missing, say) else 1


def _fully_trusted(relay: str, room: str, senders: Mapping[str, bool]) -> list[str]:
    prefix = trust.key(relay, room, "")
    names = sorted(k[len(prefix) :] for k, level in trust.load().items() if k.startswith(prefix) and level == "full")
    return [n if senders.get(n) else f"{n} (once the relay recognises that name)" for n in names]


def _cmd_approve(args: argparse.Namespace, cwd: str, *, call: Call, say: Say) -> int:
    if not _person_present("approving tasks", say):
        return 1
    relay, room, _ = _room(call, cwd, need_daemon=True)
    store = approval.Approvals()
    if not store.enabled(relay, room):
        raise _Stop("autopilot is off in this room; `hivelane autopilot on` shows you the plan and turns it on")
    plan = _plan(call, cwd)
    if plan.brief is None or not store.brief_ok(relay, room, plan.digest):
        raise _Stop("the plan itself changed since you approved it; read it with `hivelane autopilot on`")
    wanted = str(args.task_id or "").strip().upper()
    if wanted:
        wanted = wanted if wanted.startswith("T") else f"T{wanted}"
        named = [item for item in plan.items if str(item.task.get("task_id") or "") == wanted]
        if len(named) != 1:
            raise _Stop(f"there is no open task {label(wanted, 16)} (`hivelane task list`)")
        if named[0].problem:
            raise _Stop(f"{named[0].id} cannot be approved: {named[0].problem}")
        shown, left_out = named, []
    else:
        waiting = [i for i in plan.items if i.problem or not store.task_ok(relay, room, i.digest)]
        shown = [i for i in waiting if not i.problem and not i.source]
        left_out = [i for i in waiting if i.problem or i.source]
    if shown and all(store.task_ok(relay, room, item.digest) for item in shown):
        say(f"hivelane: {shown[0].id} is already approved")
        return 0
    if not shown:
        _show_left_out(left_out, say)
        say(
            "hivelane: no other task waits for your approval"
            if left_out
            else "hivelane: no task waits for your approval"
        )
        return 0
    say("hivelane: text after | was written by your team, not by Hivelane.")
    lines = _show_items(shown, say)
    _show_left_out(left_out, say)
    say(
        f"\nhivelane: that was {_count(len(shown), 'task')} ({lines} lines); your agents may do them without asking you."
    )
    for item in shown:
        if item.source:
            say(f"  Careful: {item.heading()}. Anyone with the link or a GitHub account may have written it.")
    if not negotiate_cli.confirm_by_person(f"approving {_count(len(shown), 'task')} for autopilot", say):
        return 1
    store.approve(relay, room, [item.digest for item in shown])
    say(f"hivelane: approved {', '.join(item.id for item in shown)}")
    return 0


def _cmd_off(args: argparse.Namespace, cwd: str, *, call: Call, say: Say) -> int:
    store = approval.Approvals()
    if args.all:
        rooms = store.disable_all()
        _tell_daemon(call, cwd)
        say(f"hivelane: autopilot is off everywhere (it was on in {_count(rooms, 'room')})")
        _remove_hooks(store, say)
        return 0
    relay, room, _ = _room(call, cwd, need_daemon=False)
    if not approval.key(relay, room):
        raise _Stop("cannot tell which room this is; `hivelane autopilot off --all` turns it off everywhere")
    was_on = store.disable(relay, room)
    _tell_daemon(call, cwd)
    code = label(config.canonical_room(room), 64)
    say(f"hivelane: autopilot is off in room {code}" + ("" if was_on else " (it was not on)"))
    _remove_hooks(store, say)
    return 0


def _tell_daemon(call: Call, cwd: str) -> None:
    """End a run in progress. The daemon re-reads the config anyway, so it
    not answering changes nothing."""
    try:
        call("/autopilot", {"cwd": cwd, "op": "off"})
    except Exception:  # noqa: BLE001 - already off where it counts
        pass


def _cmd_status(cwd: str, *, call: Call, say: Say) -> int:
    relay, room, _ = _room(call, cwd, need_daemon=False)
    if not approval.key(relay, room):
        raise _Stop(_REASONS["uncoordinated"])
    store = approval.Approvals()
    entry = store.get(relay, room)
    code = label(config.canonical_room(room), 64)
    if entry is None:
        say(f"hivelane: autopilot is off in room {code}")
        return 0
    say(
        f"hivelane: autopilot is on in room {code}, up to {_count(entry.limits.max_tasks, 'task')} "
        f"or {_count(entry.limits.max_minutes, 'minute')} a run"
    )
    try:
        plan = _plan(call, cwd)
    except Exception as exc:  # noqa: BLE001 - what is stored is still worth showing
        say(f"  the plan cannot be read right now: {exc}")
        return 0
    if plan.brief is None:
        say("  there is no plan in the room, so nothing runs")
    elif not store.brief_ok(relay, room, plan.digest):
        say("  the plan changed since you approved it, so nothing runs: read it with `hivelane autopilot on`")
    else:
        state = {"draft": "a draft nobody has started", "paused": "paused"}.get(str(plan.brief.get("state")), "live")
        say(f"  the plan you approved is {state}")
    waiting = [i for i in plan.items if i.problem or not store.task_ok(relay, room, i.digest)]
    say(f"  {_count(len(plan.items) - len(waiting), 'open task')} approved, {len(waiting)} not")
    for item in waiting:
        note = item.problem or {"dashboard": "from a dashboard", "import": "from a GitHub issue"}.get(item.source, "")
        say(f"    {item.id}  {item.title}" + (f"  [{note}]" if note else ""))
    if any(not i.problem for i in waiting):
        say("  read and approve them: hivelane autopilot approve [ID]")
    return 0


def cmd_autopilot(args: argparse.Namespace, *, call: Call, say: Say) -> int:
    """Run one `hivelane autopilot` command. call(path, body) POSTs to the
    daemon and returns its answer; say(text, err=False) prints."""
    cwd = os.getcwd()
    action = args.autopilot_command
    try:
        if action == "on":
            return _cmd_on(args, cwd, call=call, say=say)
        if action == "approve":
            return _cmd_approve(args, cwd, call=call, say=say)
        if action == "off":
            return _cmd_off(args, cwd, call=call, say=say)
        return _cmd_status(cwd, call=call, say=say)
    except _Stop as exc:
        say(f"hivelane: {exc}", err=True)
        return 1
