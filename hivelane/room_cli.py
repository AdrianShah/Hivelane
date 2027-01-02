"""`hivelane key` and `hivelane room`: an end-to-end encrypted room's key on this
machine, and what a room's owner decides (who gets in, whether to ask).

Modules only a running command needs are imported inside it: this one loads with
the parser, for every command.
"""

from __future__ import annotations

import argparse
import sys
from typing import Any

from hivelane import cli_common
from hivelane.cli_common import CommandFailed, ConfigError, project_root, resolve_port, say


def _room_for(args: argparse.Namespace) -> str:
    """ROOM from the command line, else the current repo's configured or remembered room."""
    from hivelane import config as cfg
    from hivelane.room_args import normalize_room
    from hivelane.room_config import resolve_repo_room

    if getattr(args, "room", None):
        return normalize_room(args.room)
    try:
        start = project_root(getattr(args, "root", None))
    except ConfigError:
        start = None
    config = cfg.load_config(start)
    room, _ = resolve_repo_room(start, config)
    if not room:
        raise ConfigError("no room given and none configured here; pass the room code")
    return normalize_room(room)


def cmd_key(args: argparse.Namespace) -> int:
    import getpass

    from hivelane import config as cfg
    from hivelane.room_config import warn_weak_key

    room = _room_for(args)
    if args.key_command == "show":
        config = cfg.load_config()
        key = config.room_key(room)
        if key is None:
            raise CommandFailed(f"no key for room {room} on this machine (`hivelane key set {room}` stores one)")
        source = config.room_key_source(room)
        say(key)
        say(f"(room {room}, from {source}; share it out of band, never with the room code)", err=True)
        return 0
    value = args.key
    if value is None:
        stdin = sys.stdin
        if stdin is not None and stdin.isatty():
            value = getpass.getpass(f"room key for {room} (input hidden): ")
        else:
            value = (stdin.readline() if stdin is not None else "").strip()
    value = (value or "").strip()
    if not value:
        raise ConfigError("an empty room key is not a key")
    warn_weak_key(value, f"the key for room {room}")
    path = cfg.set_personal_secret("room_keys", room, value)
    say(f"hivelane: saved the key for room {room} to {path} (owner-only)")
    say("hivelane: run `hivelane up` in the repo to (re)connect with it")
    return 0


def cmd_room(args: argparse.Namespace) -> int:
    port = resolve_port(args.port)
    action = args.room_command
    if action in ("approve", "deny"):
        reply = cli_common.daemon_call(
            port, "/rooms/decide", {"request_id": args.request_id, "approve": action == "approve"}
        )
        verb = "approved" if action == "approve" else "denied"
        say(f"hivelane: {verb} join request {args.request_id} in room {reply.get('room', '?')}")
        return 0
    root = project_root(args.root)
    on = args.state == "on"
    reply = cli_common.daemon_call(port, "/rooms/policy", {"root": str(root), "require_approval": on})
    if on:
        say(
            f"hivelane: room {reply.get('room', '?')} now holds newcomers until you approve them (`hivelane status` lists them)"
        )
    else:
        say(f"hivelane: room {reply.get('room', '?')} lets anyone with the code join again")
    return 0


def register(sub: Any, port_help: str, root_help: str) -> None:
    """Add `hivelane key` and `hivelane room` to the CLI's parser."""
    key = sub.add_parser(
        "key",
        help="show or set an end-to-end encrypted room's key",
        description="Rooms whose .hivelane.toml says `e2e = true` encrypt paths, diffs and prompts "
        "with a passphrase every teammate holds. It lives in your personal config (or "
        "HIVELANE_ROOM_KEY), never in the repo.",
    )
    key_sub = key.add_subparsers(dest="key_command", required=True, metavar="ACTION")
    key_show = key_sub.add_parser("show", help="print the room key (to hand to a teammate out of band)")
    key_show.add_argument("room", nargs="?", default=None, metavar="CODE", help="room code (default: this repo's)")
    key_show.add_argument("--root", default=None, metavar="PATH", help=root_help)
    key_show.set_defaults(func=cmd_key)
    key_set = key_sub.add_parser("set", help="store a room key a teammate gave you")
    key_set.add_argument("room", nargs="?", default=None, metavar="CODE", help="room code (default: this repo's)")
    key_set.add_argument("key", nargs="?", default=None, help="the key (default: prompt, hidden, or read stdin)")
    key_set.add_argument("--root", default=None, metavar="PATH", help=root_help)
    key_set.set_defaults(func=cmd_key)

    room_cmd = sub.add_parser("room", help="room owner actions: approve joins, require approval")
    room_sub = room_cmd.add_subparsers(dest="room_command", required=True, metavar="ACTION")
    for action, text in (("approve", "let a waiting teammate in"), ("deny", "turn a waiting join away")):
        p = room_sub.add_parser(action, help=text)
        p.add_argument("request_id", help="the request id `hivelane status` shows")
        p.add_argument("--port", type=int, default=None, help=port_help)
        p.set_defaults(func=cmd_room)
    policy = room_sub.add_parser("require-approval", help="hold newcomers until an owner approves them")
    policy.add_argument("state", choices=["on", "off"])
    policy.add_argument("--root", default=None, metavar="PATH", help=root_help)
    policy.add_argument("--port", type=int, default=None, help=port_help)
    policy.set_defaults(func=cmd_room)
