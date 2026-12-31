"""What a room's members changed lately, file by file.

TouchTable keeps the newest edit of each member to each file (a FileTouch,
merged from the activity batches inside the retention window) and the edits a
passed check has announced but no activity has reported yet: together, what
the edit decision compares a request with. LatestUpdates keeps each member's
last activity broadcast, for a dashboard that opens later.

Pure bookkeeping, bounded per room: no clock of its own, no await. Whether a
member is still connected is the caller's to say.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Iterator
from typing import Optional

try:
    from . import config
    from .decision import CONFLICT_WINDOW_SECONDS, FileTouch
    from .knobs import env_number
    from .models import ActivityMessage, ActivityUpdate, AgentKind
except ImportError:  # Render rootDir=server
    import config  # type: ignore[no-redef]
    from decision import CONFLICT_WINDOW_SECONDS, FileTouch  # type: ignore[no-redef]
    from knobs import env_number  # type: ignore[no-redef]
    from models import ActivityMessage, ActivityUpdate, AgentKind  # type: ignore[no-redef]

# A touch past the comparison window is invisible to every reader, so it is swept
# instead of being kept for the life of the room. Tied to the window on purpose:
# widening one without the other would start pruning touches still in use. A
# room with a wider warn window retains touches for that long instead (see
# Room.retention_seconds); a narrower one keeps this floor, so narrowing the
# window and widening it again does not lose touches in between.
ACTIVITY_RETENTION_SECONDS = CONFLICT_WINDOW_SECONDS
ACTIVITY_PRUNE_INTERVAL_SECONDS = 60.0

# A passed edit_check stands in for the edit until the editor's activity
# reports it (normally within a batch, ~1.5 s), so a second agent asking about
# the same function in between is not let through blind. Bounded, in case the
# activity never comes (the edit was abandoned, or the client predates this).
PENDING_CHECK_SECONDS = 30.0
MAX_PENDING_CHECKS = 2000

# Per-room bounds on the touch table (files x members), so no member can grow
# relay memory without limit: at most this many touches (oldest evicted), and
# at most this many bytes of retained diffs and e2e blobs. 0 = unlimited.
MAX_TOUCHES_PER_ROOM = int(env_number("HIVELANE_MAX_TOUCHES_PER_ROOM", 5000))
MAX_TOUCH_BYTES_PER_ROOM = int(env_number("HIVELANE_MAX_TOUCH_BYTES_PER_ROOM", 64 * 1024 * 1024))
# A touch keeps only this much of its diff, bounding a room's memory: no
# decision reads past the first few kilobytes.
STORED_DIFF_BYTES = 4 * 1024
# Bytes of members' latest activity snapshots (spectator catch-up) a room
# keeps; the oldest snapshots, across members, are dropped past it. Their
# diffs are cut to STORED_DIFF_BYTES like a touch's. 0 = unlimited.
# HIVELANE_MAX_LATEST_UPDATE_BYTES_PER_ROOM.
MAX_LATEST_UPDATE_BYTES_PER_ROOM = int(
    env_number("HIVELANE_MAX_LATEST_UPDATE_BYTES_PER_ROOM", 16 * 1024 * 1024)
)
# Snapshots kept per member (one per repo; oldest evicted).
MAX_LATEST_UPDATES_PER_MEMBER = 8
# Paths longer than this are not tracked at all (real paths are far shorter;
# an e2e hash is 34 characters). HIVELANE_MAX_PATH_CHARS.
MAX_TRACKED_PATH_CHARS = config.MAX_PATH_CHARS
# Symbols and line ranges a merged touch remembers (newest kept).
MAX_SYMBOLS_PER_TOUCH = 256
MAX_RANGES_PER_TOUCH = 256


def _update_cost(update: ActivityUpdate) -> int:
    """Approximate retained bytes of one activity snapshot."""
    return (
        len(update.prompt or "")
        + len(update.caption or "")
        + len(update.e2e or "")
        + sum(
            len(change.file_path)
            + len(change.diff)
            + sum(len(symbol) for symbol in change.symbols)
            + 32 * len(change.line_ranges)
            + 128
            for change in update.changes
        )
        + 256
    )


def trim_per_member(store: dict, user_id: str, limit: int) -> None:
    """Keep at most `limit` (user_id, repo) entries for user_id in an
    insertion-ordered dict, dropping its oldest."""
    keys = [key for key in store if key[0] == user_id]
    for key in keys[: max(0, len(keys) - limit)]:
        del store[key]


class TouchTable:
    """Who touched which file, and what of it."""

    def __init__(self) -> None:
        # file_path -> {(repo_id, user_id): FileTouch}, latest edit per user
        # per file per repo. Together the two keys make a touch's identity
        # (repo_id, file_path): the same relative path in two different repos
        # is two different files. The path stays the outer key so a lookup by
        # path is still one dict hit.
        self._file_activity: dict[str, dict[tuple[str, str], FileTouch]] = {}
        # Every touch, least recently updated first, keyed (path, repo, user):
        # the eviction order for the per-room touch bounds.
        self._touch_order: OrderedDict[tuple[str, str, str], None] = OrderedDict()
        self._touch_bytes = 0
        # Message-clock timestamp of the last sweep (see _prune).
        self._last_prune_at = 0.0
        # (file_path, repo_id, user_id) -> the touch a passed edit_check
        # predicts, until that member's activity for the file arrives.
        self._pending_checks: OrderedDict[tuple[str, str, str], FileTouch] = OrderedDict()

    # --- edits reported by activity ------------------------------------------

    def record(self, message: ActivityMessage, retention: float) -> None:
        """Merge a batch into each file's touch from this sender.

        A touch is the union of the sender's batches on that file inside the
        retention window: each symbol and line range keeps its own time, so a
        batch that edits bar does not make an edit to foo two batches ago
        invisible. A change without symbols (or ranges) resets that part to
        unknown, so the file is judged whole: an edit somewhere unknown cannot
        be called "a different function"."""
        self._prune(message.timestamp, retention)
        now = message.timestamp
        changes = [
            change
            for change in message.changes
            if not (MAX_TRACKED_PATH_CHARS > 0 and len(change.file_path) > MAX_TRACKED_PATH_CHARS)
        ]
        # A message's e2e blob is one string shared by all its touches; charge
        # each touch its share.
        e2e_share = len(message.e2e) // max(1, len(changes))
        key = (message.repo_id, message.user_id)
        for change in changes:
            touches = self._file_activity.setdefault(change.file_path, {})
            previous = touches.get(key)
            symbol_seen: dict[str, float] = {}
            range_seen: list[tuple[int, int, float]] = []
            if change.symbols:
                if previous is not None and previous.symbols:
                    symbol_seen = {
                        name: seen
                        for name, seen in (
                            previous.symbol_seen
                            or {name: previous.timestamp for name in previous.symbols}
                        ).items()
                        if now - seen <= retention
                    }
                for name in change.symbols:
                    symbol_seen.pop(name, None)
                    symbol_seen[name] = now
                while len(symbol_seen) > MAX_SYMBOLS_PER_TOUCH:
                    symbol_seen.pop(next(iter(symbol_seen)))
            if change.line_ranges:
                # Deduplicate in order and look ranges up in a set: a list
                # scan here is quadratic and runs on the event loop.
                fresh = list(dict.fromkeys((int(a), int(b)) for a, b in change.line_ranges))
                fresh_set = set(fresh)
                if previous is not None and previous.line_ranges:
                    earlier = previous.range_seen or [
                        (a, b, previous.timestamp) for a, b in previous.line_ranges
                    ]
                    range_seen = [
                        (a, b, seen)
                        for a, b, seen in earlier
                        if now - seen <= retention and (a, b) not in fresh_set
                    ]
                range_seen.extend((a, b, now) for a, b in fresh)
                del range_seen[:-MAX_RANGES_PER_TOUCH]
            diff = change.diff
            if len(diff) > STORED_DIFF_BYTES:
                diff = diff[:STORED_DIFF_BYTES]
            touch = FileTouch(
                user_id=message.user_id,
                file_path=change.file_path,
                diff=diff,
                prompt=message.prompt,
                timestamp=now,
                agent=message.agent,
                repo_id=message.repo_id,
                symbols=list(symbol_seen),
                line_ranges=[(a, b) for a, b, _ in range_seen],
                branch=message.branch,
                e2e=message.e2e,
                symbol_seen=symbol_seen,
                range_seen=range_seen,
                version=change.version,
            )
            # The edit a passed check predicted has now been reported.
            self._pending_checks.pop((change.file_path, message.repo_id, message.user_id), None)
            touch.cost = (
                len(diff)
                + len(change.file_path)
                + len(message.prompt or "")
                + e2e_share
                + 32 * (len(symbol_seen) + len(range_seen))
                + 256
            )
            if previous is not None:
                self._touch_bytes -= previous.cost
            touches[key] = touch
            self._touch_bytes += touch.cost
            order_key = (change.file_path, *key)
            self._touch_order.pop(order_key, None)
            self._touch_order[order_key] = None
        self._enforce_bounds()

    def _prune(self, now: float, retention: float) -> None:
        """Drop touches that can no longer affect a comparison.

        Measured against the incoming message's timestamp rather than wall clock,
        the same clock find_overlaps treats as now, and throttled so a busy room
        does not sweep on every batch.
        """
        if now - self._last_prune_at < ACTIVITY_PRUNE_INTERVAL_SECONDS:
            return
        self._last_prune_at = now
        for file_path in list(self._file_activity):
            touches = self._file_activity[file_path]
            for key in [
                key
                for key, touch in touches.items()
                if now - touch.timestamp > retention
            ]:
                self._drop(file_path, key)

    def _drop(self, file_path: str, key: tuple[str, str]) -> None:
        touches = self._file_activity.get(file_path)
        if touches is None:
            return
        touch = touches.pop(key, None)
        if touch is not None:
            self._touch_bytes -= touch.cost
            self._touch_order.pop((file_path, *key), None)
        if not touches:
            del self._file_activity[file_path]

    def _enforce_bounds(self) -> None:
        """Evict least recently updated touches past the per-room bounds."""
        while self._touch_order and (
            (MAX_TOUCHES_PER_ROOM > 0 and len(self._touch_order) > MAX_TOUCHES_PER_ROOM)
            or (MAX_TOUCH_BYTES_PER_ROOM > 0 and self._touch_bytes > MAX_TOUCH_BYTES_PER_ROOM)
        ):
            file_path, repo_id, user_id = next(iter(self._touch_order))
            self._drop(file_path, (repo_id, user_id))

    @property
    def count(self) -> int:
        return len(self._touch_order)

    @property
    def retained_bytes(self) -> int:
        return self._touch_bytes

    # --- edits a passed check announced --------------------------------------

    def note_passed_check(
        self,
        user_id: str,
        repo_id: str,
        file_path: str,
        now: float,
        *,
        agent: AgentKind,
        symbols: list[str],
        line_ranges: list[tuple[int, int]],
        version: str = "",
        branch: str = "",
        e2e: str = "",
    ) -> None:
        """Remember what a passed edit_check is about to change, until the
        member's activity for the file reports it (record) or
        PENDING_CHECK_SECONDS pass. Without this, two agents asking about the
        same function within one activity batch would both be allowed."""
        if MAX_TRACKED_PATH_CHARS > 0 and len(file_path) > MAX_TRACKED_PATH_CHARS:
            return
        key = (file_path, repo_id, user_id)
        self._pending_checks.pop(key, None)
        self._pending_checks[key] = FileTouch(
            user_id=user_id,
            file_path=file_path,
            diff="",
            prompt=None,
            timestamp=now,
            agent=agent,
            repo_id=repo_id,
            symbols=list(symbols),
            line_ranges=list(line_ranges),
            branch=branch,
            e2e=e2e,
            version=version,
        )
        while len(self._pending_checks) > MAX_PENDING_CHECKS:
            self._pending_checks.popitem(last=False)

    def forget_check(self, file_path: str, repo_id: str, user_id: str) -> None:
        self._pending_checks.pop((file_path, repo_id, user_id), None)

    def forget_member(self, user_id: str) -> None:
        """user_id left: what it was about to edit goes. Its touches stay,
        and are ignored for as long as it is not connected."""
        for key in [k for k in self._pending_checks if k[2] == user_id]:
            del self._pending_checks[key]

    # --- reading ---------------------------------------------------------------

    def recent_others(
        self,
        file_path: str,
        user_id: str,
        now: float,
        *,
        repo_id: str,
        window_seconds: float,
        is_active: Optional[Callable[[str], bool]],
        include_pending: bool,
    ) -> list[FileTouch]:
        """Other users' touches of the same file, in the same repo, within
        window_seconds. A window of zero turns touch comparison off rather
        than matching same-instant touches only. is_active None: also those
        of members who left. include_pending adds edits other members' passed
        edit_checks announced but their activity has not reported yet."""
        if window_seconds <= 0:
            return []
        touches = self._file_activity.get(file_path, {})
        results: list[FileTouch] = []
        for (touch_repo, other_id), touch in touches.items():
            if other_id == user_id or touch_repo != repo_id:
                continue
            if is_active is not None and not is_active(other_id):
                continue
            if now - touch.timestamp > window_seconds:
                continue
            results.append(touch)
        if include_pending:
            for (path, touch_repo, other_id), pending in list(self._pending_checks.items()):
                if path != file_path or touch_repo != repo_id or other_id == user_id:
                    continue
                if now - pending.timestamp > PENDING_CHECK_SECONDS:
                    del self._pending_checks[(path, touch_repo, other_id)]
                    continue
                if is_active is not None and not is_active(other_id):
                    continue
                results.append(pending)
        return results

    def latest(self, repo_id: str, file_path: str, user_id: str) -> Optional[FileTouch]:
        """user_id's own touch of the file, if any is kept."""
        return self._file_activity.get(file_path, {}).get((repo_id, user_id))

    def on_file(self, repo_id: str, file_path: str) -> Iterator[FileTouch]:
        """Every kept touch of the file, whatever its age."""
        for (touch_repo, _user), touch in self._file_activity.get(file_path, {}).items():
            if touch_repo == repo_id:
                yield touch

    def in_repo(self, repo_id: str) -> Iterator[FileTouch]:
        """Every kept touch in the repo, file by file, whatever its age."""
        for touches in self._file_activity.values():
            for (touch_repo, _user), touch in touches.items():
                if touch_repo == repo_id:
                    yield touch


