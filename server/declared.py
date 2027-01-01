"""What members said they will work on: prompts and plans.

An intent is the prompt an agent was just given; it counts for a file when it
names it. A plan lists files or symbols and lasts until it expires. Both only
ever warn: they are the last questions the edit decision asks, after every
sign of actual work on the file.

Pure bookkeeping, at most a few per member: no clock of its own, no await.
Whether a member is still connected is the caller's to say.
"""

from __future__ import annotations

import re
from collections import OrderedDict
from collections.abc import Callable, Iterable

try:
    from .activity import trim_per_member
    from .decision import IMPORTS_SYMBOL, FileTouch, symbols_intersect
    from .models import AgentKind, IntentUpdate, PlanConflict, PlanMessage, PlanUpdate
except ImportError:  # Render rootDir=server
    from activity import trim_per_member  # type: ignore[no-redef]
    from decision import IMPORTS_SYMBOL, FileTouch, symbols_intersect  # type: ignore[no-redef]
    from models import (  # type: ignore[no-redef]
        AgentKind,
        IntentUpdate,
        PlanConflict,
        PlanMessage,
        PlanUpdate,
    )

IsActive = Callable[[str], bool]

# How long a declared intent still describes what a peer is doing. Longer than
# the touch window because stating a task precedes editing, but bounded: an
# unbounded intent warns about the same file for the rest of the session.
# Not a room setting: it describes how long a stated task stays current, not
# how close two edits may land.
INTENT_WINDOW_SECONDS = 300.0
# Plans and intents kept per member (one per repo; oldest evicted).
MAX_PLANS_PER_MEMBER = 8
MAX_INTENTS_PER_MEMBER = 8


def plan_symbols_intersect(a: list[str], b: list[str]) -> bool:
    """symbols_intersect for plans, which are not tied to one file: an import
    edit is file-local, so "<imports>" never matches across plans or files."""
    return symbols_intersect(
        [s for s in a if s != IMPORTS_SYMBOL], [s for s in b if s != IMPORTS_SYMBOL]
    )


_MENTION_CACHE: OrderedDict[tuple[str, ...], re.Pattern[str]] = OrderedDict()


def _mention_pattern(needles: tuple[str, ...]) -> re.Pattern[str]:
    """A regex matching any needle as a whole word (or path segment)."""
    pattern = _MENTION_CACHE.get(needles)
    if pattern is None:
        alternatives = "|".join(re.escape(needle) for needle in needles)
        pattern = re.compile(rf"(?<![a-z0-9_])(?:{alternatives})(?![a-z0-9_])")
        _MENTION_CACHE[needles] = pattern
        while len(_MENTION_CACHE) > 1024:
            _MENTION_CACHE.popitem(last=False)
    return pattern


