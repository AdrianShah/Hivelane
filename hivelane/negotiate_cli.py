"""`hivelane ask` / `reply` / `yield` / `requests`: agent-to-agent negotiation
from a shell (hivelane/negotiate.py, server/negotiation.py).

An agent blocked on (or warned about) a teammate's file asks the member
holding it for something specific; the holder's agent sees the request in
its next hook output and replies, or yields the file. Every command talks
to the local daemon (POST /negotiate), which sends it to the room of the
repo the current directory is in.

Imports nothing from hivelane.cli: the CLI passes in what this needs.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
import time
from typing import Any, Callable, Optional

# The daemon waits up to 5 s for the relay's reply.
REQUEST_TIMEOUT = 10.0

_REASONS = {
    "disabled": "this relay has negotiation turned off",
    "invalid": "the relay refused that request (say what you need, or name a symbol)",
    "rate_limited": "too many requests at once; try again in a minute",
    "no_holder": "nobody is holding {file} right now: just edit it (or `hivelane wait {file}`)",
    "not_holder": "{to} is not holding {file}",
    "self": "that is one of your own agents",
    "duplicate": "you already have an open request to them about {file}",
    "limit": "too many open requests; wait for answers (or `hivelane requests --cancel ID`)",
    "too_large": "that request is too long; keep it to a sentence or two",
    "not_found": "there is no request {id} in this room (it may have expired)",
    "not_party": "request {id} is not addressed to you",
    "closed": "request {id} is already answered, cancelled or expired",
    "offline": "the daemon is not connected to the room right now",
    "uncoordinated": "this directory is not in a repo hivelane coordinates (run `hivelane up`)",
    "ignored": "{file} is ignored by this repo's hivelane settings",
    "timeout": "the relay did not answer in time; try again",
    "not_sent": "the request could not be sent (an e2e room without its key?)",
}


def refusal(reply: dict[str, Any], **names: str) -> str:
    reason = str(reply.get("reason") or "")
    text = _REASONS.get(reason, f"the relay refused that ({reason or 'no reason given'})")
    values = {"file": "the file", "to": "they", "id": "?", **{k: v for k, v in names.items() if v}}
    message = "hivelane: " + text.format(**values)
    holders = reply.get("holders") or []
    if holders:
        message += f"; holding it: {', '.join(holders)}"
    return message


def _where(thread: dict[str, Any]) -> str:
    symbols = [s for s in thread.get("symbols") or [] if not str(s).startswith("h:")]
    path = thread.get("file_path") or "?"
    return f"{path} ({', '.join(symbols)})" if symbols else str(path)


def thread_line(thread: dict[str, Any], now: float | None = None) -> str:
    now = time.time() if now is None else now
    tid = thread.get("thread_id", "?")
    state = thread.get("state", "?")
    if state == "open" and now >= float(thread.get("expires_at") or 0):
        state = "expired"
    if state == "answered":
        state = str(thread.get("outcome") or "answered")
    if thread.get("incoming"):
        who = f"from {thread.get('from_user')} ({thread.get('from_agent') or 'unknown'})"
    else:
        who = f"to {thread.get('to_user')} ({thread.get('to_agent') or 'unknown'})"
    line = f"{tid}  {state:<9} {who}  {_where(thread)}"
    if thread.get("text"):
        line += f"\n      asked: {thread['text']}"
    if thread.get("reply"):
        line += f"\n      reply: {thread['reply']}"
    if state == "open":
        left = max(0, int(float(thread.get("expires_at") or 0) - now))
        line += f"\n      open for {left // 60}m{left % 60:02d}s more"
    return line


def register(sub: Any, port_help: str, run: Callable[[argparse.Namespace], int]) -> None:
    """Add the negotiation commands to the CLI's parser."""
    ask = sub.add_parser(
        "ask",
        help="ask the teammate's agent holding a file for a change (it sees it on its next hook)",
        description="Send a short request to the member holding FILE: the relay routes it to "
        "that member only, and its agent sees it in its next hook output and can reply, or "
        "yield the file to you. Example: hivelane ask net/client.py --symbol connect "
        "'please add a timeout parameter to connect()'.",
    )
    ask.add_argument("file", metavar="FILE", help="the file, absolute or relative to the cwd or repo root")
    ask.add_argument("text", nargs="?", default="", help="what you need, in a sentence or two")
    ask.add_argument(
        "--symbol",
        "-s",
        action="append",
        default=[],
        metavar="NAME",
        help="a function or class it is about (repeatable)",
    )
    ask.add_argument("--to", default="", metavar="MEMBER", help="which holder to ask (default: whoever edited it last)")
    ask.add_argument("--json", action="store_true", help="print the thread as JSON")
    ask.add_argument("--port", type=int, default=None, help=port_help)
    ask.set_defaults(func=run, negotiate_command="ask")

    reply = sub.add_parser("reply", help="answer a teammate agent's request (hivelane requests lists them)")
    reply.add_argument("thread_id", metavar="ID", help="the request id (a unique prefix is enough)")
    reply.add_argument("text", help="your answer, in a sentence or two")
    reply.add_argument("--json", action="store_true", help="print the thread as JSON")
    reply.add_argument("--port", type=int, default=None, help=port_help)
    reply.set_defaults(func=run, negotiate_command="reply")

    yield_cmd = sub.add_parser(
        "yield",
        help="hand a file to the teammate who asked for it (your edits stop holding them off)",
        description="Answer request ID by letting its asker have the file: your recent edits "
        "of it stop blocking them, and the relay releases it to them once nobody else holds "
        "it. Stop editing the file after this.",
    )
    yield_cmd.add_argument("thread_id", metavar="ID", help="the request id (a unique prefix is enough)")
    yield_cmd.add_argument("text", nargs="?", default="", help="an optional note for them")
    yield_cmd.add_argument("--json", action="store_true", help="print the thread as JSON")
    yield_cmd.add_argument("--port", type=int, default=None, help=port_help)
    yield_cmd.set_defaults(func=run, negotiate_command="yield")

    requests = sub.add_parser(
        "requests",
        help="list negotiation requests; approve or deny teammates' messages held for you",
        description="Lists requests to and from your agents. Teammates' messages you have not "
        "approved are held: `hivelane requests approve ID` passes one to your agent, `deny` "
        "drops it (the sender only learns it was not delivered). Approving needs you at a "
        "terminal: agents cannot do it for you.",
    )
    requests.add_argument("decision", nargs="?", choices=("approve", "deny"), help="decide a held message")
    requests.add_argument("decide_id", nargs="?", default="", metavar="ID", help="the held message's request id")
    requests.add_argument("--cancel", default="", metavar="ID", help="withdraw one of your open requests")
    requests.add_argument("--json", action="store_true", help="print the threads as JSON")
    requests.add_argument("--port", type=int, default=None, help=port_help)
    requests.set_defaults(func=run, negotiate_command="requests")

    trust_cmd = sub.add_parser(
        "trust",
        help="how much of a teammate's messages reaches your agent without your approval",
        description="Set a teammate's trust level for this repo's room: approve (default: every "
        "message waits for you), partial (who/file/kind go straight to your agent, the text "
        "waits), full (everything goes straight to your agent). Kept in your personal config "
        "only. Names the relay cannot bind to a person are capped at approve. Raising trust "
        "needs you at a terminal.",
    )
    trust_cmd.add_argument("name", nargs="?", default="", help="the teammate's name in the room")
    trust_cmd.add_argument("level", nargs="?", choices=("full", "partial", "approve"), help="the trust level")
    trust_cmd.add_argument("--list", action="store_true", help="list trust levels and who the relay binds")
    trust_cmd.add_argument("--port", type=int, default=None, help=port_help)
    trust_cmd.set_defaults(func=run, negotiate_command="trust")


