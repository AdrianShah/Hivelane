"""The edit decision: may this member change this file right now?

judge_touch is the core rule. It compares one teammate's recent touch of the
file with what the requester is about to change, and answers block or warn
and at which granularity (symbol, lines, file, branch). decide_edit is the
full decision table around it: every teammate's touches first, then files a
claimed task reserves, unpushed work, declared plans, and prompts that only
mention the file.

Separate from Room so the rule can be read, and tried, without a room.
Nothing here keeps state, reads a clock or awaits; what the decision needs to
know it asks its caller for (RoomFacts).
"""

from __future__ import annotations

import bisect
import fnmatch
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from typing import Literal, Optional, Protocol

try:
    from .models import AgentKind, Decision, DecisionScope, PeerKind
    from .tasks import Reservation
except ImportError:  # Render rootDir=server
    from models import AgentKind, Decision, DecisionScope, PeerKind  # type: ignore[no-redef]
    from tasks import Reservation  # type: ignore[no-redef]

# Defaults for a room nobody has configured. A room's own RoomSettings (from
# POST /rooms or a member's committed .hivelane.toml) replace these per room.
#
# How long a peer's last touch of a file stays eligible for conflict comparison
# (the "warn" window).
CONFLICT_WINDOW_SECONDS = 60.0

# Inside this window a peer is presumed mid-edit, so an incoming edit is denied
# outright rather than merely flagged.
EDIT_BLOCK_WINDOW_SECONDS = 20.0

# Two line-range edits closer than this are treated as the same hunk: git's
# merge context makes near-adjacent edits conflict too.
LINE_PROXIMITY = 10

# The symbol a client sends for an import-block edit. It intersects only with
# itself: two agents both adding imports collide, but one agent's import line
# says nothing about a teammate editing an unrelated function.
IMPORTS_SYMBOL = "<imports>"
# Top-level code outside any definition. It names no one place in the file, so
# two edits that share only this are compared by their lines.
MODULE_SYMBOL = "<module>"

# Files where "different function" is no comfort: manifests, lockfiles and
# config are edited as a whole, so they are always judged at file level.
_ALWAYS_WARN_BASENAMES = (
    "package.json",
    "pyproject.toml",
    "requirements*.txt",
    "*.lock",
    "package-lock.json",
    "npm-shrinkwrap.json",
    "pnpm-lock.yaml",
    "bun.lockb",
    "go.sum",
    "go.mod",
    "Cargo.toml",
    "tsconfig*.json",
    ".env*",
    "Dockerfile",
    ".hivelane.toml",
)


def is_always_warn_file(file_path: str) -> bool:
    """True for imports/config files that are never judged by symbol."""
    parts = file_path.replace("\\", "/").split("/")
    basename = parts[-1]
    if any(fnmatch.fnmatchcase(basename, pattern) for pattern in _ALWAYS_WARN_BASENAMES):
        return True
    return ".github" in parts[:-1] and basename.endswith((".yml", ".yaml"))


def symbols_intersect(a: list[str], b: list[str]) -> bool:
    """True when two symbol lists share a name. "<imports>" is a name like any
    other: it matches only "<imports>" on the other side."""
    if not a or not b:
        return False
    return not set(a).isdisjoint(b)


def _merged_ranges(ranges: list[tuple[int, int]]) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    for start, end in sorted((min(a, b), max(a, b)) for a, b in ranges):
        if out and start <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], end))
        else:
            out.append((start, end))
    return out


def ranges_near(
    a: list[tuple[int, int]], b: list[tuple[int, int]], proximity: int = LINE_PROXIMITY
) -> bool:
    """True when any range of a overlaps or lies within proximity lines of b.

    Sorted sweep, O((n + m) log(n + m)): the queue sweep calls this for every
    waiting entry against every touch, so the quadratic loop it replaced
    could cost seconds per frame with 256 ranges a side."""
    if not a or not b:
        return False
    xs = _merged_ranges(a)
    ys = _merged_ranges(b)
    i = j = 0
    while i < len(xs) and j < len(ys):
        a_start, a_end = xs[i]
        b_start, b_end = ys[j]
        if a_start <= b_end + proximity and b_start <= a_end + proximity:
            return True
        if a_end < b_end:
            i += 1
        else:
            j += 1
    return False


