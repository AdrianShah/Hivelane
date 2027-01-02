"""Outcome labels for warn/block decisions, per-repo calibration, the
"collisions prevented" ledger and the anonymized benchmark export.

Everything here is local to this machine. The daemon (hivelane/outcome_book.py)
records every warn/block its user's agents received, git evidence
(hivelane/outcome_git.py) and explicit votes are attached to those records
later, and the functions below turn evidence into labels and labels into
numbers. Nothing in this module talks to the relay or imports the daemon, so
`hivelane stats` can read the store with the daemon down.

Labels (see docs/outcomes.md for the user-facing definitions):

* ``conflict``: the warning was about a real collision. Evidence: a git
  merge/rebase/cherry-pick conflict on the file, changes landing from
  upstream that touch the same definitions this agent was editing, or a
  "useful" vote.
* ``no_conflict``: a false alarm. Evidence: upstream changes to the file
  landed without a conflict and in other definitions (or, file-level, after
  this agent went ahead and edited it anyway), or a "noise" vote.
* ``pending``: no evidence yet, still inside the horizon.
* ``unknown``: the horizon passed without evidence. Never counted either way.

A local vote (`hivelane feedback`) outranks git evidence (the person
interrupted knows best); a conflict outranks a clean landing. The room-wide
dashboard tally the relay broadcasts is not a label: any room participant can
vote on any decision there, so it must not relabel this machine's records or
drive calibration.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import secrets
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional

# --- tunables -------------------------------------------------------------------

# Evidence older than this after the decision is ignored; a record with none
# by then is "unknown" for good.
HORIZON_SECONDS = 7 * 86400
# An edit by the same agent session to the file this soon after a warning
# means it went ahead (the warning did not stop it).
DEFER_WINDOW_SECONDS = 120.0
# Per-repo store bound: oldest records dropped first.
MAX_RECORDS = 4000
MAX_EVIDENCE = 16
MAX_PEERS = 4
MAX_SYMBOLS = 32
# Feedback sources that label a record. A vote typed on this machine is the
# user's own; the relay's dashboard tally is room-wide and unattributed.
LOCAL_VOTE_SOURCES = frozenset({"cli"})

# Calibration safety bounds. A warn class is only quieted when the decayed
# number of labelled outcomes reaches MIN_SAMPLES, the 95% Wilson upper bound
# of its conflict rate is at most HARM_CEILING, and none of its warnings led
# to a conflict in the last REARM_SECONDS.
MIN_SAMPLES = 20.0
MIN_SAMPLES_FLOOR = 10.0
HARM_CEILING = 0.10
HALF_LIFE_SECONDS = 30 * 86400
REARM_SECONDS = 14 * 86400
WILSON_Z = 1.96

# Scopes calibration never touches: a claimed task is a reservation someone
# made on purpose, not a guess.
NEVER_QUIET_SCOPES = frozenset({"task"})

CALIBRATION_MODES = ("off", "advisory", "on")
DEFAULT_CALIBRATION = "advisory"

LABELS = ("conflict", "no_conflict", "pending", "unknown")

STORE_VERSION = 1


# --- records ---------------------------------------------------------------------


@dataclass
class Peer:
    user_id: str
    symbols: list[str] = field(default_factory=list)
    branch: str = ""
    seconds_ago: float = 0.0
    kind: str = "edited"


@dataclass
class Evidence:
    """One observation about a record's file after the decision.

    kind: "merge_conflict" (the file was unmerged during a merge, rebase,
    cherry-pick or revert), "landed" (upstream changes to the file came in
    through a merge/pull/rebase without a conflict on it; symbols are the
    definitions they touched, None when unknown), or "feedback" (useful is
    the vote; source "cli" or "dashboard"). Only LOCAL_VOTE_SOURCES label a
    record; "dashboard" evidence in older stores is ignored."""

    kind: str
    t: float
    symbols: Optional[list[str]] = None
    useful: Optional[bool] = None
    source: str = ""
    op: str = ""


@dataclass
class DecisionRecord:
    id: str
    t: float
    rel: str
    decision: str
    scope: str
    decision_id: str = ""
    session_id: str = ""
    symbols: list[str] = field(default_factory=list)
    line_ranges: list[list[int]] = field(default_factory=list)
    branch: str = ""
    peers: list[Peer] = field(default_factory=list)
    # First edit by the same session to the file after the decision (unix
    # seconds), or 0 when none was seen.
    edited_at: float = 0.0
    # What calibration did: "" nothing, "advisory" (note added), "quieted"
    # (warn turned into allow).
    calibrated: str = ""
    evidence: list[Evidence] = field(default_factory=list)

    @property
    def short_id(self) -> str:
        return self.id[:8]

    def went_ahead(self) -> bool:
        return bool(self.edited_at) and self.edited_at - self.t <= DEFER_WINDOW_SECONDS

    def overlapping(self) -> bool:
        """Does any peer touch share a definition with this edit? Warn
        classes with an actual overlap are never quieted."""
        mine = set(self.symbols)
        return any(mine & set(p.symbols) for p in self.peers)

    def to_json(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> "DecisionRecord":
        peers = [Peer(**_known(Peer, p)) for p in data.get("peers") or [] if isinstance(p, dict)]
        evidence = [Evidence(**_known(Evidence, e)) for e in data.get("evidence") or [] if isinstance(e, dict)]
        fields = _known(cls, data)
        fields["peers"] = peers
        fields["evidence"] = evidence
        return cls(**fields)


def _known(kind: Any, data: dict[str, Any]) -> dict[str, Any]:
    names = kind.__dataclass_fields__.keys()
    return {k: v for k, v in data.items() if k in names}


def new_record(
    *,
    rel: str,
    decision: str,
    scope: str,
    now: Optional[float] = None,
    decision_id: str = "",
    session_id: str = "",
    symbols: Iterable[str] = (),
    line_ranges: Iterable[Iterable[int]] = (),
    branch: str = "",
    peers: Iterable[Peer] = (),
) -> DecisionRecord:
    return DecisionRecord(
        id=uuid.uuid4().hex,
        t=time.time() if now is None else now,
        rel=rel,
        decision=decision,
        scope=scope or "file",
        decision_id=decision_id,
        session_id=session_id,
        symbols=list(symbols)[:MAX_SYMBOLS],
        line_ranges=[list(r)[:2] for r in line_ranges][:MAX_SYMBOLS],
        branch=branch,
        peers=list(peers)[:MAX_PEERS],
    )


def add_evidence(record: DecisionRecord, evidence: Evidence) -> bool:
    """Attach evidence unless it is a duplicate or outside the horizon.
    Returns whether it was added."""
    if evidence.t < record.t - 1 or evidence.t > record.t + HORIZON_SECONDS:
        return False
    for old in record.evidence:
        if old.kind == evidence.kind and old.op and old.op == evidence.op:
            return False
    if evidence.kind == "feedback":
        # One vote per record and source: a later vote replaces it.
        record.evidence = [e for e in record.evidence if not (e.kind == "feedback" and e.source == evidence.source)]
    record.evidence.append(evidence)
    if len(record.evidence) > MAX_EVIDENCE:
        record.evidence = record.evidence[-MAX_EVIDENCE:]
    return True


# --- labels ------------------------------------------------------------------------


@dataclass
class Label:
    label: str
    reason: str
    # "vote", "git" or "" (pending/unknown).
    source: str = ""


def resolve(record: DecisionRecord, now: Optional[float] = None) -> Label:
    """The record's label from its evidence. Pure: same input, same label."""
    now = time.time() if now is None else now
    usable = [e for e in record.evidence if record.t - 1 <= e.t <= record.t + HORIZON_SECONDS]
    votes = sorted(
        (e for e in usable if e.kind == "feedback" and e.useful is not None and e.source in LOCAL_VOTE_SOURCES),
        key=lambda e: e.t,
    )
    if votes:
        vote = votes[-1]
        if vote.useful:
            return Label("conflict", f"voted useful ({vote.source or 'feedback'})", "vote")
        return Label("no_conflict", f"voted noise ({vote.source or 'feedback'})", "vote")
    if any(e.kind == "merge_conflict" for e in usable):
        return Label("conflict", "git reported a merge conflict on the file", "git")
    landed = [e for e in usable if e.kind == "landed"]
    mine = set(record.symbols) - {"<module>"}
    for event in landed:
        if event.symbols and mine and mine & set(event.symbols):
            shared = sorted(mine & set(event.symbols))[:3]
            return Label("conflict", f"upstream changes to {', '.join(shared)} landed", "git")
    for event in landed:
        if event.symbols and mine:
            return Label("no_conflict", "upstream changes landed in other definitions, no conflict", "git")
        if record.went_ahead():
            # Both sides changed the file and git merged it cleanly.
            return Label("no_conflict", "both sides changed the file and it merged cleanly", "git")
    if now - record.t > HORIZON_SECONDS:
        return Label("unknown", "no outcome observed within the horizon")
    return Label("pending", "waiting for a merge, pull or vote")


