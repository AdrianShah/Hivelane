"""Unpushed work: which files each member has changed and not pushed yet.

A touch says who is editing now. A pending_changes report says who will
conflict at merge, for as long as the work stays unpushed, also after its
member disconnects. PendingWork keeps the latest report per member and repo
and answers the edit decision's question about one file (peers), with the
sentence that explains it.

Pure bookkeeping: no clock of its own, no await. Whether a member is still
connected is the caller's to say.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Optional

try:
    from . import suggest
    from .decision import FileTouch, branches_differ
    from .knobs import env_number
    from .models import AgentKind, PendingChanges, PendingFile, PendingUpdate
except ImportError:  # Render rootDir=server
    import suggest  # type: ignore[no-redef]
    from decision import FileTouch, branches_differ  # type: ignore[no-redef]
    from knobs import env_number  # type: ignore[no-redef]
    from models import AgentKind, PendingChanges, PendingFile, PendingUpdate  # type: ignore[no-redef]

IsActive = Callable[[str], bool]

# Pending (unpushed) work reports, one per (member, repo), replaced by each
# report and kept for as long as the work stays unpushed rather than for the
# touch window. A member that disconnects keeps its last report (judged with
# its age, marked offline) for PENDING_OFFLINE_SECONDS: unpushed work does not
# go away when a laptop lid closes. Bounded per member, per room and in bytes
# per room (oldest report dropped first), like the touch bounds (activity.py).
PENDING_OFFLINE_SECONDS = env_number("HIVELANE_PENDING_OFFLINE_SECONDS", 4 * 3600.0)
MAX_PENDING_REPORTS_PER_MEMBER = 8
MAX_PENDING_REPORTS_PER_ROOM = int(env_number("HIVELANE_MAX_PENDING_REPORTS_PER_ROOM", 256))
MAX_PENDING_BYTES_PER_ROOM = int(env_number("HIVELANE_MAX_PENDING_BYTES_PER_ROOM", 16 * 1024 * 1024))


@dataclass
class PendingRecord:
    """A member's latest pending_changes report for one repo, as broadcast,
    with its files indexed by path. offline_since is set (Unix seconds) once
    the member disconnects; a report from it again replaces the record."""

    update: PendingUpdate
    by_path: dict[str, PendingFile]
    cost: int
    offline_since: Optional[float] = None


def _pending_age(seconds: float) -> str:
    seconds = int(max(0.0, seconds))
    if seconds < 60:
        return f"{seconds}s ago"
    if seconds < 3600:
        return f"{seconds // 60} min ago"
    if seconds < 172800:
        return f"{seconds // 3600} h ago"
    return f"{seconds // 86400} days ago"


class PendingWork:
    """One room's unpushed-work reports."""

    def __init__(self) -> None:
        # (user_id, repo_id) -> that member's unpushed files (record),
        # least recently reported first: the eviction order for the bounds.
        self._pending_work: OrderedDict[tuple[str, str], PendingRecord] = OrderedDict()
        self._pending_bytes = 0

    def record(
        self, message: PendingChanges, now: float, agent: AgentKind, is_active: IsActive
    ) -> PendingUpdate:
        """Store message as its sender's unpushed files in its repo, replacing
        the previous report (an empty list clears it). Returns the dashboards'
        pending_update."""
        update = PendingUpdate(
            user_id=message.user_id,
            agent=agent,
            repo_id=message.repo_id,
            branch=message.branch,
            base=message.base,
            base_rev=message.base_rev,
            files=[f.model_copy() for f in message.files],
            truncated=message.truncated,
            timestamp=now,
            online=True,
            e2e=message.e2e,
        )
        key = (message.user_id, message.repo_id)
        self._drop(key)
        self._prune(now, is_active)
        if not update.files:
            return update
        cost = 256 + len(update.e2e) + len(update.branch) + len(update.base) + len(update.base_rev)
        cost += sum(
            64 + len(f.path) + sum(len(s) for s in f.symbols) + 16 * len(f.line_ranges)
            for f in update.files
        )
        self._pending_work[key] = PendingRecord(
            update=update, by_path={f.path: f for f in update.files}, cost=cost
        )
        self._pending_bytes += cost
        own = [k for k in self._pending_work if k[0] == message.user_id]
        for old in own[: max(0, len(own) - MAX_PENDING_REPORTS_PER_MEMBER)]:
            self._drop(old)
        while self._pending_work and (
            (MAX_PENDING_REPORTS_PER_ROOM > 0 and len(self._pending_work) > MAX_PENDING_REPORTS_PER_ROOM)
            or (MAX_PENDING_BYTES_PER_ROOM > 0 and self._pending_bytes > MAX_PENDING_BYTES_PER_ROOM)
        ):
            self._drop(next(iter(self._pending_work)))
        return update

    def mark_offline(self, user_id: str, now: float) -> None:
        """user_id disconnected: its unpushed work is still unpushed, so it is
        kept, marked offline, until it lapses."""
        for key, record in self._pending_work.items():
            if key[0] == user_id and record.offline_since is None:
                record.offline_since = now

    def _live(self, record: PendingRecord, now: float, is_active: IsActive) -> bool:
        """False once a disconnected member's report has lapsed."""
        if is_active(record.update.user_id) or record.offline_since is None:
            return True
        return now - record.offline_since <= PENDING_OFFLINE_SECONDS

    def _prune(self, now: float, is_active: IsActive) -> None:
        for key in [k for k, r in self._pending_work.items() if not self._live(r, now, is_active)]:
            self._drop(key)

    def _drop(self, key: tuple[str, str]) -> None:
        record = self._pending_work.pop(key, None)
        if record is not None:
            self._pending_bytes -= record.cost

    @property
    def report_count(self) -> int:
        return len(self._pending_work)

    @property
    def retained_bytes(self) -> int:
        return self._pending_bytes

    def updates(self, now: float, is_active: IsActive) -> list[PendingUpdate]:
        """Every unpushed-work report still held (spectator catch-up), online
        saying whether its member is connected right now."""
        self._prune(now, is_active)
        return [
            record.update.model_copy(update={"online": is_active(record.update.user_id)})
            for record in self._pending_work.values()
        ]

    def peers(
        self,
        file_path: str,
        mine: set[str],
        now: float,
        repo_id: str,
        symbols: list[str],
        branch: str,
        always_warn: bool,
        is_active: IsActive,
    ) -> tuple[list[FileTouch], str]:
        """Other people's unpushed changes to file_path, oldest work first,
        and the reason sentence for the first. mine: the requester's names,
        lowercased (its own lanes and its daemon's main name are one person).
        When both sides name symbols only shared ones count; a config file
        counts whatever changed in it."""
        found: list[tuple[FileTouch, list[str], bool]] = []
        for (other_id, report_repo), record in list(self._pending_work.items()):
            if report_repo != repo_id or other_id.lower() in mine:
                continue
            pending = record.by_path.get(file_path)
            if pending is None:
                continue
            if not self._live(record, now, is_active):
                self._drop((other_id, report_repo))
                continue
            shared: list[str] = []
            if symbols and pending.symbols and not always_warn:
                shared = [name for name in pending.symbols if name in symbols]
                if not shared:
                    continue
            update = record.update
            touch = FileTouch(
                user_id=other_id,
                file_path=file_path,
                diff="",
                prompt=None,
                timestamp=pending.since or update.timestamp,
                agent=update.agent,
                repo_id=repo_id,
                symbols=list(pending.symbols),
                branch=update.branch,
                kind="pending",
                # No blob: a daemon that predates pending_changes cannot open
                # a "pending" envelope, and the reason names the path anyway.
            )
            found.append((touch, shared, is_active(other_id)))
        if not found:
            return [], ""
        found.sort(key=lambda item: item[0].timestamp)
        touch, shared, online = found[0]
        # In an e2e room names are hashes: only the shared ones (the
        # requester's own) turn back into names on its side.
        shown = shared or [n for n in touch.symbols if not n.startswith(suggest.HASH_PREFIX)]
        names = f" ({', '.join(shown[:3])})" if shown else ""
        age = _pending_age(now - touch.timestamp)
        who = touch.user_id if online else f"{touch.user_id} (offline)"
        if branches_differ(branch, touch.branch):
            where = (
                "another branch"
                if touch.branch.startswith(suggest.HASH_PREFIX)
                else f"branch {touch.branch}"
            )
            reason = (
                f"{who} has unpushed changes to {file_path}{names} on {where} "
                f"from {age}, this will conflict at merge; coordinate first"
            )
        else:
            reason = (
                f"{who} has unpushed changes to {file_path}{names} from {age}; "
                "pull or coordinate first"
            )
        return [item[0] for item in found], reason
