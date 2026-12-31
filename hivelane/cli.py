"""Hivelane: live coordination for parallel AI coding agents.

`hivelane up` in a git repo installs agent hooks, creates or joins the repo's
room, and connects it through a background daemon. `hivelane doctor` explains
what is wrong when something is.
"""

from __future__ import annotations

# Module-level imports here are paid by every `hivelane hook claude-code`, which
# Claude Code spawns as a fresh process around every edit. Keep them to what the
# hook itself needs: the daemon stack (fastapi, uvicorn, websockets, pydantic,
# httpx) and even argparse/json/pathlib/typing are imported inside the functions
# that need them. scripts/bench_hook.py measures the result.
import sys

from hivelane import cli_common, hook_fast
from hivelane.cli_common import CommandFailed, ConfigError, project_root, resolve_port, say
from hivelane.hook_fast import DEFAULT_PORT

# Type checkers treat any name TYPE_CHECKING as True.
TYPE_CHECKING = False
if TYPE_CHECKING:
    import argparse
    from typing import Any, Optional, Sequence

# hivelane.mcp_server still looks these up on this module. They are found on
# first use, so the hook does not pay for the modules they moved to.
_MOVED = {
    "find_git_root": "hivelane.cli_common",
    "find_repo_entry": "hivelane.status_cli",
    "normalize_relay": "hivelane.room_args",
    "room_argument": "hivelane.room_args",
}


def __getattr__(name: str) -> Any:
    if name not in _MOVED:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    import importlib

    return getattr(importlib.import_module(_MOVED[name]), name)


# --- hook entrypoint ---------------------------------------------------------


HOOK_HELP_FLAGS = ("-h", "--help")


def run_hook(port_arg: Optional[int], agent: str = "claude-code", hold: float = 0.0) -> int:
    """Fails open unconditionally: any problem means exit 0 and no decision, so
    a dead or slow daemon can never stall or break the user's agent. The work
    itself lives in hivelane.hook_fast, which is stdlib-only."""
    try:
        port = resolve_port(port_arg)
    except ConfigError as exc:
        print(f"hivelane: {exc}, proceeding without coordination", file=sys.stderr)
        return 0
    return hook_fast.run_agent(agent, port, hold)


def cmd_hook_agent(args: argparse.Namespace) -> int:
    return run_hook(args.port, args.hook_command, float(args.hold))


def parse_hook_args(argv: Sequence[str]) -> tuple[Optional[int], int]:
    """The hook's flags, `--port N` / `--port=N` and `--hold N`, by hand.

    Raises ValueError on anything else. Not argparse: building a parser costs
    the hook ~20 ms of imports (argparse sizes its help formatter through
    shutil) on every edit, for two optional integers.
    """
    port: Optional[int] = None
    hold = 0
    rest = list(argv)
    while rest:
        arg = rest.pop(0)
        if arg == "--port" and rest:
            port = int(rest.pop(0))
        elif arg.startswith("--port="):
            port = int(arg.partition("=")[2])
        elif arg == "--hold" and rest:
            hold = int(rest.pop(0))
        else:
            raise ValueError(f"unexpected argument {arg!r}")
    return port, hold


def run_hook_fast_path(argv: Sequence[str], agent: str = "claude-code") -> int:
    """`hivelane hook <agent> [--port N]` without building the full parser,
    whose choices and defaults come from the pydantic-backed modules.

    A bad flag must still fail open: argparse would exit 2, and Claude Code
    (and Codex) read exit 2 from a PreToolUse hook as "block this edit", so a
    typo in a hooks config would stall every edit.
    """
    try:
        port_arg, hold = parse_hook_args(argv)
    except ValueError as exc:
        print(f"hivelane: {exc}, proceeding without coordination", file=sys.stderr)
        return 0
    return run_hook(port_arg, agent, float(hold))


HOOK_ADMIN_COMMANDS = ("install", "uninstall")


