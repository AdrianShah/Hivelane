"""Shared exploration memory, daemon side: N agents need not read the same code N times.

Agents spend much of a task reading: files, greps, globs. When several agents
in a room work near each other, each re-reads what another just read. This
module keeps cheap records of what every agent read and searched, lets agents
publish short summaries of an area they explored, and gives an agent that
starts reading in an area a teammate already covered one compact note, through
its adapter's model-visible context ("bob's agent read these 12 files under
server/auth/ 9 min ago; its summary: ..."), so it can skip what it does not need.

Flow:
- Hooks turn Read / Grep / Glob-style tool calls into `explore` events
  (hivelane/adapters/*). `Exploration.handle` records them in memory and
  answers from memory only: no relay round-trip, no git, no disk scan beyond
  one directory listing in an e2e room. Reads are queued and sent to the
  relay in batches (`exploration` messages, every FLUSH_SECONDS).
- The relay fans out what each member read (`exploration_update`), which
  `PeerExploration` (one per room connection) keeps, bounded and expiring.
- Agents publish summaries with the `share_exploration` MCP tool or
  `hivelane explore share` (POST /exploration on the daemon).

Notes are rate-limited and never repeated: at most one per session every
NOTE_MIN_INTERVAL seconds and NOTE_MAX_PER_SESSION per session, at most once
per (teammate, area) unless a newer summary arrives, only when the teammate
read at least NOTE_MIN_FILES files there (or summarised it), and never about
files this session already read itself. Each is capped at NOTE_MAX_CHARS.

Measuring value (`hivelane status`, the dashboard), honestly and on the low side:
- duplicate_reads (measured): this session's first read of a file another
  agent had read within the window. The problem's size, notes or not.
- reads_avoided (estimated): for each note, once its window
  (MEASURE_WINDOW_SECONDS) closes, the files the note named that the agent
  had not read before the note and did not read after it, counted only if the
  agent kept working in that area afterwards (so it plausibly needed what is
  there), at most AVOIDED_CAP_PER_NOTE per note. There is no control group:
  this is an estimate, capped so it errs low.
- tokens_saved (estimated): for those files, size / 4 tokens each (at most
  TOKEN_CAP_PER_FILE), the smallest files counted first, minus the tokens
  every note delivered cost (its length / 4), never below zero.

e2e rooms: paths and areas go out as the room's keyed h: hashes; a daemon
matches its own hashed paths against them, and names a teammate's files by
listing the directory it is reading in and hashing each entry. Summary text
and real paths travel only inside each summary's e2e blob.

`exploration` in .hivelane.toml: "summaries" (default), "paths" (summaries
stay on this machine), "local" (nothing is sent; this machine's own agents
still share), "off" (no capture, no notes).
"""

from __future__ import annotations

import asyncio
import os
import posixpath
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from hivelane.protocol import (
    EXPLORATION_MAX_PATHS,
    EXPLORATION_SUMMARY_CHARS,
    EXPLORATION_SUMMARY_FILES,
    ExplorationReport,
    ExplorationStats,
    ExplorationSummary,
    ExploredPath,
)

MODES = ("summaries", "paths", "local", "off")

# How long what anyone read counts (matches the relay's default TTL).
READ_TTL_SECONDS = 3600.0
# Batching of reads to the relay.
FLUSH_SECONDS = 5.0
# The relay drops a second report for one repo inside ~1 s.
MIN_SEND_GAP = 1.2
# Notes.
NOTE_MIN_FILES = 3
NOTE_MIN_INTERVAL = 20.0
NOTE_MAX_PER_SESSION = 15
NOTE_MAX_CHARS = 700
NOTE_NAMED_FILES = 4
# Value measurement.
MEASURE_WINDOW_SECONDS = 900.0
AVOIDED_CAP_PER_NOTE = 3
TOKEN_CAP_PER_FILE = 4000
BYTES_PER_TOKEN = 4
# Bounds on what one daemon remembers.
MAX_SESSIONS = 256
MAX_SESSION_READS = 2000
MAX_LOCAL_PATHS = 5000
MAX_PEER_RECORDS = 64
MAX_PEER_PATHS = 400
MAX_PEER_SUMMARIES = 20
MAX_OPEN_WINDOWS = 512
MAX_QUEUED_PATHS = 1000
MAX_QUEUED_SUMMARIES = 5
MAX_LISTED_ENTRIES = 500
SHOWN_AREA_CHARS = 256  # longest teammate area or name `explore show` prints
SUMMARY_MIN_CHARS = 10

SessionKey = tuple[str, str, str]  # (agent, session_id, subagent_id)


