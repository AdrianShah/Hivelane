"""Autopilot: what an agent does next when it finishes its turn.

An agent's stop hook asks the daemon (a `turn_end` event), and the answer either
lets it stop or hands it the next task of the team's plan:

1. This chat holds an unfinished task: remind it once, then let it stop.
2. A task is ready and allowed: claim it and hand it over.
3. Tasks wait for other work to land: wait as long as the hook can, then let the
   agent stop and tell the person.
4. Nothing is left: let it stop and say so.

This is where text a teammate wrote may direct your agent with nobody watching,
so `_allowed` is a security boundary. A task is handed over only when this
person turned autopilot on for this room on this machine, the brief is live and
is the one they approved, and either they approved this task's exact content
(hivelane/plan_digest.py) or its author is bound to a stable identity and is
someone they trust `full` (hivelane/trust.py). Tasks from dashboards and imports
always need the approved content. The relay is not believed about what was
approved: the digest is computed here, from the opened task, before the claim
and again from the copy the claim returned, and that copy is the one shown.

Handing a task over never approves anything the agent then wants to do. Every
error, refusal or timeout means the agent stops as it would without us, and a
claim that did not reach the agent is given back.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib
import logging
import re
import time
import weakref
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Iterable, Mapping, Optional

from hivelane import autopilot_text as words
from hivelane import desktop
from hivelane.events import EventAck, NormalizedEvent
from hivelane.plan_digest import brief_digest, task_digest
from hivelane.trust import TrustStore, member_name

if TYPE_CHECKING:
    from hivelane.daemon import Daemon
    from hivelane.room_connection import RepoBinding, RoomConnection

log = logging.getLogger("hivelane.autopilot")

# Kept back from the event's `hold` for the claim and its answer. Also all the
# time there is when the hook cannot wait: it allows 5 seconds more than `hold`
# before it gives up (hivelane/hook_fast.py), and a task must not be handed to a
# hook that has gone.
ANSWER_SECONDS = 4.0
MAX_HOLD_SECONDS = 600.0
POLL_SECONDS = 5.0
# Not worth starting a claim, or another wait, with less time than this left.
CLAIM_SECONDS = 1.0
# How long the landing instructions may take (they can ask GitHub).
LANDING_SECONDS = 2.5
# How long a chat that died keeps its task from everyone else. The agent's
# events renew it (note_activity): its edits go out under its lane's name, and
# the relay renews a claim only for the claimer's own.
LEASE_SECONDS = 1800.0
RENEW_SECONDS = 600.0
# A task handed to a chat that shows no sign of life for this long never got
# there: some agents drop a hook's answer when the person interrupts, and we are
# not told.
UNHEARD_SECONDS = 300.0
# Tasks tried in one pass when others keep getting there first.
MAX_ATTEMPTS = 6
# Tasks in a row that a chat gave back or let lapse.
MAX_FAILURES = 2
# The same hook installed twice (user and project settings) asks twice.
DUPLICATE_SECONDS = 3.0
# The same notification is not repeated within this time.
NOTICE_SECONDS = 600.0
MAX_CHATS = 512
MAX_NOTICES = 256

# Task ids end up in commands the agent is told to run.
_TASK_ID = re.compile(r"T[0-9]{1,9}")
_CLOSED = ("done", "cancelled")

Task = Mapping[str, Any]


def claim_tag(agent: str, session_id: str) -> str:
    """The opaque name of one chat on a claim."""
    return hashlib.sha256(f"{agent}:{session_id}".encode("utf-8", "replace")).hexdigest()[:16]


def is_ready(task: Task, by_id: Mapping[str, Task]) -> bool:
    """Open, started, and everything it depends on is available. A dependency
    the relay no longer lists was closed long ago (server/tasks.py)."""
    if task.get("status") != "open" or task.get("draft"):
        return False
    for dep in task.get("depends_on") or []:
        other = by_id.get(str(dep))
        if other is None or other.get("status") == "cancelled":
            continue
        if other.get("status") != "done" or (other.get("landing") and not other.get("landed")):
            return False
    return True


@dataclass(eq=False)
class Chat:
    """One agent session, for as long as the daemon runs."""

    agent: str
    session_id: str
    tag: str
    # Prompts a person typed so far; a turn that began before the latest one
    # is over, whatever its hook is still waiting for.
    prompts: int = 0
    # A person has typed since the last turn ended, and when they last did.
    prompted: bool = False
    prompted_at: float = float("-inf")
    # The prompt count of the turn being answered now (None: none is).
    answering: Optional[int] = None
    # When something to do was last handed out.
    answered_at: float = float("-inf")
    # This run: tasks taken since the person last had a word.
    started: Optional[float] = None
    taken: int = 0
    failures: int = 0
    # The (id, creation time) of the task last handed over, until we know how
    # it ended.
    last: Optional[tuple[str, str]] = None
    # The claim to keep alive while the agent works on it, and when its lease
    # last began.
    claim: Optional["Claim"] = None
    renewed_at: float = 0.0
    # The chat has done anything at all since that claim.
    heard: bool = False
    # What this chat has had its go at (Autopilot._marks).
    handed: set[tuple[str, ...]] = field(default_factory=set)
    reminded: set[tuple[str, str]] = field(default_factory=set)

    def new_run(self) -> None:
        self.started, self.taken, self.failures = None, 0, 0


@dataclass(frozen=True)
class Claim:
    conn: Any
    repo_id: str
    task_id: str


@dataclass
class Sorted:
    """The open tasks of a repo, as one chat sees them."""

    ready: list[Task] = field(default_factory=list)
    waiting: list[Task] = field(default_factory=list)
    unapproved: list[Task] = field(default_factory=list)


class Autopilot:
    """Owned by the daemon (one per process); reached through POST /autopilot."""

    def __init__(self, daemon: "Daemon") -> None:
        self.daemon = daemon
        self.trust = TrustStore()
        self.clock: Callable[[], float] = time.monotonic
        self.sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep
        self.notify: Callable[[str, str], Any] = desktop.notify
        self.later: Callable[[float, Callable[[], None]], Any] = (
            lambda seconds, call: asyncio.get_running_loop().call_later(seconds, call)
        )
        self._approvals: Any = None
        self._chats: OrderedDict[str, Chat] = OrderedDict()
        # One chat at a time looks at a room's list and claims from it, so two
        # chats of one person never go for the same task.
        self._locks: "weakref.WeakKeyDictionary[Any, asyncio.Lock]" = weakref.WeakKeyDictionary()
        self._notices: OrderedDict[tuple[str, ...], float] = OrderedDict()
        # Claims being given back, by (relay, room, task id).
        self._returning: dict[tuple[str, str, str], asyncio.Task[None]] = {}
        self._renewing: set[asyncio.Task[None]] = set()

    # --- approval (hivelane/autopilot_approval.py) -----------------------------------

    @staticmethod
    def _approval_module() -> Any:
        return importlib.import_module("hivelane.autopilot_approval")

    def approvals(self) -> Any:
        """The person's approvals. Raises when there are none to read, which
        everywhere here means: not approved."""
        if self._approvals is None:
            self._approvals = self._approval_module().Approvals()
        return self._approvals

    def _allowed(self, conn: "RoomConnection", task: Task) -> tuple[str, str]:
        """("approved" or "trusted", "") when this task's text may reach the
        agent, else ("", why not). See the module's docstring."""
        if not _TASK_ID.fullmatch(str(task.get("task_id") or "")):
            return "", "invalid"
        if not str(task.get("title") or "").strip():
            # Sealed with a key we do not have.
            return "", "unreadable"
        if self.approvals().task_ok(conn.server, conn.room, task_digest(task)) is True:
            return "approved", ""
        outside = self._approval_module().outside_source(task)
        if outside or task.get("dashboard_tag"):
            return "", str(outside or "dashboard")
        author = str(task.get("created_by") or "")
        bound = task.get("created_bound") is True
        if member_name(author) and self.trust.level(conn.server, conn.room, author, bound) == "full":
            return "trusted", ""
        return "", "unapproved"

    def _closed_gate(self, conn: "RoomConnection") -> str:
        """Why no task may be taken in this room now, or ""."""
        if self.approvals().enabled(conn.server, conn.room) is not True:
            return "off"
        if not conn.live:
            return "offline"
        brief = conn.brief
        if brief is None:
            return "no_brief"
        if brief.state != "live":
            return brief.state
        if self.approvals().brief_ok(conn.server, conn.room, brief_digest(brief.model_dump())) is not True:
            return "brief_changed"
        return ""

    # --- the agent's turn ------------------------------------------------------------

    def note_prompt(self, event: NormalizedEvent) -> None:
        """A chat was prompted: a person doing so starts a new run and ends
        any wait. Some agents report our own text as a prompt; that is
        neither."""
        if event.subagent_id or not event.session_id or event.stop_active:
            return
        prompt = (event.prompt or "").lstrip()
        if not prompt or prompt.startswith(words.PREFIX.strip()):
            return
        chat = self._chats.get(event.session_id)
        if chat is not None:
            chat.prompts += 1
            chat.prompted = True
            chat.prompted_at = self.clock()

    def note_activity(self, event: NormalizedEvent) -> None:
        """An event of a chat, its subagents' included: it is alive, so the
        task it was handed stays its own. Nothing renews a claim on a timer: a
        chat that went quiet lets it lapse, and so does one past its run's
        time limit."""
        if event.kind == "turn_end" or not event.session_id:
            return
        chat = self._chats.get(event.session_id)
        if chat is None or chat.claim is None:
            return
        chat.heard = True
        now = self.clock()
        if now - chat.renewed_at < RENEW_SECONDS:
            return
        try:
            limits = self.approvals().limits(chat.claim.conn.server, chat.claim.conn.room)
            if now - max(chat.started or 0.0, chat.prompted_at) >= limits.max_minutes * 60:
                return
            job = asyncio.get_running_loop().create_task(self._renew(chat, chat.claim))
        except Exception:  # noqa: BLE001 - the event itself must go through
            log.warning("could not renew a claim", exc_info=True)
            return
        chat.renewed_at = now
        self._renewing.add(job)
        job.add_done_callback(self._renewing.discard)

    async def _renew(self, chat: Chat, claim: Claim) -> None:
        answer = await claim.conn.task_request(
            "renew", claim.repo_id, task_id=claim.task_id, lease_seconds=LEASE_SECONDS
        )
        if chat.claim is not claim or answer.get("reason") in ("offline", "timeout", "not_sent", "rate_limited"):
            return
        if not answer.get("ok") or not self._is_ours(claim.conn, answer.get("task") or {}, chat.tag):
            # Finished, handed back or lapsed.
            chat.claim = None

    def _check_heard(self, chat: Chat, claim: Claim, marks: set[tuple[str, ...]]) -> None:
        """Give back a task its chat never reacted to. That was not its go at
        the task, so it may be handed it again."""
        if chat.claim is not claim or chat.heard:
            return
        log.info("task %s got no reaction from its chat; given back", claim.task_id)
        chat.claim, chat.last = None, None
        chat.handed -= marks
        self._give_back(claim.conn, claim.repo_id, claim.task_id, chat.tag)

    async def turn_end(self, event: NormalizedEvent, binding: "RepoBinding") -> EventAck:
        """The agent is about to go idle. An ack with continue_with set keeps
        it working; an empty one lets it stop."""
        if event.subagent_id or not event.session_id:
            return EventAck()
        chat: Optional[Chat] = None
        prompts = 0
        try:
            conn = binding.connection
            if self.approvals().enabled(conn.server, conn.room) is not True:
                return EventAck()
            found = self._chat(event)
            if found.answering == found.prompts or (
                not found.prompted and self.clock() - found.answered_at < DUPLICATE_SECONDS
            ):
                return EventAck()
            chat, prompts = found, found.prompts
            chat.answering = prompts
            hold = max(0.0, min(event.hold or 0.0, MAX_HOLD_SECONDS))
            budget = max(hold, ANSWER_SECONDS)
            # Cancelled when the hook goes away (the person interrupted it): a
            # claim under way is then given back by _claim or _hand_over.
            ack = await asyncio.wait_for(self._next(event, binding, chat, self.clock() + budget), budget)
            if ack.continue_with:
                chat.answered_at = self.clock()
            return ack
        except Exception:  # noqa: BLE001 - whatever went wrong, the agent stops as usual
            log.warning("autopilot let the agent stop after an error", exc_info=True)
            return EventAck()
        finally:
            if chat is not None and chat.answering == prompts:
                chat.answering = None

    def _chat(self, event: NormalizedEvent) -> Chat:
        # By session alone: one agent can run another's hooks as well as its own
        # (Cursor runs Claude Code's), and both then report the same turn.
        chat = self._chats.pop(event.session_id, None) or Chat(
            agent=event.agent, session_id=event.session_id, tag=claim_tag(event.agent, event.session_id)
        )
        self._chats[event.session_id] = chat
        while len(self._chats) > MAX_CHATS:
            self._chats.popitem(last=False)
        return chat

    async def _next(self, event: NormalizedEvent, binding: "RepoBinding", chat: Chat, deadline: float) -> EventAck:
        conn = binding.connection
        prompts = chat.prompts
        if chat.prompted and event.stop_active is False:
            # Both signs of a person: an agent that never says it was told to
            # continue must not get a fresh allowance every turn.
            chat.new_run()
        chat.prompted = False
        gate = self._closed_gate(conn)
        if gate == "paused" and chat.taken:
            return self._stop(conn, "the plan is paused, so your agent stopped.")
        if gate not in ("", "brief_changed"):
            return EventAck()
        repo_id = await conn.repo_id_for_cwd(event.cwd, binding)
        tasks = await self._list(conn, repo_id)
        if tasks is None:
            return EventAck()
        held = self._held(conn, tasks, chat.tag)
        if held:
            return await self._remind(conn, repo_id, chat, held)
        chat.claim = None
        self._settle(chat, tasks)
        if gate:
            return self._stop(conn, "the plan changed since you approved it. Review it with: hivelane autopilot on")
        while True:
            spent = self._brakes(conn, chat)
            if spent:
                return self._stop(conn, spent)
            ack, seen = await self._pick(event, binding, chat, repo_id, prompts, deadline)
            if ack is not None:
                return ack
            left = deadline - ANSWER_SECONDS - self.clock()
            if (seen is not None and not seen.waiting) or left < CLAIM_SECONDS:
                return self._stop_idle(conn, chat, seen)
            await self.sleep(min(POLL_SECONDS, left))
            # A short relay outage is waited out like anything else.
            if chat.prompts != prompts or self._closed_gate(conn) not in ("", "offline"):
                return EventAck()

    def _brakes(self, conn: "RoomConnection", chat: Chat) -> str:
        """Why this run is over, or ""."""
        if chat.failures >= MAX_FAILURES:
            return f"your agent gave up {chat.failures} tasks in a row, so it stopped. Have a look before it goes on."
        limits = self.approvals().limits(conn.server, conn.room)
        if chat.taken >= limits.max_tasks:
            return f"your agent reached its limit of {limits.max_tasks} tasks and stopped. Prompt it to go on."
        if chat.started is not None and self.clock() - chat.started >= limits.max_minutes * 60:
            return f"your agent reached its limit of {limits.max_minutes} minutes and stopped. Prompt it to go on."
        return ""

    async def _remind(self, conn: "RoomConnection", repo_id: str, chat: Chat, held: list[Task]) -> EventAck:
        for task in held:
            key = (str(task["task_id"]), str(task.get("created_at")))
            if key in chat.reminded:
                continue
            await conn.task_request("renew", repo_id, task_id=key[0], lease_seconds=LEASE_SECONDS)
            chat.reminded.add(key)
            chat.claim, chat.renewed_at, chat.heard = Claim(conn, repo_id, key[0]), self.clock(), True
            if chat.started is None:
                chat.started = self.clock()
            # The title may have changed since it was approved.
            title = str(task.get("title") or "") if self._allowed(conn, task)[0] else ""
            return EventAck(continue_with=words.reminder(key[0], title))
        return self._stop(conn, f"your agent stopped with task {held[0]['task_id']} unfinished.")

    @staticmethod
    def _settle(chat: Chat, tasks: Iterable[Task]) -> None:
        """How the last task ended, for the repeated-failure brake. This chat
        no longer holds it: done is a success, open or someone else's a
        failure. A cancelled or forgotten one says nothing about this agent."""
        if chat.last is None:
            return
        for task in tasks:
            if (str(task.get("task_id")), str(task.get("created_at"))) == chat.last:
                if task.get("status") == "done":
                    chat.failures = 0
                elif task.get("status") != "cancelled":
                    chat.failures += 1
        chat.last = None

    # --- choosing and claiming -------------------------------------------------------

    @staticmethod
    async def _list(conn: "RoomConnection", repo_id: str) -> Optional[list[Task]]:
        """The repo's tasks, or None when the relay did not answer."""
        answer = await conn.task_request("list", repo_id, include_closed=True)
        if not answer.get("ok"):
            return None
        return [
            task
            for task in answer.get("tasks") or []
            if task.get("source") != "agent_plan" and task.get("repo_id") in ("", repo_id)
        ]

    @staticmethod
    def _is_ours(conn: "RoomConnection", task: Task, tag: str) -> bool:
        return (
            task.get("status") == "claimed"
            and member_name(str(task.get("claimer") or "")) == member_name(conn.name)
            and task.get("claim_tag") == tag
        )

    def _held(self, conn: "RoomConnection", tasks: Iterable[Task], tag: str) -> list[Task]:
        """What this chat holds. A task claimed by hand has no tag, so nobody
        can tell which chat works on it: it is left alone."""
        return [
            task
            for task in tasks
            if self._is_ours(conn, task, tag)
            and _TASK_ID.fullmatch(str(task.get("task_id") or ""))
            and (conn.server, conn.room, str(task["task_id"])) not in self._returning
        ]

    @staticmethod
    def _marks(conn: "RoomConnection", task: Task) -> set[tuple[str, ...]]:
        """Both the task and its content, since a relay that lost its memory
        numbers its tasks from T1 again."""
        return {
            (conn.server, conn.room, str(task.get("task_id")), str(task.get("created_at"))),
            (conn.server, conn.room, task_digest(task)),
        }

    def _sort(self, conn: "RoomConnection", chat: Chat, tasks: list[Task]) -> Sorted:
        """What this chat could take, best first: suggested for this person,
        then for nobody, then for someone else, oldest first."""
        by_id = {str(task.get("task_id")): task for task in tasks}
        found = Sorted()
        for task in tasks:
            if task.get("status") != "open" or task.get("draft") or self._marks(conn, task) & chat.handed:
                continue
            if not self._allowed(conn, task)[0]:
                found.unapproved.append(task)
            elif is_ready(task, by_id):
                found.ready.append(task)
            else:
                found.waiting.append(task)
        me = member_name(conn.name)

        def rank(task: Task) -> int:
            wanted = member_name(str(task.get("suggested_for") or ""))
            return 0 if wanted == me else 2 if wanted else 1

        found.ready.sort(key=rank)
        return found

    async def _pick(
        self, event: NormalizedEvent, binding: "RepoBinding", chat: Chat, repo_id: str, prompts: int, deadline: float
    ) -> tuple[Optional[EventAck], Optional[Sorted]]:
        """Claim the first task this chat may have. The ack that hands it over
        (None: none was claimed), and what the list looked like."""
        conn = binding.connection
        async with self._locks.setdefault(conn, asyncio.Lock()):
            tasks = await self._list(conn, repo_id)
            if tasks is None:
                return None, None
            seen = self._sort(conn, chat, tasks)
            for task in seen.ready[:MAX_ATTEMPTS]:
                if chat.prompts != prompts or self._closed_gate(conn):
                    return EventAck(), seen
                if deadline - self.clock() < CLAIM_SECONDS:
                    break
                claimed, reason = await self._claim(conn, repo_id, chat, task)
                if reason in ("not_ready", "claimed"):
                    # Someone was faster, or knows better: look again later.
                    seen.waiting.append(task)
                if claimed is None:
                    continue
                ack = await self._hand_over(event, binding, chat, repo_id, task, claimed, tasks, prompts)
                if ack is not None:
                    return ack, seen
            return None, seen

    async def _claim(
        self, conn: "RoomConnection", repo_id: str, chat: Chat, task: Task
    ) -> tuple[Optional[Task], str]:
        task_id = str(task["task_id"])
        try:
            answer = await conn.task_request(
                "claim", repo_id, task_id=task_id, lease_seconds=LEASE_SECONDS, claim_tag=chat.tag
            )
        except BaseException:
            # Cut off while asking: the relay may have said yes.
            self._give_back(conn, repo_id, task_id, chat.tag)
            raise
        if not answer.get("ok"):
            if answer.get("reason") in ("timeout", "offline"):
                self._give_back(conn, repo_id, task_id, chat.tag)
            return None, str(answer.get("reason") or "refused")
        claimed = answer.get("task") or {}
        if claimed.get("task_id") != task_id or not self._is_ours(conn, claimed, chat.tag):
            # The relay renewed a claim that another chat of this person has.
            return None, "claimed"
        return claimed, ""

    async def _hand_over(
        self,
        event: NormalizedEvent,
        binding: "RepoBinding",
        chat: Chat,
        repo_id: str,
        chosen: Task,
        claimed: Task,
        tasks: list[Task],
        prompts: int,
    ) -> Optional[EventAck]:
        """The ack for a task just claimed, or None after giving it back. Only
        `claimed`, the relay's copy after the claim, is checked and shown."""
        conn = binding.connection
        given = False
        try:
            if task_digest(claimed) != task_digest(chosen):
                log.warning("task %s changed while it was being claimed; given back", claimed["task_id"])
                chat.handed |= self._marks(conn, chosen) | self._marks(conn, claimed)
                return None
            landing = await self._landing(event, binding, claimed, tasks)
            # Asked again last, with nothing awaited between this and the ack.
            source, _ = self._allowed(conn, claimed)
            brief = conn.brief
            if not source or brief is None or self._closed_gate(conn) or chat.prompts != prompts:
                return None
            text = words.handover(
                claimed,
                source=source,
                me=conn.name,
                contracts=brief.contracts,
                landing=landing,
            )
            marks = self._marks(conn, claimed)
            claim = Claim(conn, repo_id, str(claimed["task_id"]))
            self.later(UNHEARD_SECONDS, lambda: self._check_heard(chat, claim, marks))
            chat.handed |= marks
            chat.taken += 1
            if chat.started is None:
                chat.started = self.clock()
            chat.last = (str(claimed["task_id"]), str(claimed.get("created_at")))
            chat.claim, chat.renewed_at, chat.heard = claim, self.clock(), False
            given = True
            return EventAck(continue_with=text)
        finally:
            if not given:
                self._give_back(conn, repo_id, str(claimed["task_id"]), chat.tag)

    async def _landing(
        self, event: NormalizedEvent, binding: "RepoBinding", task: Task, tasks: list[Task]
    ) -> str:
        """What to pull first and how the work lands (hivelane/landing.py).
        When that cannot be told, the careful way: a pull request."""
        from hivelane.repos import repo_root

        fallback = words.LANDING_FALLBACK if task.get("landing") else ""
        instructions = getattr(self.daemon.landing, "instructions", None)
        if instructions is None:
            return fallback
        # The instructions quote the titles of the work this builds on. Whoever
        # held such a task could reword it before finishing it, so a title
        # nobody approved is left out, like results and notes.
        conn = binding.connection
        tasks = [t if self._allowed(conn, t)[0] else {**t, "title": ""} for t in tasks]
        try:
            root = binding.root or repo_root(event.cwd)
            text = await asyncio.wait_for(instructions(task, tasks, root), LANDING_SECONDS)
        except Exception:  # noqa: BLE001 - including a timeout
            log.warning("no landing instructions for task %s", task.get("task_id"), exc_info=True)
            return fallback
        return text if isinstance(text, str) else fallback

    def _give_back(self, conn: "RoomConnection", repo_id: str, task_id: str, tag: str) -> None:
        """Release a claim no agent heard about, in the background: the hook
        may be out of time."""
        key = (conn.server, conn.room, task_id)
        if key in self._returning:
            return
        job = asyncio.get_running_loop().create_task(self._release(conn, repo_id, task_id, tag))
        self._returning[key] = job
        job.add_done_callback(lambda _: self._returning.pop(key, None))

    async def _release(self, conn: "RoomConnection", repo_id: str, task_id: str, tag: str) -> None:
        """Release task_id if this chat really holds it: another chat of the
        same person has the same name, and the relay goes by the name. Left to
        its lease when the relay stays away."""
        for attempt in range(3):
            if attempt:
                await self.sleep(POLL_SECONDS)
            try:
                tasks = await self._list(conn, repo_id)
                if tasks is None:
                    continue
                if not any(t.get("task_id") == task_id and self._is_ours(conn, t, tag) for t in tasks):
                    return
                if (await conn.task_request("release", repo_id, task_id=task_id)).get("ok"):
                    return
            except Exception:  # noqa: BLE001 - tried again, then left to the lease
                log.warning("could not give task %s back", task_id, exc_info=True)

    async def idle(self) -> None:
        """Wait until every claim being renewed or given back is settled."""
        while self._returning or self._renewing:
            await asyncio.gather(*self._returning.values(), *self._renewing, return_exceptions=True)
            await asyncio.sleep(0)

    # --- telling the person ----------------------------------------------------------

    def _stop_idle(self, conn: "RoomConnection", chat: Chat, seen: Optional[Sorted]) -> EventAck:
        if seen is None:
            return EventAck()
        waiting, unapproved = len(seen.waiting), len(seen.unapproved)
        if unapproved:
            return self._stop(conn, f"{_count(unapproved)} your approval. Read them with: hivelane autopilot approve")
        if waiting:
            return self._stop(
                conn, f"{_count(waiting)} other work to land, so your agent stopped. Prompt it later to go on."
            )
        # Someone who only asked their agent a question needs no notification.
        return self._stop(conn, "no tasks are left for your agent, so it stopped.", quiet=not chat.taken)

    def _stop(self, conn: "RoomConnection", text: str, quiet: bool = False) -> EventAck:
        """Let the agent stop and tell the person why, on their desktop and in
        the ack's reason. No teammate's words are in it."""
        key = (conn.server, conn.room, text)
        now = self.clock()
        told = self._notices.get(key)
        if not quiet and (told is None or now - told >= NOTICE_SECONDS):
            self._notices[key] = now
            self._notices.move_to_end(key)
            while len(self._notices) > MAX_NOTICES:
                self._notices.popitem(last=False)
            self.notify(f"Hivelane · {conn.room}", text[0].upper() + text[1:])
        return EventAck(reason=f"{words.PREFIX}{text}")

    # --- POST /autopilot ---------------------------------------------------------------

    async def op(self, body: dict[str, Any]) -> dict[str, Any]:
        """One operation: body is the request's JSON, with `cwd` and `op`:
        status, candidates (the open tasks, for a person to read and approve)
        or off. Turning on and approving are not here: they need a person at a
        terminal (hivelane/autopilot_cli.py)."""
        op, cwd = body.get("op"), str(body.get("cwd") or "")
        if op not in ("status", "candidates", "off"):
            return {"ok": False, "reason": "invalid"}
        binding = await self.daemon.binding_for(cwd)
        if binding is None:
            return {"ok": False, "reason": "uncoordinated"}
        conn = binding.connection
        try:
            if op == "off":
                self.approvals().disable(conn.server, conn.room)
                return {"ok": True, "reason": "", "enabled": False, "relay": conn.server, "room": conn.room}
            answer = self._status(conn)
            if op == "candidates":
                tasks = await self._list(conn, await conn.repo_id_for_cwd(cwd, binding))
                if tasks is None:
                    return {**answer, "ok": False, "reason": "offline"}
                answer["tasks"] = self._candidates(conn, tasks)
            return answer
        except Exception as exc:  # noqa: BLE001 - a CLI gets an answer, not a 500
            log.warning("autopilot %s failed", op, exc_info=True)
            return {"ok": False, "reason": "unavailable", "detail": type(exc).__name__}

    def _status(self, conn: "RoomConnection") -> dict[str, Any]:
        limits = self.approvals().limits(conn.server, conn.room)
        brief = conn.brief.model_dump() if conn.brief is not None else None
        now = self.clock()
        return {
            "ok": True,
            "reason": "",
            "relay": conn.server,
            "room": conn.room,
            "me": conn.name,
            "enabled": self.approvals().enabled(conn.server, conn.room) is True,
            # Why nothing is picked up now: off, offline, no_brief, draft,
            # paused or brief_changed; "" when agents do pick work up.
            "blocked": self._closed_gate(conn),
            "limits": {"max_tasks": limits.max_tasks, "max_minutes": limits.max_minutes},
            "brief": brief,
            "brief_digest": brief_digest(brief) if brief is not None else "",
            "chats": [
                {
                    "agent": chat.agent,
                    "session": chat.session_id[:12],
                    "claim_tag": chat.tag,
                    "tasks": chat.taken,
                    "minutes": round((now - chat.started) / 60, 1) if chat.started is not None else 0,
                    "last_task": chat.last[0] if chat.last else "",
                }
                for chat in self._chats.values()
                if chat.taken
            ],
        }

    def _candidates(self, conn: "RoomConnection", tasks: list[Task]) -> list[dict[str, Any]]:
        by_id = {str(task.get("task_id")): task for task in tasks}
        found = []
        for task in tasks:
            if task.get("status") in _CLOSED:
                continue
            allowed, why = self._allowed(conn, task)
            found.append(
                {**task, "digest": task_digest(task), "ready": is_ready(task, by_id), "allowed": allowed, "why": why}
            )
        return found


def _count(number: int) -> str:
    return "1 task waits for" if number == 1 else f"{number} tasks wait for"