def route_hook(rest: Sequence[str]) -> Optional[int]:
    """`hivelane hook ...` routing, before argparse ever sees it.

    An agent invocation (`hook <id> ...`) goes down the fast path. Anything
    else that is not `install`/`uninstall` or a help request is an agent hook
    hivelane does not understand, an id from a newer (or older) hivelane, a
    typo, a missing id, and exits 0 with a note on stderr: argparse would
    exit 2, which every supported agent reads as "block this edit", stalling
    every edit until someone removes the hook. None means "let argparse
    handle it" (install, uninstall, --help).
    """
    if any(a in HOOK_HELP_FLAGS for a in rest):
        return None
    if rest and rest[0] in HOOK_ADMIN_COMMANDS:
        return None
    from hivelane.adapters import REGISTRY

    if rest and rest[0] in REGISTRY:
        return run_hook_fast_path(rest[1:], rest[0])
    try:
        known = ", ".join(REGISTRY)
        # The unknown id is not echoed: argv can carry secrets (`--invite`),
        # and the list of known agents says enough.
        what = "unknown agent" if rest else "no agent given"
        print(
            f"hivelane: hook: {what} (this hivelane knows: {known}), proceeding without coordination",
            file=sys.stderr,
        )
    except Exception:  # noqa: BLE001 - a broken stderr must not change the exit code
        pass
    return 0


# --- commands that are handed the daemon -----------------------------------------
# Their modules import nothing of the CLI's: they get how to call the daemon,
# print and ask from here.


def cmd_task(args: argparse.Namespace) -> int:
    """`hivelane task ...`: the room's shared task list (hivelane/tasks_cli.py)."""
    from hivelane import tasks_cli

    port = resolve_port(args.port)
    return tasks_cli.cmd_task(
        args,
        call=lambda body: cli_common.daemon_call(port, "/tasks", body, timeout=tasks_cli.REQUEST_TIMEOUT),
        say=say,
    )


def cmd_kickoff(args: argparse.Namespace) -> int:
    """`hivelane kickoff ...`: the room's shared plan (hivelane/kickoff_cli.py)."""
    from hivelane import kickoff_cli

    port = resolve_port(args.port)
    return kickoff_cli.cmd_kickoff(
        args,
        post=lambda path, body: cli_common.daemon_call(port, path, body, timeout=kickoff_cli.REQUEST_TIMEOUT),
        say=say,
        confirm=lambda question: cli_common.confirm(question, assume_yes=False, default=False),
    )


def cmd_order(args: argparse.Namespace) -> int:
    """`hivelane order`: a suggested landing order for the room's unpushed
    work (hivelane/order_cli.py, server/merge_order.py)."""
    from hivelane import order_cli

    port = resolve_port(args.port)
    return order_cli.cmd_order(
        args,
        call=lambda body: cli_common.daemon_call(port, "/order", body, timeout=order_cli.REQUEST_TIMEOUT),
        say=say,
    )


def cmd_landing(args: argparse.Namespace) -> int:
    """`hivelane landing ...`: what finished work waits for before others can
    build on it (hivelane/landing_cli.py)."""
    from hivelane import landing_cli

    port = resolve_port(args.port)
    return landing_cli.cmd_landing(
        args,
        call=lambda body: cli_common.daemon_call(port, "/landing", body, timeout=landing_cli.REQUEST_TIMEOUT),
        say=say,
    )


def cmd_github(args: argparse.Namespace) -> int:
    """`hivelane github mirror ...`: tasks as issues (hivelane/github_cli.py)."""
    from hivelane import github_cli

    port = resolve_port(args.port)
    return github_cli.cmd_github(
        args,
        call=lambda body: cli_common.daemon_call(port, "/github", body, timeout=github_cli.REQUEST_TIMEOUT),
        say=say,
    )


def cmd_explore(args: argparse.Namespace) -> int:
    """`hivelane explore ...`: shared exploration memory (hivelane/explore_cli.py)."""
    from hivelane import explore_cli

    port = resolve_port(args.port)
    return explore_cli.cmd_explore(
        args,
        call=lambda body: cli_common.daemon_call(port, "/exploration", body, timeout=explore_cli.REQUEST_TIMEOUT),
        say=say,
    )


def cmd_negotiate(args: argparse.Namespace) -> int:
    """`hivelane ask` / `reply` / `yield` / `requests` (hivelane/negotiate_cli.py)."""
    from hivelane import negotiate_cli

    port = resolve_port(args.port)
    return negotiate_cli.cmd_negotiate(
        args,
        call=lambda body: cli_common.daemon_call(port, "/negotiate", body, timeout=negotiate_cli.REQUEST_TIMEOUT),
        say=say,
        decide=lambda body: cli_common.daemon_call(port, "/approvals", body, timeout=negotiate_cli.REQUEST_TIMEOUT),
    )


