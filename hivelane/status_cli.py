"""`hivelane status`: the daemon's status payload, read and printed, in full or as
the one line a status bar or shell prompt shows. `up` and `doctor` read the
payload through the helpers here too.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Any, Optional

from hivelane import cli_common
from hivelane.cli_common import mark, resolve_port, say, service_errors

STATUS_TIMEOUT = 2.0
# `status --line` runs on every prompt: give up quickly.
LINE_STATUS_TIMEOUT = 0.5


def same_path(a: Any, b: Any) -> bool:
    def norm(value: Any) -> str:
        try:
            return os.path.normcase(os.path.realpath(str(value)))
        except (OSError, ValueError):
            return os.path.normcase(str(value))

    return norm(a) == norm(b)


def repo_entries(status: Any) -> Optional[list[dict[str, Any]]]:
    """The multi-repo daemon's `repos`, or None for any other shape."""
    if not isinstance(status, dict):
        return None
    repos = status.get("repos")
    if not isinstance(repos, list) or not all(isinstance(r, dict) for r in repos):
        return None
    return repos


def is_single_room(status: Any) -> bool:
    """A `hivelane join` daemon: today's says so; an older one has no `repos`."""
    if not isinstance(status, dict):
        return False
    if status.get("mode") == "single-room":
        return True
    return "repos" not in status and "room" in status and "connected" in status


def find_repo_entry(status: Any, root: Path) -> Optional[dict[str, Any]]:
    for entry in repo_entries(status) or []:
        if entry.get("root") and same_path(entry["root"], root):
            return entry
    return None


def peers_text(peers: Any) -> str:
    if not isinstance(peers, list) or not peers:
        return "no teammates online yet"
    names = ", ".join(str(p) for p in peers)
    return f"{len(peers)} teammate{'s' if len(peers) != 1 else ''} online: {names}"


def _ago(timestamp: Any) -> Optional[str]:
    import time

    if not isinstance(timestamp, (int, float)) or isinstance(timestamp, bool):
        return None
    seconds = max(0, int(time.time() - timestamp))
    if seconds < 60:
        return f"{seconds}s ago"
    if seconds < 3600:
        return f"{seconds // 60}m ago"
    return f"{seconds // 3600}h{(seconds % 3600) // 60:02d}m ago"


def format_status(status: Any, port: int) -> Optional[list[str]]:
    """Human lines for a daemon status payload, or None for unknown shapes."""
    repos = repo_entries(status)
    if repos is not None:
        version = status.get("version")
        header = "Hivelane daemon" + (f" {version}" if version else "")
        mode = ", single room (`hivelane join`)" if status.get("mode") == "single-room" else ""
        header += f" (pid {status.get('pid', '?')}, port {status.get('port', port)}{mode})"
        lines = [header]
        if not repos:
            lines.append("  no repos connected; run `hivelane up` in a repo")
        for repo in repos:
            lines.extend(_format_repo(repo))
        return lines
    if isinstance(status, dict) and "room" in status and "connected" in status:
        # The single-room `hivelane join` daemon.
        lines = [f"Hivelane daemon (single room, port {status.get('port', port)})"]
        lines.extend(_format_repo({**status, "relay": status.get("server")}))
        return lines
    return None