# --- calibration -------------------------------------------------------------------


SCOPE_WORDS = {
    "symbol": "different-function",
    "lines": "distant-lines",
    "file": "same-file",
    "plan": "planned-file",
    "branch": "other-branch",
    "intent": "intent",
    "task": "reserved-by-task",
    "pending": "unpushed-work",
}


def path_pattern(rel: str) -> str:
    """The path class a record falls in: top directory plus extension
    (`frontend/**/*.tsx`, `*.md`); a file with no extension is its own
    class (`Dockerfile`)."""
    parts = rel.replace("\\", "/").split("/")
    name = parts[-1]
    stem, dot, ext = name.rpartition(".")
    if not dot or not stem:
        return rel if len(parts) == 1 else f"{parts[0]}/**/{name}"
    return f"*.{ext}" if len(parts) == 1 else f"{parts[0]}/**/*.{ext}"


def class_keys(record: DecisionRecord) -> tuple[str, str]:
    """(fine, coarse): scope plus path pattern, and scope alone."""
    return f"{record.scope}|{path_pattern(record.rel)}", record.scope


def eligible(record: DecisionRecord) -> bool:
    """Could calibration ever quiet this decision? Blocks, task reservations
    and warnings about an actual shared definition: never."""
    return record.decision == "warn" and record.scope not in NEVER_QUIET_SCOPES and not record.overlapping()