class DeclaredWork:
    """One room's current intents and plans."""

    def __init__(self) -> None:
        # Last declared intent per (user, repo) (for spectator catch-up and
        # the edit-check escalation heuristic). Per repo: a daemon serves
        # several sessions and repos, and one repo's intent must not erase
        # another's.
        self._latest_intents: dict[tuple[str, str], IntentUpdate] = {}
        # Latest declared plan per (member, repo), for the same reason.
        self._plans: dict[tuple[str, str], PlanUpdate] = {}

    def forget_member(self, user_id: str) -> None:
        for store in (self._latest_intents, self._plans):
            for key in [k for k in store if k[0] == user_id]:
                del store[key]

    # --- intents ---------------------------------------------------------------

    def record_intent(
        self,
        user_id: str,
        prompt: str,
        timestamp: float,
        agent: AgentKind,
        repo_id: str,
        e2e: str,
    ) -> IntentUpdate:
        """Store the user's latest intent and return it as the broadcast record.

        repo_id is kept with the intent so a prompt naming main.py only warns
        peers working in the same repository.
        """
        update = IntentUpdate(
            user_id=user_id,
            agent=agent,
            prompt=prompt,
            timestamp=timestamp,
            repo_id=repo_id,
            e2e=e2e,
        )
        key = (user_id, repo_id)
        self._latest_intents.pop(key, None)
        self._latest_intents[key] = update
        trim_per_member(self._latest_intents, user_id, MAX_INTENTS_PER_MEMBER)
        return update

    def latest_intents(self) -> list[IntentUpdate]:
        return list(self._latest_intents.values())

    def intent_mentions(
        self, file_path: str, user_id: str, now: float, repo_id: str, is_active: IsActive
    ) -> list[FileTouch]:
        """Active peers whose recent declared intent names this file, newest first.

        Matching on the bare stem as well as the basename catches prompts that
        talk about the module rather than the file ("refactor the Room
        broadcast" vs server/room.py). Stems under 3 characters are skipped
        because they match almost any sentence. Only intents declared in the
        same repo count: "fix main.py" in one project says nothing about
        main.py in another.
        """
        basename = file_path.rsplit("/", 1)[-1].lower()
        stem = basename.rsplit(".", 1)[0]
        needles = [basename]
        if len(stem) >= 3:
            needles.append(stem)
        # Whole words only: the stem "app" must not match "happy" or
        # "mapping", nor "form" match "format".
        pattern = _mention_pattern(tuple(needles))

        matches: list[FileTouch] = []
        for (other_id, _repo), intent in self._latest_intents.items():
            if other_id == user_id or not is_active(other_id):
                continue
            if intent.repo_id != repo_id:
                continue
            if now - intent.timestamp > INTENT_WINDOW_SECONDS:
                continue
            if not pattern.search(intent.prompt.lower()):
                continue
            matches.append(
                FileTouch(
                    user_id=other_id,
                    file_path=file_path,
                    diff="",
                    prompt=intent.prompt,
                    timestamp=intent.timestamp,
                    agent=intent.agent,
                    repo_id=intent.repo_id,
                    kind="intent",
                    e2e=intent.e2e,
                )
            )
        matches.sort(key=lambda touch: touch.timestamp, reverse=True)
        return matches

    # --- plans -----------------------------------------------------------------

    def record_plan(
        self, message: PlanMessage, now: float, agent: AgentKind
    ) -> PlanUpdate:
        """Store message as its sender's current plan, replacing any earlier one."""
        update = PlanUpdate(
            user_id=message.user_id,
            agent=agent,
            summary=message.summary,
            files=list(message.files),
            symbols=list(message.symbols),
            repo_id=message.repo_id,
            branch=message.branch,
            timestamp=now,
            expires_at=now + message.ttl_seconds,
            e2e=message.e2e,
        )
        key = (message.user_id, message.repo_id)
        self._plans.pop(key, None)
        self._plans[key] = update
        trim_per_member(self._plans, message.user_id, MAX_PLANS_PER_MEMBER)
        return update

    def active_in(
        self, repo_id: str, now: float, is_active: IsActive, exclude: str = ""
    ) -> list[PlanUpdate]:
        """Connected members' unexpired plans in one repo, but for exclude's."""
        return [
            plan
            for (other_id, _repo), plan in self._plans.items()
            if other_id != exclude
            and is_active(other_id)
            and plan.repo_id == repo_id
            and plan.expires_at > now
        ]

    def active_plans(self, now: float, is_active: IsActive) -> list[PlanUpdate]:
        """Unexpired plans of connected members (spectator catch-up)."""
        return [
            plan
            for (user_id, _repo), plan in self._plans.items()
            if plan.expires_at > now and is_active(user_id)
        ]

    def plan_mentions(
        self,
        file_path: str,
        user_id: str,
        now: float,
        repo_id: str,
        symbols: list[str],
        is_active: IsActive,
    ) -> list[FileTouch]:
        """Active peers whose plan names this file, or (for a plan that names
        no files) a requested symbol. A plan's symbols belong to its files:
        `main` in a plan for api/server.py says nothing about cli/tool.py."""
        matches: list[FileTouch] = []
        for plan in self.active_in(repo_id, now, is_active, exclude=user_id):
            if plan.files:
                if file_path not in plan.files:
                    continue
            elif not plan_symbols_intersect(symbols, plan.symbols):
                continue
            matches.append(
                FileTouch(
                    user_id=plan.user_id,
                    file_path=file_path,
                    diff="",
                    prompt=plan.summary or None,
                    timestamp=plan.timestamp,
                    agent=plan.agent,
                    repo_id=plan.repo_id,
                    symbols=list(plan.symbols),
                    branch=plan.branch,
                    kind="planned",
                    e2e=plan.e2e,
                )
            )
        matches.sort(key=lambda touch: touch.timestamp, reverse=True)
        return matches

    def plan_conflicts(
        self,
        plan: PlanUpdate,
        now: float,
        touches: Iterable[FileTouch],
        warn_window: float,
        is_active: IsActive,
    ) -> list[PlanConflict]:
        """Other members' active plans and recent edits this plan collides with,
        by file, or by symbol where one side names no files (symbols are only
        meaningful within the files they belong to). One entry per (file,
        user, kind), newest first. touches: what the room keeps of the plan's
        repo, whoever made it and however old."""
        conflicts: dict[tuple[str, str, str], PlanConflict] = {}
        planned_files = set(plan.files)
        for other in self.active_in(plan.repo_id, now, is_active, exclude=plan.user_id):
            shared = [f for f in other.files if f in planned_files]
            if (
                not shared
                and (not planned_files or not other.files)
                and plan_symbols_intersect(plan.symbols, other.symbols)
            ):
                shared = list(other.files[:1]) or list(plan.files[:1]) or [""]
            for file_path in shared:
                conflicts.setdefault(
                    (file_path, other.user_id, "planned"),
                    PlanConflict(
                        file_path=file_path,
                        user_id=other.user_id,
                        agent=other.agent,
                        kind="planned",
                        summary=other.summary,
                        seconds_ago=max(0.0, now - other.timestamp),
                        e2e=other.e2e,
                    ),
                )
        for touch in touches:
            if touch.user_id == plan.user_id:
                continue
            if not is_active(touch.user_id) or now - touch.timestamp > warn_window:
                continue
            if planned_files:
                if touch.file_path not in planned_files:
                    continue
            elif not plan_symbols_intersect(plan.symbols, touch.symbols):
                continue
            conflicts.setdefault(
                (touch.file_path, touch.user_id, "edited"),
                PlanConflict(
                    file_path=touch.file_path,
                    user_id=touch.user_id,
                    agent=touch.agent,
                    kind="edited",
                    summary=touch.prompt or "",
                    seconds_ago=max(0.0, now - touch.timestamp),
                    e2e=touch.e2e,
                ),
            )
        return sorted(conflicts.values(), key=lambda conflict: conflict.seconds_ago)
