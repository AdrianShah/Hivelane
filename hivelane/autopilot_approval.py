"""What each person has let their agents do on their own (`hivelane autopilot`).

Autopilot lets text a teammate wrote direct your agent, so it runs only what
you read and approved: the room's brief and its tasks, by content digest
(hivelane/plan_digest.py). A task edited after that has another digest and is
no longer approved, whatever id or revision the relay gives it.

Approvals are yours, not the team's: they live only in the personal config
(``~/.hivelane/config.toml``, table ``autopilot``), keyed by relay and room.
An ``autopilot`` key in the committed ``.hivelane.toml`` is refused
(hivelane/config.py), so a repository cannot switch it on for you.

Only hivelane/autopilot_cli.py may call ``enable`` and ``approve``, after a
person at a terminal typed back a code. The daemon reads (and may call
``disable``, the safe direction); a test fails if anything else grants.

Everything here fails closed: an entry that is malformed, too old or
unreadable approves nothing.

Standard library only; the daemon re-reads the file when it changes, so
`hivelane autopilot off` takes effect at once.
"""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Optional

from hivelane import config

TABLE = "autopilot"

# A run ends after this many tasks or minutes, whichever comes first.
DEFAULT_MAX_TASKS = 10
DEFAULT_MAX_MINUTES = 120
MAX_RUN_TASKS = 100
MAX_RUN_MINUTES = 24 * 60

# The config file is read often and by every command, so it must stay small.
# The relay holds 200 open tasks per room; the oldest digests go first.
MAX_TASK_DIGESTS = 250
MAX_ROOMS = 8
# A forgotten approval does not last forever.
MAX_AGE_SECONDS = 90 * 86400

_DIGEST = re.compile(r"[0-9a-f]{64}")
_ROOM = re.compile(r"[A-Z0-9_]{1,64}")
_RELAY = re.compile(r"wss?://[^\s|\"'\\]{1,300}")
# `hivelane task import-github` titles its tasks "#12 The issue's title" and
# starts the body with the issue's address.
_IMPORTED_TITLE = re.compile(r"\s*#\d+\s")
_ISSUE_URL = re.compile(r"\s*https?://\S+/issues/\d+", re.IGNORECASE)


@dataclass(frozen=True)
class Limits:
    max_tasks: int
    max_minutes: int

    def valid(self) -> bool:
        return (
            type(self.max_tasks) is int
            and 1 <= self.max_tasks <= MAX_RUN_TASKS
            and type(self.max_minutes) is int
            and 1 <= self.max_minutes <= MAX_RUN_MINUTES
        )


DEFAULT_LIMITS = Limits(DEFAULT_MAX_TASKS, DEFAULT_MAX_MINUTES)
# For a room where autopilot is off: no task, no time.
NO_LIMITS = Limits(0, 0)


@dataclass(frozen=True)
class Approval:
    """One room's approval. tasks is oldest first."""

    brief: str
    tasks: tuple[str, ...]
    limits: Limits
    at: int

    def dump(self) -> dict[str, Any]:
        return {
            "brief": self.brief,
            "max_tasks": self.limits.max_tasks,
            "max_minutes": self.limits.max_minutes,
            "at": self.at,
            "tasks": list(self.tasks),
        }


def outside_source(task: Mapping[str, Any]) -> str:
    """Where a task no member wrote came from: "dashboard", "import" or "".
    Dashboard names are unverified, and on a public repo anyone can open an
    issue, so such a task runs only once a person approved it by its id."""
    if task.get("dashboard_tag"):
        return "dashboard"
    if _IMPORTED_TITLE.match(str(task.get("title") or "")) or _ISSUE_URL.match(str(task.get("body") or "")):
        return "import"
    return ""


def key(relay: str, room: str) -> str:
    """The table key for a room on a relay; "" when either is not usable."""
    origin = config.relay_origin(relay)
    code = config.canonical_room(room)
    # Room codes keep "_" (canonical_room drops only "-" and spaces).
    if not _RELAY.fullmatch(origin) or not _ROOM.fullmatch(code):
        return ""
    return f"{origin}|{code}"


def _parse_entry(raw: Any, now: float) -> Optional[Approval]:
    if not isinstance(raw, dict):
        return None
    brief, tasks, at = raw.get("brief"), raw.get("tasks"), raw.get("at")
    limits = Limits(raw.get("max_tasks"), raw.get("max_minutes"))  # type: ignore[arg-type]
    if not isinstance(brief, str) or not _DIGEST.fullmatch(brief) or not limits.valid():
        return None
    if not isinstance(tasks, list) or type(at) is not int or abs(now - at) > MAX_AGE_SECONDS:
        return None
    good = [t for t in tasks if isinstance(t, str) and _DIGEST.fullmatch(t)]
    return Approval(brief=brief, tasks=tuple(good[-MAX_TASK_DIGESTS:]), limits=limits, at=at)