def wilson_upper(harmful: float, n: float, z: float = WILSON_Z) -> float:
    if n <= 0:
        return 1.0
    p = harmful / n
    denom = 1 + z * z / n
    centre = p + z * z / (2 * n)
    margin = z * math.sqrt(max(0.0, p * (1 - p) / n + z * z / (4 * n * n)))
    return min(1.0, (centre + margin) / denom)


@dataclass
class ClassStats:
    key: str
    harmful: float = 0.0
    harmless: float = 0.0
    raw_harmful: int = 0
    raw_harmless: int = 0
    issued: int = 0
    last_harmful: float = 0.0

    @property
    def n(self) -> float:
        return self.harmful + self.harmless

    def upper(self) -> float:
        return wilson_upper(self.harmful, self.n)


@dataclass
class Verdict:
    quiet: bool
    key: str = ""
    explanation: str = ""


class Calibrator:
    """Per-repo warn-class statistics, built from labelled records.

    Weights decay with a half-life, so a class that was noisy months ago but
    collides now re-arms; any conflict in the last REARM_SECONDS re-arms it
    immediately, whatever the rate."""

    def __init__(
        self,
        records: Iterable[DecisionRecord],
        now: Optional[float] = None,
        *,
        min_samples: float = MIN_SAMPLES,
        harm_ceiling: float = HARM_CEILING,
        half_life: float = HALF_LIFE_SECONDS,
    ) -> None:
        self.now = time.time() if now is None else now
        self.min_samples = max(MIN_SAMPLES_FLOOR, float(min_samples))
        self.harm_ceiling = min(max(0.0, harm_ceiling), 0.25)
        self.half_life = max(86400.0, half_life)
        self.classes: dict[str, ClassStats] = {}
        for record in records:
            if not eligible(record):
                continue
            label = resolve(record, self.now).label
            weight = 0.5 ** (max(0.0, self.now - record.t) / self.half_life)
            for key in class_keys(record):
                stats = self.classes.setdefault(key, ClassStats(key))
                stats.issued += 1
                if label == "conflict":
                    stats.harmful += weight
                    stats.raw_harmful += 1
                    stats.last_harmful = max(stats.last_harmful, record.t)
                elif label == "no_conflict":
                    stats.harmless += weight
                    stats.raw_harmless += 1

    def _quiet(self, stats: Optional[ClassStats]) -> Optional[bool]:
        """True/False when stats has enough data to decide, None otherwise."""
        if stats is None or stats.n < self.min_samples:
            return None
        if stats.last_harmful and self.now - stats.last_harmful < REARM_SECONDS:
            return False
        return stats.upper() <= self.harm_ceiling

    def verdict(self, record: DecisionRecord) -> Verdict:
        if not eligible(record):
            return Verdict(False)
        fine, coarse = class_keys(record)
        # The most specific class with enough data decides.
        for key in (fine, coarse):
            stats = self.classes.get(key)
            decided = self._quiet(stats)
            if decided is None:
                continue
            assert stats is not None
            if not decided:
                return Verdict(False, key)
            return Verdict(True, key, self.explain(stats))
        return Verdict(False)

    def explain(self, stats: ClassStats) -> str:
        scope, _, pattern = stats.key.partition("|")
        what = SCOPE_WORDS.get(scope, scope)
        where = f" on {pattern}" if pattern else ""
        total = stats.raw_harmful + stats.raw_harmless
        return (
            f"calibrated: {stats.raw_harmless} of {total} {what} warnings{where} in this repo "
            f"turned out harmless (conflict rate at most {stats.upper():.0%}, 95% bound), "
            f"none led to a conflict in {REARM_SECONDS // 86400} days"
        )

    def table(self) -> list[dict[str, Any]]:
        rows = []
        for stats in sorted(self.classes.values(), key=lambda s: (-s.issued, s.key)):
            decided = self._quiet(stats)
            rows.append(
                {
                    "class": stats.key,
                    "issued": stats.issued,
                    "conflicts": stats.raw_harmful,
                    "false_alarms": stats.raw_harmless,
                    "weight": round(stats.n, 1),
                    "conflict_rate_upper": round(stats.upper(), 3),
                    "quiet": bool(decided),
                    "why": (
                        "not enough labelled outcomes"
                        if decided is None
                        else "recent conflict"
                        if stats.last_harmful and self.now - stats.last_harmful < REARM_SECONDS
                        else "quiet"
                        if decided
                        else "conflict rate too high"
                    ),
                }
            )
        return rows