# --- the user's decisions: approvals and trust ------------------------------------
#
# Human-only. Nothing here is reachable through the MCP server or hook
# output, and these commands refuse to act without a person at a terminal:
# stdin and stdout must be a TTY, and the person types back a code shown
# there. An agent's shell tool runs commands without a TTY, so an agent that
# tries `hivelane requests approve` or `hivelane trust NAME full` is refused.
# (An agent free to run arbitrary programs as you could forge a terminal or
# edit your files directly; see docs/negotiation.md for what that means.)


def is_terminal() -> bool:
    try:
        return sys.stdin.isatty() and sys.stdout.isatty()
    except (AttributeError, ValueError):
        return False


def read_line(prompt: str) -> str:
    return input(prompt)


def confirm_by_person(what: str, say: Callable[..., None]) -> bool:
    """True only when a person at this terminal types back the code shown."""
    if not is_terminal():
        say(
            f"hivelane: {what} needs you at a terminal; run it yourself, not through an agent "
            "(agents cannot approve messages or raise trust)",
            err=True,
        )
        return False
    code = "".join(secrets.choice("ABCDEFGHJKMNPQRSTUVWXYZ23456789") for _ in range(4))
    try:
        # On a short line of its own: at the end of a long one a narrow or
        # resized terminal can cut it off.
        say(f"hivelane: to confirm {what}, type this code and press Enter")
        typed = read_line(f"hivelane: type {code}: ")
    except (EOFError, KeyboardInterrupt):
        typed = ""
    if typed.strip().upper() != code:
        say("hivelane: not confirmed; nothing changed", err=True)
        return False
    return True


