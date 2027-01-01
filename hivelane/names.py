"""The names agents go by in a room, under the relay's rules for them.

A person's display name (chosen, or derived from git or the OS login), and the
name of each further agent of theirs. The relay strips, lowercases and caps
names; everything here keeps to that, so the daemon can recognise itself in
what the relay sends back.
"""

from __future__ import annotations

import getpass
import re
from pathlib import Path
from typing import Optional

from hivelane.gitinfo import run_git

# Auto-derived display names are capped at the relay's own limit (it strips
# spaces and lowercases, then rejects anything over 20 characters), so a long
# git user.name degrades to a truncated name rather than a rejected one.
NAME_MAX_LENGTH = 20

_LANE_SHORT_NAMES = {"claude-code": "claude", "gemini-cli": "gemini", "antigravity": "agy"}

_NAME_UNSAFE = re.compile(r"[^A-Za-z0-9 _-]")
_RELAY_UNSAFE = re.compile(r"[^a-z0-9_-]")


def sanitize_name(raw: str) -> str:
    """A display name built from letters, digits, space, - and _ only.

    Applied to names we derive (git user.name, the OS login), never to one the
    user chose: those go to the relay as typed, and its verdict is reported.
    """
    name = " ".join(_NAME_UNSAFE.sub("", raw or "").split())
    return name[:NAME_MAX_LENGTH].strip()


def relay_user_id(name: str) -> str:
    """The user_id the relay will know `name` by (server/sanitize.py strips
    and lowercases), so the daemon can recognise itself in peer lists."""
    return _RELAY_UNSAFE.sub("", name.strip().lower())


def default_name(root: Optional[Path] = None) -> Optional[str]:
    """Display name for a repo whose config names nobody: git's user.name as
    seen from the repo (so per-repo identities win), else the OS login."""
    name = sanitize_name(run_git(root or Path.cwd(), "config", "user.name"))
    if name:
        return name
    try:
        login = getpass.getuser()
    except Exception:  # noqa: BLE001 - no login name is an ordinary outcome
        login = ""
    return sanitize_name(login) or None


def lane_suffix(
    agent: str, subagent_id: Optional[str], subagent_type: Optional[str], worktree: str = ""
) -> str:
    """The part after the person's name in a lane's relay name: the agent for
    a main session (`cursor`), the worktree for a main session in a linked
    git worktree (`ghost-merge`), type plus a short id for a subagent
    (`explore-3f2a`)."""
    if not subagent_id and worktree:
        tag = _RELAY_UNSAFE.sub("", worktree.lower())[:12].strip("-_")
        if tag:
            return tag
    if subagent_id:
        # Cut, then trimmed: "general-purpose"[:8] is "general-", and its
        # dash would double up with the separator below.
        kind = _RELAY_UNSAFE.sub("", (subagent_type or "").lower())[:8].strip("-_") or "sub"
        tag = _RELAY_UNSAFE.sub("", subagent_id.lower().replace("agent-", "").replace("agent_", ""))
        return f"{kind}-{(tag or '0')[-4:]}"
    return _LANE_SHORT_NAMES.get(agent, _RELAY_UNSAFE.sub("", agent.lower())[:10] or "agent")


def lane_name(base: str, suffix: str) -> str:
    """`base-suffix` within the relay's name limit, the base cut to fit."""
    base = relay_user_id(base) or "agent"
    suffix = suffix[: NAME_MAX_LENGTH - 2]
    room = max(1, NAME_MAX_LENGTH - len(suffix) - 1)
    return f"{base[:room].rstrip('-_') or base[:1]}-{suffix}"
