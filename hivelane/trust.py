"""Per-teammate trust for negotiation messages (hivelane/negotiate.py).

How much of a teammate's request (or answer) reaches your agent's context
without you approving it first:

- ``approve`` (the default for everyone, unknown teammates included):
  nothing reaches the agent until you approve that message
  (``hivelane requests approve ID``);
- ``partial``: who, which file and symbols, and the kind (ask, reply or
  yield) go straight to the agent; the free text waits for your approval;
- ``full``: the whole message goes straight to the agent.

Levels are yours, not the team's: they live only in the personal config
(``~/.hivelane/config.toml``, table ``trust``), keyed by relay, room and
teammate name. A ``trust`` key in the committed ``.hivelane.toml`` is
refused (hivelane/config.py), so a repository cannot decide whom you trust.

Trust is only as strong as the name it is attached to. The relay marks a
name bound when it is tied to a stable identity in the room (see
``name_binding`` in server/join_handshake.py); any other name is capped at
``approve``, whatever level it was given.

Standard library only (tomllib through hivelane.config); the daemon re-reads
the file when it changes, so `hivelane trust` takes effect at once.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Optional

from hivelane import config

LEVELS = ("approve", "partial", "full")
DEFAULT = "approve"
TABLE = "trust"
_RANK = {level: rank for rank, level in enumerate(LEVELS)}
_NAME_STRIP = re.compile(r"[^a-z0-9_-]")


def member_name(name: str) -> str:
    """A name as the relay spells it (lowercase, a-z 0-9 _ -)."""
    return _NAME_STRIP.sub("", (name or "").strip().lower())[:64]


def key(relay: str, room: str, name: str) -> str:
    """The trust table key: relay URL, room code and member name."""
    return f"{(relay or '').strip().rstrip('/')}|{config.canonical_room(room)}|{member_name(name)}"


def parse_table(value: Any) -> dict[str, str]:
    """The valid entries of a ``trust`` table; anything else is ignored
    (an unreadable entry means the default, never more trust)."""
    if not isinstance(value, dict):
        return {}
    table: dict[str, str] = {}
    for raw_key, level in value.items():
        if isinstance(raw_key, str) and raw_key.count("|") == 2 and level in LEVELS:
            relay, room, name = raw_key.split("|")
            table[key(relay, room, name)] = str(level)
    return table


def load() -> dict[str, str]:
    """The trust table from the personal config ({} when absent or unreadable)."""
    try:
        return parse_table(config.personal_values().get(TABLE))
    except (config.ConfigFileError, OSError, ValueError):
        return {}


def set_level(relay: str, room: str, name: str, level: str) -> Path:
    """Record name's level (``approve`` removes the entry: it is the default)."""
    if level not in LEVELS:
        raise ValueError(f"trust level must be one of {', '.join(LEVELS)}")
    if not member_name(name):
        raise ValueError(f"{name!r} is not a member name")
    table = load()
    entry = key(relay, room, name)
    if level == DEFAULT:
        table.pop(entry, None)
    else:
        table[entry] = level
    return config.write_personal_config(**{TABLE: table})


def configured(table: dict[str, str], relay: str, room: str, name: str) -> str:
    return table.get(key(relay, room, name), DEFAULT)


def effective(level: str, bound: bool) -> str:
    """level as applied: a name the relay does not bind is capped at approve."""
    if level not in _RANK:
        return DEFAULT
    return level if bound else DEFAULT


class TrustStore:
    """The trust table, re-read when the personal config changes (by mtime
    and size), so the daemon honours `hivelane trust` without a restart."""

    def __init__(self, path: Optional[Path] = None) -> None:
        self._path = path
        self._stamp: Optional[tuple[str, int, int]] = None
        self._table: dict[str, str] = {}

    def table(self) -> dict[str, str]:
        path = self._path or config.personal_config_path()
        try:
            stat = os.stat(path)
            stamp: Optional[tuple[str, int, int]] = (str(path), stat.st_mtime_ns, stat.st_size)
        except OSError:
            stamp = None
        if stamp != self._stamp:
            self._stamp = stamp
            self._table = load() if stamp is not None else {}
        return self._table

    def level(self, relay: str, room: str, name: str, bound: bool) -> str:
        return effective(configured(self.table(), relay, room, name), bound)