def held_line(item: dict[str, Any], *, show_text: bool) -> str:
    kind = {"ask": "asks", "reply": "replied", "yield": "yielded the file"}.get(str(item.get("kind")), "sent")
    line = f"{item.get('thread_id', '?')}  {item.get('sender', '?')} {kind} about {_where(item)}"
    if item.get("level") == "partial":
        line += "  [partial trust: your agent knows who and where, not the text]"
    if show_text:
        line += f"\n      text: {item.get('text') or '(none)'}"
    return line


def _held(cwd: str, decide: Callable[[dict[str, Any]], dict[str, Any]]) -> list[dict[str, Any]]:
    try:
        reply = decide({"cwd": cwd, "op": "list"})
    except Exception:  # noqa: BLE001 - an older daemon without /approvals
        return []
    return list(reply.get("held") or []) if reply.get("ok") else []


def _cmd_decide(
    args: argparse.Namespace, cwd: str, *, decide: Callable[[dict[str, Any]], dict[str, Any]], say: Callable[..., None]
) -> int:
    tid = (args.decide_id or "").strip()
    if not tid:
        say(f"hivelane: which message? `hivelane requests {args.decision} ID`", err=True)
        return 2
    held = [h for h in _held(cwd, decide) if str(h.get("thread_id", "")).startswith(tid.lower())]
    if len(held) != 1:
        say(f"hivelane: no single held message matches {tid} (`hivelane requests` lists them)", err=True)
        return 1
    item = held[0]
    if args.decision == "approve":
        if is_terminal():
            say(held_line(item, show_text=True))
        if not confirm_by_person(f"passing {item.get('sender', 'a teammate')}'s message to your agent", say):
            return 1
    reply = decide({"cwd": cwd, "op": args.decision, "thread_id": item["thread_id"]})
    if not reply.get("ok"):
        say(f"hivelane: could not {args.decision} {tid} ({reply.get('reason') or 'no reason given'})", err=True)
        return 1
    if args.decision == "approve":
        say("hivelane: approved; your agent sees it in its next step")
    else:
        told = "" if reply.get("sender_told") else " (the sender could not be told right now)"
        say(f"hivelane: dropped; the sender only sees that it was not delivered{told}")
    return 0


def _cmd_trust(
    args: argparse.Namespace, cwd: str, *, decide: Callable[[dict[str, Any]], dict[str, Any]], say: Callable[..., None]
) -> int:
    from hivelane import config, trust

    try:
        info = decide({"cwd": cwd, "op": "senders"})
    except Exception:  # noqa: BLE001 - daemon down: the project file still names the room
        info = {}
    relay, room = info.get("relay"), info.get("room")
    if not (relay and room):
        loaded = config.load_config(cwd)
        relay, room = loaded.relay, loaded.room
    if not room:
        say("hivelane: this directory is not in a repo with a room (run `hivelane up`)", err=True)
        return 1
    if args.list or not args.name:
        table = trust.load()
        senders: dict[str, bool] = dict(info.get("senders") or {})
        prefix = trust.key(relay, room, "")
        names = sorted({*senders, *(k[len(prefix) :] for k in table if k.startswith(prefix))})
        say(f"hivelane: trust in room {config.canonical_room(room)} (default: approve)")
        if not names:
            say("  no teammates seen yet; everyone is at approve")
        for name in names:
            level = trust.configured(table, relay, room, name)
            bound = senders.get(name)
            applied = trust.effective(level, bool(bound))
            note = ""
            if level != applied:
                note = "  -> applied as approve: " + (
                    "the relay has not seen this name yet"
                    if bound is None
                    else "the relay does not bind this name to a person (code-only join, a first join by "
                    "invite link, or a member token used under a new name)"
                )
            say(f"  {name:<20} {level}{note}")
        return 0
    if not args.level:
        say("hivelane: give a level: full, partial or approve", err=True)
        return 2
    name = trust.member_name(args.name)
    current = trust.configured(trust.load(), relay, room, name)
    raising = trust.LEVELS.index(args.level) > trust.LEVELS.index(current)
    if raising and not confirm_by_person(f"trusting {name} at {args.level}", say):
        return 1
    trust.set_level(relay, room, name, args.level)
    senders = info.get("senders") or {}
    capped = args.level != "approve" and not senders.get(name)
    say(
        f"hivelane: {name} is now at {args.level} in room {config.canonical_room(room)}"
        + (" (applied as approve until the relay binds this name: see `hivelane trust --list`)" if capped else "")
    )
    return 0


