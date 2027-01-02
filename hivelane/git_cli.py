"""`hivelane githook` and `hivelane ghost-merge`: the commands that work on the
repo's own git. The work is hivelane/githook.py's and hivelane/ghost_merge.py's.

Git runs `githook post-commit` and `post-rewrite` after every commit; those go
straight to provenance_cli from cli.main and only get here through --help or
odd arguments.
"""

from __future__ import annotations

import argparse
from typing import Any

from hivelane.cli_common import CommandFailed, project_root, resolve_port, say


def cmd_githook(args: argparse.Namespace) -> int:
    import subprocess

    from hivelane import githook

    root = project_root(args.root)
    if args.githook_command == "run":
        return githook.run(root, resolve_port(args.port), strict=args.strict, say=lambda t: say(t, err=True))
    if args.githook_command in ("post-commit", "post-rewrite"):
        from hivelane import provenance_cli

        return provenance_cli.run_githook(args.githook_command, list(getattr(args, "kind", None) or []), str(root))
    if args.githook_command == "probe":
        return githook.probe(root, resolve_port(args.port))
    try:
        if args.githook_command == "install":
            say(githook.install(root, blame=not args.no_blame, outcomes=args.outcomes))
        else:
            say(githook.uninstall(root))
    except (RuntimeError, OSError, subprocess.CalledProcessError) as exc:
        raise CommandFailed(f"githook {args.githook_command}: {exc}") from None
    return 0


def cmd_ghost_merge(args: argparse.Namespace) -> int:
    from hivelane import ghost_merge

    try:
        say(ghost_merge.trust_command(project_root(args.root), revoke=args.revoke))
    except (ValueError, OSError) as exc:
        raise CommandFailed(f"ghost-merge trust: {exc}") from None
    return 0


def register_githook(sub: Any, port_help: str, root_help: str) -> None:
    """Add `hivelane githook` to the CLI's parser."""
    githook_cmd = sub.add_parser(
        "githook", help="git hooks: pre-commit check against teammates' edits, prompt-blame notes on commit"
    )
    githook_sub = githook_cmd.add_subparsers(dest="githook_command", required=True, metavar="ACTION")
    for action, text in (("install", "install pre-commit, post-commit and post-rewrite (chaining any existing hooks)"),
                         ("uninstall", "remove and restore any previous hooks"),
                         ("run", "check staged files (called by the pre-commit hook)"),
                         ("post-commit", "attach prompt-blame notes to HEAD (called by the hook)"),
                         ("post-rewrite", "carry notes across amend/rebase (called by the hook)"),
                         ("probe", "look for merge conflicts and landed changes now (called by the outcome hooks)")):
        p = githook_sub.add_parser(action, help=text)
        p.add_argument("--root", default=None, metavar="PATH", help=root_help)
        if action == "install":
            p.add_argument("--no-blame", action="store_true", help="no prompt-blame hooks (post-commit, and post-rewrite unless --outcomes)")
        if action in ("run", "probe"):
            p.add_argument("--port", type=int, default=None, help=port_help)
        if action == "run":
            p.add_argument("--strict", action="store_true", help="fail the commit when a teammate touched a staged file")
        if action == "post-rewrite":
            p.add_argument("kind", nargs="*", help="amend or rebase (from git)")
        if action == "install":
            p.add_argument(
                "--outcomes",
                action="store_true",
                help="also install post-merge and post-rewrite hooks that label past warnings from merge outcomes",
            )
        p.set_defaults(func=cmd_githook)


def register_ghost_merge(sub: Any, root_help: str) -> None:
    """Add `hivelane ghost-merge` to the CLI's parser."""
    ghost_cmd = sub.add_parser(
        "ghost-merge", help="rehearse merging teammates' in-flight work (docs/ghost-merge.md)"
    )
    ghost_sub = ghost_cmd.add_subparsers(dest="ghost_command", required=True, metavar="ACTION")
    ghost_trust = ghost_sub.add_parser(
        "trust", help="allow the check command in this repo's .hivelane.toml to run"
    )
    ghost_trust.add_argument("--root", default=None, metavar="PATH", help=root_help)
    ghost_trust.add_argument("--revoke", action="store_true", help="forget the trusted command")
    ghost_trust.set_defaults(func=cmd_ghost_merge)