def _format_repo(repo: dict[str, Any]) -> list[str]:
    if repo.get("fatal"):
        state, kind = f"stopped: {repo['fatal']}", "fail"
    elif repo.get("connected"):
        since = _ago(repo.get("connected_since"))
        state, kind = "connected" + (f" since {since}" if since else ""), "ok"
    elif repo.get("awaiting_approval"):
        state, kind = "waiting for the owner to let you in", "info"
    else:
        state, kind = "connecting to the relay", "info"
    lines = [f"  {mark(kind)} {repo.get('root') or '(no root)'}"]
    # The agent is learned from the first hook, so a fresh repo has none yet.
    agent = repo.get("agent")
    agent_text = agent if agent and agent != "unknown" else "no agent seen yet"
    lines.append(
        f"      room {repo.get('room', '?')} on {repo.get('relay', '?')} as {repo.get('name', '?')} ({agent_text})"
    )
    details = [state, peers_text(repo.get("peers"))]
    queued = repo.get("queued_events")
    if isinstance(queued, int) and queued:
        details.append(f"{queued} queued event{'s' if queued != 1 else ''}")
    contact = _ago(repo.get("last_relay_contact"))
    if contact:
        details.append(f"last relay contact {contact}")
    lines.append("      " + "; ".join(details))
    flags = []
    if repo.get("e2e"):
        flags.append("end-to-end encrypted" if repo.get("e2e_key") else "end-to-end encrypted, NO KEY")
    if repo.get("owner"):
        policy = repo.get("require_approval")
        flags.append("you own this room" + ("; joins need your approval" if policy else ""))
    if flags:
        lines.append("      " + "; ".join(flags))
    exploration = repo.get("exploration")
    if isinstance(exploration, dict) and exploration.get("mode") != "off":
        from hivelane.explore_cli import stats_line

        lines.append(f"      shared exploration ({exploration.get('mode')}): {stats_line(exploration)}")
    waiting = repo.get("awaiting_approval")
    if isinstance(waiting, dict):
        lines.append(f"      {mark('info')} waiting for an owner to approve this join")
    ghost = repo.get("ghost_merge")
    if isinstance(ghost, dict):
        lines.extend(_format_ghost_merge(ghost))
    for request in repo.get("join_requests") or []:
        if not isinstance(request, dict):
            continue
        rid = request.get("request_id", "?")
        lines.append(
            f"      {mark('info')} {request.get('name', 'someone')} ({request.get('agent', 'unknown')}) "
            f"asks to join: `hivelane room approve {rid}` or `hivelane room deny {rid}`"
        )
    # Negotiation requests (hivelane/negotiate.py): the place an agent whose
    # hooks cannot carry context still learns of them.
    import time

    now = time.time()
    pending = repo.get("approvals_pending")
    if isinstance(pending, int) and pending > 0:
        noun = "message" if pending == 1 else "messages"
        lines.append(
            f"      {mark('info')} {pending} teammate {noun} await your approval before your agent sees them: "
            "`hivelane requests` (approve or deny there)"
        )
    for thread in repo.get("negotiations") or []:
        if not isinstance(thread, dict) or thread.get("state") != "open" or thread.get("held") == "message":
            continue
        if float(thread.get("expires_at") or 0) <= now:
            continue
        tid = thread.get("thread_id", "?")
        where = thread.get("file_path", "?")
        if thread.get("incoming"):
            lines.append(
                f"      {mark('info')} {thread.get('from_user', '?')} asks about {where}: "
                f"{thread.get('text') or '(no text)'}: `hivelane reply {tid} '...'` or `hivelane yield {tid}`"
            )
        else:
            lines.append(
                f"      {mark('info')} waiting for {thread.get('to_user', '?')} to answer your request {tid} about {where}"
            )
    return lines


def _format_ghost_merge(ghost: dict[str, Any]) -> list[str]:
    """`hivelane status` lines for a repo's ghost merges."""
    if ghost.get("problem"):
        return [f"      {mark('warn')} ghost merge off: {ghost['problem']}"]
    if not ghost.get("enabled"):
        return []
    last = _ago(ghost.get("last_round"))
    head = "ghost merge on" + (f", last rehearsed {last}" if last else ", nothing rehearsed yet")
    if ghost.get("check") == "untrusted":
        head += f"; check `{ghost.get('check_command', '')}` not trusted (`hivelane ghost-merge trust`)"
    elif ghost.get("check_state"):
        head += f"; check: {ghost['check_state']}"
    lines = [f"      {mark('info')} {head}"]
    for finding in ghost.get("findings") or []:
        if not isinstance(finding, dict):
            continue
        files = ", ".join(str(f) for f in (finding.get("files") or [])[:3])
        kind = {"textual": "conflicts in", "branch": "pushed branch conflicts in", "check": "check fails merged:"}.get(
            str(finding.get("kind")), "conflicts in"
        )
        lines.append(f"      {mark('warn')} {finding.get('peer', '?')}: {kind} {files} ({finding.get('detail', '')})")
    unverified = ghost.get("unverified") or []
    if unverified:
        lines.append(
            f"      {mark('info')} {len(unverified)} teammate file(s) could not be rebuilt (edits made outside an agent hook)"
        )
    return lines


# The one-line status (Claude Code's status line, a shell prompt): the
# hexagon mark, a state dot and the room's counts.
LINE_MARK = "\u2b21"
LINE_DOT = {"live": ("\u25cf", "32"), "held": ("\u25cf", "31"), "off": ("\u25cb", "90"), "error": ("\u25cf", "33")}
PROMPT_SNIPPET = """# Hivelane in your shell prompt (Codex, Gemini CLI, any terminal agent).
# zsh (~/.zshrc):
setopt PROMPT_SUBST
PROMPT='$(hivelane status --line --plain 2>/dev/null) '$PROMPT
# bash (~/.bashrc):
PS1='$(hivelane status --line --plain 2>/dev/null) '$PS1"""