def branches_differ(a: str, b: str) -> bool:
    # Empty on either side means "unknown": treated as the same branch.
    return bool(a) and bool(b) and a != b


@dataclass
class FileTouch:
    user_id: str
    file_path: str
    diff: str
    prompt: Optional[str]
    timestamp: float
    agent: AgentKind = "unknown"
    # Which repository the path is relative to (see models.RepoId). Two touches
    # conflict only when both the path and the repo_id match.
    repo_id: str = ""
    symbols: list[str] = field(default_factory=list)
    line_ranges: list[tuple[int, int]] = field(default_factory=list)
    branch: str = ""
    # How the peer is involved: an edit, a declared plan, or an intent mention.
    kind: PeerKind = "edited"
    # The e2e blob of the message this touch came from, copied verbatim onto
    # the PeerTouch / PlanConflict a peer receives (see models.E2EBlob).
    e2e: str = ""
    # When each symbol / line range was last edited. A peer's touch is the
    # union of its batches inside the window, so a block on a function edited
    # two batches ago is not lost when the latest batch edits another one.
    # Empty for touches built elsewhere (plans, intents): then every symbol
    # counts as edited at `timestamp`.
    symbol_seen: dict[str, float] = field(default_factory=dict)
    range_seen: list[tuple[int, int, float]] = field(default_factory=list)
    # Bytes this touch holds in the room's touch budget.
    cost: int = 0
    # Fingerprint of the file version line_ranges are numbered in ("" when
    # the client did not say): line numbers from different versions (two
    # checkouts, one edited) are not compared.
    version: str = ""

    def symbol_time(self, names: set[str]) -> float:
        """When the newest of `names` (all in self.symbols) was edited."""
        return max(
            (self.symbol_seen.get(name, self.timestamp) for name in names),
            default=self.timestamp,
        )

    def ranges_time(self, ranges: list[tuple[int, int]], proximity: int) -> Optional[float]:
        """When the newest of this touch's ranges near `ranges` was edited,
        or None when none is near."""
        if not ranges_near(ranges, self.line_ranges, proximity):
            return None
        if not self.range_seen:
            return self.timestamp
        # Merge `ranges` once and binary-search it per seen range: calling
        # ranges_near per seen range re-sorted all of `ranges` each time,
        # and the queue sweep runs this for every waiting file against every
        # touch on the shared event loop.
        xs = _merged_ranges(ranges)
        starts = [start for start, _ in xs]

        def near(a: int, b: int) -> bool:
            start, end = min(a, b), max(a, b)
            # Merged ranges are disjoint, so their ends ascend with their
            # starts: the last one starting in reach reaches furthest.
            i = bisect.bisect_right(starts, end + proximity) - 1
            return i >= 0 and xs[i][1] + proximity >= start

        times = [seen for start, end, seen in self.range_seen if near(start, end)]
        return max(times) if times else None


@dataclass
class EditVerdict:
    """Room.evaluate_edit's answer: the decision, the peers that justified it
    (most relevant first) and the granularity at which it was decided."""

    decision: Decision
    peers: list[FileTouch]
    scope: DecisionScope = "file"
    # scope "task": the claimed task reserving the file, and the directory it
    # does so through ("" when the task names the file itself).
    task_id: str = ""
    task_lease_until: float = 0.0
    task_area: str = ""
    # A reason sentence of the verdict's own (else main builds one from peers).
    reason: str = ""
    # A warn about the very code the requester is about to edit (the block
    # window passed, or the block was waived): never worded as safe.
    overlap: bool = False


# --- one touch ------------------------------------------------------------------

# What one touch was judged by. "imports" (both sides only share the import
# block) stays inside this module: it is reported as "symbol", with a reason of
# its own when nothing else is shared.
TouchScope = Literal["symbol", "lines", "file", "branch", "imports"]


