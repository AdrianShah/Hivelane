"""The commands that run or stop Hivelane's background pieces: `down`, `leave` and
`bee`, and the daemon in the foreground or at login (`serve`, `service`,
`daemon`). `hivelane up` is what starts them normally.

Modules only a running command needs are imported inside it: this one loads with
the parser, for every command.
"""

from __future__ import annotations

import argparse
import os
from typing import Any

from hivelane import cli_common
from hivelane.cli_common import CommandFailed, ConfigError, project_root, resolve_port, resolve_root, say, service_errors

# hivelane.constants, not hivelane.daemon/protocol: those import fastapi,
# uvicorn and pydantic, which cost every command (even --help) a second.
from hivelane.constants import AGENT_KINDS, DEFAULT_SERVER
from hivelane.hook_fast import DEFAULT_PORT


def cmd_down(args: argparse.Namespace) -> int:
    port = resolve_port(args.port)
    svc = cli_common.load_service()
    was_running = svc.is_running(port)
    # Called even when nothing answers: stop() also clears a hung daemon that
    # still holds the port.
    with service_errors(svc, "could not stop the daemon"):
        stopped = svc.stop(port)
    if not stopped:
        raise CommandFailed(f"the daemon on port {port} did not stop in time")
    from hivelane import bee

    bee.stop()
    if was_running:
        say("hivelane: daemon stopped. Hooks stay installed; agents run uncoordinated until `hivelane up`.")
    else:
        say(f"hivelane: no daemon running on port {port}")
    return 0


def cmd_leave(args: argparse.Namespace) -> int:
    from hivelane import config as cfg
    from hivelane import room_config

    root = project_root(args.root)
    port = resolve_port(args.port)
    svc = cli_common.load_service()
    if svc.is_running(port):
        with service_errors(svc, "could not disconnect this repo"):
            removed = svc.disconnect_repo(port, root)
        if removed:
            say(f"hivelane: disconnected {root} from its room")
        else:
            say(f"hivelane: {root} was not connected")
    else:
        say(f"hivelane: no daemon running on port {port}; nothing to disconnect")

    if args.forget:
        repo_id = room_config.repo_id_for_root(root)
        try:
            forgot_personal = cfg.forget_checkout(root, repo_id)
        except cfg.ConfigFileError as exc:
            raise ConfigError(str(exc)) from None
        project = cfg.find_project_config(root)
        if project is None:
            if forgot_personal:
                say(
                    f"hivelane: forgot the remembered room for {root}; the next `hivelane up` "
                    "creates a new one"
                )
            else:
                say(f"hivelane: no {cfg.PROJECT_FILE} or remembered room to forget")
            return 0
        try:
            forgotten = cfg.remove_project_keys(project.parent, "room")
        except cfg.ConfigFileError as exc:
            raise ConfigError(str(exc)) from None
        if forgotten:
            say(
                f"hivelane: removed the room from {project}; the next `hivelane up` "
                "creates a new one (commit the change to move the whole team)"
            )
        elif forgot_personal:
            say(f"hivelane: forgot the remembered room for {root}")
        else:
            say(f"hivelane: {project} has no room set")
    return 0


def cmd_bee(args: argparse.Namespace) -> int:
    from hivelane import bee

    if args.action == "on":
        shown = bee.start(resolve_port(args.port), force=True)
        say(f"hivelane: desktop bee {shown}")
        return 0 if shown.startswith("on") else 1
    if args.action == "off":
        bee.stop(hide=True)
        say("hivelane: desktop bee off (`hivelane bee on` brings it back; `hivelane up` leaves it off until then)")
        return 0
    say(f"hivelane: desktop bee {bee.describe()}")
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    port = resolve_port(args.port)
    svc = cli_common.load_service()
    try:
        with service_errors(svc, "the daemon failed"):
            return int(svc.serve(port) or 0)
    except KeyboardInterrupt:
        say("\nhivelane: stopped")
        return 0


def cmd_service_install(args: argparse.Namespace) -> int:
    port = resolve_port(args.port)
    svc = cli_common.load_service()
    with service_errors(svc, "could not install autostart"):
        message = svc.install_autostart(port)
    say(f"hivelane: {message}")
    return 0