# --- ledger ------------------------------------------------------------------------


SCOPES = ("symbol", "lines", "file", "plan", "branch", "intent", "task", "pending")


def ledger(records: Iterable[DecisionRecord], now: Optional[float] = None, since: float = 0.0) -> dict[str, Any]:
    """The counts `hivelane stats` and the dashboard card show.

    * warnings / blocks: decisions received (since `since`).
    * likely_prevented: labelled conflict and the agent held off (a block, or
      no edit to the file by the same session within DEFER_WINDOW_SECONDS).
    * conflicts_anyway: labelled conflict, but the agent went ahead.
    * false_alarms: labelled no_conflict (votes plus clean landings).
    * unlabelled: pending or unknown; counted on neither side.
    * quieted: warnings calibration turned into allow (mode "on").
    """
    now = time.time() if now is None else now
    out: dict[str, Any] = {
        "warnings": 0,
        "blocks": 0,
        "likely_prevented": 0,
        "conflicts_anyway": 0,
        "false_alarms": 0,
        "false_alarms_voted": 0,
        "unlabelled": 0,
        "quieted": 0,
        "since": 0.0,
    }
    by_scope: dict[str, dict[str, int]] = {}
    first = 0.0
    for record in records:
        if record.t < since:
            continue
        first = record.t if not first else min(first, record.t)
        label = resolve(record, now)
        out["blocks" if record.decision == "block" else "warnings"] += 1
        if record.calibrated == "quieted":
            out["quieted"] += 1
        row = by_scope.setdefault(record.scope, {"issued": 0, "conflicts": 0, "false_alarms": 0})
        row["issued"] += 1
        if label.label == "conflict":
            row["conflicts"] += 1
            if record.decision == "block" or not record.went_ahead():
                out["likely_prevented"] += 1
            else:
                out["conflicts_anyway"] += 1
        elif label.label == "no_conflict":
            row["false_alarms"] += 1
            out["false_alarms"] += 1
            if label.source == "vote":
                out["false_alarms_voted"] += 1
        else:
            out["unlabelled"] += 1
    out["since"] = first
    out["by_scope"] = [{"scope": scope, **by_scope[scope]} for scope in SCOPES if scope in by_scope]
    return out


# --- store -------------------------------------------------------------------------


def store_dir() -> Path:
    from hivelane.config import hivelane_home

    return hivelane_home() / "outcomes"


def repo_key(root: Path | str) -> str:
    return hashlib.sha256(str(Path(root)).encode("utf-8", "replace")).hexdigest()[:16]


