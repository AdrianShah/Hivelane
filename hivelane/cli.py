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
import os
import sys

from hivelane import hook_fast
from hivelane.hook_fast import DEFAULT_PORT

# Dashboard links live in links.py, so the desktop bee can build them without
# importing the CLI.
from hivelane.links import (
    DASHBOARD_ENV,
    INSTALL_COMMAND,
    agent_join_prompt,
    invite_url,
    parse_invite_link,
    room_url,
    share_link,
)

# Type checkers treat any name TYPE_CHECKING as True.
TYPE_CHECKING = False
if TYPE_CHECKING:
    import argparse
    from pathlib import Path
    from types import ModuleType
    from typing import Any, Optional, Sequence

    from hivelane.config import HivelaneConfig

STATUS_TIMEOUT = 2.0
# `status --line` runs on every prompt: give up quickly.
LINE_STATUS_TIMEOUT = 0.5
# Relay HTTP calls (room creation, doctor's probes).
HTTP_TIMEOUT = 10.0
DOCTOR_HTTP_TIMEOUT = 5.0
# How long `hivelane up` waits for the repo to report connected (or fatal).
CONNECT_WAIT = 5.0
POLL_INTERVAL = 0.2
# Foreground mode: how long to wait for the in-process daemon to answer.
FOREGROUND_ATTACH_WAIT = 15.0
MAX_CLOCK_SKEW = 5.0
# `hivelane wait`: default overall timeout, and how long one daemon call waits.
WAIT_TIMEOUT = 90.0
WAIT_SLICE = 5.0

# Mirrors server/sanitize.py, which is authoritative: a display name the relay
# keeps is lowercase [a-z0-9_-], 1..MAX_LENGTH long, with no blocked substring.
NAME_MAX_LENGTH = 20
NAME_BLOCKLIST = (
    "admin",
    "root",
    "system",
    "moderator",
    "fuck",
    "shit",
    "bitch",
    "cunt",
    "nigg",
    "rape",
)


class ConfigError(Exception):
    """Bad local configuration: report it, never guess around it."""


class CommandFailed(Exception):
    """A command ran but could not do its job (exit 1, not a usage error)."""


# --- console output ----------------------------------------------------------

MARKS = {"ok": "✔", "fail": "✖", "skip": "-", "info": "•", "warn": "!"}
ASCII_MARKS = {"ok": "[ok]", "fail": "[x]", "skip": "[-]", "info": "*", "warn": "[!]"}
# Applied only when the console cannot encode the original.
ASCII_FALLBACKS = {
    "\u2014": "-",
    "–": "-",
    "…": "...",
    "→": "->",
    "✔": "[ok]",
    "✖": "[x]",
    "•": "*",
}


def _stream(err: bool) -> Any:
    return sys.stderr if err else sys.stdout


def can_encode(text: str, stream: Any = None) -> bool:
    encoding = getattr(stream if stream is not None else sys.stdout, "encoding", None) or "ascii"
    try:
        text.encode(encoding)
    except (UnicodeError, LookupError):
        return False
    return True


def mark(kind: str, *, err: bool = False) -> str:
    glyph = MARKS[kind]
    return glyph if can_encode(glyph, _stream(err)) else ASCII_MARKS[kind]


def say(text: str = "", *, err: bool = False) -> None:
    """print() that never dies on a console that cannot encode the text
    (cp1252 Windows consoles, pipes with an ASCII locale)."""
    stream = _stream(err)
    if stream is None:
        return
    try:
        print(text, file=stream)
        return
    except UnicodeEncodeError:
        pass
    encoding = getattr(stream, "encoding", None) or "ascii"
    for char, ascii_text in ASCII_FALLBACKS.items():
        text = text.replace(char, ascii_text)
    try:
        print(text.encode(encoding, "replace").decode(encoding, "replace"), file=stream)
    except (UnicodeError, LookupError):
        print(text.encode("ascii", "replace").decode("ascii"), file=stream)


def confirm(question: str, *, assume_yes: bool, default: bool = True) -> bool:
    """Ask on a terminal; anywhere else (CI, pipes) take the default."""
    if assume_yes:
        return True
    stdin = sys.stdin
    if stdin is None or not stdin.isatty():
        return default
    suffix = " [Y/n] " if default else " [y/N] "
    try:
        answer = input(question + suffix).strip().lower()
    except EOFError:
        return default
    if not answer:
        return default
    return answer in ("y", "yes")


# --- small resolvers ---------------------------------------------------------


def resolve_port(explicit: Optional[int] = None) -> int:
    if explicit is not None:
        port = explicit
    else:
        raw = os.environ.get("HIVELANE_PORT")
        if not raw:
            return DEFAULT_PORT
        try:
            port = int(raw)
        except ValueError:
            raise ConfigError(f"HIVELANE_PORT is not a number: {raw!r}") from None
    if not 1 <= port <= 65535:
        raise ConfigError(f"port out of range: {port}")
    return port


def resolve_root(raw: Optional[str]) -> Optional[str]:
    """Check --root up front: a typo would otherwise key every path against a
    directory that does not exist, and no overlap would ever be detected."""
    if raw is None:
        return None
    if not raw.strip():
        raise ConfigError("--root is empty")
    expanded = os.path.expanduser(raw)
    if not os.path.exists(expanded):
        raise ConfigError(f"--root {raw!r} does not exist")
    if not os.path.isdir(expanded):
        raise ConfigError(f"--root {raw!r} is not a directory")
    return raw


def find_git_root(start: Optional[Path] = None) -> Optional[Path]:
    """Nearest ancestor holding `.git` (a file in worktrees, so test existence)."""
    from pathlib import Path

    try:
        current = Path(start).resolve() if start is not None else Path.cwd().resolve()
    except OSError:
        return None
    for candidate in (current, *current.parents):
        if (candidate / ".git").exists():
            return candidate
    return None


def project_root(raw: Optional[str]) -> Path:
    """`--root`, else the git repo around the cwd. Outside git there is no
    root every teammate agrees on, so refuse rather than guess."""
    from pathlib import Path

    if raw is not None:
        return Path(os.path.expanduser(str(resolve_root(raw)))).resolve()
    root = find_git_root()
    if root is None:
        raise ConfigError(
            "not inside a git repository. Run this from your project's checkout "
            "(`git init` first for a brand-new project), or pass --root PATH to use a plain directory (then every teammate "
            "must point --root at the same project)."
        )
    return root


def daemon_url(port: int, path: str) -> str:
    return f"http://127.0.0.1:{port}{path}"


def normalize_room(raw: str) -> str:
    import re

    code = raw.strip().upper()
    if not re.fullmatch(r"[A-Z0-9_-]{1,64}", code):
        raise ConfigError(f"{raw!r} is not a room code (letters and digits, e.g. K7Q2XM)")
    return code


def normalize_relay(raw: str) -> str:
    """A relay WebSocket base from what a person is likely to paste: ws(s)://
    or http(s)://, with or without the /ws path."""
    from urllib.parse import urlsplit, urlunsplit

    from hivelane.config import ConfigFileError, _check_relay

    text = raw.strip()
    bad = ConfigError(f"--relay {raw!r} is not a relay URL; use one like wss://relay.example.com/ws")
    try:
        parts = urlsplit(text)
    except ValueError:
        raise bad from None
    scheme = {"ws": "ws", "wss": "wss", "http": "ws", "https": "wss"}.get(parts.scheme.lower())
    if "://" not in text or scheme is None or not parts.netloc:
        raise bad
    path = parts.path.rstrip("/") or "/ws"
    relay = urlunsplit((scheme, parts.netloc, path, "", ""))
    # Printed into share lines teammates paste into a shell: plain characters only.
    try:
        return _check_relay(relay, "--relay")
    except ConfigFileError as exc:
        raise ConfigError(str(exc)) from None


def http_origin(relay: str) -> str:
    """`ws://host:8000/ws` -> `http://host:8000`: where the relay's HTTP API lives."""
    base = relay.strip().rstrip("/")
    if base.endswith("/ws"):
        base = base[: -len("/ws")]
    if base.startswith("wss://"):
        return "https://" + base[len("wss://") :]
    if base.startswith("ws://"):
        return "http://" + base[len("ws://") :]
    return base


def check_transport(relay: str, insecure: bool) -> None:
    """Refuse a plaintext relay on another machine unless explicitly allowed."""
    from hivelane.config import transport_problem

    problem = transport_problem(relay, insecure)
    if problem:
        raise ConfigError(problem)


def share_command(room: str, relay: str) -> str:
    """What a teammate runs to join. Never carries an e2e room key: that goes
    to them separately (`hivelane key set ROOM`), so a leaked share line alone
    reads nothing."""
    import shlex

    from hivelane.config import DEFAULT_RELAY, transport_problem

    command = f"{INSTALL_COMMAND} && hivelane up --room {shlex.quote(room)}"
    if relay != DEFAULT_RELAY:
        command += f" --relay {shlex.quote(relay)}"
        if transport_problem(relay, False):
            command += " --insecure"
    return command


def same_path(a: Any, b: Any) -> bool:
    def norm(value: Any) -> str:
        try:
            return os.path.normcase(os.path.realpath(str(value)))
        except (OSError, ValueError):
            return os.path.normcase(str(value))

    return norm(a) == norm(b)


def display_path(path: Path, root: Path) -> str:
    try:
        relative = os.path.relpath(path, root)
    except ValueError:  # different drives on Windows
        return str(path)
    return str(path) if relative.startswith("..") else relative


# --- display names -------------------------------------------------------------


def normalize_name(raw: str) -> str:
    """`raw` rewritten into the form the relay keeps: ASCII-folded, lowercase,
    whitespace runs as `-`, anything outside [a-z0-9_-] dropped."""
    import re
    import unicodedata

    text = unicodedata.normalize("NFKD", raw).encode("ascii", "ignore").decode("ascii")
    text = re.sub(r"\s+", "-", text.strip().lower())
    text = re.sub(r"[^a-z0-9_-]", "", text)
    return re.sub(r"-{2,}", "-", text).strip("-_")


def name_problem(name: str) -> Optional[str]:
    if not name:
        return "it has no letters or digits"
    if len(name) > NAME_MAX_LENGTH:
        return f"it is longer than {NAME_MAX_LENGTH} characters"
    if any(blocked in name for blocked in NAME_BLOCKLIST):
        return "the relay does not allow it"
    return None