def area_of(rel: str) -> str:
    """The directory a repo-relative path lies in ("" for the repo root)."""
    return posixpath.dirname(rel.rstrip("/"))


def ancestors(area: str) -> list[str]:
    """area and every directory above it, nearest first, ending with ""."""
    out: list[str] = []
    current = area
    while current:
        out.append(current)
        current = posixpath.dirname(current)
    out.append("")
    return out


def clean_line(text: Any, limit: int) -> str:
    """One printable line, quotes and backticks made harmless, capped."""
    if not isinstance(text, str):
        return ""
    chars = []
    for ch in text[: limit * 4]:
        if ch in '`"':
            ch = "'"
        elif not ch.isprintable():
            ch = " "
        chars.append(ch)
    line = " ".join("".join(chars).split())
    if len(line) > limit:
        line = line[: limit - 1].rstrip() + "…"
    return line


def ago(seconds: float) -> str:
    seconds = int(max(0.0, seconds))
    if seconds < 60:
        return "just now" if seconds < 10 else f"{seconds}s ago"
    if seconds < 3600:
        return f"{seconds // 60} min ago"
    return f"{seconds // 3600} h ago"


def shown_area(area: str) -> str:
    return f"{area}/" if area else "the repo root"


# --- what teammates explored (one per room connection) -------------------------


@dataclass
class PeerSummary:
    area: str  # wire form (h: hash in an e2e room)
    text: str
    files: list[str]
    at: float  # local wall clock
    blob: str = ""
    opened: bool = False


@dataclass
class PeerRecord:
    user_id: str
    repo_id: str  # wire form
    agent: str = "unknown"
    # wire path -> (wire area, kind, local wall-clock time)
    paths: "OrderedDict[str, tuple[str, str, float]]" = field(default_factory=OrderedDict)
    summaries: "OrderedDict[str, PeerSummary]" = field(default_factory=OrderedDict)
    stats: dict[str, int] = field(default_factory=dict)
    updated: float = 0.0


class PeerExploration:
    """What the room says other members' agents read: exploration_update
    frames, kept bounded and dropped after READ_TTL_SECONDS."""

    def __init__(self, wall: Callable[[], float] = time.time) -> None:
        self.records: "OrderedDict[tuple[str, str], PeerRecord]" = OrderedDict()
        self._wall = wall

    def apply(self, data: dict[str, Any], self_ids: Iterable[str] = (), now: Optional[float] = None) -> None:
        user_id = data.get("user_id")
        if not isinstance(user_id, str) or not user_id or user_id in set(self_ids):
            return
        now = self._wall() if now is None else now
        relay_now = data.get("timestamp")
        relay_now = (
            float(relay_now) if isinstance(relay_now, (int, float)) and not isinstance(relay_now, bool) else None
        )
        repo_id = str(data.get("repo_id") or "")

        def local_time(at: Any) -> float:
            # Ages from the relay's own clock, so clock skew does not matter.
            if relay_now is None or not isinstance(at, (int, float)) or isinstance(at, bool):
                return now
            return now - max(0.0, relay_now - float(at))

        key = (user_id, repo_id)
        record = self.records.pop(key, None)
        if record is None or data.get("full"):
            record = PeerRecord(user_id=user_id, repo_id=repo_id)
        self.records[key] = record
        agent = data.get("agent")
        if isinstance(agent, str):
            record.agent = agent
        record.updated = now
        for entry in data.get("paths") or []:
            if not isinstance(entry, dict) or not isinstance(entry.get("path"), str) or not entry["path"]:
                continue
            area = entry.get("area")
            if not isinstance(area, str):
                area = ""
            kind = "search" if entry.get("kind") == "search" else "read"
            record.paths.pop(entry["path"], None)
            record.paths[entry["path"]] = (area, kind, local_time(entry.get("at")))
        while len(record.paths) > MAX_PEER_PATHS:
            record.paths.popitem(last=False)
        for entry in data.get("summaries") or []:
            if not isinstance(entry, dict) or not isinstance(entry.get("area"), str):
                continue
            files = [f for f in entry.get("files") or [] if isinstance(f, str)][:EXPLORATION_SUMMARY_FILES]
            blob = entry.get("e2e")
            if not isinstance(blob, str):
                blob = ""
            record.summaries.pop(entry["area"], None)
            record.summaries[entry["area"]] = PeerSummary(
                area=entry["area"],
                text=str(entry.get("text") or "")[:EXPLORATION_SUMMARY_CHARS],
                files=files,
                at=local_time(entry.get("at")),
                blob=blob,
            )
        while len(record.summaries) > MAX_PEER_SUMMARIES:
            record.summaries.popitem(last=False)
        stats = data.get("stats")
        if isinstance(stats, dict):
            record.stats = {
                k: int(v) for k, v in stats.items() if isinstance(v, int) and not isinstance(v, bool) and v >= 0
            }
        while len(self.records) > MAX_PEER_RECORDS:
            self.records.popitem(last=False)

    def prune(self, now: float) -> None:
        cutoff = now - READ_TTL_SECONDS
        for key, record in list(self.records.items()):
            for path, (_, _, at) in list(record.paths.items()):
                if at < cutoff:
                    del record.paths[path]
            for area, summary in list(record.summaries.items()):
                if summary.at < cutoff:
                    del record.summaries[area]
            if not record.paths and not record.summaries and record.updated < cutoff:
                del self.records[key]

    def team_stats(self) -> dict[str, int]:
        total: dict[str, int] = {}
        for record in self.records.values():
            for k, v in record.stats.items():
                total[k] = total.get(k, 0) + v
        return total