@dataclass
class RepoOutcomes:
    """One repo's records and git-probe cursor, persisted as JSON."""

    root: str
    records: list[DecisionRecord] = field(default_factory=list)
    # Bytes of the HEAD reflog already read, and the newest entry time seen.
    reflog_offset: int = 0
    reflog_seen: float = 0.0
    # Conflicted paths already recorded for the operation in progress.
    conflict_op: str = ""
    conflict_seen: list[str] = field(default_factory=list)
    dirty: bool = False

    def add(self, record: DecisionRecord) -> None:
        self.records.append(record)
        if len(self.records) > MAX_RECORDS:
            del self.records[: len(self.records) - MAX_RECORDS]
        self.dirty = True

    def find(self, ref: str) -> Optional[DecisionRecord]:
        """A record by its id prefix (>= 6 chars) or relay decision_id."""
        ref = ref.strip().lower()
        if not ref:
            return None
        for record in reversed(self.records):
            if record.decision_id and record.decision_id == ref:
                return record
            if len(ref) >= 6 and record.id.startswith(ref):
                return record
        return None

    def open_records(self, now: float) -> list[DecisionRecord]:
        """Records still inside the horizon (git evidence can attach)."""
        return [r for r in self.records if now - r.t <= HORIZON_SECONDS]

    def to_json(self) -> dict[str, Any]:
        return {
            "version": STORE_VERSION,
            "root": self.root,
            "reflog_offset": self.reflog_offset,
            "reflog_seen": self.reflog_seen,
            "conflict_op": self.conflict_op,
            "conflict_seen": self.conflict_seen,
            "records": [r.to_json() for r in self.records],
        }

    @classmethod
    def from_json(cls, data: dict[str, Any], root: str) -> "RepoOutcomes":
        records = []
        for raw in data.get("records") or []:
            if not isinstance(raw, dict):
                continue
            try:
                records.append(DecisionRecord.from_json(raw))
            except (TypeError, ValueError):
                continue  # one bad row never loses the rest
        return cls(
            root=str(data.get("root") or root),
            records=records[-MAX_RECORDS:],
            reflog_offset=int(data.get("reflog_offset") or 0),
            reflog_seen=float(data.get("reflog_seen") or 0.0),
            conflict_op=str(data.get("conflict_op") or ""),
            conflict_seen=[str(p) for p in data.get("conflict_seen") or []][:500],
        )


def store_path(root: Path | str, directory: Optional[Path] = None) -> Path:
    return (directory or store_dir()) / f"{repo_key(root)}.json"


def load_repo(root: Path | str, directory: Optional[Path] = None) -> RepoOutcomes:
    path = store_path(root, directory)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return RepoOutcomes(root=str(root))
    if not isinstance(data, dict):
        return RepoOutcomes(root=str(root))
    return RepoOutcomes.from_json(data, str(root))


def save_repo(repo: RepoOutcomes, directory: Optional[Path] = None) -> None:
    """Atomic write (temp file + rename), owner-only permissions: paths and
    teammates' names are in here."""
    path = store_path(repo.root, directory)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    data = json.dumps(repo.to_json(), separators=(",", ":"))
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(data)
        os.replace(tmp, path)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            # The temp file was never created, or is already gone.
            pass
        raise
    repo.dirty = False


def all_repos(directory: Optional[Path] = None) -> list[RepoOutcomes]:
    base = directory or store_dir()
    out = []
    try:
        paths = sorted(base.glob("*.json"))
    except OSError:
        return []
    for path in paths:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data.get("root"):
            out.append(RepoOutcomes.from_json(data, str(data["root"])))
    return out


# --- anonymized export (benchmarks/sessions format) -----------------------------

# Exported decisions whose situation the benchmark harness can replay. lines:
# the peer's line ranges are not recorded; intent, pending and task: the
# harness has no event kind that recreates them.
EXPORTABLE_SCOPES = frozenset({"symbol", "file", "branch", "plan"})
# Kept verbatim: generic names the engine's always-warn rules look at.
_PUBLIC_NAMES = frozenset(
    {
        "package.json",
        "pyproject.toml",
        "go.mod",
        "Cargo.toml",
        "Dockerfile",
        "requirements.txt",
        "package-lock.json",
        "yarn.lock",
        "pnpm-lock.yaml",
        "poetry.lock",
        "Cargo.lock",
        "uv.lock",
        "tsconfig.json",
        ".env",
        ".github",
        "workflows",
    }
)
_PUBLIC_SYMBOLS = frozenset({"<imports>", "<module>"})