def judge_touch(
    touch: FileTouch,
    now: float,
    symbols: list[str],
    line_ranges: list[tuple[int, int]],
    branch: str,
    always_warn: bool,
    version: str = "",
    *,
    block_window: float,
    warn_window: float,
) -> tuple[Decision, TouchScope]:
    """Decision table for one peer touch already inside the warn window."""
    if branches_differ(branch, touch.branch):
        # Not a live collision, but a merge conflict waiting to happen.
        return "warn", "branch"

    def hard_at(when: float) -> Decision:
        # Each part of a merged touch is judged by its own age.
        return "block" if block_window > 0 and now - when <= block_window else "warn"

    hard = hard_at(touch.timestamp)
    # Symbols edited before the warn window no longer describe the peer.
    touch_symbols = [
        name
        for name in touch.symbols
        if now - touch.symbol_seen.get(name, touch.timestamp) <= warn_window
    ]
    # Line numbers compare only within one version of the file: after a
    # peer adds lines in their checkout, the same numbers name different
    # code in ours. Unknown versions (older clients) are compared as before.
    same_version = not (version and touch.version and version != touch.version)
    if symbols and touch_symbols:
        shared = set(symbols).intersection(touch_symbols)
        if shared == {IMPORTS_SYMBOL} and not always_warn:
            # Both only change the import block: separate import lines
            # are separate edits. Literally the same lines still collide.
            if same_version and line_ranges and touch.line_ranges:
                when = touch.ranges_time(line_ranges, 0)
                if when is not None:
                    return hard_at(when), "lines"
            return "warn", "imports"
        if (
            MODULE_SYMBOL in shared
            and shared <= {MODULE_SYMBOL, IMPORTS_SYMBOL}
            and not always_warn
            and line_ranges
            and touch.line_ranges
        ):
            # Compared across versions too: the proximity margin absorbs
            # a few shifted lines, and the worst a larger shift does is
            # turn a block into a warn.
            when = touch.ranges_time(line_ranges, LINE_PROXIMITY)
            if when is not None:
                return hard_at(when), "lines"
            return "warn", "lines"
        if shared:
            return hard_at(touch.symbol_time(shared)), "symbol"
        if always_warn:
            return hard, "file"
        # Symbol extraction can mislabel a hunk on a definition boundary;
        # literally overlapping lines are a collision whatever the names say.
        if same_version and line_ranges and touch.line_ranges:
            when = touch.ranges_time(line_ranges, 0)
            if when is not None:
                return hard_at(when), "lines"
        return "warn", "symbol"
    if line_ranges and touch.line_ranges:
        when = touch.ranges_time(line_ranges, LINE_PROXIMITY)
        if when is not None:
            return hard_at(when), "lines"
        if always_warn:
            return hard, "file"
        return "warn", "lines"
    return hard, "file"


def same_code(
    touch: FileTouch,
    scope: TouchScope,
    symbols: list[str],
    line_ranges: list[tuple[int, int]],
    now: float,
    *,
    warn_window: float,
) -> bool:
    """Whether a judged touch is in the code the requester wants, however
    old it is: what tells "same function, a while ago" from "different
    function" when both are a warn with the same scope."""
    if scope == "symbol":
        return any(
            name in symbols and now - touch.symbol_seen.get(name, touch.timestamp) <= warn_window
            for name in touch.symbols
        )
    if scope == "lines":
        shared = set(symbols).intersection(touch.symbols)
        if symbols and touch.symbols and MODULE_SYMBOL not in shared:
            # Decided on literally overlapping lines, or not at all.
            return touch.ranges_time(line_ranges, 0) is not None
        return touch.ranges_time(line_ranges, LINE_PROXIMITY) is not None
    return False


def _reported_scope(scope: TouchScope) -> DecisionScope:
    return "symbol" if scope == "imports" else scope


# --- the whole table ------------------------------------------------------------

# How much of a reserving task's title a block reason quotes.
TASK_TITLE_IN_REASON = 80