def cmd_service_uninstall(args: argparse.Namespace) -> int:
    svc = cli_common.load_service()
    with service_errors(svc, "could not remove autostart"):
        message = svc.uninstall_autostart()
    say(f"hivelane: {message}")
    return 0


def cmd_daemon(args: argparse.Namespace) -> int:
    import asyncio

    from hivelane.daemon import Daemon
    from hivelane.room_args import check_transport

    check_transport(args.server, getattr(args, "insecure", False))
    daemon = Daemon(
        room=args.room,
        name=args.name,
        agent=args.agent,
        server=args.server,
        port=resolve_port(args.port),
        root=resolve_root(args.root),
        invite_secret=args.invite or os.environ.get("HIVELANE_INVITE") or None,
    )
    try:
        return asyncio.run(daemon.run())
    except KeyboardInterrupt:
        print("\nhivelane: stopped")
        return 0


def register(sub: Any, port_help: str, root_help: str) -> None:
    """Add `hivelane bee`, `down` and `leave` to the CLI's parser."""
    bee_cmd = sub.add_parser("bee", help="show or hide the desktop bee (menu bar, system tray or screen-edge room status)")
    bee_cmd.add_argument("action", choices=["on", "off", "status"], nargs="?", default="status")
    bee_cmd.add_argument("--port", type=int, default=None, help=port_help)
    bee_cmd.set_defaults(func=cmd_bee)

    down = sub.add_parser("down", help="stop the background daemon (hooks stay installed)")
    down.add_argument("--port", type=int, default=None, help=port_help)
    down.set_defaults(func=cmd_down)

    leave = sub.add_parser("leave", help="disconnect this repo from its room")
    leave.add_argument("--forget", action="store_true", help="also remove the room from .hivelane.toml")
    leave.add_argument("--root", default=None, metavar="PATH", help=root_help)
    leave.add_argument("--port", type=int, default=None, help=port_help)
    leave.set_defaults(func=cmd_leave)


def register_serving(sub: Any, port_help: str) -> None:
    """Add `hivelane serve`, `service` and `daemon` to the CLI's parser."""
    serve = sub.add_parser("serve", help="run the multi-repo daemon in the foreground")
    serve.add_argument("--port", type=int, default=None, help=port_help)
    serve.set_defaults(func=cmd_serve)

    service = sub.add_parser("service", help="start the daemon automatically at login")
    service_sub = service.add_subparsers(dest="service_command", required=True, metavar="ACTION")
    service_install = service_sub.add_parser("install", help="register the daemon to start at login")
    service_install.add_argument("--port", type=int, default=None, help=port_help)
    service_install.set_defaults(func=cmd_service_install)
    service_uninstall = service_sub.add_parser("uninstall", help="remove the login item")
    service_uninstall.set_defaults(func=cmd_service_uninstall)

    run = sub.add_parser("daemon", help="run a single-room daemon in the foreground (advanced)")
    run.add_argument("room", help="room code, e.g. TEAM42")
    run.add_argument("--name", required=True, help="your display name in the room")
    run.add_argument("--server", default=DEFAULT_SERVER, help=f"relay ws base (default {DEFAULT_SERVER})")
    run.add_argument("--agent", default="claude-code", choices=AGENT_KINDS, help="agent you are driving")
    run.add_argument("--insecure", action="store_true", help="allow a plaintext ws:// relay on another machine")
    run.add_argument("--port", type=int, default=None, help=f"loopback port (default {DEFAULT_PORT})")
    run.add_argument(
        "--invite",
        default=None,
        metavar="SECRET",
        help="the room's invite secret (the #invite= part of an invite link; also HIVELANE_INVITE), "
        "so this daemon is let in without an owner's approval",
    )
    run.add_argument(
        "--root",
        default=None,
        metavar="PATH",
        help="project directory file paths are keyed against (default: the git repo "
        "around each agent's cwd); outside git, every teammate must pass one",
    )
    run.set_defaults(func=cmd_daemon)
