"""The daemon's side of outcome calibration (hivelane/outcomes.py).

OutcomeBook is the one object the daemon holds. RoomConnection calls three
methods on it, each in-memory and cheap enough for the hook path:

* observe_decision: after an edit_check came back warn/block. Records it and
  applies calibration to the ack (advisory note, or quieting a warn).
* observe_edit: a post_edit, to tell "went ahead" from "held off".
* observe_feedback: a dashboard vote's tally (decision_feedback_update).

Everything slow (git probes, JSON writes, the ledger sent to the room) runs
in `run()`, a background task, through worker threads. Any failure in here
is swallowed and logged once: outcome tracking must never stop an edit.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Optional

from hivelane import outcome_git, outcomes
from hivelane.outcomes import Calibrator, Evidence, Peer, RepoOutcomes

PROBE_INTERVAL = 30.0
SAVE_DELAY = 2.0
CONFIG_TTL = 60.0
CALIBRATOR_TTL = 60.0
# The ledger goes to the room when it changes, at most this often, and
# unchanged as a refresh every LEDGER_REFRESH seconds.
LEDGER_MIN_INTERVAL = 60.0
LEDGER_REFRESH = 600.0
DECISION_INDEX = 4096
ENV_SWITCH = "HIVELANE_OUTCOMES"


class Settings:
    def __init__(
        self,
        calibration: str = outcomes.DEFAULT_CALIBRATION,
        share_ledger: bool = True,
        min_samples: float = outcomes.MIN_SAMPLES,
    ) -> None:
        self.calibration = calibration
        self.share_ledger = share_ledger
        self.min_samples = min_samples


def settings_for(root: Path) -> Settings:
    """The repo's calibration settings from its .hivelane.toml (and the
    personal config); defaults when it cannot be read."""
    try:
        from hivelane.config import load_config

        config = load_config(root)
    except Exception:  # noqa: BLE001 - a broken config is reported elsewhere
        return Settings()
    return Settings(
        calibration=getattr(config, "calibration", outcomes.DEFAULT_CALIBRATION),
        share_ledger=getattr(config, "share_ledger", True),
        min_samples=getattr(config, "calibration_min_samples", outcomes.MIN_SAMPLES),
    )


def root_key(root: Path | str) -> str:
    """One spelling per repo (symlinks, /private/var on macOS)."""
    return os.path.realpath(str(root))


class OutcomeBook:
    def __init__(self, directory: Optional[Path] = None, *, enabled: Optional[bool] = None) -> None:
        self.directory = directory
        self.enabled = os.environ.get(ENV_SWITCH, "1").strip() != "0" if enabled is None else enabled
        self._repos: dict[str, RepoOutcomes] = {}
        self._settings: dict[str, tuple[float, Settings]] = {}
        self._calibrators: dict[str, tuple[float, Calibrator]] = {}
        # The repo's primary connection (and its local repo_id): where its
        # ledger and votes go.
        self._conns: dict[str, tuple[Any, str]] = {}
        self._decision_roots: dict[str, str] = {}
        self._ledger_sent: dict[str, tuple[str, float]] = {}
        self._save_handle: Optional[asyncio.TimerHandle] = None
        self._task: Optional[asyncio.Task[None]] = None
        self._complained = False
        self._lock = asyncio.Lock()

    # --- state -------------------------------------------------------------------

    def _complain(self, what: str, exc: BaseException) -> None:
        if not self._complained:
            self._complained = True
            print(f"hivelane: outcome tracking: {what} failed ({exc!r}); edits are unaffected", file=sys.stderr)

    def repo(self, root: Path | str) -> RepoOutcomes:
        key = root_key(root)
        repo = self._repos.get(key)
        if repo is None:
            repo = outcomes.load_repo(key, self.directory)
            self._repos[key] = repo
            for record in repo.records:
                if record.decision_id:
                    self._index(record.decision_id, key)
        return repo

    def _index(self, decision_id: str, root: str) -> None:
        self._decision_roots.pop(decision_id, None)
        self._decision_roots[decision_id] = root
        while len(self._decision_roots) > DECISION_INDEX:
            self._decision_roots.pop(next(iter(self._decision_roots)))

    def settings(self, root: Path | str) -> Settings:
        key = root_key(root)
        now = time.monotonic()
        cached = self._settings.get(key)
        if cached is not None and now - cached[0] < CONFIG_TTL:
            return cached[1]
        found = settings_for(Path(key))
        self._settings[key] = (now, found)
        return found

    def calibrator(self, root: Path | str, settings: Settings) -> Calibrator:
        key = root_key(root)
        now = time.monotonic()
        cached = self._calibrators.get(key)
        if cached is not None and now - cached[0] < CALIBRATOR_TTL:
            return cached[1]
        built = Calibrator(self.repo(key).records, min_samples=settings.min_samples)
        self._calibrators[key] = (now, built)
        return built

    def _changed(self, root: str) -> None:
        self._calibrators.pop(root, None)
        self._save_soon()

    def _save_soon(self) -> None:
        if self._save_handle is not None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self.save_all()
            return
        self._save_handle = loop.call_later(SAVE_DELAY, self._save_later)

    def _save_later(self) -> None:
        self._save_handle = None
        asyncio.ensure_future(asyncio.to_thread(self.save_all))

    def save_all(self) -> None:
        for repo in list(self._repos.values()):
            if repo.dirty:
                try:
                    outcomes.save_repo(repo, self.directory)
                except OSError as exc:
                    self._complain("saving", exc)

    # --- hook-path observers -----------------------------------------------------

    def observe_decision(
        self,
        ack: Any,
        *,
        conn: Any,
        primary: Any,
        root: Optional[Path],
        rel: str,
        repo_id: str,
        branch: str,
        session_id: str,
        symbols: list[str],
        line_ranges: list[Any],
        decision_id: str,
    ) -> Any:
        """Record a warn/block ack; return it, calibrated."""
        if not self.enabled or root is None or getattr(ack, "decision", "allow") not in ("warn", "block"):
            return ack
        try:
            return self._observe_decision(
                ack,
                primary=primary,
                root=root_key(root),
                rel=rel,
                repo_id=repo_id,
                branch=branch,
                session_id=session_id,
                symbols=symbols,
                line_ranges=line_ranges,
                decision_id=decision_id,
            )
        except Exception as exc:  # noqa: BLE001 - fail open
            self._complain("recording a decision", exc)
            return ack

    def _observe_decision(
        self,
        ack: Any,
        *,
        primary: Any,
        root: str,
        rel: str,
        repo_id: str,
        branch: str,
        session_id: str,
        symbols: list[str],
        line_ranges: list[Any],
        decision_id: str,
    ) -> Any:
        peers = [
            Peer(
                user_id=str(other.user_id),
                symbols=list(other.symbols or [])[: outcomes.MAX_SYMBOLS],
                branch=str(other.branch or ""),
                seconds_ago=float(other.seconds_ago or 0.0),
                kind=str(other.kind or "edited"),
            )
            for other in (ack.others or [])
        ]
        record = outcomes.new_record(
            rel=rel,
            decision=ack.decision,
            scope=ack.scope or "file",
            decision_id=decision_id,
            session_id=session_id,
            symbols=symbols,
            line_ranges=line_ranges,
            branch=branch,
            peers=peers,
        )
        if primary is not None:
            self._conns[root] = (primary, repo_id)
        settings = self.settings(root)
        if settings.calibration != "off":
            verdict = self.calibrator(root, settings).verdict(record)
            if verdict.quiet:
                if settings.calibration == "on":
                    record.calibrated = "quieted"
                    ack = ack.model_copy(update={"decision": "allow", "reason": "", "others": [], "scope": ""})
                else:
                    record.calibrated = "advisory"
                    note = f"{verdict.explanation}; `hivelane stats --calibration` explains"
                    ack = ack.model_copy(update={"reason": f"{ack.reason} ({note})" if ack.reason else note})
        repo = self.repo(root)
        repo.add(record)
        if decision_id:
            self._index(decision_id, root)
        self._changed(root)
        return ack

    def observe_edit(self, root: Optional[Path], rel: str, session_id: str, now: Optional[float] = None) -> None:
        if not self.enabled or root is None or not session_id:
            return
        repo = self._repos.get(root_key(root))
        if repo is None or not repo.records:
            return
        now = time.time() if now is None else now
        for record in reversed(repo.records[-64:]):
            if now - record.t > outcomes.DEFER_WINDOW_SECONDS:
                break
            if record.rel == rel and record.session_id == session_id and not record.edited_at and now >= record.t:
                record.edited_at = now
                repo.dirty = True
                self._save_soon()

    def observe_feedback(self, decision_id: str, useful_count: int, noise_count: int) -> None:
        """A dashboard vote tally for one of our decisions. Not recorded: the
        relay lets any room participant vote on any decision id, so the tally
        says nothing trustworthy about this user's warning and must not
        override local git evidence or `hivelane feedback` votes, nor feed
        calibration."""
        return

    # --- explicit feedback (`hivelane feedback`) ----------------------------------

    def feedback(self, ref: str, useful: bool, root: Optional[str] = None) -> dict[str, Any]:
        if root:
            roots = [root_key(root)]
        else:
            roots = list(dict.fromkeys([*self._repos, *(r.root for r in outcomes.all_repos(self.directory))]))
        for key in roots:
            repo = self.repo(key)
            record = repo.find(ref)
            if record is None:
                continue
            outcomes.add_evidence(record, Evidence("feedback", time.time(), useful=useful, source="cli"))
            repo.dirty = True
            self._changed(key)
            sent = False
            conn = self._conns.get(key, (None, ""))[0]
            if record.decision_id and conn is not None:
                from hivelane.protocol import DecisionFeedback

                # Only a random id and a bool: safe in an e2e room too.
                sent = bool(conn._send(DecisionFeedback(decision_id=record.decision_id, useful=useful)))
            return {
                "found": True,
                "id": record.short_id,
                "root": key,
                "file": record.rel,
                "label": outcomes.resolve(record).label,
                "sent_to_room": sent,
            }
        return {"found": False}

    # --- background work ------------------------------------------------------------

    def probe(self, root: Optional[str] = None, now: Optional[float] = None) -> int:
        """Run the git probes (blocking: call from a worker thread)."""
        now = time.time() if now is None else now
        added = 0
        for key in [root_key(root)] if root else list(self._repos):
            repo = self.repo(key)
            if not repo.open_records(now):
                continue
            try:
                found = outcome_git.probe(Path(key), repo, now)
            except Exception as exc:  # noqa: BLE001 - fail open
                self._complain("probing git", exc)
                continue
            count = outcome_git.attach(found)
            if count:
                repo.dirty = True
                self._calibrators.pop(key, None)
            added += count
        return added

    def ledger(self, root: str, now: Optional[float] = None) -> dict[str, Any]:
        counts = outcomes.ledger(self.repo(root).records, now)
        counts["calibration"] = self.settings(root).calibration
        return counts

    def send_ledgers(self, now: Optional[float] = None) -> int:
        """Send each repo's ledger to its room when it changed. Never in an
        e2e room, nor with share_ledger = false."""
        from hivelane.protocol import LedgerCounts, OutcomeLedger

        now = time.time() if now is None else now
        sent = 0
        for root, (conn, repo_id) in list(self._conns.items()):
            if getattr(conn, "e2e_key", None) is not None or getattr(conn, "e2e_required", False):
                continue
            if not getattr(conn, "live", False) or not self.settings(root).share_ledger:
                continue
            counts = self.ledger(root, now)
            body = json.dumps(counts, sort_keys=True)
            last = self._ledger_sent.get(root)
            if last is not None and (
                now - last[1] < LEDGER_MIN_INTERVAL or (last[0] == body and now - last[1] < LEDGER_REFRESH)
            ):
                continue
            try:
                message = OutcomeLedger(repo_id=repo_id, counts=LedgerCounts.model_validate(counts))
            except ValueError as exc:
                self._complain("building the ledger", exc)
                continue
            if conn._send(message):
                self._ledger_sent[root] = (body, now)
                sent += 1
        return sent

    async def tick(self) -> None:
        async with self._lock:
            await asyncio.to_thread(self.probe)
            self.send_ledgers()
            await asyncio.to_thread(self.save_all)

    async def run(self) -> None:
        while True:
            await asyncio.sleep(PROBE_INTERVAL)
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - keep the loop alive
                self._complain("the background probe", exc)

    def start(self) -> None:
        if self.enabled and self._task is None:
            self._task = asyncio.create_task(self.run(), name="outcomes")

    async def aclose(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None
        if self._save_handle is not None:
            self._save_handle.cancel()
            self._save_handle = None
        await asyncio.to_thread(self.save_all)

    async def probe_now(self, root: str) -> dict[str, Any]:
        """For the git hooks: probe one repo right away."""
        if not self.enabled:
            return {"enabled": False, "added": 0}
        async with self._lock:
            added = await asyncio.to_thread(self.probe, root)
            await asyncio.to_thread(self.save_all)
        return {"enabled": True, "added": added}