# --- this machine's sessions and the notes they got ------------------------------


@dataclass
class SessionState:
    # (repo_id, rel) -> monotonic time this session first read it
    reads: "OrderedDict[tuple[str, str], float]" = field(default_factory=OrderedDict)
    # (repo_id, area) -> last monotonic time this session edited there
    edits: dict[tuple[str, str], float] = field(default_factory=dict)
    # (teammate label, repo_id, area) -> the summary time the note carried
    delivered: dict[tuple[str, str, str], float] = field(default_factory=dict)
    last_note: float = -1e9
    notes: int = 0


@dataclass
class NoteWindow:
    session: SessionKey
    repo_id: str
    area: str
    root: Optional[Path]
    files: set[str]  # repo-relative files the note named (local names)
    already_read: set[str]
    opened: float  # monotonic
    stats_key: tuple[int, str]


@dataclass
class Stats:
    notes: int = 0
    duplicate_reads: int = 0
    reads_avoided: int = 0
    tokens_gross: int = 0
    note_tokens: int = 0
    reads: int = 0
    searches: int = 0
    summaries_shared: int = 0

    @property
    def tokens_saved(self) -> int:
        return max(0, self.tokens_gross - self.note_tokens)

    def wire(self) -> ExplorationStats:
        return ExplorationStats(
            notes=self.notes,
            duplicate_reads=self.duplicate_reads,
            reads_avoided=self.reads_avoided,
            tokens_saved=self.tokens_saved,
        )

    def add(self, other: "Stats") -> None:
        for name in self.__dataclass_fields__:
            setattr(self, name, getattr(self, name) + getattr(other, name))

    def describe(self) -> dict[str, int]:
        return {
            "reads": self.reads,
            "searches": self.searches,
            "notes": self.notes,
            "summaries_shared": self.summaries_shared,
            "duplicate_reads": self.duplicate_reads,
            "reads_avoided": self.reads_avoided,
            "tokens_saved": self.tokens_saved,
            "note_tokens": self.note_tokens,
        }


@dataclass
class Outgoing:
    conn: Any
    repo_id: str
    mode: str
    paths: "OrderedDict[str, tuple[str, str]]" = field(default_factory=OrderedDict)
    summaries: list[dict[str, Any]] = field(default_factory=list)
    stats_dirty: bool = False
    last_sent: float = -1e9


@dataclass
class Peer:
    """One candidate a note could be about."""

    label: str
    agent: str
    files: list[str]  # local repo-relative names where known
    count: int
    last_at: float  # wall clock
    summary: Optional[tuple[str, str, float]] = None  # (area shown, text, wall time)