def git_user_name(root: Path) -> Optional[str]:
    import subprocess

    try:
        result = subprocess.run(
            ["git", "config", "user.name"],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=3,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def os_user_name() -> Optional[str]:
    import getpass

    try:
        return getpass.getuser() or None
    except Exception:  # getpass raises OSError, KeyError or ImportError by platform
        return None


def resolve_name(explicit: Optional[str], configured: Optional[str], root: Path) -> tuple[str, str]:
    """(display name, where it came from): --name > configured name (personal
    file, HIVELANE_NAME, project file) > git user.name > OS user name."""
    for raw, source in ((explicit, "--name"), (configured, "configured name")):
        if raw is None or not raw.strip():
            continue
        name = normalize_name(raw)
        problem = name_problem(name)
        if problem:
            raise ConfigError(
                f"{source} {raw!r} can't be used as a display name: {problem}. "
                f"Use 1-{NAME_MAX_LENGTH} letters, digits, '-' or '_'."
            )
        return name, source
    for raw, source in ((git_user_name(root), "git user.name"), (os_user_name(), "OS user name")):
        if not raw:
            continue
        name = normalize_name(raw)[:NAME_MAX_LENGTH].strip("-_")
        if name_problem(name) is None:
            return name, source
    raise ConfigError(
        f"could not work out a display name; pass --name NAME (1-{NAME_MAX_LENGTH} "
        "letters, digits, '-' or '_')"
    )


# --- seams: the background service and the relay's HTTP API --------------------


def load_service() -> ModuleType:
    import importlib

    return importlib.import_module("hivelane.service")


class service_errors:
    """`with service_errors(svc, "doing X"):` turns svc.ServiceError into a
    CommandFailed with context, so every command reports it the same way."""

    def __init__(self, svc: Any, doing: str) -> None:
        self.svc = svc
        self.doing = doing

    def __enter__(self) -> service_errors:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        # Typed None, not bool: this never swallows an exception, and saying
        # so lets mypy see that code after a `with service_errors(...)` runs.
        error_type = getattr(self.svc, "ServiceError", None)
        if exc is not None and error_type is not None and isinstance(exc, error_type):
            raise CommandFailed(f"{self.doing}: {exc}") from exc


def http_client(timeout: float = HTTP_TIMEOUT) -> Any:
    import httpx

    return httpx.Client(timeout=timeout, follow_redirects=True)


def _retry_hint(raw: Optional[str]) -> str:
    try:
        seconds = int(raw or "")
    except ValueError:
        return "Try again later"
    if seconds >= 120:
        return f"Try again in about {round(seconds / 60)} minutes"
    return f"Try again in {seconds} seconds"


def create_room(relay: str) -> str:
    """Ask the relay for a fresh room code (POST /rooms)."""
    return create_room_with_owner(relay)[0]


def looks_like_link(raw: str) -> bool:
    """True for a pasted invite link rather than a bare room code."""
    return any(mark in raw for mark in ("://", "/", "#", "?"))


def room_and_link(raw: str) -> tuple[str, Any]:
    """(room code, parsed InviteTarget or None) from `--room`, which takes a
    room code or a full invite link (whose #invite= secret lets this machine
    in without an owner's approval)."""
    if not looks_like_link(raw):
        return normalize_room(raw), None
    try:
        target = parse_invite_link(raw)
    except ValueError as exc:
        raise ConfigError(str(exc)) from None
    return normalize_room(target.room), target


def save_secret(table: str, room: str, value: Optional[str], relay: Optional[str] = None) -> Path:
    """A per-room secret into the personal config (never .hivelane.toml),
    bound to the relay that issued it (see config.set_personal_secret)."""
    from hivelane import config as cfg

    try:
        return cfg.set_personal_secret(table, room, value, relay)
    except cfg.ConfigFileError as exc:
        raise ConfigError(str(exc)) from None


def fetch_invite_secret(
    relay: str, room: str, owner_token: str, *, rotate: bool = False
) -> Optional[str]:
    """The room's invite secret from the relay, for its owner (GET
    /rooms/<code>/invite), or a fresh one (POST .../invite/rotate). Reading
    is best-effort (None when the relay cannot say); rotating raises."""
    import httpx

    origin = http_origin(relay)
    url = f"{origin}/rooms/{room}/invite" + ("/rotate" if rotate else "")
    headers = {"X-Hivelane-Owner-Token": owner_token}
    try:
        with http_client(timeout=HTTP_TIMEOUT if rotate else 3.0) as client:
            response = client.post(url, headers=headers) if rotate else client.get(url, headers=headers)
    except httpx.HTTPError as exc:
        if not rotate:
            return None
        raise ConfigError(f"cannot reach the relay at {origin} ({exc.__class__.__name__}: {exc})") from None
    if response.status_code != 200:
        if not rotate:
            return None
        if response.status_code == 404:
            raise ConfigError(
                f"the relay does not know room {room} with this machine's owner token "
                "(the room expired, or another machine owns it)"
            )
        raise ConfigError(f"the relay at {origin} refused to rotate the invite link (HTTP {response.status_code})")
    try:
        secret = response.json().get("invite_secret")
    except (ValueError, AttributeError):
        return None
    return secret if isinstance(secret, str) and secret else None


def current_invite_secret(config: HivelaneConfig, relay: str, room: str) -> Optional[str]:
    """The invite secret to put in this room's share link: the relay's
    current one when this machine owns the room (a rotation from the
    dashboard shows up here), else the one saved from a link. A fresher one
    from the relay is saved over the old. Only secrets that relay issued
    are used: an owner token is never sent to another relay."""
    saved = config.invite_secret(room, relay=relay)
    owner = config.owner_token(room, relay=relay)
    if owner:
        fetched = fetch_invite_secret(relay, room, owner)
        if fetched and fetched != saved:
            save_secret("invite_secrets", room, fetched, relay)
            return fetched
    return saved


def repo_lookup_key_for(root: Path) -> tuple[str, Optional[str]]:
    """(repo_id, hashed relay lookup key) for `root`, or ("", None) outside git/remotes."""
    from hivelane import gitinfo

    repo_id = repo_id_for_root(root)
    if not repo_id:
        return "", None
    return repo_id, gitinfo.repo_lookup_key(repo_id)


def lookup_room_by_repo(relay: str, repo_key: str) -> Optional[str]:
    """Ask the relay whether a room is already bound to `repo_key`."""
    import httpx

    origin = http_origin(relay)
    url = f"{origin}/rooms/by-repo/{repo_key}"
    try:
        with http_client() as client:
            response = client.get(url)
    except httpx.TimeoutException:
        raise ConfigError(
            f"the relay at {origin} did not answer within {HTTP_TIMEOUT:.0f}s. "
            "Check your network, or point at another relay with --relay URL."
        ) from None
    except httpx.HTTPError as exc:
        raise ConfigError(
            f"cannot reach the relay at {origin} ({exc.__class__.__name__}: {exc}). "
            "Is it running? Point at another one with --relay URL, or join an "
            "existing room with --room CODE."
        ) from None
    if response.status_code in (404, 405, 501):
        return None
    if response.status_code == 429:
        raise ConfigError(
            "the relay is rate-limiting repository lookups from your address. "
            f"{_retry_hint(response.headers.get('Retry-After'))}, or pass "
            "`hivelane up --room CODE`."
        )
    if response.status_code >= 400:
        raise ConfigError(
            f"the relay at {origin} refused repository lookup (HTTP {response.status_code})"
        )
    try:
        body = response.json()
        room = body["room_id"]
    except (ValueError, KeyError, TypeError):
        raise ConfigError(f"unexpected answer from {url}: no room_id in the response") from None
    if not isinstance(room, str) or not room.strip():
        raise ConfigError(f"unexpected answer from {url}: room_id is not a string")
    return normalize_room(room)


def bind_room_repo(relay: str, room: str, owner_token: str, repo_key: str) -> bool:
    """Tell the relay which repo a room we own belongs to, so a teammate who
    clones it and runs `hivelane up` is pointed at this room instead of
    getting one of their own. Best-effort: the invite link works regardless."""
    import httpx

    try:
        with http_client(timeout=3.0) as client:
            response = client.post(
                f"{http_origin(relay)}/rooms/{room}/repo",
                json={"repo_key": repo_key},
                headers={"X-Hivelane-Owner-Token": owner_token},
            )
    except (httpx.HTTPError, ConfigError):
        return False
    return response.status_code == 200


def owned_room_gone(relay: str, room: str, owner_token: str) -> bool:
    """Whether the relay says a room we own no longer exists (GET
    /rooms/<code>). Only its explicit `"alive": false` counts: a relay that is
    unreachable, asleep, throttling or too old to know must not cost anyone a
    room that is fine."""
    import httpx

    try:
        with http_client(timeout=3.0) as client:
            response = client.get(
                f"{http_origin(relay)}/rooms/{room}", headers={"X-Hivelane-Owner-Token": owner_token}
            )
        body = response.json()
    except (httpx.HTTPError, ValueError, ConfigError):
        return False
    return response.status_code == 404 and isinstance(body, dict) and body.get("alive") is False


def create_room_with_owner(
    relay: str, *, repo_key: Optional[str] = None
) -> tuple[str, Optional[str], Optional[str]]:
    """(room code, owner token or None, invite secret or None) from POST
    /rooms. The token makes whoever holds it the room's owner (join
    approvals); the invite secret goes in the share link and lets whoever
    opens it in without approval. A relay that predates either sends none."""
    import httpx

    origin = http_origin(relay)
    url = f"{origin}/rooms"
    post_kwargs: dict[str, Any] = {"json": {"repo_key": repo_key}} if repo_key else {}
    try:
        with http_client() as client:
            response = client.post(url, **post_kwargs)
    except httpx.TimeoutException:
        raise ConfigError(
            f"the relay at {origin} did not answer within {HTTP_TIMEOUT:.0f}s. "
            "Check your network, or point at another relay with --relay URL."
        ) from None
    except httpx.HTTPError as exc:
        raise ConfigError(
            f"cannot reach the relay at {origin} ({exc.__class__.__name__}: {exc}). "
            "Is it running? Point at another one with --relay URL, or join an "
            "existing room with --room CODE."
        ) from None
    if response.status_code == 429:
        raise ConfigError(
            "the relay is rate-limiting room creation from your address. "
            f"{_retry_hint(response.headers.get('Retry-After'))}, or join a "
            "teammate's room with `hivelane up --room CODE`."
        )
    if response.status_code == 409:
        raise ConfigError(
            "this repository already has a room on the relay; re-run `hivelane up` "
            "to find and join it, or pass `--no-repo-lookup` for a separate room."
        )
    if response.status_code == 503:
        raise ConfigError(
            f"the relay at {origin} is full and cannot create rooms right now. "
            "Try again later, join an existing room with --room CODE, or run "
            "your own relay and pass --relay URL."
        )
    if response.status_code >= 400:
        raise ConfigError(f"the relay at {origin} refused to create a room (HTTP {response.status_code})")
    try:
        body = response.json()
        room = body["room_id"]
    except (ValueError, KeyError, TypeError):
        raise ConfigError(f"unexpected answer from {url}: no room_id in the response") from None
    if not isinstance(room, str):
        raise ConfigError(f"unexpected answer from {url}: room_id is not a string")
    owner = body.get("owner_token") if isinstance(body, dict) else None
    invite = body.get("invite_secret") if isinstance(body, dict) else None
    return (
        normalize_room(room),
        owner if isinstance(owner, str) and owner else None,
        invite if isinstance(invite, str) and invite else None,
    )


# --- daemon status helpers -------------------------------------------------------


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


def wait_for_repo(svc: Any, port: int, root: Path, timeout: Optional[float] = None) -> Optional[dict[str, Any]]:
    """Poll the daemon until this repo reports connected, fatal or held for
    an owner's approval, or time runs out. Returns the last entry seen (None
    if it never appeared).

    A held join returns at once: `hivelane up` is often run by an agent in a
    tool call, and an owner may take minutes (or be away), so the command must
    not sit there. The daemon finishes the join in the background, asking the
    owner again if the relay's hold times out (daemon.APPROVAL_*)."""
    import time

    deadline = time.monotonic() + (CONNECT_WAIT if timeout is None else timeout)
    entry: Optional[dict[str, Any]] = None
    while True:
        found = find_repo_entry(svc.status(port), root)
        if found is not None:
            entry = found
            if entry.get("connected") or entry.get("fatal") or entry.get("awaiting_approval"):
                return entry
        if time.monotonic() >= deadline:
            return entry
        time.sleep(POLL_INTERVAL)


def _peers_text(peers: Any) -> str:
    if not isinstance(peers, list) or not peers:
        return "no teammates online yet"
    names = ", ".join(str(p) for p in peers)
    return f"{len(peers)} teammate{'s' if len(peers) != 1 else ''} online: {names}"


def report_connection(entry: Optional[dict[str, Any]], name: str, log_hint: str) -> bool:
    """Print how the repo's relay connection looks. False means fatal."""
    if entry is None:
        say(f"  {mark('info')} the daemon has not reported this repo yet")
        say(f"      check `hivelane status`; logs: {log_hint}")
        return True
    if entry.get("fatal"):
        say(f"  {mark('fail')} the relay refused this repo: {entry['fatal']}")
        say(f"      logs: {log_hint}")
        return False
    if entry.get("connected"):
        say(f"  {mark('ok')} connected as {entry.get('name') or name} ({_peers_text(entry.get('peers'))})")
        return True
    if entry.get("awaiting_approval"):
        say(f"  {mark('info')} waiting for the owner of room {entry.get('room')} to let you in")
        say(
            "      you can keep working: the daemon joins in the background as soon as they do,\n"
            "      and the desktop bee or `hivelane status` shows when you are in"
        )
        return True
    say(f"  {mark('info')} still connecting to the relay; the daemon keeps retrying in the background")
    say("      check progress with `hivelane status`")
    return True


# --- daemon / single-room (foreground) -----------------------------------------


def cmd_daemon(args: argparse.Namespace) -> int:
    import asyncio

    from hivelane.daemon import Daemon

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


# --- hook install / uninstall ------------------------------------------------
# The JSON merge logic lives in hivelane.adapters.base, shared by every adapter
# whose hooks config is Claude-Code-shaped; these wrappers keep cli's
# ConfigError contract.


def hook_scope(global_scope: bool) -> tuple[str, Optional[Path]]:
    """(scope, root) for `hivelane hook install/uninstall`: the user's config,
    or the project's, the git repo around the cwd (where the agent reads its
    project config), else the cwd itself."""
    from pathlib import Path

    if global_scope:
        return "user", None
    return "project", find_git_root() or Path.cwd()


def settings_path(global_scope: bool, agent: str = "claude-code") -> Path:
    from hivelane import adapters

    return adapters.load(agent).settings_path(*hook_scope(global_scope))


def path_warning(command: str) -> Optional[str]:
    """A note for the user when the installed hook had to use an absolute
    command because `hivelane` is not on PATH."""
    from hivelane.adapters import base

    if base.hivelane_on_path():
        return None
    return (
        f"`hivelane` is not on PATH here, so the hook runs {command.rsplit(' hook ', 1)[0]} by absolute path. "
        "If this settings file is shared with teammates, put hivelane on PATH and reinstall instead."
    )


def load_settings(path: Path) -> dict[str, Any]:
    """Parse an existing settings file, or raise ConfigError (never {} for
    content it failed to understand: the caller writes this file back)."""
    from hivelane.adapters import base

    try:
        return base.load_settings(path)
    except base.SettingsError as exc:
        raise ConfigError(str(exc)) from None


def save_settings(path: Path, settings: dict[str, Any]) -> None:
    from hivelane.adapters import base

    base.save_settings(path, settings)


def has_hivelane_hooks(settings: dict[str, Any], events: Sequence[str]) -> bool:
    """Every one of `events` carries a hivelane hook entry."""
    from hivelane.adapters import base

    return base.has_hivelane_hooks(settings, events)


def merge_hooks(settings: dict[str, Any], desired: dict[str, list[dict[str, Any]]]) -> list[str]:
    """Add hivelane's hook entries without disturbing anything already there."""
    from hivelane.adapters import base

    try:
        return base.merge_hooks(settings, desired)
    except base.SettingsError as exc:
        raise ConfigError(str(exc)) from None


def remove_hooks(settings: dict[str, Any]) -> list[str]:
    from hivelane.adapters import base

    return base.remove_hooks(settings)


CODEX_REVIEW = "Codex asks you to review and trust new hooks (`/hooks`) before they run."


def turn_end_line(change: Any) -> str:
    """One hivelane.turn_end_hooks.Change, for the user."""
    if change.error:
        return f"{change.label}'s end-of-turn hook for autopilot was not changed: {change.error}"
    return f"set {change.label}'s end-of-turn hook for autopilot in {change.path} ({', '.join(change.events)})"


def cmd_hook_install(args: argparse.Namespace) -> int:
    from hivelane import adapters

    adapter = adapters.load(args.target)
    from hivelane.adapters import base

    path = settings_path(args.global_scope, args.target)
    scope, root = hook_scope(args.global_scope)
    try:
        # Through the adapter: not every agent's file has Claude Code's shape.
        changes = adapter.install(scope, root)
    except base.SettingsError as exc:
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
    from hivelane.adapters import base

    path = settings_path(args.global_scope, args.target)
    scope, root = hook_scope(args.global_scope)
    try:
        changes = adapters.load(args.target).uninstall(scope, root)
    except base.SettingsError as exc:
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


# --- up ----------------------------------------------------------------------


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
        elif confirm(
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
        from hivelane.adapters import base

        warning = path_warning(base.hook_command_for(detect.PRIMARY_AGENT))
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
    if not confirm(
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
        say(f"  {mark('warn')} agent instructions: {display_path(path, root)} is a symlink or leads outside the repo, not changed")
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
    if not confirm(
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
        verb = {"created": "created", "added": "added the Hivelane section to", "updated": "updated the Hivelane section in"}[
            change.action
        ]
        say(f"  {mark('ok')} agent instructions: {verb} {display_path(change.path, root)} (commit it for your team)")


STATUS_LINE_ARGS = "status --line"


def status_line_command() -> str:
    """`hivelane status --line`, spelled the way installed hooks call hivelane
    (bare when it is on PATH, else its absolute path)."""
    from hivelane import detect
    from hivelane.adapters import base

    hook = base.hook_command_for(detect.PRIMARY_AGENT)
    program = hook.rsplit(" hook ", 1)[0] if " hook " in hook else "hivelane"
    return f"{program} {STATUS_LINE_ARGS}"


def offer_status_line(root: Path, *, choice: Optional[bool]) -> None:
    """Offer to show Hivelane in Claude Code's status line (the project's
    .claude/settings.json, where the hooks went). Never replaces a status line
    someone already set, and --yes alone does not turn it on: it changes what
    the person sees, so it takes their own yes (or --status-line)."""
    from hivelane.adapters import base

    if choice is False:
        return
    path = root / ".claude" / "settings.json"
    if not base.inside_root(root, path):
        say(f"  {mark('warn')} Claude Code status line: not changed, {display_path(path, root)} is a symlink or leads outside the repo")
        return
    try:
        settings, fmt = base.read_settings(path)
    except base.SettingsError:
        return
    current = settings.get("statusLine")
    where = display_path(path, root)
    if isinstance(current, dict) and STATUS_LINE_ARGS in str(current.get("command") or ""):
        say(f"  {mark('ok')} Claude Code status line: already shows Hivelane ({where})")
        return
    if current:
        say(f"  {mark('info')} Claude Code status line: yours is kept; `hivelane status --line` prints Hivelane's")
        return
    if choice is None and not confirm(
        "Show the room, agents and held edits in Claude Code's status line?", assume_yes=False, default=False
    ):
        say(f"  {mark('info')} Claude Code status line: not changed (hivelane up --status-line adds it)")
        return
    if fmt.commented:
        say(f"  {mark('warn')} {where} has comments, add by hand: \"statusLine\": {{\"type\": \"command\", \"command\": \"{status_line_command()}\"}}")
        return
    settings["statusLine"] = {"type": "command", "command": status_line_command(), "padding": 0}
    try:
        base.save_settings(path, settings, fmt)
    except (base.SettingsError, OSError) as exc:
        say(f"  {mark('warn')} Claude Code status line: could not write {where} ({exc})")
        return
    say(f"  {mark('ok')} Claude Code status line: shows Hivelane ({where})")


def project_file_values(root: Path) -> dict[str, Any]:
    """The raw contents of `<root>/.hivelane.toml` ({} when absent)."""
    import tomllib

    from hivelane.config import PROJECT_FILE

    path = root / PROJECT_FILE
    if not path.is_file():
        return {}
    try:
        return tomllib.loads(path.read_bytes().decode("utf-8-sig"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"{path} is not valid TOML ({exc})") from None


def repo_id_for_root(root: Optional[Path]) -> str:
    """Compute the git-derived repo_id for `root` (or "" outside git / no identity)."""
    if root is None or not (root / ".git").exists():
        return ""
    from hivelane import gitinfo

    return gitinfo.compute_repo_id(root)


def _resolve_repo_room(
    root: Optional[Path], config: HivelaneConfig
) -> tuple[Optional[str], str]:
    """(canonical room or None, relay) from `.hivelane.toml`, else remembered on this machine."""
    from hivelane import config as cfg

    if config.room:
        return cfg.canonical_room(config.room), config.relay
    if root is not None:
        remembered = cfg.room_of_checkout(root, repo_id_for_root(root))
        if remembered is not None:
            return remembered
    return None, config.relay


def _effective_e2e(
    config: HivelaneConfig,
    room: str,
    project_vals: dict[str, Any],
    *,
    explicit_e2e: bool = False,
) -> bool:
    """Whether `room` uses end-to-end encryption on this connection."""
    if explicit_e2e or config.e2e:
        return True
    if "e2e" in project_vals:
        return bool(project_vals["e2e"])
    return config.room_key(room, generic_env=False) is not None


def _connect_and_finish(
    args: argparse.Namespace,
    root: Path,
    port: int,
    config: HivelaneConfig,
    name: str,
    name_source: str,
    svc: Any,
    *,
    via_repo_lookup: bool = False,
    created_room: bool = False,
) -> int:
    # 3. the daemon
    if args.foreground:
        print_summary(config, name_source)
        return run_foreground(svc, port, root, config, via_repo_lookup=via_repo_lookup)

    if is_single_room(svc.status(port)):
        raise CommandFailed(
            f"port {port} is held by a single-room `hivelane join` daemon, which would "
            "shadow this repo; stop it (Ctrl+C in its terminal) and run `hivelane up` again"
        )
    with service_errors(svc, "could not start the background daemon"):
        pid = svc.start_background(port)
    say(f"  {mark('ok')} daemon running on port {port} (pid {pid})")
    with service_errors(svc, f"could not connect {root} to the daemon"):
        svc.connect_repo(port, root, config, via_repo_lookup=via_repo_lookup)
    entry = wait_for_repo(svc, port, root)
    ok = report_connection(entry, name, str(svc.log_path()))
    if not ok:
        return 1
    # 4. the desktop bee: one line, started detached (never holds this command open).
    if args.bee:
        from hivelane import bee

        shown = bee.start(port)
        on = shown.startswith("on")
        say(f"  {mark('ok' if on else 'info')} desktop bee {shown}" + ("  (`hivelane bee off` hides it)" if on else ""))
    # The relay answered for this room just now: it made it, or it knows us in it.
    room_exists = created_room or (
        entry is not None and bool(entry.get("connected") or entry.get("awaiting_approval"))
    )
    print_summary(config, name_source, share=room_exists)
    return 0


def room_argument(raw: Optional[str]) -> tuple[Optional[str], Optional[str], Optional[str]]:
    """(room, relay, e2e key) from `--room`, which takes a bare code or a
    whole share link: the dashboard and `hivelane up` hand people a link, and
    an agent told to run `hivelane up --room <link>` should not have to pick
    the code out of it. relay and key are None for a bare code."""
    if not raw:
        return None, None, None
    text = raw.strip()
    if "/" not in text and "?" not in text and "#" not in text:
        return normalize_room(text), None, None
    try:
        target = parse_invite_link(text)
    except ValueError as exc:
        raise ConfigError(f"--room {raw!r} is not a room code or a share link: {exc}") from None
    return normalize_room(target.room), target.relay, target.key


def cmd_up(args: argparse.Namespace) -> int:
    from hivelane import config as cfg

    root = project_root(args.root)
    port = resolve_port(args.port)
    room_flag, link = room_and_link(args.room) if args.room else (None, None)
    if args.relay:
        relay_flag: Optional[str] = normalize_relay(args.relay)
    elif link is not None and link.relay:
        relay_flag = normalize_relay(link.relay)
    else:
        relay_flag = None
    link_key = link.key if link is not None else None
    try:
        config = cfg.load_config(root, relay=relay_flag)
    except cfg.ConfigFileError as exc:
        raise ConfigError(str(exc)) from None
    insecure = bool(getattr(args, "insecure", False)) or config.insecure
    check_transport(config.relay, insecure)
    name, name_source = resolve_name(args.name, config.name, root)
    svc = load_service()

    say(f"hivelane: setting up {root}")

    # 1. agent hooks
    setup_hooks(root, skip=args.no_hooks, assume_yes=args.yes)
    if not args.no_hooks:
        offer_status_line(root, choice=args.status_line)
    setup_agent_docs(root, skip=getattr(args, "no_agent_docs", False), assume_yes=args.yes)

    # 2. the room: --room > .hivelane.toml > remembered on this machine > relay lookup > create a new room
    repo_id, lookup_key_raw = repo_lookup_key_for(root)
    lookup_key = None if getattr(args, "no_repo_lookup", False) else lookup_key_raw
    try:
        remembered = cfg.room_of_checkout(root, repo_id)
        # Known only by the checkout: the repo got its identity after it joined.
        new_identity = remembered is not None and bool(repo_id) and cfg.remembered_room(repo_id) is None
    except cfg.ConfigFileError as exc:
        raise ConfigError(str(exc)) from None
    existing_file = cfg.canonical_room(config.room) if config.room else None
    existing = existing_file or (remembered[0] if remembered is not None else None)
    effective_relay = config.relay
    relay_chosen = relay_flag is not None or bool(os.environ.get(cfg.RELAY_ENV, "").strip())
    created_room = False
    from_lookup = False
    on_file = project_file_values(root)
    # The room this run replaces, and whether it was end-to-end encrypted: its
    # replacement must be too, or the team would drop to cleartext unasked.
    replaced: Optional[str] = None
    replaced_e2e = False
    if room_flag is None and existing is not None:
        # A relay without --state forgets its rooms when it restarts. Rejoining
        # one that is gone can never work, and only its owner may be told.
        room_relay = config.relay
        if not existing_file and remembered is not None and not relay_chosen:
            room_relay = remembered[1]
        check_transport(room_relay, insecure)
        owner = config.owner_token(existing, relay=room_relay)
        if owner and owned_room_gone(room_relay, existing, owner):
            say(
                f"  {mark('info')} room {existing} no longer exists: the relay restarted, or nobody "
                "was in it for a while"
            )
            replaced = existing
            replaced_e2e = _effective_e2e(config, existing, on_file)
            effective_relay = room_relay
            existing_file = remembered = None
    if room_flag is not None:
        room = room_flag
        if existing and existing != room:
            source_desc = (
                f"{cfg.PROJECT_FILE} says room {existing}"
                if existing_file
                else f"this repo is remembered in room {existing}"
            )
            if not confirm(f"{source_desc}. Switch this repo to {room}?", assume_yes=args.yes):
                raise CommandFailed(f"kept room {existing}; nothing else changed")
        say(f"  {mark('ok')} joining room {room}" + (f" (was {existing})" if existing and existing != room else ""))
        # A pasted invite link: its secrets go to the personal config only,
        # never .hivelane.toml (which is committed).
        if link is not None and link.invite:
            path = save_secret("invite_secrets", room, link.invite, effective_relay)
            say(f"  {mark('ok')} saved the invite from the link to {path}; you will be let in without waiting")
        if link is not None and link.key:
            warn_weak_key(link.key, f"the key for room {room}")
            path = save_secret("room_keys", room, link.key)
            say(f"  {mark('ok')} saved end-to-end room key for {room} to {path}")
    elif existing_file:
        room = existing_file
        say(f"  {mark('ok')} joining room {room} from {cfg.PROJECT_FILE}")
    elif remembered is not None:
        room, remembered_relay = remembered
        if not relay_chosen:
            effective_relay = remembered_relay
            check_transport(effective_relay, insecure)
        say(f"  {mark('ok')} joining remembered room {room} on {effective_relay}")
        owner = config.owner_token(room, relay=effective_relay)
        if new_identity and lookup_key is not None and owner:
            if bind_room_repo(effective_relay, room, owner, lookup_key):
                say(f"  {mark('ok')} room {room} now goes with this repo's new identity")
    else:
        looked_up = lookup_room_by_repo(effective_relay, lookup_key) if lookup_key is not None else None
        if looked_up is not None:
            # Anyone on the relay can bind a repo's lookup key (it is derived
            # from the public remote URL), so a looked-up room is not proof of
            # a team room: joining it streams this repo's activity to whoever
            # owns it. Only a person at a terminal may say yes; --yes, agents
            # and scripts never auto-join it.
            if not confirm(
                f"The relay has room {looked_up} registered for this repo's remote. Anyone on "
                "the relay can register a repo, and its owner sees your prompts and diffs. "
                "Join it only if a teammate told you this code. Ask its owner to let you in?",
                assume_yes=False,
                default=False,
            ):
                raise CommandFailed(
                    f"did not join room {looked_up}, which the relay found for this repo. Ask a "
                    "teammate for the invite link and run `hivelane up --room <link>`, or start "
                    "your own room with `hivelane up --no-repo-lookup`"
                )
            room = looked_up
            from_lookup = True
            say(f"  {mark('info')} joining room {room} found for this repo; asking the owner to let you in")
        else:
            room, owner_token, invite_secret = create_room_with_owner(effective_relay, repo_key=lookup_key)
            created_room = True
            say(f"  {mark('ok')} created room {room} on {effective_relay}" + (f" to replace {replaced}" if replaced else ""))
            if replaced:
                say("      links to the old room are dead: send teammates the new one")
            if lookup_key is not None:
                say("      teammates who clone this repo will find it automatically")
            if owner_token:
                save_secret("owner_tokens", room, owner_token, effective_relay)
                say(
                    f"  {mark('ok')} you own room {room} (owner token saved to {cfg.personal_config_path()}); "
                    + (
                        "teammates you send the invite link come straight in, anyone with just the code waits for you"
                        if invite_secret
                        else "`hivelane room require-approval on` makes newcomers wait for you"
                    )
                )
            if invite_secret:
                save_secret("invite_secrets", room, invite_secret, effective_relay)

    save_project = bool(getattr(args, "save_project", False))
    e2e_flag = bool(getattr(args, "e2e", False))
    updates: dict[str, Any] = {}
    if save_project or ("room" in on_file and str(on_file.get("room", "")).upper() != room):
        if str(on_file.get("room", "")).upper() != room:
            updates["room"] = room
        if e2e_flag and on_file.get("e2e") is not True:
            updates["e2e"] = True
        # The relay is recorded when asked for, or when a new room lives on a
        # non-default relay: teammates can only join it there.
        if save_project and (relay_flag is not None or ("room" in updates and effective_relay != cfg.DEFAULT_RELAY)):
            if on_file.get("relay") != effective_relay:
                updates["relay"] = effective_relay
    if updates:
        try:
            path = cfg.write_project_config(root, **updates)
        except cfg.ConfigFileError as exc:
            raise ConfigError(str(exc)) from None
        say(
            f"  {mark('ok')} wrote {', '.join(updates)} to {display_path(path, root)} "
            "(commit it so teammates join the same room)"
        )
        if "room" in updates:
            say(
                f"  {mark('info')} the committed room code alone does not let anyone in: they wait for "
                "an owner's approval. Send teammates the invite link below instead."
            )

    # An explicit --name is remembered, or the next plain `hivelane up` would
    # quietly rename you back to your git identity.
    if args.name is not None and normalize_name(config.name or "") != name:
        try:
            path = cfg.write_personal_config(name=name)
        except cfg.ConfigFileError as exc:
            raise ConfigError(str(exc)) from None
        say(f"  {mark('ok')} saved name {name} to {path} (used in every repo)")

    relay_override = effective_relay if (relay_flag is not None or effective_relay != config.relay) else None
    if not created_room and config.owner_token(room, relay=effective_relay):
        # An owner's share link carries the relay's current invite secret
        # (it may have been rotated from the dashboard since).
        current_invite_secret(config, effective_relay, room)
    e2e_active = _effective_e2e(config, room, on_file, explicit_e2e=e2e_flag or bool(link_key) or replaced_e2e)
    try:
        config = cfg.load_config(
            root,
            relay=relay_override,
            room=room,
            name=name,
            e2e=True if e2e_active else None,
        )
    except cfg.ConfigFileError as exc:
        raise ConfigError(str(exc)) from None

    # A key is generated only for a room this run made e2e (it created the
    # room, or just enabled --e2e): anyone else is joining a team that already
    # has one, and a fresh key would silently split them from it.
    may_generate = created_room or e2e_flag or ("e2e" in updates)
    if config.e2e and ensure_room_key(config, room, may_generate=may_generate):
        # A key was just generated into the personal file: the registration
        # below must carry it.
        try:
            config = cfg.load_config(
                root,
                relay=relay_override,
                room=room,
                name=name,
                e2e=True,
            )
        except cfg.ConfigFileError as exc:
            raise ConfigError(str(exc)) from None

    try:
        cfg.remember_checkout(root, repo_id, room, config.relay)
    except cfg.ConfigFileError as exc:
        raise ConfigError(str(exc)) from None

    return _connect_and_finish(
        args, root, port, config, name, name_source, svc, via_repo_lookup=from_lookup, created_room=created_room
    )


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
            room, relay = _resolve_repo_room(start, config)
        except cfg.ConfigFileError as exc:
            raise ConfigError(str(exc)) from None
        if relay_flag is not None:
            relay = relay_flag

    if not room:
        raise ConfigError("no room configured here; run `hivelane up` first (or pass --room CODE)")

    on_file = project_file_values(start) if start is not None else {}
    e2e_active = _effective_e2e(config, room, on_file)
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


def cmd_join(args: argparse.Namespace) -> int:
    from hivelane import config as cfg

    if args.server is not None or args.agent is not None:
        raise ConfigError(
            "`hivelane join` now joins from an invite link; the single-room foreground daemon "
            f"is `hivelane daemon {args.target} --name NAME --server URL --agent AGENT`"
        )

    try:
        target = parse_invite_link(args.target)
    except ValueError as exc:
        raise ConfigError(str(exc)) from None

    room = normalize_room(target.room)
    root = project_root(args.root)
    port = resolve_port(args.port)

    if args.relay:
        relay_override: Optional[str] = normalize_relay(args.relay)
    elif target.relay:
        relay_override = normalize_relay(target.relay)
    else:
        relay_override = None

    try:
        config = cfg.load_config(root, relay=relay_override)
    except cfg.ConfigFileError as exc:
        raise ConfigError(str(exc)) from None
    insecure = bool(getattr(args, "insecure", False)) or config.insecure
    check_transport(config.relay, insecure)
    name, name_source = resolve_name(args.name, config.name, root)
    svc = load_service()

    on_file = project_file_values(root)
    existing_file = cfg.canonical_room(config.room) if config.room else None
    if existing_file and existing_file != room and not confirm(
        f"{cfg.PROJECT_FILE} says room {existing_file}. Join {room} instead?",
        assume_yes=args.yes,
    ):
        raise CommandFailed(f"kept room {existing_file}; nothing else changed")

    say(f"hivelane: joining room {room} in {root}")

    # 1. agent hooks
    setup_hooks(root, skip=args.no_hooks, assume_yes=args.yes)
    if not args.no_hooks:
        offer_status_line(root, choice=args.status_line)

    # 2. save the invite secret and optional e2e key from the fragment & remember
    # the room on this machine (never writes .hivelane.toml)
    if target.invite:
        invite_path = save_secret("invite_secrets", room, target.invite, config.relay)
        say(f"  {mark('ok')} saved the invite for {room} to {invite_path}; you will be let in without waiting")
    if target.key:
        warn_weak_key(target.key, f"the key for room {room}")
        try:
            key_path = cfg.set_personal_secret("room_keys", room, target.key)
        except cfg.ConfigFileError as exc:
            raise ConfigError(str(exc)) from None
        say(f"  {mark('ok')} saved end-to-end room key for {room} to {key_path}")

    if args.name is not None and normalize_name(config.name or "") != name:
        try:
            path = cfg.write_personal_config(name=name)
        except cfg.ConfigFileError as exc:
            raise ConfigError(str(exc)) from None
        say(f"  {mark('ok')} saved name {name} to {path} (used in every repo)")

    e2e_active = _effective_e2e(config, room, on_file, explicit_e2e=bool(target.key))
    try:
        config = cfg.load_config(
            root,
            relay=relay_override,
            room=room,
            name=name,
            e2e=True if e2e_active else None,
        )
    except cfg.ConfigFileError as exc:
        raise ConfigError(str(exc)) from None

    if config.e2e:
        ensure_room_key(config, room, may_generate=False)

    repo_id = repo_id_for_root(root)
    try:
        cfg.remember_checkout(root, repo_id, room, config.relay)
    except cfg.ConfigFileError as exc:
        raise ConfigError(str(exc)) from None

    return _connect_and_finish(args, root, port, config, name, name_source, svc)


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


def warn_weak_key(passphrase: str, what: str) -> None:
    """Say so when a room key is guessable: the relay holds ciphertext it can
    test guesses against offline, so a human passphrase protects little."""
    from hivelane import crypto

    problem = getattr(crypto, "passphrase_problem", None)
    reason = problem(passphrase) if problem is not None else None
    if reason:
        say(
            f"hivelane: warning: {what} is weak ({reason}); a generated key "
            "(`hivelane up --e2e` in a new room) is far safer",
            err=True,
        )


def ensure_room_key(config: HivelaneConfig, room: str, *, may_generate: bool = True) -> bool:
    """An e2e room needs its passphrase on this machine: use the configured
    one, or (first teammate in, may_generate) generate one, store it in the
    personal config and show it once, to be handed to teammates out of band.
    Joining an existing e2e room without its key is an error naming
    `hivelane key set`. True when a key was generated (the caller's config
    predates it)."""
    from hivelane import config as cfg
    from hivelane import crypto

    if not crypto.available():
        raise ConfigError(
            f"{cfg.PROJECT_FILE} turns on end-to-end encryption (e2e = true), which needs "
            f"the e2e extra: {crypto.INSTALL_HINT}"
        )
    source = config.room_key_source(room)
    if source is not None and not (may_generate and source == cfg.ROOM_KEY_ENV):
        say(f"  {mark('ok')} end-to-end encrypted room (key from {source})")
        if source.startswith(cfg.ROOM_KEY_ENV):
            warn_weak_key(config.room_key(room) or "", source)
        return False
    if not may_generate:
        raise ConfigError(
            f"room {room} is end-to-end encrypted (e2e = true in {cfg.PROJECT_FILE}) and this "
            f"machine has no key for it. Ask a teammate for the room key (`hivelane key show {room}` "
            f"on their machine), run `hivelane key set {room}` and paste it, then `hivelane up` again"
        )
    if source == cfg.ROOM_KEY_ENV:
        # HIVELANE_ROOM_KEY belongs to some other room; it must not quietly
        # become the key of a brand-new one.
        raise ConfigError(
            f"{cfg.ROOM_KEY_ENV} is set, and would become the key of the new e2e room {room}. "
            f"Unset it (or set {cfg.room_key_env_name(room)} instead) and run `hivelane up` again"
        )
    passphrase = crypto.generate_passphrase()
    try:
        path = cfg.set_personal_secret("room_keys", room, passphrase)
    except cfg.ConfigFileError as exc:
        raise ConfigError(str(exc)) from None
    say(f"  {mark('ok')} end-to-end encrypted room: generated its key and saved it to {path}")
    say()
    say(f"  ROOM KEY   {passphrase}")
    say("  This is the only time it is shown here (`hivelane key show` prints it again).")
    say("  Send it to each teammate over a separate channel from the room code (a password")
    say(f"  manager, a DM): they run `hivelane key set {room}` and paste it. The relay never sees it.")
    say("  Dashboard viewers open the room link with #k=<key> appended, or paste the key when asked.")
    say()
    return True


def print_summary(config: HivelaneConfig, name_source: str, *, share: bool = True) -> None:
    """What this repo is connected to and, with share, the invite to send. An
    invite is only worth printing for a room the relay is known to have."""
    from hivelane.config import DEFAULT_RELAY

    room = config.room or ""
    say()
    say(f"  room       {room}")
    say(f"  relay      {config.relay}" + ("" if config.relay != DEFAULT_RELAY else " (default)"))
    say(f"  name       {config.name}  (from {name_source})")
    say(f"  dashboard  {room_url(config.relay, room)}")
    if config.e2e:
        say("  e2e        on: paths, diffs and prompts are encrypted; the relay sees hashes")
    say()
    if not share:
        say(f"No invite link yet: the relay has not confirmed that room {room} still exists.")
        say("Run `hivelane up` again in a minute to get one.")
        return
    from hivelane.config import transport_problem

    invite = config.invite_secret(room)
    insecure_relay = bool(transport_problem(config.relay, False))
    if invite:
        say("Share with teammates (the line to share; it lets them in, anyone with just the code waits for you):")
        say(f"  {share_link(config.relay, room, invite)}")
    else:
        say("Share with teammates (they will wait for your approval; `hivelane invite` prints a link that skips it):")
        say(f"  {share_command(room, config.relay)}")
    say("  or have them paste this into their coding agent, any agent:")
    say(f"  {agent_join_prompt(config.relay, room, insecure=insecure_relay, invite=invite)}")
    if config.e2e:
        say(f"  and, separately (not in the same message), the room key: `hivelane key show {room}`")


def run_foreground(
    svc: Any, port: int, root: Path, config: HivelaneConfig, *, via_repo_lookup: bool = False
) -> int:
    """Serve in this process; register the repo from a helper thread once the
    daemon answers, since serve() only returns on shutdown."""
    import threading
    import time

    if svc.is_running(port):
        raise ConfigError(
            f"a Hivelane daemon is already running on port {port}; stop it with "
            "`hivelane down`, or drop --foreground"
        )

    def attach() -> None:
        deadline = time.monotonic() + FOREGROUND_ATTACH_WAIT
        while not svc.is_running(port):
            if time.monotonic() >= deadline:
                say(f"hivelane: the daemon did not come up on port {port}", err=True)
                return
            time.sleep(POLL_INTERVAL)
        try:
            svc.connect_repo(port, root, config, via_repo_lookup=via_repo_lookup)
        except Exception as exc:  # reported, never fatal to the serving thread
            say(f"hivelane: could not connect {root}: {exc}", err=True)
            return
        report_connection(wait_for_repo(svc, port, root), config.name or "", str(svc.log_path()))

    say()
    say(f"hivelane: running the daemon in the foreground on port {port} (Ctrl+C to stop)")
    threading.Thread(target=attach, name="hivelane-attach", daemon=True).start()
    try:
        with service_errors(svc, "the daemon failed"):
            return int(svc.serve(port) or 0)
    except KeyboardInterrupt:
        say("\nhivelane: stopped")
        return 0


# --- down / leave / open / serve / service ---------------------------------------


def cmd_down(args: argparse.Namespace) -> int:
    port = resolve_port(args.port)
    svc = load_service()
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

    root = project_root(args.root)
    port = resolve_port(args.port)
    svc = load_service()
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
        repo_id = repo_id_for_root(root)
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


def cmd_open(args: argparse.Namespace) -> int:
    import webbrowser

    from hivelane import config as cfg

    try:
        start = project_root(args.root)
    except ConfigError:
        if args.root is not None:
            raise
        start = None
    try:
        config = cfg.load_config(start)
        room, relay = _resolve_repo_room(start, config)
    except cfg.ConfigFileError as exc:
        raise ConfigError(str(exc)) from None
    if not room:
        raise ConfigError(f"no room configured here (no {cfg.PROJECT_FILE} or remembered room); run `hivelane up` first")
    url = room_url(relay, room)
    say(f"hivelane: opening {url}")
    if not webbrowser.open(url):
        say("hivelane: could not open a browser; visit the URL above")
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    port = resolve_port(args.port)
    svc = load_service()
    try:
        with service_errors(svc, "the daemon failed"):
            return int(svc.serve(port) or 0)
    except KeyboardInterrupt:
        say("\nhivelane: stopped")
        return 0


def cmd_service_install(args: argparse.Namespace) -> int:
    port = resolve_port(args.port)
    svc = load_service()
    with service_errors(svc, "could not install autostart"):
        message = svc.install_autostart(port)
    say(f"hivelane: {message}")
    return 0


def cmd_service_uninstall(args: argparse.Namespace) -> int:
    svc = load_service()
    with service_errors(svc, "could not remove autostart"):
        message = svc.uninstall_autostart()
    say(f"hivelane: {message}")
    return 0


# --- status ------------------------------------------------------------------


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
        f"      room {repo.get('room', '?')} on {repo.get('relay', '?')} as "
        f"{repo.get('name', '?')} ({agent_text})"
    )
    details = [state, _peers_text(repo.get("peers"))]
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
            lines.append(f"      {mark('info')} waiting for {thread.get('to_user', '?')} to answer your request {tid} about {where}")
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
        lines.append(
            f"      {mark('warn')} {finding.get('peer', '?')}: {kind} {files} ({finding.get('detail', '')})"
        )
    unverified = ghost.get("unverified") or []
    if unverified:
        lines.append(f"      {mark('info')} {len(unverified)} teammate file(s) could not be rebuilt (edits made outside an agent hook)")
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
    from pathlib import Path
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
    from pathlib import Path

    if getattr(args, "prompt_snippet", False):
        say(PROMPT_SNIPPET)
        return 0
    port = resolve_port(args.port)
    svc = load_service()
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


# --- doctor ------------------------------------------------------------------


class Check:
    def __init__(self, label: str, status: str, detail: str = "", fix: str = "") -> None:
        self.label = label
        self.status = status  # "ok" | "fail" | "skip"
        self.detail = detail
        self.fix = fix

    @property
    def failed(self) -> bool:
        return self.status == "fail"


def _relay_checks(relay: str) -> list[Check]:
    import time
    from email.utils import parsedate_to_datetime

    import httpx

    from hivelane.protocol import PROTOCOL_VERSION

    origin = http_origin(relay)
    checks: list[Check] = []
    relay_fix = "start the relay, or fix the relay URL (--relay, .hivelane.toml, HIVELANE_RELAY)"
    try:
        with http_client(DOCTOR_HTTP_TIMEOUT) as client:
            sent = time.time()
            health = client.get(f"{origin}/health")
            received = time.time()
            readyz = client.get(f"{origin}/readyz") if health.status_code == 200 else None
    except httpx.HTTPError as exc:
        checks.append(Check("Relay reachable", "fail", f"{origin}: {exc.__class__.__name__}: {exc}", relay_fix))
        checks.append(Check("Relay protocol compatible", "skip", "relay unreachable"))
        checks.append(Check("Clock in sync with the relay", "skip", "relay unreachable"))
        return checks

    if health.status_code != 200:
        checks.append(Check("Relay reachable", "fail", f"{origin}/health answered HTTP {health.status_code}", relay_fix))
        checks.append(Check("Relay protocol compatible", "skip", "relay unhealthy"))
    else:
        checks.append(Check("Relay reachable", "ok", origin))
        checks.append(_protocol_check(readyz, PROTOCOL_VERSION))

    date = health.headers.get("date")
    try:
        relay_time = parsedate_to_datetime(date).timestamp() if date else None
    except (TypeError, ValueError):
        relay_time = None
    if relay_time is None:
        checks.append(Check("Clock in sync with the relay", "skip", "relay sent no Date header"))
    else:
        # The Date header has one-second resolution; compare with the midpoint.
        skew = (sent + received) / 2 - relay_time
        if abs(skew) > MAX_CLOCK_SKEW:
            ahead = "ahead of" if skew > 0 else "behind"
            checks.append(
                Check(
                    "Clock in sync with the relay",
                    "fail",
                    f"your clock is {abs(skew):.0f}s {ahead} the relay's; conflict windows use timestamps",
                    "sync your system clock (Windows: Settings > Time & language > Sync now; "
                    "macOS/Linux: enable NTP)",
                )
            )
        else:
            checks.append(Check("Clock in sync with the relay", "ok", f"within {MAX_CLOCK_SKEW:.0f}s ({skew:+.1f}s)"))
    return checks


def _protocol_check(readyz: Any, ours: int) -> Check:
    label = "Relay protocol compatible"
    upgrade = "upgrade hivelane: `pipx upgrade hivelane` (or `pip install -U hivelane`)"
    if readyz is None or readyz.status_code != 200:
        code = "no answer" if readyz is None else f"HTTP {readyz.status_code}"
        return Check(label, "fail", f"/readyz: {code}", "the relay may predate protocol versioning; upgrade it")
    try:
        data = readyz.json()
        theirs = data["protocol_version"]
        minimum = data["min_supported_protocol"]
    except (ValueError, KeyError, TypeError):
        return Check(label, "fail", "relay did not report a protocol version", "upgrade the relay")
    if not isinstance(theirs, int) or not isinstance(minimum, int):
        return Check(label, "fail", "relay reported a malformed protocol version", "upgrade the relay")
    if ours < minimum:
        return Check(label, "fail", f"relay needs protocol >= {minimum}; this hivelane speaks {ours}", upgrade)
    detail = f"protocol {ours} (relay speaks {theirs}, accepts >= {minimum})"
    if theirs > ours:
        detail += "; a newer hivelane is available"
    return Check(label, "ok", detail)


def run_doctor_checks(root_arg: Optional[str], port: int) -> list[Check]:
    import platform

    from hivelane import config as cfg
    from hivelane import detect

    checks: list[Check] = []
    version_ok = sys.version_info >= (3, 12)
    checks.append(
        Check(
            "Python >= 3.12",
            "ok" if version_ok else "fail",
            f"Python {platform.python_version()}",
            "install Python 3.12+ and reinstall hivelane (`pipx install --python python3.12 hivelane`)",
        )
    )

    root: Optional[Path] = None
    try:
        root = project_root(root_arg)
        checks.append(Check("Git repository", "ok", str(root)))
    except ConfigError as exc:
        checks.append(Check("Git repository", "fail", str(exc), "cd into your project's git checkout, or pass --root PATH"))

    config: Optional[HivelaneConfig] = None
    remembered: Optional[tuple[str, str]] = None
    project = cfg.find_project_config(root) if root is not None else cfg.find_project_config()
    if project is None:
        if root is not None:
            try:
                remembered = cfg.room_of_checkout(root, repo_id_for_root(root))
            except cfg.ConfigFileError as exc:
                checks.append(Check(f"{cfg.PROJECT_FILE} valid", "fail", str(exc), f"fix {cfg.personal_config_path()}, then run `hivelane up`"))
                remembered = None
        if remembered is not None:
            rem_room, rem_relay = remembered
            try:
                base_cfg = cfg.load_config(root)
                has_key = base_cfg.room_key(rem_room, generic_env=False) is not None
                config = cfg.load_config(root, root=root, room=rem_room, relay=rem_relay, e2e=True if has_key else None)
            except cfg.ConfigFileError as exc:
                checks.append(Check(f"{cfg.PROJECT_FILE} valid", "fail", str(exc), f"fix {cfg.personal_config_path()}, then run `hivelane up`"))
            else:
                checks.append(Check(f"{cfg.PROJECT_FILE} / room", "ok", f"remembered room {rem_room} on {rem_relay}"))
        elif not checks or not checks[-1].label.startswith(cfg.PROJECT_FILE):
            checks.append(
                Check(f"{cfg.PROJECT_FILE} found", "fail", "no project config or remembered room", "run `hivelane up` (or `hivelane join <invite-link>`)")
            )
    else:
        try:
            config = cfg.load_config(project.parent)
        except cfg.ConfigFileError as exc:
            checks.append(Check(f"{cfg.PROJECT_FILE} valid", "fail", str(exc), f"fix {project}, then run `hivelane up`"))
        else:
            if config.room:
                checks.append(Check(f"{cfg.PROJECT_FILE} valid", "ok", f"{project} (room {config.room})"))
            else:
                checks.append(Check(f"{cfg.PROJECT_FILE} valid", "fail", f"{project} sets no room", "run `hivelane up` to create one"))

    claude = detect.get_agent(detect.PRIMARY_AGENT)
    scopes = ([detect.HookScope.project(root)] if root is not None else []) + [detect.HookScope.user()]
    where = [claude.adapter.settings_path(s) for s in scopes if claude.is_installed(s)] if claude.adapter else []
    if where:
        checks.append(Check("Agent hooks installed", "ok", ", ".join(str(p) for p in where)))
    else:
        checks.append(
            Check(
                "Agent hooks installed",
                "fail",
                f"no hivelane hooks in the project's or your global {claude.label} settings",
                "run `hivelane up` (or `hivelane hook install claude-code`)",
            )
        )

    turn_end = _turn_end_check()
    if turn_end is not None:
        checks.append(turn_end)

    checks.append(_token_check())

    svc = load_service()
    auth_error = getattr(svc, "DaemonAuthError", None)
    try:
        status = svc.status(port)
    except Exception as exc:  # noqa: BLE001 - only the auth error is expected
        if auth_error is None or not isinstance(exc, auth_error):
            raise
        checks.append(Check("Daemon running", "ok", f"port {port}"))
        checks.append(
            Check("Daemon accepts this token", "fail", str(exc), "use the daemon's HIVELANE_HOME, or `hivelane down` then `hivelane up`")
        )
        checks.append(Check("Repo connected", "skip", "daemon refused the token"))
        status = None
    else:
        if status is None:
            checks.append(
                Check("Daemon running", "fail", f"nothing answering on 127.0.0.1:{port}", f"run `hivelane up` (logs: {svc.log_path()})")
            )
            checks.append(Check("Repo connected", "skip", "daemon not running"))
        else:
            checks.append(Check("Daemon running", "ok", f"pid {status.get('pid', '?')}, port {port}"))
            checks.append(_repo_check(status, root, port))

    if config is not None and config.e2e:
        checks.append(_e2e_check(config))

    relay = config.relay if config is not None else (os.environ.get(cfg.RELAY_ENV) or cfg.DEFAULT_RELAY)
    checks.append(_transport_check(relay, bool(config is not None and config.insecure)))
    checks.extend(_relay_checks(relay))
    return checks


def _turn_end_check() -> Optional[Check]:
    """The end-of-turn hook autopilot needs. None without it: most people never
    turn autopilot on, and a line about it would read as something missing."""
    from hivelane import adapters, turn_end_hooks
    from hivelane.adapters import base

    found = turn_end_hooks.states()
    if not found:
        return None
    label = "Autopilot hook installed"
    old = [adapters.load(agent).label for agent, state in found.items() if state == "old"]
    if old:
        # Its timeout may be shorter than its wait: the agent would kill the
        # hook and never hear of the task it was given.
        return Check(label, "fail", f"out of date for {', '.join(old)}", "run `hivelane up`")
    return Check(label, "ok", ", ".join(str(adapters.load(agent).settings_path(base.USER_SCOPE)) for agent in found))


def _token_check() -> Check:
    """The per-install secret every daemon client presents (hivelane.auth)."""
    from hivelane import auth

    label = "Daemon token readable"
    path = auth.token_path()
    if not path.exists():
        return Check(label, "skip", f"{path} not created yet (the daemon creates it on start)")
    if auth.read_token(path) is None:
        return Check(label, "fail", f"{path} is unreadable or not a token", f"delete {path}, then `hivelane down` and `hivelane up`")
    if os.name != "nt":
        mode = path.stat().st_mode & 0o777
        if mode & 0o077:
            return Check(label, "fail", f"{path} is readable by other users (mode {mode:o})", f"chmod 600 {path}")
    return Check(label, "ok", str(path))


def _transport_check(relay: str, insecure: bool) -> Check:
    from hivelane.config import transport_problem

    label = "Relay transport encrypted"
    if relay.startswith("wss://"):
        return Check(label, "ok", "wss:// (TLS)")
    if transport_problem(relay, False) is None:
        return Check(label, "ok", "ws:// to this machine (never leaves it)")
    if insecure:
        return Check(
            label,
            "warn",
            f"{relay} is plaintext (allowed by `insecure = true`): paths, diffs and prompts cross the network unencrypted",
        )
    return Check(label, "fail", f"{relay} is plaintext ws:// to another machine", "use a wss:// relay, or opt in with `insecure = true` on a trusted network")


def _e2e_check(config: HivelaneConfig) -> Check:
    from hivelane import crypto

    label = "End-to-end room key"
    if not crypto.available():
        return Check(label, "fail", "e2e = true but the `cryptography` package is missing", crypto.INSTALL_HINT)
    source = config.room_key_source()
    if source is None:
        return Check(
            label,
            "fail",
            f"room {config.room} is end-to-end encrypted and this machine has no key for it",
            f"get the key from a teammate and run `hivelane key set {config.room}`",
        )
    return Check(label, "ok", f"from {source}")


def _repo_check(status: dict[str, Any], root: Optional[Path], port: int) -> Check:
    label = "Repo connected"
    if root is None:
        return Check(label, "skip", "no repository")
    entry = find_repo_entry(status, root)
    if entry is None and is_single_room(status):
        # `hivelane join`: one room for every repo on the machine.
        single = (repo_entries(status) or [status])[0]
        if single.get("fatal") or not single.get("connected"):
            return Check(
                label,
                "fail",
                f"single-room `hivelane join` daemon on port {port}: "
                + str(single.get("fatal") or "not connected to the relay"),
                "stop it (Ctrl+C in its terminal), then run `hivelane up`",
            )
        return Check(label, "ok", f"single-room `hivelane join` daemon in room {single.get('room')}")
    if entry is None:
        return Check(label, "fail", "this repo is not registered with the daemon", "run `hivelane up`")
    if entry.get("fatal"):
        return Check(label, "fail", str(entry["fatal"]), "fix the cause above, then run `hivelane up` again")
    if not entry.get("connected"):
        return Check(label, "fail", "registered but not connected to the relay", "see the relay checks below; `hivelane status` shows retries")
    return Check(label, "ok", f"room {entry.get('room')} as {entry.get('name')} ({_peers_text(entry.get('peers'))})")


def cmd_doctor(args: argparse.Namespace) -> int:
    port = resolve_port(args.port)
    checks = run_doctor_checks(args.root, port)
    say("Hivelane doctor")
    width = max(len(c.label) for c in checks)
    for check in checks:
        line = f"  {mark(check.status)} {check.label.ljust(width)}"
        if check.detail:
            line += f"  {check.detail}"
        say(line.rstrip())
        if check.failed and check.fix:
            say(f"      fix: {check.fix}")
    for check in checks:
        if check.status == "warn" and check.fix:
            say(f"      note: {check.fix}")
    failed = sum(1 for c in checks if c.failed)
    say()
    if failed:
        say(f"{failed} check{'s' if failed != 1 else ''} failed.")
        return 1
    say("All checks passed.")
    return 0


# --- parser ------------------------------------------------------------------


# --- fallbacks for agents without native hooks (mcp / watch / githook) ------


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
        raise ConfigError("hivelane run: no command given, e.g. `hivelane run aider` or `hivelane run --agent unknown -- mytool`")
    from pathlib import Path

    agent = args.agent or Path(argv[0]).stem.lower()
    root = project_root(args.root)
    ignore = tuple(getattr(load_config(root), "ignore", ()) or ())
    port = resolve_port(args.port)
    watcher = watch.Watcher(root, watch.daemon_poster(port, say), agent=agent, ignore=ignore)
    say(f"hivelane run: watching {root} as {watcher.agent} while `{argv[0]}` runs (observe only: warns after the fact)")
    code = watch.run_wrapped(argv, watcher, interval=args.interval, say=say)
    say(f"hivelane run: {argv[0]} exited ({code}); watcher stopped")
    return code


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


def _stats_root(raw: Optional[str]) -> Optional[Path]:
    try:
        return project_root(raw)
    except ConfigError:
        return None


def cmd_stats(args: argparse.Namespace) -> int:
    """`hivelane stats`: warnings issued, collisions likely prevented, false
    alarms (hivelane/outcomes_cli.py, docs/outcomes.md)."""
    from pathlib import Path

    from hivelane import outcomes_cli

    root = None if args.all else _stats_root(args.root)
    export = Path(args.export).expanduser().resolve() if args.export else None
    return outcomes_cli.stats(
        root, all_repos=args.all or root is None, as_json=args.json, calibration=args.calibration,
        recent=args.recent, export=export, say=say,
    )


def cmd_feedback(args: argparse.Namespace) -> int:
    from hivelane import outcomes_cli

    root = _stats_root(args.root) if args.root else None
    return outcomes_cli.feedback(args.ref, args.verdict == "useful", root, resolve_port(args.port), say=say)


# --- hivelane relay: a relay (and dashboard) for a LAN or a hackathon ---------

RELAY_EXTRA_INSTALL = 'pip install "hivelane[relay]"'
RELAY_DEFAULT_HOST = "0.0.0.0"
RELAY_DEFAULT_PORT = 8000
RELAY_STATIC_ENV = "HIVELANE_STATIC_DIR"


def relay_missing_module() -> Optional[str]:
    """The first module `hivelane relay` needs but cannot import, or None.

    `server` ships in the wheel; python-dotenv is what the `relay` extra adds.
    """
    import importlib.util

    for module in ("server.main", "dotenv", "fastapi", "uvicorn"):
        try:
            if importlib.util.find_spec(module) is None:
                return module.split(".")[0]
        except (ImportError, ValueError):  # e.g. a stray non-package `server`
            return module.split(".")[0]
    return None


def lan_address() -> Optional[str]:
    """This machine's address on the local network, or None if it has none.

    Connecting a UDP socket sends nothing; it only makes the OS pick the
    interface it would route through.
    """
    import socket

    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("192.0.2.1", 9))  # TEST-NET-1: never actually contacted
        address = probe.getsockname()[0]
    except OSError:
        return None
    finally:
        probe.close()
    return None if address.startswith("127.") or address == "0.0.0.0" else address


def relay_public_host(bind_host: str, lan: Optional[str]) -> str:
    """The host teammates should dial for a relay bound to `bind_host`."""
    if bind_host in ("0.0.0.0", "::", ""):
        return lan or "localhost"
    if ":" in bind_host and not bind_host.startswith("["):
        return f"[{bind_host}]"
    return bind_host


def relay_join_command(relay_url: str) -> str:
    """The line teammates run to use this relay. A ws:// relay on another
    machine is refused without --insecure (hivelane.config.transport_problem),
    so the line carries it whenever they would need it."""
    import shlex

    from hivelane.config import transport_problem

    command = f"hivelane up --relay {shlex.quote(relay_url)}"
    if transport_problem(relay_url, False):
        command += " --insecure"
    return command


def find_dashboard_build(explicit: Optional[str]) -> Optional[Path]:
    """A built dashboard to serve: --dashboard, $HIVELANE_STATIC_DIR, a build
    bundled at server/static, or a source checkout's frontend/dist."""
    from pathlib import Path

    if explicit:
        return Path(explicit).expanduser().resolve()
    candidates = []
    configured = os.environ.get(RELAY_STATIC_ENV, "").strip()
    if configured:
        candidates.append(Path(configured))
    try:
        import server

        package = Path(server.__file__).resolve().parent
        candidates += [package / "static", package.parent / "frontend" / "dist"]
    except (ImportError, TypeError):
        pass
    for candidate in candidates:
        if (candidate / "index.html").is_file():
            return candidate.resolve()
    return None


def cmd_relay(args: argparse.Namespace) -> int:
    from pathlib import Path

    missing = relay_missing_module()
    if missing is not None:
        raise CommandFailed(
            f"the relay needs the {missing!r} module, which is not installed. "
            f"Install the relay extra: {RELAY_EXTRA_INSTALL}"
        )
    port = args.port
    if not 0 < port < 65536:
        raise ConfigError(f"--port {port} is not a TCP port")

    build = find_dashboard_build(args.dashboard)
    if args.dashboard and (build is None or not (build / "index.html").is_file()):
        raise ConfigError(
            f"--dashboard {args.dashboard}: no index.html there "
            "(build it with `npm ci && npm run build` in frontend/)"
        )
    state = Path(args.state).expanduser().resolve() if args.state else None

    # The relay reads its configuration from the environment once, at import.
    # A LAN relay is a development one unless HIVELANE_ENV says otherwise: the
    # bundled dashboard is same-origin, so it needs no CORS_ORIGINS.
    os.environ.setdefault("HIVELANE_ENV", "development")
    if state is not None:
        os.environ["HIVELANE_STATE_PATH"] = str(state)
    if build is not None:
        os.environ[RELAY_STATIC_ENV] = str(build)

    import uvicorn

    from server.main import app

    public = relay_public_host(args.host, lan_address())
    http_base = f"http://{public}:{port}"
    relay_url = f"ws://{public}:{port}/ws"
    say(f"hivelane relay: listening on {args.host}:{port} (Ctrl+C to stop)")
    if args.host in ("127.0.0.1", "localhost", "::1"):
        say("  only this machine can connect; use --host 0.0.0.0 to let teammates in")
    say(f"  teammates run:  {relay_join_command(relay_url)}")
    if relay_join_command(relay_url).endswith(" --insecure"):
        say("                  (--insecure: ws:// is unencrypted, so only on a network you trust;")
        say("                  for TLS, put the relay behind Caddy and use wss://, see docs/self-hosting.md)")
    if build is not None:
        say(f"  dashboard:      {http_base}  (served from {build})")
        say(f"  for `hivelane open` links: export {DASHBOARD_ENV}={http_base}")
    else:
        say("  dashboard:      not bundled; build frontend/ and pass --dashboard frontend/dist")
    if state is not None:
        say(f"  room codes:     saved in {state}")
    else:
        say("  room codes:     in memory (pass --state relay.db to keep them across restarts)")
    say("  anyone who can reach this port and has a room code can join that room")

    try:
        uvicorn.run(app, host=args.host, port=port, log_level=args.log_level)
    except KeyboardInterrupt:
        pass
    say("hivelane relay: stopped")
    return 0


# --- key / room: e2e room keys and room ownership ---------------------------------


def _room_for(args: argparse.Namespace) -> str:
    """ROOM from the command line, else the current repo's configured or remembered room."""
    from hivelane import config as cfg

    if getattr(args, "room", None):
        return normalize_room(args.room)
    try:
        start = project_root(getattr(args, "root", None))
    except ConfigError:
        start = None
    config = cfg.load_config(start)
    room, _ = _resolve_repo_room(start, config)
    if not room:
        raise ConfigError("no room given and none configured here; pass the room code")
    return normalize_room(room)


def cmd_key(args: argparse.Namespace) -> int:
    import getpass

    from hivelane import config as cfg

    room = _room_for(args)
    if args.key_command == "show":
        config = cfg.load_config()
        key = config.room_key(room)
        if key is None:
            raise CommandFailed(f"no key for room {room} on this machine (`hivelane key set {room}` stores one)")
        source = config.room_key_source(room)
        say(key)
        say(f"(room {room}, from {source}; share it out of band, never with the room code)", err=True)
        return 0
    value = args.key
    if value is None:
        stdin = sys.stdin
        if stdin is not None and stdin.isatty():
            value = getpass.getpass(f"room key for {room} (input hidden): ")
        else:
            value = (stdin.readline() if stdin is not None else "").strip()
    value = (value or "").strip()
    if not value:
        raise ConfigError("an empty room key is not a key")
    warn_weak_key(value, f"the key for room {room}")
    path = cfg.set_personal_secret("room_keys", room, value)
    say(f"hivelane: saved the key for room {room} to {path} (owner-only)")
    say("hivelane: run `hivelane up` in the repo to (re)connect with it")
    return 0


def _daemon_call(port: int, path: str, body: dict[str, Any], timeout: Optional[float] = None) -> dict[str, Any]:
    import urllib.error

    svc = load_service()
    if not svc.is_running(port):
        raise CommandFailed(f"no daemon running on port {port}; run `hivelane up` first")
    with service_errors(svc, "the daemon refused"):
        try:
            reply = svc._request(port, "POST", path, body, timeout=timeout or svc.REGISTER_TIMEOUT)
        except urllib.error.HTTPError as exc:
            raise CommandFailed(svc._error_detail(exc)) from None
        except OSError as exc:
            raise CommandFailed(f"could not reach the daemon on port {port} ({exc})") from None
    return reply if isinstance(reply, dict) else {}


def cmd_room(args: argparse.Namespace) -> int:
    port = resolve_port(args.port)
    action = args.room_command
    if action in ("approve", "deny"):
        reply = _daemon_call(port, "/rooms/decide", {"request_id": args.request_id, "approve": action == "approve"})
        verb = "approved" if action == "approve" else "denied"
        say(f"hivelane: {verb} join request {args.request_id} in room {reply.get('room', '?')}")
        return 0
    root = project_root(args.root)
    on = args.state == "on"
    reply = _daemon_call(port, "/rooms/policy", {"root": str(root), "require_approval": on})
    if on:
        say(f"hivelane: room {reply.get('room', '?')} now holds newcomers until you approve them (`hivelane status` lists them)")
    else:
        say(f"hivelane: room {reply.get('room', '?')} lets anyone with the code join again")
    return 0


def cmd_task(args: argparse.Namespace) -> int:
    """`hivelane task ...`: the room's shared task list (hivelane/tasks_cli.py)."""
    from hivelane import tasks_cli

    port = resolve_port(args.port)
    return tasks_cli.cmd_task(
        args,
        call=lambda body: _daemon_call(port, "/tasks", body, timeout=tasks_cli.REQUEST_TIMEOUT),
        say=say,
    )


def cmd_kickoff(args: argparse.Namespace) -> int:
    """`hivelane kickoff ...`: the room's shared plan (hivelane/kickoff_cli.py)."""
    from hivelane import kickoff_cli

    port = resolve_port(args.port)
    return kickoff_cli.cmd_kickoff(
        args,
        post=lambda path, body: _daemon_call(port, path, body, timeout=kickoff_cli.REQUEST_TIMEOUT),
        say=say,
        confirm=lambda question: confirm(question, assume_yes=False, default=False),
    )


def cmd_order(args: argparse.Namespace) -> int:
    """`hivelane order`: a suggested landing order for the room's unpushed
    work (hivelane/order_cli.py, server/merge_order.py)."""
    from hivelane import order_cli

    port = resolve_port(args.port)
    return order_cli.cmd_order(
        args,
        call=lambda body: _daemon_call(port, "/order", body, timeout=order_cli.REQUEST_TIMEOUT),
        say=say,
    )


def cmd_landing(args: argparse.Namespace) -> int:
    """`hivelane landing ...`: what finished work waits for before others can
    build on it (hivelane/landing_cli.py)."""
    from hivelane import landing_cli

    port = resolve_port(args.port)
    return landing_cli.cmd_landing(
        args,
        call=lambda body: _daemon_call(port, "/landing", body, timeout=landing_cli.REQUEST_TIMEOUT),
        say=say,
    )


def cmd_github(args: argparse.Namespace) -> int:
    """`hivelane github mirror ...`: tasks as issues (hivelane/github_cli.py)."""
    from hivelane import github_cli

    port = resolve_port(args.port)
    return github_cli.cmd_github(
        args,
        call=lambda body: _daemon_call(port, "/github", body, timeout=github_cli.REQUEST_TIMEOUT),
        say=say,
    )


def cmd_explore(args: argparse.Namespace) -> int:
    """`hivelane explore ...`: shared exploration memory (hivelane/explore_cli.py)."""
    from hivelane import explore_cli

    port = resolve_port(args.port)
    return explore_cli.cmd_explore(
        args,
        call=lambda body: _daemon_call(port, "/exploration", body, timeout=explore_cli.REQUEST_TIMEOUT),
        say=say,
    )


def cmd_negotiate(args: argparse.Namespace) -> int:
    """`hivelane ask` / `reply` / `yield` / `requests` (hivelane/negotiate_cli.py)."""
    from hivelane import negotiate_cli

    port = resolve_port(args.port)
    return negotiate_cli.cmd_negotiate(
        args,
        call=lambda body: _daemon_call(port, "/negotiate", body, timeout=negotiate_cli.REQUEST_TIMEOUT),
        say=say,
        decide=lambda body: _daemon_call(port, "/approvals", body, timeout=negotiate_cli.REQUEST_TIMEOUT),
    )


def cmd_autopilot(args: argparse.Namespace) -> int:
    """`hivelane autopilot on | off | status | approve` (hivelane/autopilot_cli.py)."""
    from hivelane import autopilot_cli

    port = resolve_port(args.port)
    return autopilot_cli.cmd_autopilot(
        args,
        call=lambda path, body: _daemon_call(port, path, body, timeout=autopilot_cli.REQUEST_TIMEOUT),
        say=say,
    )


def cmd_wait(args: argparse.Namespace) -> int:
    """Block until FILE is free for this repo's room: 0 when it is (or nothing
    coordinates it), 1 on timeout. Polls the daemon, which asks the relay for
    the file (file_request) and waits for its file_released, or for one of our
    own edit checks on it to pass."""
    import time
    import urllib.error

    port = resolve_port(args.port)
    timeout = max(0.0, float(args.timeout))
    svc = load_service()
    if not svc.is_running(port):
        say(f"hivelane: no daemon on port {port}, so edits are not being checked; go ahead")
        return 0
    cwd = os.getcwd()
    deadline = time.monotonic() + timeout
    announced = False
    while True:
        remaining = deadline - time.monotonic()
        slice_seconds = max(0.0, min(WAIT_SLICE, remaining))
        body = {"cwd": cwd, "file_path": args.file, "timeout": slice_seconds}
        with service_errors(svc, "the daemon refused"):
            try:
                reply = svc._request(port, "POST", "/wait", body, timeout=slice_seconds + svc.REGISTER_TIMEOUT)
            except urllib.error.HTTPError as exc:
                raise CommandFailed(svc._error_detail(exc)) from None
            except OSError as exc:
                raise CommandFailed(f"could not reach the daemon on port {port} ({exc})") from None
        reply = reply if isinstance(reply, dict) else {}
        path = reply.get("file_path") or args.file
        if reply.get("free"):
            state = reply.get("state")
            if state == "offline":
                say(f"hivelane: not connected to the room right now, so {path} is not being checked; go ahead")
            elif state in ("uncoordinated", "ignored"):
                say(f"hivelane: {path} is not coordinated by hivelane; go ahead")
            else:
                say(f"hivelane: {path} is free, go ahead")
            return 0
        if not announced:
            position = reply.get("queue_position") or 0
            place = f" (#{position} in line)" if position else ""
            say(f"hivelane: waiting for {path}{place}…")
            announced = True
        if time.monotonic() >= deadline:
            say(f"hivelane: {path} is still taken after {timeout:g}s; try again, or pick another file", err=True)
            return 1


def poll_interval(raw: str) -> float:
    """--interval: a positive number of seconds (0 would busy-loop, and a
    negative one crashes the poll loop's sleep)."""
    import argparse
    import math

    try:
        value = float(raw)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{raw!r} is not a number of seconds") from None
    if not math.isfinite(value) or value < 0.05 or value > 3600:
        raise argparse.ArgumentTypeError("the interval must be between 0.05 and 3600 seconds")
    return value


def build_parser() -> argparse.ArgumentParser:
    # hivelane.constants, not hivelane.daemon/protocol: those import fastapi,
    # uvicorn and pydantic, which cost every command (even --help) a second.
    import argparse

    from hivelane import __version__
    from hivelane.constants import AGENT_KINDS, DEFAULT_SERVER

    parser = argparse.ArgumentParser(
        prog="hivelane",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"hivelane {__version__}")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    port_help = f"daemon loopback port (default {DEFAULT_PORT}, or HIVELANE_PORT)"
    root_help = "project directory (default: the git repo around the current directory)"

    up = sub.add_parser(
        "up",
        help="set up this repo: hooks, room, background daemon (start here)",
        description="Install agent hooks, create or join this repo's room, and connect "
        "it through the background daemon. Safe to re-run.",
    )
    up.add_argument(
        "--room",
        default=None,
        metavar="CODE_OR_LINK",
        help="join this room: a code, or the invite link a teammate sent (lets you in without waiting for approval; "
        "default: .hivelane.toml, remembered room, relay lookup, else create one)",
    )
    up.add_argument("--relay", default=None, metavar="URL", help="relay URL, e.g. wss://relay.example.com/ws")
    up.add_argument("--name", default=None, help="display name (default: config, git user.name, OS user)")
    up.add_argument("--root", default=None, metavar="PATH", help=root_help)
    up.add_argument("--port", type=int, default=None, help=port_help)
    up.add_argument("-y", "--yes", action="store_true", help="answer yes to every question")
    up.add_argument("--no-hooks", action="store_true", help="do not install agent hooks")
    up.add_argument(
        "--no-agent-docs",
        action="store_true",
        help="do not add the Hivelane section to AGENTS.md / CLAUDE.md and other agent instruction files",
    )
    up.add_argument(
        "--no-repo-lookup",
        action="store_true",
        help="do not look up or bind a room by this repository's identity",
    )
    up.add_argument(
        "--status-line",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="show Hivelane in Claude Code's status line (default: ask; never replaces your own)",
    )
    up.add_argument(
        "--bee",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="show the desktop bee: room status in the menu bar, system tray or screen edge (default: on; HIVELANE_BEE=0 also turns it off)",
    )
    up.add_argument("--foreground", action="store_true", help="run the daemon in this terminal (debugging, CI)")
    up.add_argument("--insecure", action="store_true", help="allow a plaintext ws:// relay on another machine")
    up.add_argument(
        "--e2e",
        action="store_true",
        help="turn on end-to-end encryption for this repo's room",
    )
    up.add_argument(
        "--save-project",
        action="store_true",
        help="write room, relay, and --e2e to .hivelane.toml (optional; off by default)",
    )
    up.set_defaults(func=cmd_up)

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
    invite_cmd.add_argument("--json", action="store_true", help="output JSON with room, relay, e2e, invite, owner and url")
    invite_cmd.add_argument(
        "--rotate",
        action="store_true",
        help="owner only: replace the invite link (links sent before only ask for approval; people already let in stay)",
    )
    invite_cmd.set_defaults(func=cmd_invite)

    join_cmd = sub.add_parser(
        "join",
        help="join a room from an invite link or room code",
        description="Join a teammate's room from an invite link (`hivelane invite`) or room code: "
        "installs hooks, saves any e2e key from the #key= fragment, remembers the room on this machine "
        "(without writing .hivelane.toml), and connects the daemon.",
    )
    join_cmd.add_argument("target", metavar="LINK_OR_ROOM", help="invite link (from `hivelane invite`) or room code")
    join_cmd.add_argument("--relay", default=None, metavar="URL", help="relay URL (default: link's ?relay=, else config/default)")
    join_cmd.add_argument("--name", default=None, help="display name (default: config, git user.name, OS user)")
    join_cmd.add_argument("--root", default=None, metavar="PATH", help=root_help)
    join_cmd.add_argument("--port", type=int, default=None, help=port_help)
    join_cmd.add_argument("-y", "--yes", action="store_true", help="answer yes to every question")
    join_cmd.add_argument("--no-hooks", action="store_true", help="do not install agent hooks")
    join_cmd.add_argument(
        "--status-line",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="show Hivelane in Claude Code's status line (default: ask; never replaces your own)",
    )
    join_cmd.add_argument(
        "--bee",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="show the desktop bee (default: on; HIVELANE_BEE=0 also turns it off)",
    )
    join_cmd.add_argument("--foreground", action="store_true", help="run the daemon in this terminal (debugging, CI)")
    join_cmd.add_argument("--insecure", action="store_true", help="allow a plaintext ws:// relay on another machine")
    # The single-room foreground daemon used to answer to `join` too; it is
    # `hivelane daemon` now. Its flags are kept (hidden) to say so.
    join_cmd.add_argument("--server", default=None, help=argparse.SUPPRESS)
    join_cmd.add_argument("--agent", default=None, help=argparse.SUPPRESS)
    join_cmd.set_defaults(func=cmd_join)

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

    wait = sub.add_parser(
        "wait",
        help="wait until a teammate's agent is done with a file (exit 0 when free, 1 on timeout)",
        description="Block until FILE is free for this repo's room: the relay hands it over "
        "when the teammate holding it stops editing, in queue order. Agents can run this "
        "from a shell when an edit is blocked. FILE is absolute, relative to the current "
        "directory, or relative to the repo root.",
    )
    wait.add_argument("file", metavar="FILE", help="the file to wait for, e.g. server/room.py")
    wait.add_argument("--timeout", type=float, default=WAIT_TIMEOUT, metavar="S", help=f"give up after S seconds (default {WAIT_TIMEOUT:g})")
    wait.add_argument("--port", type=int, default=None, help=port_help)
    wait.set_defaults(func=cmd_wait)

    # `hivelane task ...` (hivelane/tasks_cli.py): imported here, at parse
    # time, but it has no heavy imports of its own. It never imports this
    # module back: cmd_task hands it what it needs.
    from hivelane import tasks_cli

    tasks_cli.register(sub, port_help, cmd_task)
    from hivelane import kickoff_cli

    kickoff_cli.register(sub, port_help, cmd_kickoff)
    from hivelane import explore_cli

    explore_cli.register(sub, port_help, cmd_explore)

    from hivelane import landing_cli

    landing_cli.register(sub, port_help, cmd_landing)

    # `hivelane order` (hivelane/order_cli.py): stdlib imports only.
    from hivelane import order_cli

    order_cli.register(sub, port_help, cmd_order)

    # `hivelane github mirror` (hivelane/github_cli.py).
    from hivelane import github_cli

    github_cli.register(sub, port_help, cmd_github)

    # `hivelane ask` / `reply` / `yield` / `requests` (hivelane/negotiate_cli.py).
    from hivelane import negotiate_cli

    negotiate_cli.register(sub, port_help, cmd_negotiate)

    # `hivelane autopilot` (hivelane/autopilot_cli.py): stdlib imports only.
    from hivelane import autopilot_cli

    autopilot_cli.register(sub, port_help, cmd_autopilot)

    doctor = sub.add_parser("doctor", help="check the setup and say how to fix what is wrong")
    doctor.add_argument("--root", default=None, metavar="PATH", help=root_help)
    doctor.add_argument("--port", type=int, default=None, help=port_help)
    doctor.set_defaults(func=cmd_doctor)

    open_cmd = sub.add_parser("open", help="open this repo's room in the dashboard")
    open_cmd.add_argument("--root", default=None, metavar="PATH", help=root_help)
    open_cmd.set_defaults(func=cmd_open)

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

    key = sub.add_parser(
        "key",
        help="show or set an end-to-end encrypted room's key",
        description="Rooms whose .hivelane.toml says `e2e = true` encrypt paths, diffs and prompts "
        "with a passphrase every teammate holds. It lives in your personal config (or "
        "HIVELANE_ROOM_KEY), never in the repo.",
    )
    key_sub = key.add_subparsers(dest="key_command", required=True, metavar="ACTION")
    key_show = key_sub.add_parser("show", help="print the room key (to hand to a teammate out of band)")
    key_show.add_argument("room", nargs="?", default=None, metavar="CODE", help="room code (default: this repo's)")
    key_show.add_argument("--root", default=None, metavar="PATH", help=root_help)
    key_show.set_defaults(func=cmd_key)
    key_set = key_sub.add_parser("set", help="store a room key a teammate gave you")
    key_set.add_argument("room", nargs="?", default=None, metavar="CODE", help="room code (default: this repo's)")
    key_set.add_argument("key", nargs="?", default=None, help="the key (default: prompt, hidden, or read stdin)")
    key_set.add_argument("--root", default=None, metavar="PATH", help=root_help)
    key_set.set_defaults(func=cmd_key)

    room_cmd = sub.add_parser("room", help="room owner actions: approve joins, require approval")
    room_sub = room_cmd.add_subparsers(dest="room_command", required=True, metavar="ACTION")
    for action, text in (("approve", "let a waiting teammate in"), ("deny", "turn a waiting join away")):
        p = room_sub.add_parser(action, help=text)
        p.add_argument("request_id", help="the request id `hivelane status` shows")
        p.add_argument("--port", type=int, default=None, help=port_help)
        p.set_defaults(func=cmd_room)
    policy = room_sub.add_parser("require-approval", help="hold newcomers until an owner approves them")
    policy.add_argument("state", choices=["on", "off"])
    policy.add_argument("--root", default=None, metavar="PATH", help=root_help)
    policy.add_argument("--port", type=int, default=None, help=port_help)
    policy.set_defaults(func=cmd_room)

    hook = sub.add_parser("hook", help="agent hook entrypoint and installation")
    hook_sub = hook.add_subparsers(dest="hook_command", required=True)

    # Normally reached only for --help: main() routes the hook around this parser.
    from hivelane import adapters

    for agent_id in adapters.ids():
        label = adapters.load(agent_id).label
        hook_cmd = hook_sub.add_parser(agent_id, help=f"handle one {label} hook invocation")
        hook_cmd.add_argument("--port", type=int, default=None)
        hook_cmd.add_argument(
            "--hold", type=int, default=0, metavar="SECONDS",
            help="let a blocked edit wait this long for its turn, or a finished agent for its next task "
            "(keep it well under the hook's timeout; 0: never)",
        )
        hook_cmd.set_defaults(func=cmd_hook_agent)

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
    run_cmd.add_argument("--agent", default=None, help="agent id reported to the room (default: the command name, e.g. aider; unknown ids read as unknown)")
    run_cmd.add_argument("--interval", type=poll_interval, default=1.0, help="poll interval in seconds (default 1)")
    run_cmd.add_argument("--root", default=None, metavar="PATH", help=root_help)
    run_cmd.add_argument("--port", type=int, default=None, help=port_help)
    run_cmd.add_argument("cmd", nargs=argparse.REMAINDER, metavar="COMMAND [ARGS...]", help="command to run, e.g. aider -m 'fix the login bug'")
    run_cmd.set_defaults(func=cmd_run)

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

    # `hivelane blame` / `hivelane notes` (hivelane/provenance_cli.py): no heavy
    # imports at parse time, and it never imports this module back.
    from hivelane import provenance_cli

    provenance_cli.register(sub, root_help, project_root, CommandFailed)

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

    stats_cmd = sub.add_parser(
        "stats",
        help="warnings issued, collisions likely prevented and false alarms, from real outcomes",
        description="The outcome ledger for this repo (or every repo with --all): each warn/block your "
        "agents received, labelled later from merge conflicts, landed upstream changes and votes. "
        "Definitions: docs/outcomes.md.",
    )
    stats_cmd.add_argument("--root", default=None, metavar="PATH", help=root_help)
    stats_cmd.add_argument("--all", action="store_true", help="every repo with records")
    stats_cmd.add_argument("--json", action="store_true", help="machine-readable output")
    stats_cmd.add_argument("--calibration", action="store_true", help="show each warn class and whether calibration quiets it")
    stats_cmd.add_argument("--recent", type=int, default=0, metavar="N", help="list the N most recent decisions with their ids")
    stats_cmd.add_argument(
        "--export",
        default=None,
        metavar="DIR",
        help="write labelled decisions, anonymized, as benchmarks/sessions/*.json files to DIR",
    )
    stats_cmd.set_defaults(func=cmd_stats)

    feedback_cmd = sub.add_parser("feedback", help="vote on a recorded warning: was it useful or noise?")
    feedback_cmd.add_argument("ref", help="the decision's id from `hivelane stats --recent`")
    feedback_cmd.add_argument("verdict", choices=("useful", "noise"))
    feedback_cmd.add_argument("--root", default=None, metavar="PATH", help=root_help)
    feedback_cmd.add_argument("--port", type=int, default=None, help=port_help)
    feedback_cmd.set_defaults(func=cmd_feedback)

    relay_cmd = sub.add_parser(
        "relay",
        help="run a relay (and the dashboard, if built) for your LAN or a hackathon",
        description="Run the Hivelane relay in this terminal, serving the bundled dashboard when "
        "a build is found, and print the line teammates use to join it. Needs the relay "
        f"extra: {RELAY_EXTRA_INSTALL}. For an internet-facing deploy, see docs/self-hosting.md.",
    )
    relay_cmd.add_argument("--host", default=RELAY_DEFAULT_HOST, help=f"interface to listen on (default {RELAY_DEFAULT_HOST}: every interface)")
    relay_cmd.add_argument("--port", type=int, default=RELAY_DEFAULT_PORT, help=f"TCP port (default {RELAY_DEFAULT_PORT})")
    relay_cmd.add_argument("--state", default=None, metavar="PATH", help="SQLite file that keeps room codes across restarts (default: memory)")
    relay_cmd.add_argument(
        "--dashboard",
        default=None,
        metavar="DIR",
        help=f"built dashboard to serve (default: ${RELAY_STATIC_ENV}, else a frontend/dist next to the relay)",
    )
    relay_cmd.add_argument("--log-level", default="info", choices=["critical", "error", "warning", "info", "debug"], help="uvicorn log level (default info)")
    relay_cmd.set_defaults(func=cmd_relay)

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