def cmd_negotiate(
    args: argparse.Namespace,
    *,
    call: Callable[[dict[str, Any]], dict[str, Any]],
    say: Callable[..., None],
    decide: Optional[Callable[[dict[str, Any]], dict[str, Any]]] = None,
) -> int:
    """Run one negotiation command. call(body) POSTs to the daemon's
    /negotiate, decide(body) to its /approvals (the user's decisions)."""
    if decide is None:

        def decide(body: dict[str, Any]) -> dict[str, Any]:
            return {"ok": False, "reason": "unavailable"}

    action = args.negotiate_command
    cwd = os.getcwd()
    if action == "trust":
        return _cmd_trust(args, cwd, decide=decide, say=say)
    if action == "requests" and args.decision:
        return _cmd_decide(args, cwd, decide=decide, say=say)
    if action == "requests" and not args.cancel:
        reply = call({"cwd": cwd, "op": "list"})
        threads = list(reply.get("threads") or [])
        if not reply.get("ok") and not threads:
            say(refusal(reply), err=True)
            return 1
        if args.json:
            print(json.dumps(threads, indent=2))
            return 0
        held = _held(cwd, decide)
        threads = [t for t in threads if t.get("held") != "message"]
        if not threads and not held:
            say("hivelane: no negotiation requests")
            return 0
        if threads:
            say("\n".join(thread_line(t) for t in threads))
        if held:
            say(f"hivelane: {len(held)} teammate message{'s' if len(held) != 1 else ''} held for your approval:")
            show = is_terminal()
            for item in held:
                say("  " + held_line(item, show_text=show))
            if not show:
                say("  (run `hivelane requests` yourself in a terminal to read them)")
            else:
                say("  approve: hivelane requests approve ID   deny: hivelane requests deny ID")
        return 0

    if action == "ask":
        body = {
            "cwd": cwd,
            "op": "ask",
            "file_path": args.file,
            "symbols": list(args.symbol),
            "text": args.text,
            "to": args.to,
            "session_id": os.environ.get("HIVELANE_SESSION_ID", ""),
        }
        names = {"file": args.file, "to": args.to}
    elif action == "requests":
        body = {"cwd": cwd, "op": "cancel", "thread_id": args.cancel}
        names = {"id": args.cancel}
    else:
        body = {"cwd": cwd, "op": action, "thread_id": args.thread_id, "text": args.text}
        names = {"id": args.thread_id}
    reply = call(body)
    if not reply.get("ok"):
        say(refusal(reply, **names), err=True)
        return 1
    thread = reply.get("thread") or {}
    if args.json:
        print(json.dumps(thread, indent=2))
        return 0
    tid = thread.get("thread_id", "?")
    if action == "ask":
        note = "" if thread.get("delivered", True) else " (their daemon is not reachable right now)"
        say(
            f"hivelane: asked {thread.get('to_user', '?')} about {_where(thread)}{note}; request {tid}. "
            "Their answer shows up in your next hook output and `hivelane requests`."
        )
    elif action == "reply":
        say(f"hivelane: answered {thread.get('from_user', '?')} ({tid})")
    elif action == "yield":
        say(
            f"hivelane: yielded {_where(thread)} to {thread.get('from_user', '?')} ({tid}); "
            "stop editing it so they can take it"
        )
    else:
        say(f"hivelane: withdrew request {tid}")
    return 0