def _reservation_reason(verdict: EditVerdict, file_path: str, now: float) -> str:
    """Why a scope "task" verdict: whose task, and for how long. The daemon
    recognises the "is in AREA/, reserved by" form (hivelane/areas.py)."""
    claimer = verdict.peers[0].user_id if verdict.peers else "a teammate"
    minutes = max(1, int((verdict.task_lease_until - now) // 60))
    # The title, when the relay can read it (an e2e room's is sealed).
    title = " ".join((verdict.peers[0].prompt or "").split()) if verdict.peers else ""
    if len(title) > TASK_TITLE_IN_REASON:
        title = title[: TASK_TITLE_IN_REASON - 1].rstrip() + "…"
    named = f' "{title}"' if title else ""
    where = f"is in {verdict.task_area}/, reserved" if verdict.task_area else "is reserved"
    return (
        f"{file_path} {where} by {claimer}'s task {verdict.task_id}{named} "
        f"({minutes} min left on its lease)"
    )


class RoomFacts(Protocol):
    """What the decision asks about the room. Room answers; each question is
    put only when the answers before it did not settle the check."""

    def recent_other_touches(
        self,
        file_path: str,
        user_id: str,
        now: float,
        *,
        repo_id: str,
        active_only: bool,
        window_seconds: Optional[float],
        include_pending: bool,
    ) -> list[FileTouch]: ...

    def has_override(self, repo_id: str, file_path: str, user_id: str, now: float) -> bool: ...

    def yielded_by(self, repo_id: str, file_path: str, user_id: str, now: float) -> set[str]: ...

    def reservation_for(
        self,
        repo_id: str,
        file_path: str,
        requester: str,
        exempt: Collection[str],
        now: float,
        area_hashes: Sequence[str],
    ) -> Optional[Reservation]: ...

    def member_agent(self, user_id: str) -> AgentKind: ...

    def pending_peers(
        self,
        file_path: str,
        mine: set[str],
        now: float,
        repo_id: str,
        symbols: list[str],
        branch: str,
        always_warn: bool,
    ) -> tuple[list[FileTouch], str]: ...

    def plan_mentions(
        self, file_path: str, user_id: str, now: float, repo_id: str, symbols: list[str]
    ) -> list[FileTouch]: ...

    def intent_mentions(
        self, file_path: str, user_id: str, now: float, repo_id: str
    ) -> list[FileTouch]: ...


def decide_edit(
    room: RoomFacts,
    user_id: str,
    file_path: str,
    now: float,
    repo_id: str = "",
    *,
    symbols: Optional[list[str]] = None,
    line_ranges: Optional[list[tuple[int, int]]] = None,
    branch: str = "",
    same_chat: Collection[str] = (),
    siblings: Collection[str] = (),
    own_names: Collection[str] = (),
    base_version: str = "",
    area_hashes: Sequence[str] = (),
    block_window: float,
    warn_window: float,
) -> EditVerdict:
    """The full decision table: block/warn/allow plus the deciding scope.

    Order: peer touches (judged by branch, then symbol, line or file
    granularity), then active plans naming the file or a requested
    symbol, then the intent-mention fallback. Both windows are this room's
    settings; a block window of zero never blocks, so the room still warns.
    A request without symbols or line ranges gets the legacy file-level
    answer.

    same_chat names members that are agents of the requester's own chat
    (a parent and its subagents): they are left out entirely, a hand-off
    is not a conflict. siblings (two subagents of one chat) warn at most.

    A file reserved by a claimed task (server/tasks.py) blocks, scope
    "task", unless the claimer is the requester, one of its own_names (its
    daemon's main name and lanes) or same_chat. Touch blocks come first:
    they name who is editing right now. A manifest or lockfile that is
    only inside a task's area warns: every task needs those now and then,
    and whoever claimed the folder did not single them out. area_hashes
    are the hashes of the file's directories (e2e rooms).
    """
    wanted_symbols = list(symbols or [])
    wanted_ranges = [(int(a), int(b)) for a, b in (line_ranges or [])]
    always_warn = is_always_warn_file(file_path)
    ignored = {name.lower() for name in same_chat}
    capped = {name.lower() for name in siblings}
    others = [
        touch
        for touch in room.recent_other_touches(
            file_path,
            user_id,
            now,
            repo_id=repo_id,
            active_only=True,
            window_seconds=warn_window,
            include_pending=True,
        )
        if touch.user_id.lower() not in ignored
    ]
    others.sort(key=lambda touch: touch.timestamp, reverse=True)

    # An owner let this member go first on the file: the others' touches
    # still show (warn), they no longer hold it off.
    let_through = room.has_override(repo_id, file_path, user_id, now)
    yielded = room.yielded_by(repo_id, file_path, user_id, now)
    judged: list[tuple[FileTouch, Decision, TouchScope]] = []
    for touch in others:
        decision, scope = judge_touch(
            touch,
            now,
            wanted_symbols,
            wanted_ranges,
            branch,
            always_warn,
            base_version,
            block_window=block_window,
            warn_window=warn_window,
        )
        if decision == "block" and (
            let_through or touch.user_id.lower() in capped or touch.user_id in yielded
        ):
            decision = "warn"
        judged.append((touch, decision, scope))
    in_same_code = {
        id(touch)
        for touch, _, scope in judged
        if same_code(touch, scope, wanted_symbols, wanted_ranges, now, warn_window=warn_window)
    }
    blocking = [(touch, scope) for touch, decision, scope in judged if decision == "block"]
    if blocking:
        return EditVerdict(
            "block", [touch for touch, _ in blocking], _reported_scope(blocking[0][1])
        )
    reserved = room.reservation_for(
        repo_id, file_path, user_id, [*own_names, *same_chat], now, area_hashes
    )
    reservation: Optional[EditVerdict] = None
    if reserved is not None:
        task, area = reserved
        claimer = task.claimer or ""
        reservation = EditVerdict(
            "warn" if area and always_warn else "block",
            [
                FileTouch(
                    user_id=claimer,
                    file_path=file_path,
                    diff="",
                    prompt=task.title or None,
                    timestamp=task.claimed_at or now,
                    agent=room.member_agent(claimer),
                    repo_id=repo_id,
                    kind="planned",
                    # No blob: the task's is a "task" envelope, which a
                    # daemon older than tasks cannot open.
                )
            ],
            "task",
            task_id=task.task_id,
            task_lease_until=task.lease_until or now,
            task_area=area,
        )
        reservation.reason = _reservation_reason(reservation, file_path, now)
        if reservation.decision == "block":
            return reservation
    mine = {user_id.lower(), *ignored, *(name.lower() for name in own_names)}
    pending, pending_reason = room.pending_peers(
        file_path, mine, now, repo_id, wanted_symbols, branch, always_warn
    )
    if judged:
        # Same-branch peers first (stable sort keeps newest-first within):
        # a live edit matters more than a future merge conflict.
        # Then whoever is in the same code: they decide scope and reason.
        judged.sort(key=lambda item: (item[2] == "branch", id(item[0]) not in in_same_code))
        peers = [touch for touch, _, _ in judged]
        # Unpushed work rides along after the live peers; the live touch
        # decides scope and reason.
        live_ids = {touch.user_id for touch in peers}
        peers.extend(touch for touch in pending if touch.user_id not in live_ids)
        if all(scope == "imports" for _, _, scope in judged):
            who = f"{peers[0].user_id}'s {peers[0].agent}"
            return EditVerdict(
                "warn",
                peers,
                "symbol",
                reason=f"{who} is also adding imports to {file_path}; different lines, safe to proceed",
            )
        return EditVerdict(
            "warn",
            peers,
            _reported_scope(judged[0][2]),
            overlap=id(judged[0][0]) in in_same_code,
        )

    if reservation is not None:
        return reservation

    if pending:
        return EditVerdict("warn", pending, "pending", reason=pending_reason)

    planned = [
        touch
        for touch in room.plan_mentions(file_path, user_id, now, repo_id, wanted_symbols)
        if touch.user_id.lower() not in ignored
    ]
    if planned:
        return EditVerdict("warn", planned, "plan")

    mentions = [
        touch
        for touch in room.intent_mentions(file_path, user_id, now, repo_id)
        if touch.user_id.lower() not in ignored
    ]
    if mentions:
        return EditVerdict("warn", mentions, "intent")
    return EditVerdict("allow", [], "file")