def parse_table(value: Any, now: Optional[float] = None) -> dict[str, Approval]:
    """The entries that still count; anything malformed or too old is left
    out (never read as an approval)."""
    if not isinstance(value, dict):
        return {}
    now = time.time() if now is None else now
    table: dict[str, Approval] = {}
    for raw_key, raw in value.items():
        relay, _, room = str(raw_key).partition("|")
        name = key(relay, room)
        entry = _parse_entry(raw, now)
        if name and entry is not None:
            table[name] = entry
    return table


def _checked(digests: Iterable[str]) -> list[str]:
    found = list(dict.fromkeys(digests))
    if not all(isinstance(d, str) and _DIGEST.fullmatch(d) for d in found):
        raise ValueError("not a content digest")
    return found


def _save(table: dict[str, Approval]) -> None:
    """Write the table (atomically and owner-only, leaving the rest of the
    personal config as it was), keeping the newest rooms."""
    kept = sorted(table.items(), key=lambda item: item[1].at)[-MAX_ROOMS:]
    config.write_personal_config(**{TABLE: {name: entry.dump() for name, entry in kept}})


def _load_for_update() -> dict[str, Approval]:
    # Raises ConfigFileError on a broken file: never rewritten from a guess.
    return parse_table(config.personal_values().get(TABLE))


class Approvals:
    """The table, re-read when the personal config changes."""

    def __init__(self) -> None:
        self._stamp: Optional[tuple[Any, ...]] = None
        self._raw: Any = None

    def _table(self) -> dict[str, Approval]:
        path = config.personal_config_path()
        try:
            stat = os.stat(path)
            # Every write replaces the file, so its inode tells apart two
            # writes of the same size within one clock tick.
            stamp: Optional[tuple[Any, ...]] = (
                str(path),
                stat.st_mtime_ns,
                stat.st_ctime_ns,
                stat.st_size,
                stat.st_ino,
            )
        except OSError:
            stamp = None
        if stamp is None:
            self._stamp, self._raw = None, None
        elif stamp != self._stamp:
            try:
                self._raw = config.personal_values().get(TABLE)
                self._stamp = stamp
            except (config.ConfigFileError, OSError, ValueError):
                # Not remembered as read: tried again next time.
                self._stamp, self._raw = None, None
        # Parsed each time: an entry also ends by growing old.
        return parse_table(self._raw)

    def get(self, relay: str, room: str) -> Optional[Approval]:
        name = key(relay, room)
        return self._table().get(name) if name else None

    def enabled(self, relay: str, room: str) -> bool:
        return self.get(relay, room) is not None

    def on_anywhere(self) -> bool:
        return bool(self._table())

    def task_ok(self, relay: str, room: str, digest: str) -> bool:
        entry = self.get(relay, room)
        return entry is not None and digest in entry.tasks

    def brief_ok(self, relay: str, room: str, digest: str) -> bool:
        entry = self.get(relay, room)
        return entry is not None and digest == entry.brief

    def limits(self, relay: str, room: str) -> Limits:
        entry = self.get(relay, room)
        return entry.limits if entry is not None else NO_LIMITS

    # --- granting: only from hivelane/autopilot_cli.py, after a typed code ----------

    def enable(self, relay: str, room: str, brief_digest: str, task_digests: Iterable[str], limits: Limits) -> None:
        """Turn autopilot on in a room for exactly this brief and these tasks,
        replacing what was approved there before."""
        name = key(relay, room)
        if not name:
            raise ValueError("autopilot needs a relay and a room")
        if not limits.valid():
            raise ValueError("a run needs a limit on tasks and minutes")
        [brief] = _checked([brief_digest])
        tasks = _checked(task_digests)
        if len(tasks) > MAX_TASK_DIGESTS:
            raise ValueError(f"at most {MAX_TASK_DIGESTS} tasks can be approved in a room")
        table = _load_for_update()
        table[name] = Approval(brief=brief, tasks=tuple(tasks), limits=limits, at=int(time.time()))
        _save(table)

    def approve(self, relay: str, room: str, task_digests: Iterable[str]) -> None:
        """Add tasks to a room where autopilot is on. The oldest approvals
        make room for new ones."""
        name = key(relay, room)
        added = _checked(task_digests)
        table = _load_for_update()
        entry = table.get(name)
        if entry is None:
            raise ValueError("autopilot is not on in this room")
        tasks = [t for t in entry.tasks if t not in added] + added
        table[name] = Approval(
            brief=entry.brief,
            tasks=tuple(tasks[-MAX_TASK_DIGESTS:]),
            limits=entry.limits,
            at=entry.at,
        )
        _save(table)

    # --- the safe direction: anyone may ---------------------------------------------

    def disable(self, relay: str, room: str) -> bool:
        """Turn autopilot off in a room and forget what was approved there.
        True when it was on."""
        table = _load_for_update()
        was_on = table.pop(key(relay, room), None) is not None
        # Also when it had expired: a clock set back must not revive it.
        if config.personal_values().get(TABLE):
            _save(table)
        return was_on

    def disable_all(self) -> int:
        """Turn autopilot off everywhere; how many rooms it was on in."""
        table = _load_for_update()
        if config.personal_values().get(TABLE):
            _save({})
        return len(table)
