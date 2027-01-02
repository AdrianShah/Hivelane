"""`hivelane invite` and `hivelane open`: this repo's room as a link, to send to a
teammate or to open in the browser. hivelane/links.py builds the URLs.

Modules only a running command needs are imported inside it: this one loads with
the parser, for every command.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Any, Optional

from hivelane.cli_common import ConfigError, project_root, say


def _copy_to_clipboard(text: str) -> bool:
    """Copy `text` to the OS clipboard when a standard tool is available."""
    import shutil
    import subprocess

    commands: list[list[str]] = []
    if sys.platform == "darwin":
        commands.append(["pbcopy"])
    elif os.name == "nt":
        commands.append(["clip"])
    else:
        commands.extend([["wl-copy"], ["xclip", "-selection", "clipboard"], ["xsel", "--clipboard", "--input"]])
    for cmd in commands:
        if shutil.which(cmd[0]) is None:
            continue
        try:
            done = subprocess.run(cmd, input=text, text=True, capture_output=True, timeout=3, check=False)
        except (OSError, subprocess.SubprocessError):
            continue
        if done.returncode == 0:
            return True
    return False


def cmd_invite(args: argparse.Namespace) -> int:
    import json

    from hivelane import config as cfg
    from hivelane.links import invite_url
    from hivelane.relay_rooms import fetch_invite_secret
    from hivelane.room_args import normalize_relay, normalize_room
    from hivelane.room_config import (
        current_invite_secret,
        effective_e2e,
        project_file_values,
        resolve_repo_room,
        save_secret,
    )

    try:
        start: Optional[Path] = project_root(args.root)
    except ConfigError:
        if args.root is not None:
            raise
        start = None

    relay_flag = normalize_relay(args.relay) if args.relay else None
    try:
        config = cfg.load_config(start, relay=relay_flag)
    except cfg.ConfigFileError as exc:
        raise ConfigError(str(exc)) from None

    if args.room:
        room: Optional[str] = normalize_room(args.room)
        relay = config.relay
    else:
        try:
            room, relay = resolve_repo_room(start, config)
        except cfg.ConfigFileError as exc:
            raise ConfigError(str(exc)) from None
        if relay_flag is not None:
            relay = relay_flag

    if not room:
        raise ConfigError("no room configured here; run `hivelane up` first (or pass --room CODE)")

    on_file = project_file_values(start) if start is not None else {}
    e2e_active = effective_e2e(config, room, on_file)
    key = None if args.no_key else config.room_key(room)
    if e2e_active and key is None and not args.no_key:
        say(
            f"hivelane: warning: room {room} is end-to-end encrypted, but this machine has no key for it; "
            "the invite link omits #key=",
            err=True,
        )

    owner = config.owner_token(room, relay=relay)
    if getattr(args, "rotate", False):
        if not owner:
            raise ConfigError(
                f"only an owner can rotate room {room}'s invite link, and this machine has no owner token for it"
            )
        invite: Optional[str] = fetch_invite_secret(relay, room, owner, rotate=True)
        if invite:
            save_secret("invite_secrets", room, invite, relay)
        say("hivelane: rotated the invite link; links sent before now only ask an owner to let them in", err=True)
    else:
        invite = current_invite_secret(config, relay, room)
    if invite is None:
        say(
            f"hivelane: note: no invite secret for room {room} on this machine; whoever uses this link "
            "waits for an owner's approval" + ("" if owner else " (ask the room's owner for their link)"),
            err=True,
        )

    url = invite_url(relay, room, key=key, invite=invite)
    if args.copy:
        if _copy_to_clipboard(url):
            say("hivelane: copied invite link to clipboard", err=True)
        else:
            say("hivelane: could not access system clipboard; copy the link below", err=True)

    if args.json:
        say(
            json.dumps(
                {
                    "room": room,
                    "relay": relay,
                    "e2e": bool(e2e_active or key),
                    "invite": invite is not None,
                    "owner": bool(owner),
                    "url": url,
                }
            )
        )
        return 0

    say(url)
    note = f'Teammates run: hivelane join "{url}"'
    if key or invite:
        note += " (the #fragment stays in the browser and is never sent to any server)"
    say(note, err=True)
    return 0


def cmd_open(args: argparse.Namespace) -> int:
    import webbrowser

    from hivelane import config as cfg
    from hivelane.links import room_url
    from hivelane.room_config import resolve_repo_room

    try:
        start = project_root(args.root)
    except ConfigError:
        if args.root is not None:
            raise
        start = None
    try:
        config = cfg.load_config(start)
        room, relay = resolve_repo_room(start, config)
    except cfg.ConfigFileError as exc:
        raise ConfigError(str(exc)) from None
    if not room:
        raise ConfigError(
            f"no room configured here (no {cfg.PROJECT_FILE} or remembered room); run `hivelane up` first"
        )
    url = room_url(relay, room)
    say(f"hivelane: opening {url}")
    if not webbrowser.open(url):
        say("hivelane: could not open a browser; visit the URL above")
    return 0


def register_invite(sub: Any, root_help: str) -> None:
    """Add `hivelane invite` to the CLI's parser."""
    invite_cmd = sub.add_parser(
        "invite",
        help="print a shareable invite link for this repo's room",
        description="Print a `<dashboard>/j/<ROOM>` invite link for teammates (carries ?relay= "
        "when needed, #invite= so they come straight in without approval, and #key= when e2e is enabled). "
        "An owner's link carries the relay's current invite secret.",
    )
    invite_cmd.add_argument("--root", default=None, metavar="PATH", help=root_help)
    invite_cmd.add_argument("--room", default=None, metavar="CODE", help="room code (default: this repo's)")
    invite_cmd.add_argument("--relay", default=None, metavar="URL", help="relay URL override")
    invite_cmd.add_argument("--no-key", action="store_true", help="omit the e2e room key fragment from the invite link")
    invite_cmd.add_argument("--copy", action="store_true", help="copy the invite link to the system clipboard")
    invite_cmd.add_argument(
        "--json", action="store_true", help="output JSON with room, relay, e2e, invite, owner and url"
    )
    invite_cmd.add_argument(
        "--rotate",
        action="store_true",
        help="owner only: replace the invite link (links sent before only ask for approval; people already let in stay)",
    )
    invite_cmd.set_defaults(func=cmd_invite)


def register_open(sub: Any, root_help: str) -> None:
    """Add `hivelane open` to the CLI's parser."""
    open_cmd = sub.add_parser("open", help="open this repo's room in the dashboard")
    open_cmd.add_argument("--root", default=None, metavar="PATH", help=root_help)
    open_cmd.set_defaults(func=cmd_open)
