"""The room codes, invite links and relay URLs people type, checked and put in
the form the rest of Hivelane uses. A bad one is a ConfigError that says what a
good one looks like.
"""

from __future__ import annotations

from hivelane.cli_common import ConfigError
from hivelane.links import parse_invite_link

# Type checkers treat any name TYPE_CHECKING as True.
TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any, Optional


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


def check_transport(relay: str, insecure: bool) -> None:
    """Refuse a plaintext relay on another machine unless explicitly allowed."""
    from hivelane.config import transport_problem

    problem = transport_problem(relay, insecure)
    if problem:
        raise ConfigError(problem)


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