class LatestUpdates:
    """Each member's last activity broadcast per repo, for catch-up."""

    def __init__(self) -> None:
        # Last broadcast activity per (user, repo) (for spectator catch-up).
        self._latest_updates: dict[tuple[str, str], ActivityUpdate] = {}

    def remember(self, update: ActivityUpdate) -> None:
        # The catch-up snapshot keeps only what a touch keeps of each diff;
        # the broadcast itself still carries the full update.
        if any(len(change.diff) > STORED_DIFF_BYTES for change in update.changes):
            update = update.model_copy(
                update={
                    "changes": [
                        change.model_copy(update={"diff": change.diff[:STORED_DIFF_BYTES]})
                        if len(change.diff) > STORED_DIFF_BYTES
                        else change
                        for change in update.changes
                    ]
                }
            )
        key = (update.user_id, update.repo_id)
        self._latest_updates.pop(key, None)
        self._latest_updates[key] = update
        trim_per_member(self._latest_updates, update.user_id, MAX_LATEST_UPDATES_PER_MEMBER)
        self._enforce_bounds()

    def _enforce_bounds(self) -> None:
        """Drop the oldest snapshots, across members, until the room's kept
        snapshots fit MAX_LATEST_UPDATE_BYTES_PER_ROOM (the newest stays)."""
        if MAX_LATEST_UPDATE_BYTES_PER_ROOM <= 0:
            return
        total = sum(_update_cost(update) for update in self._latest_updates.values())
        while total > MAX_LATEST_UPDATE_BYTES_PER_ROOM and len(self._latest_updates) > 1:
            oldest = next(iter(self._latest_updates))
            total -= _update_cost(self._latest_updates.pop(oldest))

    def forget_member(self, user_id: str) -> None:
        for key in [k for k in self._latest_updates if k[0] == user_id]:
            del self._latest_updates[key]

    def all(self) -> list[ActivityUpdate]:
        return list(self._latest_updates.values())
