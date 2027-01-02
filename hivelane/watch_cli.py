"""`hivelane mcp`, `watch` and `run`: for agents without native hooks. An MCP
server they can ask, and a file watcher that shares their edits after the fact
(hivelane/mcp_server.py, hivelane/watch.py).
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from hivelane.cli_common import ConfigError, project_root, resolve_port, say


def poll_interval(raw: str) -> float:
    """--interval: a positive number of seconds (0 would busy-loop, and a
    negative one crashes the poll loop's sleep)."""
    import math

    try:
        value = float(raw)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{raw!r} is not a number of seconds") from None
    if not math.isfinite(value) or value < 0.05 or value > 3600:
        raise argparse.ArgumentTypeError("the interval must be between 0.05 and 3600 seconds")
    return value


def cmd_mcp(args: argparse.Namespace) -> int:
    from hivelane import mcp_server

    if args.print_config:
        print(mcp_server.config_snippet(args.agent, args.port))
        return 0
    if args.agents_md:
        print(mcp_server.AGENTS_MD, end="")
        return 0
    return mcp_server.run(resolve_port(args.port), args.agent)


def cmd_watch(args: argparse.Namespace) -> int:
    from hivelane import watch
    from hivelane.config import load_config

    root = project_root(args.root)
    ignore = tuple(getattr(load_config(root), "ignore", ()) or ())
    port = resolve_port(args.port)
    watcher = watch.Watcher(root, watch.daemon_poster(port, say), agent=args.agent, ignore=ignore)
    say(f"hivelane watch: watching {root} for {args.agent} (observe only: warns after the fact). Ctrl+C to stop.")
    try:
        watcher.run(args.interval)
    except KeyboardInterrupt:
        say("hivelane watch: stopped")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    from hivelane import watch
    from hivelane.config import load_config

    argv = list(args.cmd)
    if argv and argv[0] == "--":
        argv = argv[1:]
    if not argv:
        raise ConfigError(
            "hivelane run: no command given, e.g. `hivelane run aider` or `hivelane run --agent unknown -- mytool`"
        )

    agent = args.agent or Path(argv[0]).stem.lower()
    root = project_root(args.root)
    ignore = tuple(getattr(load_config(root), "ignore", ()) or ())
    port = resolve_port(args.port)
    watcher = watch.Watcher(root, watch.daemon_poster(port, say), agent=agent, ignore=ignore)
    say(f"hivelane run: watching {root} as {watcher.agent} while `{argv[0]}` runs (observe only: warns after the fact)")
    code = watch.run_wrapped(argv, watcher, interval=args.interval, say=say)
    say(f"hivelane run: {argv[0]} exited ({code}); watcher stopped")
    return code


def register(sub: Any, port_help: str, root_help: str) -> None:
    """Add `hivelane mcp`, `watch` and `run` to the CLI's parser."""
    mcp = sub.add_parser("mcp", help="MCP server (stdio) for agents without native hooks")
    mcp.add_argument("--agent", default="unknown", help="agent id reported to the room (default: unknown)")
    mcp.add_argument("--port", type=int, default=None, help=port_help)
    mcp.add_argument("--print-config", action="store_true", help="print a JSON config snippet for an MCP client")
    mcp.add_argument("--agents-md", action="store_true", help="print an instruction block for AGENTS.md / CLAUDE.md")
    mcp.set_defaults(func=cmd_mcp)

    watch_cmd = sub.add_parser("watch", help="observe-only file watcher for agents without hooks (e.g. aider)")
    watch_cmd.add_argument("--agent", default="unknown", help="agent id, e.g. aider")
    watch_cmd.add_argument("--interval", type=poll_interval, default=1.0, help="poll interval in seconds (default 1)")
    watch_cmd.add_argument("--root", default=None, metavar="PATH", help=root_help)
    watch_cmd.add_argument("--port", type=int, default=None, help=port_help)
    watch_cmd.set_defaults(func=cmd_watch)

    run_cmd = sub.add_parser(
        "run",
        help="run a hookless agent (e.g. aider) with an observe-only watcher",
        description="Run COMMAND in this terminal while `hivelane watch` shares its edits. "
        "An `-m/--message` argument is posted as the agent's intent first. "
        "Exits with COMMAND's exit code.",
    )
    run_cmd.add_argument(
        "--agent",
        default=None,
        help="agent id reported to the room (default: the command name, e.g. aider; unknown ids read as unknown)",
    )
    run_cmd.add_argument("--interval", type=poll_interval, default=1.0, help="poll interval in seconds (default 1)")
    run_cmd.add_argument("--root", default=None, metavar="PATH", help=root_help)
    run_cmd.add_argument("--port", type=int, default=None, help=port_help)
    run_cmd.add_argument(
        "cmd",
        nargs=argparse.REMAINDER,
        metavar="COMMAND [ARGS...]",
        help="command to run, e.g. aider -m 'fix the login bug'",
    )
    run_cmd.set_defaults(func=cmd_run)