def _repo_for_cwd(repos: list[dict[str, Any]], cwd: Path) -> Optional[dict[str, Any]]:
    """The connected repo cwd is inside (deepest root first), else the first."""
    best: Optional[dict[str, Any]] = None
    best_depth = -1
    for repo in repos:
        root = repo.get("root")
        if not isinstance(root, str):
            continue
        try:
            Path(cwd).resolve().relative_to(Path(root).resolve())
        except (ValueError, OSError):
            continue
        depth = len(Path(root).parts)
        if depth > best_depth:
            best, best_depth = repo, depth
    return best or (repos[0] if repos else None)


def format_status_line(status: Any, cwd: Path, *, color: bool) -> str:
    """One line: mark, state dot, room, how many agents are in it, and how
    many of our edits are held (waiting in a file's line)."""

    def dot(state: str) -> str:
        glyph, code = LINE_DOT[state]
        return f"\x1b[{code}m{glyph}\x1b[0m" if color else glyph

    if status is None:
        return f"{LINE_MARK} {dot('off')} hivelane off"
    repos = repo_entries(status)
    if repos is None:
        repos = [status] if isinstance(status, dict) and "room" in status else []
    repo = _repo_for_cwd(repos, cwd)
    if repo is None:
        return f"{LINE_MARK} {dot('off')} no room here"
    room = str(repo.get("room") or "?")
    if repo.get("fatal"):
        return f"{LINE_MARK} {dot('error')} {room} stopped"
    if not repo.get("connected"):
        if repo.get("awaiting_approval"):
            return f"{LINE_MARK} {dot('error')} {room} waiting for the owner to let you in"
        return f"{LINE_MARK} {dot('off')} {room} connecting"
    peers = repo.get("peers")
    agents = (len(peers) if isinstance(peers, list) else 0) + 1
    held = repo.get("held") if isinstance(repo.get("held"), int) else 0
    parts = [f"{LINE_MARK} {dot('held' if held else 'live')} {room}", f"{agents} agent{'s' if agents != 1 else ''}"]
    if held:
        parts.append(f"{held} held")
    return " \u00b7 ".join(parts)


def cmd_status(args: argparse.Namespace) -> int:
    import json

    if getattr(args, "prompt_snippet", False):
        say(PROMPT_SNIPPET)
        return 0
    port = resolve_port(args.port)
    svc = cli_common.load_service()
    if getattr(args, "line", False):
        # Runs on every prompt or status refresh: never fails, never slow.
        try:
            status = svc.status(port, timeout=LINE_STATUS_TIMEOUT)
        except Exception:
            status = None
        cwd = Path.cwd()
        if not sys.stdin.isatty():
            # Claude Code passes the session as JSON on stdin.
            try:
                data = json.loads(sys.stdin.read() or "{}")
                current = (data.get("workspace") or {}).get("current_dir") or data.get("cwd")
                if isinstance(current, str) and current:
                    cwd = Path(current)
            except (ValueError, AttributeError, OSError):
                # No usable session JSON on stdin: the status line falls back
                # to this process's own directory rather than failing the bar.
                pass
        say(format_status_line(status, cwd, color=not args.plain))
        return 0
    with service_errors(svc, "could not read the daemon's status"):
        status = svc.status(port, timeout=STATUS_TIMEOUT)
    if status is None:
        say(f"hivelane: no daemon on 127.0.0.1:{port}; start one with `hivelane up`")
        return 1
    lines = format_status(status, port)
    if lines is None:
        say(json.dumps(status, indent=2))
    else:
        for line in lines:
            say(line)
        from hivelane import bee

        say(f"  desktop bee: {bee.describe()}")
    return 0


def register(sub: Any, port_help: str) -> None:
    """Add `hivelane status` to the CLI's parser."""
    status = sub.add_parser("status", help="show the daemon and its connected repos")
    status.add_argument("--port", type=int, default=None, help=port_help)
    status.add_argument(
        "--line",
        action="store_true",
        help="one line (mark, state dot, room, agents, held edits) for a status line or shell prompt",
    )
    status.add_argument("--plain", action="store_true", help="with --line: no colours")
    status.add_argument(
        "--prompt-snippet",
        action="store_true",
        help="print shell prompt snippets that show --line (for Codex, Gemini CLI and other terminal agents)",
    )
    status.set_defaults(func=cmd_status)