class Exploration:
    """The daemon's exploration memory: records, notes, measurement, sending."""

    def __init__(self, clock: Callable[[], float] = time.monotonic, wall: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._wall = wall
        self._sessions: "OrderedDict[SessionKey, SessionState]" = OrderedDict()
        # (repo_id, rel) -> {session key: wall time}: this machine's reads.
        self._local: "OrderedDict[tuple[str, str], dict[SessionKey, float]]" = OrderedDict()
        # (repo_id, area) -> rel paths read there on this machine.
        self._local_areas: dict[tuple[str, str], set[str]] = {}
        self._local_summaries: dict[tuple[str, str], tuple[SessionKey, str, list[str], float]] = {}
        self._windows: list[NoteWindow] = []
        self._stats: dict[tuple[int, str], Stats] = {}
        self._outgoing: dict[tuple[int, str], Outgoing] = {}
        self._flush_handle: Optional[asyncio.TimerHandle] = None

    # --- the hook path --------------------------------------------------------

    def handle(
        self,
        *,
        session: SessionKey,
        agent: str,
        repo_id: str,
        root: Optional[Path],
        rels: list[str],
        search: bool,
        conn: Any,
        mode: str,
        own_names: Iterable[str] = (),
        note_chars: int = NOTE_MAX_CHARS,
    ) -> str:
        """Record one explore event (repo-relative paths, already filtered) and
        return the note for the agent, or "". Memory only: safe on the hook path.
        note_chars: the longest note this session may still get (0: none)."""
        if mode == "off" or not rels:
            return ""
        now = self._clock()
        wall = self._wall()
        stats_key = (id(conn), repo_id)
        stats = self._stats.setdefault(stats_key, Stats())
        state = self._session(session)
        peers = getattr(conn, "exploration_peers", None)
        own = {n.lower() for n in own_names}
        self._finish_windows(now)
        for rel in rels:
            if search:
                stats.searches += 1
            else:
                stats.reads += 1
            key = (repo_id, rel)
            first = key not in state.reads
            if not search and first and self._read_by_other(session, repo_id, rel, conn, peers, own, wall):
                stats.duplicate_reads += 1
                stats_dirty = True
            else:
                stats_dirty = False
            if first:
                state.reads[key] = now
                while len(state.reads) > MAX_SESSION_READS:
                    state.reads.popitem(last=False)
            if not search:
                self._remember_local(session, repo_id, rel, wall)
            if mode in ("summaries", "paths"):
                self._queue(
                    conn, repo_id, mode, rel, area_of(rel) if not search else rel, "search" if search else "read"
                )
            if stats_dirty:
                self._mark_stats(conn, repo_id, mode)
        area = rels[0] if search else area_of(rels[0])
        return self._note(
            state, session, agent, repo_id, root, area, conn, peers, own, stats, stats_key, now, wall, mode, note_chars
        )

    def note_edit(self, session: SessionKey, repo_id: str, rel: str) -> None:
        """An edit counts as working in its area (see the measurement)."""
        state = self._sessions.get(session)
        if state is not None:
            state.edits[(repo_id, area_of(rel))] = self._clock()
            if len(state.edits) > 256:
                state.edits.pop(next(iter(state.edits)))

    def _session(self, key: SessionKey) -> SessionState:
        state = self._sessions.pop(key, None)
        if state is None:
            state = SessionState()
        self._sessions[key] = state
        while len(self._sessions) > MAX_SESSIONS:
            self._sessions.popitem(last=False)
        return state

    def _remember_local(self, session: SessionKey, repo_id: str, rel: str, wall: float) -> None:
        key = (repo_id, rel)
        readers = self._local.pop(key, None) or {}
        readers[session] = wall
        self._local[key] = readers
        self._local_areas.setdefault((repo_id, area_of(rel)), set()).add(rel)
        while len(self._local) > MAX_LOCAL_PATHS:
            (old_repo, old_rel), _ = self._local.popitem(last=False)
            members = self._local_areas.get((old_repo, area_of(old_rel)))
            if members is not None:
                members.discard(old_rel)
                if not members:
                    del self._local_areas[(old_repo, area_of(old_rel))]

    def _read_by_other(
        self,
        session: SessionKey,
        repo_id: str,
        rel: str,
        conn: Any,
        peers: Optional[PeerExploration],
        own: set[str],
        wall: float,
    ) -> bool:
        cutoff = wall - READ_TTL_SECONDS
        for other, at in (self._local.get((repo_id, rel)) or {}).items():
            if other != session and at >= cutoff:
                return True
        if peers is None:
            return False
        wire_repo, wire_path = _wire(conn, repo_id, rel)
        for (user_id, peer_repo), record in peers.records.items():
            if peer_repo != wire_repo or user_id.lower() in own:
                continue
            entry = record.paths.get(wire_path)
            if entry is not None and entry[1] == "read" and entry[2] >= cutoff:
                return True
        return False

    # --- notes ------------------------------------------------------------------

    def _candidates(
        self,
        session: SessionKey,
        repo_id: str,
        root: Optional[Path],
        area: str,
        conn: Any,
        peers: Optional[PeerExploration],
        own: set[str],
        wall: float,
    ) -> list[Peer]:
        cutoff = wall - READ_TTL_SECONDS
        found: dict[str, Peer] = {}
        # This machine's other sessions.
        for rel in self._local_areas.get((repo_id, area), set()):
            for other, at in (self._local.get((repo_id, rel)) or {}).items():
                if other == session or at < cutoff:
                    continue
                label = f"another {other[0]} agent on this machine"
                peer = found.setdefault(label, Peer(label=label, agent=other[0], files=[], count=0, last_at=0.0))
                if rel not in peer.files:
                    peer.files.append(rel)
                    peer.count += 1
                peer.last_at = max(peer.last_at, at)
        for above in ancestors(area):
            local = self._local_summaries.get((repo_id, above))
            if local is not None and local[0] != session and local[3] >= cutoff:
                label = f"another {local[0][0]} agent on this machine"
                peer = found.setdefault(
                    label, Peer(label=label, agent=local[0][0], files=[], count=0, last_at=local[3])
                )
                if peer.summary is None:
                    peer.summary = (above, local[1], local[3])
        if peers is None:
            return list(found.values())
        wire_repo, _ = _wire(conn, repo_id, "")
        wire_area = _hash(conn, area)
        wire_above = {_hash(conn, a): a for a in ancestors(area)}
        names: Optional[dict[str, str]] = None
        for (user_id, peer_repo), record in peers.records.items():
            if peer_repo != wire_repo or user_id.lower() in own:
                continue
            files: list[str] = []
            last = 0.0
            for wire_path, (path_area, kind, at) in record.paths.items():
                if kind != "read" or path_area != wire_area or at < cutoff:
                    continue
                if names is None:
                    names = _area_names(conn, root, area)
                files.append(names.get(wire_path, wire_path))
                last = max(last, at)
            summary: Optional[tuple[str, str, float]] = None
            for wire_summary_area, item in reversed(record.summaries.items()):
                if wire_summary_area in wire_above and item.at >= cutoff:
                    text = _summary_text(conn, item)
                    if text:
                        summary = (wire_above[wire_summary_area], text, item.at)
                        break
            if not files and summary is None:
                continue
            label = f"{user_id}'s agent"
            found[label] = Peer(
                label=label,
                agent=record.agent,
                files=files,
                count=len(files),
                last_at=last or (summary[2] if summary else 0.0),
                summary=summary,
            )
        return list(found.values())

    def _note(
        self,
        state: SessionState,
        session: SessionKey,
        agent: str,
        repo_id: str,
        root: Optional[Path],
        area: str,
        conn: Any,
        peers: Optional[PeerExploration],
        own: set[str],
        stats: Stats,
        stats_key: tuple[int, str],
        now: float,
        wall: float,
        mode: str,
        note_chars: int,
    ) -> str:
        if note_chars <= 0:
            return ""
        if state.notes >= NOTE_MAX_PER_SESSION or now - state.last_note < NOTE_MIN_INTERVAL:
            return ""
        best: Optional[Peer] = None
        best_rank: tuple[int, int] = (-1, -1)
        for peer in self._candidates(session, repo_id, root, area, conn, peers, own, wall):
            summary_at = peer.summary[2] if peer.summary else 0.0
            key = (peer.label, repo_id, peer.summary[0] if peer.summary else area)
            if key in state.delivered and state.delivered[key] >= summary_at:
                continue  # already told, and nothing new since
            unread = [f for f in peer.files if (repo_id, f) not in state.reads]
            if peer.summary is None and (peer.count < NOTE_MIN_FILES or len(unread) < NOTE_MIN_FILES - 1):
                continue
            rank = (1 if peer.summary else 0, len(unread))
            if rank > best_rank:
                best, best_rank = peer, rank
        if best is None:
            return ""
        note = _compose(best, area, wall, note_chars)
        key = (best.label, repo_id, best.summary[0] if best.summary else area)
        state.delivered[key] = best.summary[2] if best.summary else wall
        if len(state.delivered) > 512:
            state.delivered.pop(next(iter(state.delivered)))
        state.last_note = now
        state.notes += 1
        stats.notes += 1
        stats.note_tokens += len(note) // BYTES_PER_TOKEN + 1
        self._mark_stats(conn, repo_id, mode)
        named = {f for f in best.files if not f.startswith("h:")}
        if named:
            self._windows.append(
                NoteWindow(
                    session=session,
                    repo_id=repo_id,
                    area=area,
                    root=root,
                    files=named,
                    already_read={f for f in named if (repo_id, f) in state.reads},
                    opened=now,
                    stats_key=stats_key,
                )
            )
            if len(self._windows) > MAX_OPEN_WINDOWS:
                self._close(self._windows.pop(0))
        return note

    # --- measurement --------------------------------------------------------------

    def _finish_windows(self, now: float, force: bool = False) -> None:
        if not self._windows:
            return
        keep: list[NoteWindow] = []
        for window in self._windows:
            if force or now - window.opened >= MEASURE_WINDOW_SECONDS or window.session not in self._sessions:
                self._close(window)
            else:
                keep.append(window)
        self._windows = keep

    def _close(self, window: NoteWindow) -> None:
        stats = self._stats.get(window.stats_key)
        state = self._sessions.get(window.session)
        if stats is None or state is None:
            return
        after = {
            rel
            for (repo, rel), at in state.reads.items()
            if repo == window.repo_id and at > window.opened and area_of(rel) == window.area
        }
        edited = state.edits.get((window.repo_id, window.area), -1e9) > window.opened
        if not after and not edited:
            return  # the agent left the area: no evidence it would have read more
        unread = sorted(window.files - window.already_read - after)
        if not unread:
            return
        sizes: list[int] = []
        for rel in unread:
            try:
                size = os.stat(window.root / rel).st_size if window.root is not None else 0
            except OSError:
                continue  # gone: not counted
            sizes.append(size)
        sizes.sort()
        counted = sizes[:AVOIDED_CAP_PER_NOTE]
        stats.reads_avoided += len(counted)
        stats.tokens_gross += sum(min(size // BYTES_PER_TOKEN, TOKEN_CAP_PER_FILE) for size in counted)

    def stats_for(self, conn: Any, *, close: bool = True) -> dict[str, int]:
        """This connection's counters, summed over its repos (status)."""
        if close:
            self._finish_windows(self._clock())
        total = Stats()
        for (conn_id, _), stats in self._stats.items():
            if conn_id == id(conn):
                total.add(stats)
        result = total.describe()
        peers = getattr(conn, "exploration_peers", None)
        if peers is not None:
            team = peers.team_stats()
            result["team_reads_avoided"] = team.get("reads_avoided", 0) + total.reads_avoided
            result["team_tokens_saved"] = team.get("tokens_saved", 0) + total.tokens_saved
        result["open_windows"] = sum(1 for w in self._windows if w.stats_key[0] == id(conn))
        return result

    # --- summaries ---------------------------------------------------------------

    def share_summary(
        self,
        *,
        session: SessionKey,
        repo_id: str,
        area: str,
        text: str,
        files: list[str],
        conn: Any,
        mode: str,
    ) -> dict[str, Any]:
        """Publish an agent's summary of an area it explored."""
        if mode == "off":
            return {"ok": False, "reason": "off"}
        text = clean_line(text, EXPLORATION_SUMMARY_CHARS)
        if len(text) < SUMMARY_MIN_CHARS:
            return {"ok": False, "reason": "too_short"}
        area = area.strip().strip("/")
        files = list(dict.fromkeys(f for f in files if f))[:EXPLORATION_SUMMARY_FILES]
        wall = self._wall()
        self._local_summaries[(repo_id, area)] = (session, text, files, wall)
        while len(self._local_summaries) > 256:
            self._local_summaries.pop(next(iter(self._local_summaries)))
        stats = self._stats.setdefault((id(conn), repo_id), Stats())
        stats.summaries_shared += 1
        shared = mode == "summaries"
        if shared:
            out = self._outgoing_for(conn, repo_id, mode)
            out.summaries = [s for s in out.summaries if s["area"] != area][-(MAX_QUEUED_SUMMARIES - 1) :]
            out.summaries.append({"area": area, "text": text, "files": files})
            self._schedule(soon=True)
        return {"ok": True, "area": area, "text": text, "files": files, "shared": shared, "mode": mode}

    def known(self, conn: Any, repo_id: str, own_names: Iterable[str] = ()) -> list[dict[str, Any]]:
        """What teammates explored in this repo (for `hivelane explore show`)."""
        peers = getattr(conn, "exploration_peers", None)
        own = {n.lower() for n in own_names}
        wall = self._wall()
        out: list[dict[str, Any]] = []
        if peers is None:
            return out
        peers.prune(wall)
        wire_repo, _ = _wire(conn, repo_id, "")
        for (user_id, peer_repo), record in peers.records.items():
            if peer_repo != wire_repo or user_id.lower() in own:
                continue
            # Everything here is teammate-supplied and printed to a terminal:
            # areas, names and agents get the same clean_line as summary text.
            areas: dict[str, int] = {}
            for _, (path_area, kind, _) in record.paths.items():
                if kind == "read":
                    shown = clean_line(
                        conn.reveal(path_area) if hasattr(conn, "reveal") else path_area, SHOWN_AREA_CHARS
                    )
                    areas[shown] = areas.get(shown, 0) + 1
            summaries = []
            for item in record.summaries.values():
                text = _summary_text(conn, item)
                area = clean_line(conn.reveal(item.area) if hasattr(conn, "reveal") else item.area, SHOWN_AREA_CHARS)
                if text:
                    summaries.append({"area": area, "text": text, "ago": ago(wall - item.at)})
            out.append(
                {
                    "user_id": clean_line(user_id, SHOWN_AREA_CHARS),
                    "agent": clean_line(record.agent, SHOWN_AREA_CHARS),
                    "areas": areas,
                    "summaries": summaries,
                    "ago": ago(wall - record.updated),
                }
            )
        return out

    # --- sending -------------------------------------------------------------------

    def _outgoing_for(self, conn: Any, repo_id: str, mode: str) -> Outgoing:
        key = (id(conn), repo_id)
        out = self._outgoing.get(key)
        if out is None or out.conn is not conn:
            out = Outgoing(conn=conn, repo_id=repo_id, mode=mode)
            self._outgoing[key] = out
        out.mode = mode
        return out

    def _queue(self, conn: Any, repo_id: str, mode: str, rel: str, area: str, kind: str) -> None:
        out = self._outgoing_for(conn, repo_id, mode)
        out.paths.pop(rel, None)
        out.paths[rel] = (area, kind)
        while len(out.paths) > MAX_QUEUED_PATHS:
            out.paths.popitem(last=False)
        self._schedule()

    def _mark_stats(self, conn: Any, repo_id: str, mode: str) -> None:
        if mode in ("summaries", "paths"):
            self._outgoing_for(conn, repo_id, mode).stats_dirty = True
            self._schedule()

    def _schedule(self, soon: bool = False) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # tests driving this without a loop flush by hand
        if self._flush_handle is not None and not self._flush_handle.cancelled():
            if not soon:
                return
            self._flush_handle.cancel()
        self._flush_handle = loop.call_later(MIN_SEND_GAP if soon else FLUSH_SECONDS, self._flush_timer)

    def _flush_timer(self) -> None:
        self._flush_handle = None
        if self.flush():
            self._schedule()

    def flush(self) -> bool:
        """Send what is queued; True when something is left for later."""
        now = self._clock()
        left = False
        for key, out in list(self._outgoing.items()):
            if not out.paths and not out.summaries and not out.stats_dirty:
                del self._outgoing[key]
                continue
            conn = out.conn
            if getattr(conn, "_closed", False):
                del self._outgoing[key]
                continue
            if not getattr(conn, "live", False):
                out.paths.clear()  # stale by the time the relay is back
                left = left or bool(out.summaries)
                continue
            if now - out.last_sent < MIN_SEND_GAP:
                left = True
                continue
            if getattr(conn, "e2e_required", False) and getattr(conn, "e2e_key", None) is None:
                # An e2e room without its key: never fall back to cleartext.
                out.paths.clear()
                out.summaries.clear()
                out.stats_dirty = False
                continue
            batch: list[tuple[str, tuple[str, str]]] = []
            while out.paths and len(batch) < EXPLORATION_MAX_PATHS:
                batch.append(out.paths.popitem(last=False))
            summaries = out.summaries if out.mode == "summaries" else []
            report = build_report(conn, out.repo_id, batch, summaries, self._stats.get(key, Stats()).wire())
            out.summaries = []
            out.stats_dirty = False
            out.last_sent = now
            try:
                conn._send(report)
            except Exception:  # noqa: BLE001 - never break the daemon over a cache
                pass
            left = left or bool(out.paths)
        return left


# --- paths -----------------------------------------------------------------------------

_resolved_roots: dict[str, str] = {}


def repo_relative(paths: Iterable[Any], cwd: str, root: Path) -> list[str]:
    """Repo-relative posix paths for the ones inside root (others, and
    anything under .git, are dropped), deduplicated in order."""
    key = str(root)
    base = _resolved_roots.get(key)
    if base is None:
        base = os.path.realpath(key)
        if len(_resolved_roots) > 256:
            _resolved_roots.clear()
        _resolved_roots[key] = base
    out: list[str] = []
    for path in paths:
        if not isinstance(path, str) or not path:
            continue
        full = path if os.path.isabs(path) else os.path.join(cwd or key, path)
        try:
            real = os.path.realpath(full)
            rel = os.path.relpath(real, base)
        except (OSError, ValueError):
            continue
        rel = rel.replace(os.sep, "/")
        if rel == ".":
            rel = ""
        if rel.startswith("..") or rel == ".git" or rel.startswith(".git/"):
            continue
        if rel not in out:
            out.append(rel)
    return out


# --- wire helpers -------------------------------------------------------------------


def _hash(conn: Any, value: str) -> str:
    if getattr(conn, "e2e_key", None) is None or not value:
        return value
    return conn._hash(value)


def _wire(conn: Any, repo_id: str, rel: str) -> tuple[str, str]:
    wire_repo = conn._wire_repo_id(repo_id) if hasattr(conn, "_wire_repo_id") else repo_id
    return wire_repo, _hash(conn, rel)


def _area_names(conn: Any, root: Optional[Path], area: str) -> dict[str, str]:
    """wire path -> repo-relative path for the files in area, by listing the
    directory (e2e rooms only: elsewhere the wire path is the name)."""
    if getattr(conn, "e2e_key", None) is None or root is None:
        return {}
    names: dict[str, str] = {}
    try:
        with os.scandir(root / area if area else root) as entries:
            for index, entry in enumerate(entries):
                if index >= MAX_LISTED_ENTRIES:
                    break
                rel = f"{area}/{entry.name}" if area else entry.name
                names[conn._hash(rel)] = rel
    except OSError:
        pass  # the area is gone or unreadable: no names to resolve
    return names


def _summary_text(conn: Any, item: PeerSummary) -> str:
    """A teammate's summary text, from its blob when it has one.

    In an e2e room the text and files are taken only from an `exploration`
    blob that opens under the room key. Cleartext ones (no blob, or one that
    does not open) could be the relay's own, so they are dropped before any
    note or `hivelane explore` shows them."""
    e2e = getattr(conn, "e2e_key", None) is not None or bool(getattr(conn, "e2e_required", False))
    if (item.blob or e2e) and not item.opened:
        item.opened = True
        opened = conn.open_blob(item.blob) if item.blob and hasattr(conn, "open_blob") else None
        if opened is not None and opened[0] == "exploration":
            envelope = opened[1]
            item.text = str(envelope.get("text") or "")[:EXPLORATION_SUMMARY_CHARS]
            files = envelope.get("files")
            if isinstance(files, list):
                item.files = [f for f in files if isinstance(f, str)][:EXPLORATION_SUMMARY_FILES]
            elif e2e:
                item.files = []
        elif e2e:
            item.text = ""
            item.files = []
    return clean_line(item.text, 300)


def build_report(
    conn: Any,
    repo_id: str,
    batch: list[tuple[str, tuple[str, str]]],
    summaries: list[dict[str, Any]],
    stats: ExplorationStats,
) -> ExplorationReport:
    """The `exploration` message, hashed and sealed in an e2e room."""
    key = getattr(conn, "e2e_key", None)
    wire_repo, _ = _wire(conn, repo_id, "")
    paths = [
        ExploredPath(path=_hash(conn, rel), area=_hash(conn, area), kind=kind)  # type: ignore[arg-type]
        for rel, (area, kind) in batch
    ]
    wire_summaries: list[ExplorationSummary] = []
    for summary in summaries:
        if key is None:
            wire_summaries.append(
                ExplorationSummary(area=summary["area"], text=summary["text"], files=summary["files"])
            )
            continue
        blob = key.seal(
            "exploration", {"v": 1, "area": summary["area"], "text": summary["text"], "files": summary["files"]}
        )
        wire_summaries.append(
            ExplorationSummary(
                area=_hash(conn, summary["area"]),
                text="",
                files=[_hash(conn, f) for f in summary["files"]],
                e2e=blob,
            )
        )
    return ExplorationReport(
        user_id=getattr(conn, "name", ""),
        repo_id=wire_repo,
        paths=paths,
        summaries=wire_summaries,
        stats=stats,
    )


def _compose(peer: Peer, area: str, wall: float, limit: int = NOTE_MAX_CHARS) -> str:
    """The note itself: who, how much, where, when, their summary. Teammate
    text is quoted as theirs and flattened (it reaches the model)."""
    where = shown_area(area)
    parts: list[str] = []
    if peer.count:
        named = [posixpath.basename(f) for f in peer.files if not f.startswith("h:")][:NOTE_NAMED_FILES]
        extra = peer.count - len(named)
        listed = ", ".join(named)
        if listed and extra > 0:
            listed += f" and {extra} more"
        files = f" ({listed})" if listed else ""
        plural = "s" if peer.count != 1 else ""
        parts.append(
            f"{peer.label} already read {peer.count} file{plural} under {where}{files}, {ago(wall - peer.last_at)}"
        )
    else:
        parts.append(f"{peer.label} already explored {where}")
    if peer.summary is not None:
        summary_area, text, _ = peer.summary
        parts.append(f"its summary of {shown_area(summary_area)}, in its own words: '{text}'")
    if limit < NOTE_MAX_CHARS:
        # The agent has had the advice before, on this session's full notes.
        note = "; ".join(parts) + "."
    else:
        note = "; ".join(parts) + ". Reuse what it found and skip re-reading files you do not need in full."
    return clean_line(note.replace('"', "”"), min(limit, NOTE_MAX_CHARS)).replace("”", '"')
