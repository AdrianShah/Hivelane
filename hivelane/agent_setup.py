"""What `up` and `join` set up for the agents on this machine before they touch a
room: hooks for every agent found, the same hooks for linked worktrees, the
Hivelane section in the repo's agent instructions, and Claude Code's status line.

A project file that is a symlink or leads outside the repo is reported, never
written (adapters/base.py and agent_docs.py check).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

from hivelane import cli_common
from hivelane.cli_common import ConfigError, display_path, mark, say
from hivelane.hooks_cli import CODEX_REVIEW, path_warning, turn_end_line


def setup_hooks(root: Path, *, skip: bool, assume_yes: bool) -> None:
    """Install hooks for every detected agent Hivelane has an adapter for, plus
    Claude Code (the primary adapter) even when it was not detected."""
    from hivelane import detect

    found = detect.detect_agents()
    targets: list[tuple[Any, str]] = [(a.spec, a.evidence) for a in found if a.has_adapter]
    if not any(spec.id == detect.PRIMARY_AGENT for spec, _ in targets):
        primary = detect.get_agent(detect.PRIMARY_AGENT)
        if skip:
            targets.append((primary, "not detected"))  # reported as skipped below
        elif cli_common.confirm(
            f"{primary.label} was not found on this machine. Install its hooks anyway?",
            assume_yes=assume_yes,
        ):
            targets.append((primary, "not detected"))
        else:
            say(f"  {mark('skip')} {primary.label}: hooks not installed")

    scope = detect.HookScope.project(root)
    # One agent's unreadable config must not stop the others' hooks or the
    # rest of `up`; only the primary agent's is fatal, after the others ran.
    primary_error: Optional[ConfigError] = None
    wrote_any = False
    for spec, evidence in targets:
        if skip:
            say(f"  {mark('skip')} {spec.label} ({evidence}): hooks not installed (--no-hooks)")
            continue
        try:
            result = spec.install(scope)
        except (ConfigError, OSError) as exc:
            error = exc if isinstance(exc, ConfigError) else ConfigError(f"cannot write {spec.label}'s hooks: {exc}")
            if spec.id == detect.PRIMARY_AGENT:
                primary_error = error
            else:
                say(f"  {mark('fail')} {spec.label} ({evidence}): hooks not installed, {error}")
            continue
        where = display_path(result.path, root)
        if result.changed:
            wrote_any = True
            say(f"  {mark('ok')} {spec.label} ({evidence}): added hooks to {where} ({', '.join(result.added)})")
        else:
            say(f"  {mark('ok')} {spec.label} ({evidence}): hooks already in {where}")
    if not skip:
        from hivelane import turn_end_hooks

        for change in turn_end_hooks.sync([spec.id for spec, _ in targets]):
            wrote_any = wrote_any or not change.error
            say(f"  {mark('warn' if change.error else 'ok')} {turn_end_line(change)}")
            if change.agent == "codex" and not change.error:
                say(f"      {CODEX_REVIEW}")
    if not skip and primary_error is None and any(spec.id == detect.PRIMARY_AGENT for spec, _ in targets):
        wrote_any = cover_worktrees(root, assume_yes=assume_yes) or wrote_any
    if wrote_any:
        from hivelane.adapters import hook_install

        warning = path_warning(hook_install.hook_command_for(detect.PRIMARY_AGENT))
        if warning:
            say(f"  {mark('warn')} {warning}")
    if primary_error is not None:
        raise primary_error
    for agent in found:
        if not agent.has_adapter:
            hint = agent.spec.note or "adapter coming soon"
            say(f"  {mark('info')} {agent.label} ({agent.evidence}): detected, {hint}")


def cover_worktrees(root: Path, *, assume_yes: bool) -> bool:
    """Claude Code reads project hooks from the checkout it runs in, so a
    session in a linked git worktree (parallel agents, `claude --worktree`,
    the desktop app's worktree sessions) only has them when the settings file
    is committed. When it is not, offer the same hooks in the user's own
    Claude Code settings: they then fire in every worktree, and the daemon
    ignores a repo no room covers. True when that file was changed."""
    from hivelane import detect, gitinfo

    primary = detect.get_agent(detect.PRIMARY_AGENT)
    project_file = primary.adapter.settings_path(detect.HookScope.project(root)) if primary.adapter else None
    if project_file is None:
        return False
    try:
        rel = project_file.relative_to(root).as_posix()
    except ValueError:
        return False
    if gitinfo.is_tracked(root, rel) is not False:
        return False  # committed (every worktree has it) or not a git repo
    if not cli_common.confirm(
        f"{rel} is not committed, so agents in other git worktrees of this repo will not have "
        f"Hivelane's hooks. Add them to your user-level {primary.label} settings too?",
        assume_yes=assume_yes,
    ):
        say(f"  {mark('skip')} {primary.label}: worktrees of this repo are not covered ({rel} is not committed)")
        return False
    try:
        result = primary.install(detect.HookScope.user())
    except (ConfigError, OSError) as exc:
        say(f"  {mark('warn')} {primary.label}: could not cover worktrees ({exc})")
        return False
    where = display_path(result.path, root)
    if result.changed:
        say(f"  {mark('ok')} {primary.label}: added hooks to {where} so worktrees and their subagents show up")
    else:
        say(f"  {mark('ok')} {primary.label}: hooks already in {where}, worktrees are covered")
    return result.changed


def setup_agent_docs(root: Path, *, skip: bool, assume_yes: bool) -> None:
    """Keep the Hivelane section in the repo's agent instruction files
    (hivelane/agent_docs.py), so a teammate's agent connects the repo on its
    own. Asks first, like the hooks: these files are committed and shared.
    Never fatal: a file that cannot be written is reported and `up` goes on."""
    from hivelane import agent_docs

    if skip:
        return
    for path in agent_docs.skipped(root):
        say(
            f"  {mark('warn')} agent instructions: {display_path(path, root)} is a symlink or leads outside the repo, not changed"
        )
    try:
        todo = agent_docs.pending(root)
    except OSError as exc:
        say(f"  {mark('warn')} agent instructions: could not read them ({exc})")
        return
    if not todo and not agent_docs.targets(root):
        return
    if not todo:
        names = ", ".join(display_path(p, root) for p, _ in agent_docs.targets(root))
        say(f"  {mark('ok')} agent instructions: Hivelane section already in {names}")
        return
    names = ", ".join(display_path(p, root) for p in todo)
    if not cli_common.confirm(
        f"Add a short Hivelane section to {names}, so any teammate's coding agent can connect this repo itself?",
        assume_yes=assume_yes,
    ):
        say(f"  {mark('skip')} agent instructions: not changed (`hivelane up --no-agent-docs` skips this question)")
        return
    try:
        changes = agent_docs.apply(root)
    except (OSError, UnicodeError) as exc:
        say(f"  {mark('warn')} agent instructions: could not update them ({exc})")
        return
    for change in changes:
        if change.action == "unchanged":
            continue
        verb = {
            "created": "created",
            "added": "added the Hivelane section to",
            "updated": "updated the Hivelane section in",
        }[change.action]
        say(f"  {mark('ok')} agent instructions: {verb} {display_path(change.path, root)} (commit it for your team)")


STATUS_LINE_ARGS = "status --line"


def status_line_command() -> str:
    """`hivelane status --line`, spelled the way installed hooks call hivelane
    (bare when it is on PATH, else its absolute path)."""
    from hivelane import detect
    from hivelane.adapters import hook_install

    hook = hook_install.hook_command_for(detect.PRIMARY_AGENT)
    program = hook.rsplit(" hook ", 1)[0] if " hook " in hook else "hivelane"
    return f"{program} {STATUS_LINE_ARGS}"


def offer_status_line(root: Path, *, choice: Optional[bool]) -> None:
    """Offer to show Hivelane in Claude Code's status line (the project's
    .claude/settings.json, where the hooks went). Never replaces a status line
    someone already set, and --yes alone does not turn it on: it changes what
    the person sees, so it takes their own yes (or --status-line)."""
    from hivelane.adapters import hook_install

    if choice is False:
        return
    path = root / ".claude" / "settings.json"
    if not hook_install.inside_root(root, path):
        say(
            f"  {mark('warn')} Claude Code status line: not changed, {display_path(path, root)} is a symlink or leads outside the repo"
        )
        return
    try:
        settings, fmt = hook_install.read_settings(path)
    except hook_install.SettingsError:
        return
    current = settings.get("statusLine")
    where = display_path(path, root)
    if isinstance(current, dict) and STATUS_LINE_ARGS in str(current.get("command") or ""):
        say(f"  {mark('ok')} Claude Code status line: already shows Hivelane ({where})")
        return
    if current:
        say(f"  {mark('info')} Claude Code status line: yours is kept; `hivelane status --line` prints Hivelane's")
        return
    if choice is None and not cli_common.confirm(
        "Show the room, agents and held edits in Claude Code's status line?", assume_yes=False, default=False
    ):
        say(f"  {mark('info')} Claude Code status line: not changed (hivelane up --status-line adds it)")
        return
    if fmt.commented:
        say(
            f'  {mark("warn")} {where} has comments, add by hand: "statusLine": {{"type": "command", "command": "{status_line_command()}"}}'
        )
        return
    settings["statusLine"] = {"type": "command", "command": status_line_command(), "padding": 0}
    try:
        hook_install.save_settings(path, settings, fmt)
    except (hook_install.SettingsError, OSError) as exc:
        say(f"  {mark('warn')} Claude Code status line: could not write {where} ({exc})")
        return
    say(f"  {mark('ok')} Claude Code status line: shows Hivelane ({where})")
