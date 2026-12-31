"""Which room tasks an agent's plan made, kept across a daemon restart.

PlanTasks (hivelane/plan_tasks.py) keeps the working state; this is only what
the next daemon needs to find those tasks again. One small file per plan in
HIVELANE_HOME/plans/, owner-only, named by a hash of all that makes a plan
that plan: relay, room, name, repo, agent, session and subagent. If any of
them differs, nothing is found.

No text is written, in any room: a step's title and the agent's own id for it
are kept as keyed digests, enough to recognise them when the agent sends them
again. The key comes from the session id, which is not in the file either.
Titles and files are read back from the relay.

The files are read once, when the daemon starts, and written from a worker
thread, so no hook waits for the disk.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import re
import time
from collections import OrderedDict
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Optional

from hivelane import auth, config

log = logging.getLogger("hivelane.plan_memory")

VERSION = 1
# Plans remembered (the oldest are forgotten).
MAX_PLANS = 64
# Steps per plan: the live ones, and removed ones still to be cancelled.
MAX_SAVED_STEPS = 60
MAX_FILE_BYTES = 64 * 1024
# A plan that has not changed for this long is not picked up again.
MAX_AGE_SECONDS = 7 * 24 * 3600.0

_STATUSES = ("pending", "in_progress", "completed", "removed")
_TASK_ID = re.compile(r"T[0-9]{1,15}")
_DIGEST = re.compile(r"(?:[0-9a-f]{16})?")
_NAME = re.compile(r"[0-9a-f]{32}")


@dataclass(frozen=True)
class SavedStep:
    task_id: str
    # When the relay made the task. Ids start again at T1 in a new room, so
    # the id alone may name somebody else's task.
    created_at: float
    status: str
    closed: bool
    title: str  # digest
    agent_id: str  # digest, "" when the agent gave none


class PlanIdentity:
    """The name of a plan's file, and the key of the digests in it."""

    def __init__(self, relay: str, room: str, name: str, repo_id: str, key: tuple[str, str, str]) -> None:
        parts = [relay.strip().rstrip("/"), config.canonical_room(room), name, repo_id, *key]
        whole = json.dumps(parts).encode("utf-8")
        self.name = hashlib.sha256(b"plan-name\0" + whole).hexdigest()[:32]
        self._secret = hashlib.sha256(b"plan-text\0" + whole).digest()

    def digest(self, text: str) -> str:
        if not text:
            return ""
        return hashlib.blake2b(text.encode("utf-8", "replace"), key=self._secret, digest_size=8).hexdigest()


class PlanMemory:
    def __init__(self, folder: Optional[Path] = None) -> None:
        self.folder = folder or config.hivelane_home() / "plans"
        # Plan name -> its steps, the most recently changed last.
        self._known: OrderedDict[str, tuple[SavedStep, ...]] = OrderedDict()
        for path in reversed(_prune(self.folder, time.time())):
            steps = _read(path)
            if steps:
                self._known[path.stem] = steps

    def recall(self, name: str) -> tuple[SavedStep, ...]:
        return self._known.get(name, ())

    async def remember(self, name: str, steps: tuple[SavedStep, ...]) -> None:
        """Replace what is kept for a plan (nothing: forget it). Never raises:
        a disk that cannot be written costs the memory, not the tasks."""
        steps = steps[:MAX_SAVED_STEPS]
        self._known.pop(name, None)
        if steps:
            self._known[name] = steps
            while len(self._known) > MAX_PLANS:
                self._known.popitem(last=False)
        try:
            await asyncio.to_thread(self._write, name, steps)
        except OSError as exc:
            log.warning("cannot remember a plan's tasks: %s", exc)

    def _write(self, name: str, steps: tuple[SavedStep, ...]) -> None:
        path = self.folder / f"{name}.json"
        if not steps:
            path.unlink(missing_ok=True)
            return
        new = not path.exists()
        body = {"v": VERSION, "steps": [asdict(step) for step in steps]}
        auth.write_private(path, json.dumps(body, separators=(",", ":")))
        if new:
            _prune(self.folder, time.time())


def _prune(folder: Path, now: float) -> list[Path]:
    """Delete what is stale (a temp file a crash left, too) and the oldest
    plans beyond MAX_PLANS. The plans that stay, newest first."""
    stamped = []
    for path in folder.glob("*"):
        try:
            modified = path.lstat().st_mtime
        except OSError:
            continue
        if now - modified > MAX_AGE_SECONDS:
            _remove(path)
        elif path.suffix == ".json" and _NAME.fullmatch(path.stem):
            stamped.append((modified, path))
    stamped.sort(reverse=True)
    for _, path in stamped[MAX_PLANS:]:
        _remove(path)
    return [path for _, path in stamped[:MAX_PLANS]]


def _remove(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass  # already gone, or not removable now: the next clean-up tries again


def _read(path: Path) -> tuple[SavedStep, ...]:
    """A plan's steps; none from a file that is damaged (then removed), a link
    or written by a newer version (left alone)."""
    try:
        if path.is_symlink() or path.stat().st_size > MAX_FILE_BYTES:
            return ()
        text = path.read_text(encoding="utf-8")
    except OSError:
        return ()
    except ValueError:  # not UTF-8
        _remove(path)
        return ()
    try:
        data = json.loads(text)
        if isinstance(data, dict) and isinstance(data.get("v"), int) and data["v"] > VERSION:
            return ()
        return tuple(_step(raw) for raw in data["steps"][:MAX_SAVED_STEPS])
    except (ValueError, KeyError, TypeError, RecursionError):
        _remove(path)
        return ()


def _step(raw: Any) -> SavedStep:
    """One step as written, or ValueError. A step that cannot be trusted
    spoils its file: a guess could cancel the wrong task."""
    step = SavedStep(**raw)
    if not (
        isinstance(step.task_id, str)
        and _TASK_ID.fullmatch(step.task_id)
        and isinstance(step.created_at, float)
        and math.isfinite(step.created_at)
        and step.status in _STATUSES
        and isinstance(step.closed, bool)
        and isinstance(step.title, str)
        and _DIGEST.fullmatch(step.title)
        and isinstance(step.agent_id, str)
        and _DIGEST.fullmatch(step.agent_id)
    ):
        raise ValueError("not a plan step")
    return step
