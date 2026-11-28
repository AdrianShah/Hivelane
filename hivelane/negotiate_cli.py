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
import time
from typing import Any, Callable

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
    ask.add_argument("--symbol", "-s", action="append", default=[], metavar="NAME", help="a function or class it is about (repeatable)")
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

    requests = sub.add_parser("requests", help="list negotiation requests to and from your agents")
    requests.add_argument("--cancel", default="", metavar="ID", help="withdraw one of your open requests")
    requests.add_argument("--json", action="store_true", help="print the threads as JSON")
    requests.add_argument("--port", type=int, default=None, help=port_help)
    requests.set_defaults(func=run, negotiate_command="requests")


def cmd_negotiate(
    args: argparse.Namespace,
    *,
    call: Callable[[dict[str, Any]], dict[str, Any]],
    say: Callable[..., None],
) -> int:
    """Run one negotiation command. call(body) POSTs to the daemon's /negotiate."""
    action = args.negotiate_command
    cwd = os.getcwd()
    if action == "requests" and not args.cancel:
        reply = call({"cwd": cwd, "op": "list"})
        threads = list(reply.get("threads") or [])
        if not reply.get("ok") and not threads:
            say(refusal(reply), err=True)
            return 1
        if args.json:
            print(json.dumps(threads, indent=2))
            return 0
        if not threads:
            say("hivelane: no negotiation requests")
            return 0
        say("\n".join(thread_line(t) for t in threads))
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
