"""Shared exploration memory, relay side: what each member's agents read.

A daemon reports, per repo, the paths its agents read or searched since its
last report (each with its directory, the "area"), short summaries its agents
published of an area they explored, and its running value counters
(`exploration` messages, hivelane/exploration.py). The relay keeps one record
per (member, repo): the newest EXPLORATION_MAX_PATHS paths and
EXPLORATION_MAX_SUMMARIES summaries, each dropped EXPLORATION_TTL_SECONDS after
it was last reported, and at most EXPLORATION_MAX_RECORDS records per room
(the least recently updated go first). Every accepted report is fanned out as
an `exploration_update` carrying only what changed; a joining member or
dashboard gets every record whole (full=True).

The relay never judges anything here: the daemons decide what is worth a note
to their agent. In an e2e room every path and area is an h: hash and a
summary's text and real files are inside its own e2e blob, so the relay holds
nothing readable (counters are plain numbers in either case).
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Optional

try:
    from . import config
    from .models import (
        EXPLORATION_MAX_PATHS as WIRE_MAX_PATHS,
        EXPLORATION_MAX_SUMMARIES as WIRE_MAX_SUMMARIES,
        EXPLORATION_SUMMARY_CHARS,
        EXPLORATION_SUMMARY_FILES,
        AgentKind,
        ExplorationReport,
        ExplorationStats,
        ExplorationSummary,
        ExploredPath,
        ExplorationUpdate,
    )
except ImportError:  # Render rootDir=server
    import config  # type: ignore[no-redef]
    from models import (  # type: ignore[no-redef]
        EXPLORATION_MAX_PATHS as WIRE_MAX_PATHS,
        EXPLORATION_MAX_SUMMARIES as WIRE_MAX_SUMMARIES,
        EXPLORATION_SUMMARY_CHARS,
        EXPLORATION_SUMMARY_FILES,
        AgentKind,
        ExplorationReport,
        ExplorationStats,
        ExplorationSummary,
        ExploredPath,
        ExplorationUpdate,
    )

# Copied at import so a test can patch them (see server/config.py).
TTL_SECONDS: int = config.EXPLORATION_TTL_SECONDS
MAX_PATHS: int = config.EXPLORATION_MAX_PATHS
MAX_SUMMARIES: int = config.EXPLORATION_MAX_SUMMARIES
MAX_RECORDS: int = config.EXPLORATION_MAX_RECORDS
# Minimum gap between two accepted reports from one member for one repo; the
# daemon batches reads for several seconds, so this only stops a flood.
MIN_INTERVAL_SECONDS = 1.0


@dataclass
class ExplorationRecord:
    user_id: str
    repo_id: str
    agent: AgentKind = "unknown"
    paths: "OrderedDict[str, ExploredPath]" = field(default_factory=OrderedDict)
    summaries: "OrderedDict[str, ExplorationSummary]" = field(default_factory=OrderedDict)
    stats: Optional[ExplorationStats] = None
    updated: float = 0.0


def _path_ok(value: str) -> bool:
    limit = config.MAX_PATH_CHARS
    # Teammates print these; control characters are never part of a real path.
    return bool(value) and value.isprintable() and (limit <= 0 or len(value) <= limit)


def cap_report(message: ExplorationReport) -> None:
    """Trim a report in place: over-long paths are dropped (a truncated path
    names another file), lists keep their first entries, summary text and
    file lists are capped."""
    limit = config.MAX_PATH_CHARS
    kept: list[ExploredPath] = []
    for entry in message.paths:
        if not _path_ok(entry.path):
            continue
        if not entry.area.isprintable() or (limit > 0 and len(entry.area) > limit):
            entry.area = ""
        kept.append(entry)
        if len(kept) >= WIRE_MAX_PATHS:
            break
    message.paths = kept
    summaries: list[ExplorationSummary] = []
    for summary in message.summaries:
        if not _path_ok(summary.area) and summary.area != "":
            continue
        summary.text = summary.text[:EXPLORATION_SUMMARY_CHARS]
        summary.files = [f for f in summary.files if _path_ok(f)][:EXPLORATION_SUMMARY_FILES]
        summaries.append(summary)
        if len(summaries) >= WIRE_MAX_SUMMARIES:
            break
    message.summaries = summaries


class ExplorationStore:
    """Per-room exploration records, keyed by (member, repo)."""

    def __init__(self) -> None:
        self._records: "OrderedDict[tuple[str, str], ExplorationRecord]" = OrderedDict()

    def __len__(self) -> int:
        return len(self._records)

    def prune(self, now: float) -> None:
        """Drop paths and summaries past the TTL, then records left empty."""
        if TTL_SECONDS <= 0:
            return
        cutoff = now - TTL_SECONDS
        for key, record in list(self._records.items()):
            for path, entry in list(record.paths.items()):
                if entry.at < cutoff:
                    del record.paths[path]
            for area, summary in list(record.summaries.items()):
                if summary.at < cutoff:
                    del record.summaries[area]
            if not record.paths and not record.summaries and record.updated < cutoff:
                del self._records[key]

    def record(
        self, message: ExplorationReport, now: float, agent: AgentKind = "unknown"
    ) -> Optional[ExplorationUpdate]:
        """Merge message into its sender's record; the update to fan out (only
        what changed), or None when nothing did."""
        cap_report(message)
        self.prune(now)
        key = (message.user_id, message.repo_id)
        record = self._records.pop(key, None)
        if record is None:
            record = ExplorationRecord(user_id=message.user_id, repo_id=message.repo_id)
        self._records[key] = record  # most recently updated last
        record.agent = agent
        record.updated = now
        changed_paths: list[ExploredPath] = []
        for entry in message.paths:
            stamped = entry.model_copy(update={"at": now})
            record.paths.pop(entry.path, None)
            record.paths[entry.path] = stamped
            changed_paths.append(stamped)
        while MAX_PATHS > 0 and len(record.paths) > MAX_PATHS:
            record.paths.popitem(last=False)
        changed_summaries: list[ExplorationSummary] = []
        for summary in message.summaries:
            stamped_summary = summary.model_copy(update={"at": now})
            record.summaries.pop(summary.area, None)
            record.summaries[summary.area] = stamped_summary
            changed_summaries.append(stamped_summary)
        while MAX_SUMMARIES > 0 and len(record.summaries) > MAX_SUMMARIES:
            record.summaries.popitem(last=False)
        stats_changed = message.stats is not None and message.stats != record.stats
        if message.stats is not None:
            record.stats = message.stats
        while MAX_RECORDS > 0 and len(self._records) > MAX_RECORDS:
            self._records.popitem(last=False)
        if key not in self._records:
            return None  # a room full of busier records pushed this one out
        if not changed_paths and not changed_summaries and not stats_changed:
            return None
        return ExplorationUpdate(
            user_id=record.user_id,
            agent=record.agent,
            repo_id=record.repo_id,
            paths=changed_paths,
            summaries=changed_summaries,
            stats=record.stats if stats_changed else None,
            full=False,
            timestamp=now,
        )

    def snapshot(self, now: float) -> list[ExplorationUpdate]:
        """Every record whole, for a joining member or dashboard."""
        self.prune(now)
        return [
            ExplorationUpdate(
                user_id=record.user_id,
                agent=record.agent,
                repo_id=record.repo_id,
                paths=list(record.paths.values()),
                summaries=list(record.summaries.values()),
                stats=record.stats,
                full=True,
                timestamp=now,
            )
            for record in self._records.values()
        ]
