"""`hivelane up` and `hivelane join`: their arguments. hivelane/up.py does the
work; it is loaded once one of them runs, since this module loads with the
parser, for every command.
"""

from __future__ import annotations

import argparse
from typing import Any


def cmd_up(args: argparse.Namespace) -> int:
    from hivelane import up

    return up.up(args)


def cmd_join(args: argparse.Namespace) -> int:
    from hivelane import up

    return up.join(args)


def register_up(sub: Any, port_help: str, root_help: str) -> None:
    """Add `hivelane up` to the CLI's parser."""
    up = sub.add_parser(
        "up",
        help="set up this repo: hooks, room, background daemon (start here)",
        description="Install agent hooks, create or join this repo's room, and connect "
        "it through the background daemon. Safe to re-run.",
    )
    up.add_argument(
        "--room",
        default=None,
        metavar="CODE_OR_LINK",
        help="join this room: a code, or the invite link a teammate sent (lets you in without waiting for approval; "
        "default: .hivelane.toml, remembered room, relay lookup, else create one)",
    )
    up.add_argument("--relay", default=None, metavar="URL", help="relay URL, e.g. wss://relay.example.com/ws")
    up.add_argument("--name", default=None, help="display name (default: config, git user.name, OS user)")
    up.add_argument("--root", default=None, metavar="PATH", help=root_help)
    up.add_argument("--port", type=int, default=None, help=port_help)
    up.add_argument("-y", "--yes", action="store_true", help="answer yes to every question")
    up.add_argument("--no-hooks", action="store_true", help="do not install agent hooks")
    up.add_argument(
        "--no-agent-docs",
        action="store_true",
        help="do not add the Hivelane section to AGENTS.md / CLAUDE.md and other agent instruction files",
    )
    up.add_argument(
        "--no-repo-lookup",
        action="store_true",
        help="do not look up or bind a room by this repository's identity",
    )
    up.add_argument(
        "--status-line",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="show Hivelane in Claude Code's status line (default: ask; never replaces your own)",
    )
    up.add_argument(
        "--bee",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="show the desktop bee: room status in the menu bar, system tray or screen edge (default: on; HIVELANE_BEE=0 also turns it off)",
    )
    up.add_argument("--foreground", action="store_true", help="run the daemon in this terminal (debugging, CI)")
    up.add_argument("--insecure", action="store_true", help="allow a plaintext ws:// relay on another machine")
    up.add_argument(
        "--e2e",
        action="store_true",
        help="turn on end-to-end encryption for this repo's room",
    )
    up.add_argument(
        "--save-project",
        action="store_true",
        help="write room, relay, and --e2e to .hivelane.toml (optional; off by default)",
    )
    up.set_defaults(func=cmd_up)


def register_join(sub: Any, port_help: str, root_help: str) -> None:
    """Add `hivelane join` to the CLI's parser."""
    join_cmd = sub.add_parser(
        "join",
        help="join a room from an invite link or room code",
        description="Join a teammate's room from an invite link (`hivelane invite`) or room code: "
        "installs hooks, saves any e2e key from the #key= fragment, remembers the room on this machine "
        "(without writing .hivelane.toml), and connects the daemon.",
    )
    join_cmd.add_argument("target", metavar="LINK_OR_ROOM", help="invite link (from `hivelane invite`) or room code")
    join_cmd.add_argument(
        "--relay", default=None, metavar="URL", help="relay URL (default: link's ?relay=, else config/default)"
    )
    join_cmd.add_argument("--name", default=None, help="display name (default: config, git user.name, OS user)")
    join_cmd.add_argument("--root", default=None, metavar="PATH", help=root_help)
    join_cmd.add_argument("--port", type=int, default=None, help=port_help)
    join_cmd.add_argument("-y", "--yes", action="store_true", help="answer yes to every question")
    join_cmd.add_argument("--no-hooks", action="store_true", help="do not install agent hooks")
    join_cmd.add_argument(
        "--status-line",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="show Hivelane in Claude Code's status line (default: ask; never replaces your own)",
    )
    join_cmd.add_argument(
        "--bee",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="show the desktop bee (default: on; HIVELANE_BEE=0 also turns it off)",
    )
    join_cmd.add_argument("--foreground", action="store_true", help="run the daemon in this terminal (debugging, CI)")
    join_cmd.add_argument("--insecure", action="store_true", help="allow a plaintext ws:// relay on another machine")
    # The single-room foreground daemon used to answer to `join` too; it is
    # `hivelane daemon` now. Its flags are kept (hidden) to say so.
    join_cmd.add_argument("--server", default=None, help=argparse.SUPPRESS)
    join_cmd.add_argument("--agent", default=None, help=argparse.SUPPRESS)
    join_cmd.set_defaults(func=cmd_join)
