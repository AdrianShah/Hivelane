"""`hivelane hook install` and `uninstall`: put Hivelane's hooks in an agent's
settings, and take them out. The JSON merge logic lives in
hivelane.adapters.hook_install, shared by every adapter whose hooks config is
Claude-Code-shaped; the wrappers here keep the CLI's ConfigError contract.

`hivelane hook <agent>`, which agents run around every edit, never gets here:
cli.route_hook sends it down the fast path before a parser exists.
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any, Callable, Optional

from hivelane import cli_common
from hivelane.cli_common import ConfigError


def hook_scope(global_scope: bool) -> tuple[str, Optional[Path]]:
    """(scope, root) for `hivelane hook install/uninstall`: the user's config,
    or the project's, the git repo around the cwd (where the agent reads its
    project config), else the cwd itself."""
    if global_scope:
        return "user", None
    return "project", cli_common.find_git_root() or Path.cwd()


def settings_path(global_scope: bool, agent: str = "claude-code") -> Path:
    from hivelane import adapters

    return adapters.load(agent).settings_path(*hook_scope(global_scope))


def load_settings(path: Path) -> dict[str, Any]:
    """Parse an existing settings file, or raise ConfigError (never {} for
    content it failed to understand: the caller writes this file back)."""
    from hivelane.adapters import hook_install

    try:
        return hook_install.load_settings(path)
    except hook_install.SettingsError as exc:
        raise ConfigError(str(exc)) from None


def path_warning(command: str) -> Optional[str]:
    """A note for the user when the installed hook had to use an absolute
    command because `hivelane` is not on PATH."""
    from hivelane.adapters import hook_install

    if hook_install.hivelane_on_path():
        return None
    return (
        f"`hivelane` is not on PATH here, so the hook runs {command.rsplit(' hook ', 1)[0]} by absolute path. "
        "If this settings file is shared with teammates, put hivelane on PATH and reinstall instead."
    )


CODEX_REVIEW = "Codex asks you to review and trust new hooks (`/hooks`) before they run."


def turn_end_line(change: Any) -> str:
    """One hivelane.turn_end_hooks.Change, for the user."""
    if change.error:
        return f"{change.label}'s end-of-turn hook for autopilot was not changed: {change.error}"
    return f"set {change.label}'s end-of-turn hook for autopilot in {change.path} ({', '.join(change.events)})"


def cmd_hook_install(args: argparse.Namespace) -> int:
    from hivelane import adapters

    adapter = adapters.load(args.target)
    from hivelane.adapters import hook_install

    path = settings_path(args.global_scope, args.target)
    scope, root = hook_scope(args.global_scope)
    try:
        # Through the adapter: not every agent's file has Claude Code's shape.
        changes = adapter.install(scope, root)
    except hook_install.SettingsError as exc:
        raise ConfigError(str(exc)) from None
    from hivelane import turn_end_hooks

    if args.autopilot and not adapter.turn_end_settings():
        print(f"hivelane: there is no separate autopilot hook to add for {adapter.label}")
    turn_end = (turn_end_hooks.install if args.autopilot else turn_end_hooks.sync)([args.target])
    for change in turn_end:
        print(f"hivelane: {turn_end_line(change)}")
    code = 1 if any(change.error for change in turn_end) else 0
    if not changes:
        if not turn_end:
            print(f"hivelane: hooks already installed in {path}, nothing to do")
        elif args.target == "codex" and not code:
            print(f"  {CODEX_REVIEW}")
        return code
    command = adapter.hook_command
    print(f"hivelane: added hooks to {path}")
    for event in changes:
        print(f"  + {event} -> {command}")
    warning = path_warning(command)
    if warning:
        print(f"  ! {warning}")
    if args.target == "codex":
        print(f"  {CODEX_REVIEW}")
    return code


def cmd_hook_uninstall(args: argparse.Namespace) -> int:
    from hivelane import adapters
    from hivelane.adapters import hook_install

    path = settings_path(args.global_scope, args.target)
    scope, root = hook_scope(args.global_scope)
    try:
        changes = adapters.load(args.target).uninstall(scope, root)
    except hook_install.SettingsError as exc:
        raise ConfigError(str(exc)) from None
    if not args.global_scope and adapters.load(args.target).turn_end_state():
        # It serves every repo, so it goes with the user-level hooks.
        print(
            "hivelane: the end-of-turn hook for autopilot is in your user-level settings and stays; "
            f"`hivelane hook uninstall {args.target} --global` removes it"
        )
    if not changes:
        print(f"hivelane: no hivelane hooks found in {path}")
        return 0
    print(f"hivelane: removed hooks from {path}")
    for event in changes:
        print(f"  - {event}")
    return 0


def register(sub: Any, run_hook: Callable[[argparse.Namespace], int]) -> None:
    """Add `hivelane hook` to the CLI's parser; `run_hook` (cli.cmd_hook_agent)
    handles an agent's own invocation."""
    hook = sub.add_parser("hook", help="agent hook entrypoint and installation")
    hook_sub = hook.add_subparsers(dest="hook_command", required=True)

    # Normally reached only for --help: main() routes the hook around this parser.
    from hivelane import adapters

    for agent_id in adapters.ids():
        label = adapters.load(agent_id).label
        hook_cmd = hook_sub.add_parser(agent_id, help=f"handle one {label} hook invocation")
        hook_cmd.add_argument("--port", type=int, default=None)
        hook_cmd.add_argument(
            "--hold",
            type=int,
            default=0,
            metavar="SECONDS",
            help="let a blocked edit wait this long for its turn, or a finished agent for its next task "
            "(keep it well under the hook's timeout; 0: never)",
        )
        hook_cmd.set_defaults(func=run_hook)

    install = hook_sub.add_parser("install", help="install hivelane hooks into an agent's hooks config")
    install.add_argument("target", choices=list(adapters.ids()))
    install.add_argument(
        "--global",
        dest="global_scope",
        action="store_true",
        help="use the user-level config (~/.claude, ~/.codex, ~/.cursor, ~/.gemini)",
    )
    install.add_argument(
        "--autopilot",
        action="store_true",
        help="also add the end-of-turn hook autopilot needs, to your user-level config",
    )
    install.set_defaults(func=cmd_hook_install)

    uninstall = hook_sub.add_parser("uninstall", help="remove hivelane hooks from an agent's hooks config")
    uninstall.add_argument("target", choices=list(adapters.ids()))
    uninstall.add_argument("--global", dest="global_scope", action="store_true")
    uninstall.set_defaults(func=cmd_hook_uninstall)
