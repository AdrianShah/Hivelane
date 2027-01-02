"""The end-of-turn hook: who has it, and adding, upgrading and removing it.

Not part of what `hivelane up` installs for everyone. It would start a process
at the end of every turn of every repo for people who never turn autopilot on,
Codex would ask each of them to review a new hook, and in a committed project
file it would do so for the whole team. So it is added when someone asks for
it (`hivelane autopilot on`, `hivelane hook install <agent> --autopilot`), in
their own user-level settings, where it covers every repo and worktree.

And only there. The other hooks are often in the project's and the user's
settings at once, which is harmless: asking about an edit twice gives the same
answer twice. Asking for work twice can claim two tasks for one agent.

The installed entry is itself the record that it was asked for: once one agent
on this machine has it, `sync` keeps it current and gives it to the others.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from hivelane import adapters
from hivelane.adapters import base, hook_install


@dataclass(frozen=True)
class Change:
    agent: str
    label: str
    path: Path
    events: tuple[str, ...] = ()
    # Why the file was left alone; it is then as it was.
    error: str = ""


def _capable(agent_ids: Optional[Iterable[str]] = None) -> list[base.Adapter]:
    ids = adapters.ids() if agent_ids is None else agent_ids
    return [a for a in (adapters.load(i) for i in ids) if a.turn_end_settings()]


def states() -> dict[str, str]:
    """Agent id -> "ok" or "old", for the agents that have the entry."""
    return {a.id: state for a in _capable() if (state := a.turn_end_state())}


def _apply(agent_ids: Optional[Iterable[str]], action: str) -> list[Change]:
    changes: list[Change] = []
    for adapter in _capable(agent_ids):
        path = adapter.settings_path(base.USER_SCOPE)
        try:
            events = getattr(adapter, action)()
        except (hook_install.SettingsError, OSError) as exc:
            changes.append(Change(adapter.id, adapter.label, path, error=str(exc)))
            continue
        if events:
            changes.append(Change(adapter.id, adapter.label, path, tuple(events)))
    return changes


def install(agent_ids: Iterable[str]) -> list[Change]:
    """Add or upgrade the entry for these agents. Only what changed, or could
    not be changed, is returned: [] means every one of them already had it."""
    return _apply(agent_ids, "install_turn_end")


def sync(agent_ids: Iterable[str]) -> list[Change]:
    """`install`, for `hivelane up` and `hook install`: only once it was asked
    for, or for an adapter that wants it always."""
    asked = bool(states())
    return install([a.id for a in _capable(agent_ids) if asked or a.turn_end_always])


def remove() -> list[Change]:
    """Take the entry out for every agent, and nothing else."""
    return _apply(None, "uninstall_turn_end")