def cmd_autopilot(args: argparse.Namespace) -> int:
    """`hivelane autopilot on | off | status | approve` (hivelane/autopilot_cli.py)."""
    from hivelane import autopilot_cli

    port = resolve_port(args.port)
    return autopilot_cli.cmd_autopilot(
        args,
        call=lambda path, body: cli_common.daemon_call(port, path, body, timeout=autopilot_cli.REQUEST_TIMEOUT),
        say=say,
    )


# --- parser and main ---------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    # The command modules are imported here, at parse time, so every command,
    # even --help, pays for what they import at their top. They keep that light
    # and load the rest (httpx, pydantic, the daemon) inside the commands. None
    # of them imports this module back.
    import argparse

    from hivelane import (
        __version__,
        autopilot_cli,
        daemon_cli,
        doctor_cli,
        explore_cli,
        git_cli,
        github_cli,
        hooks_cli,
        kickoff_cli,
        landing_cli,
        links_cli,
        negotiate_cli,
        order_cli,
        provenance_cli,
        relay_cli,
        room_cli,
        stats_cli,
        status_cli,
        tasks_cli,
        up_cli,
        wait_cli,
        watch_cli,
    )

    parser = argparse.ArgumentParser(
        prog="hivelane",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"hivelane {__version__}")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    port_help = f"daemon loopback port (default {DEFAULT_PORT}, or HIVELANE_PORT)"
    root_help = "project directory (default: the git repo around the current directory)"

    # In the order `hivelane --help` lists them.
    up_cli.register_up(sub, port_help, root_help)
    links_cli.register_invite(sub, root_help)
    up_cli.register_join(sub, port_help, root_help)
    daemon_cli.register(sub, port_help, root_help)
    status_cli.register(sub, port_help)
    wait_cli.register(sub, port_help)
    tasks_cli.register(sub, port_help, cmd_task)
    kickoff_cli.register(sub, port_help, cmd_kickoff)
    explore_cli.register(sub, port_help, cmd_explore)
    landing_cli.register(sub, port_help, cmd_landing)
    order_cli.register(sub, port_help, cmd_order)
    github_cli.register(sub, port_help, cmd_github)
    negotiate_cli.register(sub, port_help, cmd_negotiate)
    autopilot_cli.register(sub, port_help, cmd_autopilot)
    doctor_cli.register(sub, port_help, root_help)
    links_cli.register_open(sub, root_help)
    daemon_cli.register_serving(sub, port_help)
    room_cli.register(sub, port_help, root_help)
    hooks_cli.register(sub, cmd_hook_agent)
    watch_cli.register(sub, port_help, root_help)
    git_cli.register_githook(sub, port_help, root_help)
    provenance_cli.register(sub, root_help, project_root, CommandFailed)
    git_cli.register_ghost_merge(sub, root_help)
    stats_cli.register(sub, port_help, root_help)
    relay_cli.register(sub)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "hook":
        routed = route_hook(argv[1:])
        if routed is not None:
            return routed
    if argv[:1] == ["githook"] and argv[1:2] in (["post-commit"], ["post-rewrite"]):
        # Run by git after every commit: straight to the work, no parser, and
        # never a failure (hivelane/provenance_cli.py).
        from hivelane import provenance_cli

        return provenance_cli.run_githook(argv[1], argv[2:])
    args = build_parser().parse_args(argv)

    from hivelane.config import ConfigFileError

    try:
        return args.func(args)
    except (ConfigError, ConfigFileError) as exc:
        say(f"hivelane: {exc}", err=True)
        return 2
    except CommandFailed as exc:
        say(f"hivelane: {exc}", err=True)
        return 1
    except Exception as exc:
        # A daemon problem outside any `service_errors` block (a token the
        # daemon refuses, say) is still reported, not a traceback.
        service = sys.modules.get("hivelane.service")
        error_type = getattr(service, "ServiceError", None)
        if error_type is not None and isinstance(exc, error_type):
            say(f"hivelane: {exc}", err=True)
            return 1
        raise


if __name__ == "__main__":
    raise SystemExit(main())