class Anonymizer:
    """Keyed hashes for names, so equal names stay equal within an export
    but cannot be reversed with a dictionary of likely names. The key is
    random per export unless one is given (to keep several exports
    consistent)."""

    def __init__(self, key: Optional[bytes] = None) -> None:
        self.key = key or secrets.token_bytes(32)

    def _h(self, kind: str, value: str) -> str:
        return hmac.new(self.key, f"{kind}\0{value}".encode(), hashlib.sha256).hexdigest()[:10]

    def path(self, rel: str) -> str:
        parts = rel.replace("\\", "/").split("/")
        out = []
        for index, part in enumerate(parts):
            if (
                part in _PUBLIC_NAMES
                or (part.startswith("requirements") and part.endswith(".txt"))
                or part.startswith(".env")
                or (part.startswith("tsconfig") and part.endswith(".json"))
            ):
                out.append(part)
                continue
            last = index == len(parts) - 1
            stem, dot, ext = part.rpartition(".")
            if last and dot and stem:
                out.append(f"f{self._h('file', part)}.{ext}")
            else:
                out.append(("f" if last else "d") + self._h("dir" if not last else "file", part))
        return "/".join(out)

    def symbol(self, name: str) -> str:
        return name if name in _PUBLIC_SYMBOLS else f"s{self._h('sym', name)}"

    def branch(self, name: str) -> str:
        return f"b{self._h('branch', name)}" if name else ""


def export_session(record: DecisionRecord, anon: Anonymizer, now: Optional[float] = None) -> Optional[dict[str, Any]]:
    """One labelled record as a benchmark session, or None when it has no
    final label or its situation cannot be replayed."""
    label = resolve(record, now)
    if label.label not in ("conflict", "no_conflict") or record.scope not in EXPORTABLE_SCOPES:
        return None
    if not record.peers:
        return None
    file = anon.path(record.rel)
    lead = max(0.0, max(p.seconds_ago for p in record.peers))
    t_check = round(lead, 1)
    events: list[dict[str, Any]] = []
    for index, peer in enumerate(record.peers, start=1):
        user = f"peer{index}"
        t = round(max(0.0, lead - peer.seconds_ago), 1)
        symbols = [anon.symbol(s) for s in peer.symbols]
        branch = anon.branch(peer.branch) if peer.branch else anon.branch(record.branch)
        if peer.kind == "planned":
            events.append(
                {
                    "t": t,
                    "user": user,
                    "kind": "plan",
                    "prompt": "planned work",
                    "files": [file],
                    "symbols": symbols,
                    "branch": branch,
                }
            )
        elif peer.kind == "edited":
            events.append(
                {
                    "t": t,
                    "user": user,
                    "kind": "post_edit",
                    "file": file,
                    "symbols": symbols,
                    "line_ranges": [],
                    "branch": branch,
                }
            )
    if not events:
        return None
    events.append(
        {
            "t": t_check,
            "user": "me",
            "kind": "pre_edit",
            "file": file,
            "symbols": [anon.symbol(s) for s in record.symbols],
            "line_ranges": [list(r) for r in record.line_ranges],
            "branch": anon.branch(record.branch),
            "label": label.label,
            # Extra keys the harness ignores: what was decided at the time,
            # and why the label is what it is.
            "recorded_decision": record.decision,
            "recorded_scope": record.scope,
            "label_source": label.source,
        }
    )
    digest = hashlib.sha256(anon.key + record.id.encode()).hexdigest()[:10]
    return {
        "name": f"real_{record.scope}_{digest}",
        "description": f"exported from real use: {record.decision} ({record.scope}), {label.reason}",
        "source": "hivelane stats --export",
        "events": sorted(events, key=lambda e: e["t"]),
    }


def export_sessions(
    records: Iterable[DecisionRecord],
    out_dir: Path,
    anon: Optional[Anonymizer] = None,
    now: Optional[float] = None,
) -> dict[str, int]:
    """Write every exportable labelled record to out_dir/<name>.json.
    Returns counts: written, skipped_unlabelled, skipped_scope."""
    anon = anon or Anonymizer()
    out_dir.mkdir(parents=True, exist_ok=True)
    counts = {"written": 0, "skipped_unlabelled": 0, "skipped_scope": 0}
    for record in records:
        label = resolve(record, now).label
        if label not in ("conflict", "no_conflict"):
            counts["skipped_unlabelled"] += 1
            continue
        session = export_session(record, anon, now)
        if session is None:
            counts["skipped_scope"] += 1
            continue
        (out_dir / f"{session['name']}.json").write_text(json.dumps(session, indent=1) + "\n", encoding="utf-8")
        counts["written"] += 1
    return counts
