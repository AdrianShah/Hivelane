"""An agent's own plan, mirrored as room tasks.

When a coding agent writes a step plan (Claude Code's TodoWrite or its
TaskCreate / TaskUpdate tools, Codex's update_plan), its adapter sends a
`plan` event carrying the steps. The daemon hands them to PlanTasks, which
keeps one room task per step, claimed by the person (the repo connection's
main name) and marked source "agent_plan" with the agent's lane:

    new step             -> task created and claimed at once
    pending              -> claimed, not active (reserves nothing)
    in_progress          -> active: it reserves its files
    completed            -> done
    removed from a list  -> cancelled

While a step is in progress, every file the agent edits is attached to its
task, so the reservation grows with the work. A plan is keyed by the agent
session (agent, session id, subagent id): a re-sent list updates the tasks
it made instead of adding new ones. Steps are matched by the agent's own id
when it has one, then by their text, then by their place in the list (a
step reworded in place keeps its task).

Nothing here runs on the hook's path: submit() and note_edit() only record
what the agent wants and wake a worker task, which talks to the relay
(RoomConnection.task_request, sealed in e2e rooms like every task request)
at its own pace. What finds no relay is sent when the connection is back
(joined()).

Which task belongs to which step outlives the daemon: PlanMemory
(hivelane/plan_memory.py) keeps the task ids on disk, and the next daemon
picks a plan up when its session sends (part of) it again. The room's task
list alone cannot answer that. It does not say which session made a task, two
sessions of one person can have steps with the same text, and lanes are
handed out anew after a restart; a tag for the session would tell the relay
more than it knows today. What the list does have is everything else, so the
file holds only ids and digests, and the title, files and state of a task are
read back from the relay.

An id is trusted for one relay connection. After a new one (this daemon or
the relay may have restarted, and a new room counts from T1 again) the list is
read once, and a task counts as ours only if it was also made at the moment
the relay told us then. A step whose task is gone gets a new one; a task a
teammate has claimed since is theirs, and is left alone.
"""

from __future__ import annotations

import asyncio
import logging
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Optional, Protocol

from hivelane.plan_memory import PlanIdentity, PlanMemory, SavedStep

log = logging.getLogger("hivelane.plan_tasks")

# Plans worked on at once (the oldest is dropped; if its session goes on after
# all, it is picked up again as after a restart).
MAX_PLANS = 64
# Steps per plan; the relay holds 200 open tasks per room in all.
MAX_STEPS = 30
# Files attached to one step (the relay keeps 50 per task).
MAX_STEP_FILES = 50
# A step that is not the active one is held this long between updates (the
# relay's maximum), so a long plan's later steps do not lapse to open...
IDLE_LEASE_SECONDS = 8 * 3600.0
# ...while the active step, which reserves files, lapses like any claim
# unless the agent keeps working (its edits renew it on the relay).
ACTIVE_LEASE_SECONDS = 1800.0
# A daemon that has just started is often still joining the room when the
# agent sends its list again: tasks made earlier wait this long for the link.
LINK_WAIT_SECONDS = 60.0
LINK_POLL_SECONDS = 0.25
# On shutdown, how long the request in flight may take to come back.
CLOSE_GRACE_SECONDS = 2.0
# Answers that mean the relay may not have heard the request at all.
NO_LINK = ("offline", "not_sent")

OPEN = ("pending", "in_progress")
PlanKey = tuple[str, str, str]


class TaskSender(Protocol):
    name: str
    server: str
    room: str
    # When the current relay connection began; None while there is none.
    connected_since: Optional[float]

    async def task_request(self, op: str, repo_id: str, **fields: Any) -> dict[str, Any]:
        """Send one task frame to the room and return the relay's reply."""
        raise NotImplementedError


@dataclass(eq=False)
class Step:
    title: str
    status: str
    agent_id: str = ""
    files: list[str] = field(default_factory=list)
    # Digests of the title and id, for a step remembered from before a
    # restart, whose text we do not know until the agent or the relay says it.
    title_digest: str = ""
    id_digest: str = ""
    # What the relay has (task_id None: not created yet).
    task_id: Optional[str] = None
    created_at: float = 0.0
    synced: Optional[tuple[str, tuple[str, ...], bool]] = None
    closed: bool = False
    # The relay refused to create it (room list full), or a teammate took its
    # task over: not created until the step changes.
    refused: bool = False


@dataclass(eq=False)
class Plan:
    conn: TaskSender
    repo_id: str
    lane: str
    identity: PlanIdentity
    steps: list[Step] = field(default_factory=list)
    dirty: bool = False
    # Something could not be sent for want of a relay: joined() tries again.
    unsent: bool = False
    worker: Optional[asyncio.Task[None]] = None
    # The relay connection (its connected_since) the task ids were checked on.
    link: Optional[float] = None
    # What PlanMemory holds.
    saved: tuple[SavedStep, ...] = ()

    def titled(self, step: Step, title: str) -> bool:
        return self._same(title, step.title, step.title_digest)

    def numbered(self, step: Step, agent_id: str) -> bool:
        return self._same(agent_id, step.agent_id, step.id_digest)

    def _same(self, text: str, known: str, digest: str) -> bool:
        return bool(text) and (text == known or (bool(digest) and digest == self.identity.digest(text)))

    def to_save(self) -> tuple[SavedStep, ...]:
        digest = self.identity.digest
        return tuple(
            SavedStep(
                task_id=step.task_id,
                created_at=step.created_at,
                status=step.status,
                closed=step.closed,
                title=step.title_digest or digest(step.title),
                agent_id=step.id_digest or digest(step.agent_id),
            )
            for step in self.steps
            if step.task_id
        )


def _merge_full(plan: Plan, incoming: list[dict[str, str]]) -> None:
    """A whole list: match each step to one we have, the rest are new, and
    the ones it no longer lists are removed."""
    live = [s for s in plan.steps if s.status != "removed"]
    gone = [s for s in plan.steps if s.status == "removed" and not s.closed and s.task_id]
    unmatched = list(live)
    pairs: list[tuple[dict[str, str], Optional[Step]]] = []
    for item in incoming:
        found = None
        if item.get("id"):
            found = next((s for s in unmatched if plan.numbered(s, item["id"])), None)
        if found is None:
            found = next((s for s in unmatched if plan.titled(s, item["content"])), None)
        if found is not None:
            unmatched.remove(found)
        pairs.append((item, found))
    # Reworded in place: the step at the same position keeps its task.
    for index, (item, found) in enumerate(pairs):
        if found is None and index < len(live) and live[index] in unmatched:
            unmatched.remove(live[index])
            pairs[index] = (item, live[index])
    steps: list[Step] = []
    for item, found in pairs:
        status = item.get("status") or "pending"
        if found is None:
            steps.append(Step(title=item["content"], status=status, agent_id=item.get("id", "")))
        else:
            _change(found, item["content"], status)
            if item.get("id"):
                found.agent_id, found.id_digest = item["id"], ""
            steps.append(found)
    for step in unmatched:
        step.status = "removed"
    plan.steps = steps + unmatched + gone


def _merge_partial(plan: Plan, incoming: list[dict[str, str]]) -> None:
    """Single steps by the agent's id: a new one is appended, a known one
    changes its text and/or status ("" status: as it was)."""
    for item in incoming:
        ident = item.get("id", "")
        found = next((s for s in plan.steps if ident and plan.numbered(s, ident)), None)
        if found is None:
            if item["content"] and item.get("status") != "removed":
                plan.steps.append(Step(title=item["content"], status=item.get("status") or "pending", agent_id=ident))
            continue
        _change(found, item["content"] or found.title, item.get("status") or found.status)


def _compare(step: Step, task: Optional[dict[str, Any]]) -> None:
    """Bring a step in line with what the relay has under its task id."""
    if task is None or task.get("created_at") != step.created_at:
        # Gone, or the id is another task's now: made again, if still listed.
        step.task_id, step.synced = None, None
        return
    if task.get("claimer") not in (None, task.get("created_by")):
        # A teammate took it over: not ours to change or cancel any more, nor
        # to add a second time until the agent gets on with it itself.
        step.task_id, step.synced, step.refused = None, None, True
        return
    files = list(task.get("files") or [])
    step.title = step.title or str(task.get("title") or "")
    step.files = list(dict.fromkeys([*files, *step.files]))[:MAX_STEP_FILES]
    step.closed = task.get("status") in ("done", "cancelled")
    # Open: its lease lapsed, so there is a claim to take back.
    held = task.get("status") == "claimed"
    step.synced = (str(task.get("title") or ""), tuple(files), bool(task.get("active"))) if held else None


def _change(step: Step, title: str, status: str) -> None:
    if (title, status) != (step.title, step.status):
        step.refused = False
    if title:
        step.title, step.title_digest = title, ""
    if step.closed and status in OPEN:
        # Finished, then back on the list: a closed task cannot reopen, so
        # the step gets a new one.
        step.task_id, step.synced, step.closed, step.files = None, None, False, []
    step.status = status


class PlanTasks:
    def __init__(self, memory: Optional[PlanMemory] = None) -> None:
        """memory: where plans outlive the daemon; None: they do not."""
        self._plans: OrderedDict[tuple[int, PlanKey], Plan] = OrderedDict()
        self._memory = memory
        self._closing = False

    # --- what the hooks report (never awaits) ----------------------------------

    def submit(
        self,
        conn: TaskSender,
        key: PlanKey,
        repo_id: str,
        lane: str,
        steps: list[dict[str, str]],
        partial: bool = False,
    ) -> None:
        """The agent wrote (part of) its plan."""
        index = (id(conn), key)
        plan = self._plans.get(index)
        if plan is None:
            identity = PlanIdentity(conn.server, conn.room, conn.name, repo_id, key)
            plan = Plan(conn=conn, repo_id=repo_id, lane=lane, identity=identity)
            self._recall(plan)
            self._plans[index] = plan
            while len(self._plans) > MAX_PLANS:
                self._plans.popitem(last=False)
        else:
            self._plans.move_to_end(index)
        plan.lane = lane or plan.lane
        clean = [s for s in steps if isinstance(s, dict) and isinstance(s.get("content", ""), str)]
        (_merge_partial if partial else _merge_full)(plan, clean)
        # Steps beyond the cap are never created (the agent's list is still
        # its own); removed ones stay until their task is cancelled.
        kept: list[Step] = []
        count = 0
        for step in plan.steps:
            if step.status == "removed":
                if step.task_id and not step.closed:
                    kept.append(step)
                continue
            count += 1
            if count <= MAX_STEPS:
                kept.append(step)
        plan.steps = kept
        self._wake(plan)

    def note_edit(self, conn: TaskSender, key: PlanKey, rel: str) -> None:
        """The agent edited rel: attach it to the step it is on, if any
        (a subagent's edit counts for its parent's step)."""
        plan = self._plans.get((id(conn), key))
        if plan is None or not any(s.status == "in_progress" for s in plan.steps):
            plan = self._plans.get((id(conn), (key[0], key[1], "")))
        if plan is None:
            return
        step = next((s for s in plan.steps if s.status == "in_progress"), None)
        if step is None or rel in step.files or len(step.files) >= MAX_STEP_FILES:
            return
        step.files.append(rel)
        self._wake(plan)

    def joined(self, conn: TaskSender) -> None:
        """The relay admitted conn (again): send what waited for that. Only
        that: a plan that missed nothing may be of an agent long gone, whose
        tasks a relay that restarted should not get again."""
        for plan in list(self._plans.values()):
            if plan.conn is conn and plan.unsent:
                self._wake(plan)

    # --- for tests and status ----------------------------------------------------

    def plan(self, conn: TaskSender, key: PlanKey) -> Optional[Plan]:
        return self._plans.get((id(conn), key))

    async def idle(self) -> None:
        """Wait until every worker has caught up."""
        while True:
            running = [p.worker for p in self._plans.values() if p.worker is not None and not p.worker.done()]
            if not running:
                return
            await asyncio.gather(*running, return_exceptions=True)

    async def aclose(self) -> None:
        """Stop, before the connections close. The request in flight may come
        back first: a task made but not remembered would be made again."""
        self._closing = True
        running = [p.worker for p in self._plans.values() if p.worker is not None and not p.worker.done()]
        if running:
            _, late = await asyncio.wait(running, timeout=CLOSE_GRACE_SECONDS)
            for worker in late:
                worker.cancel()

    # --- across a restart ------------------------------------------------------------

    def _recall(self, plan: Plan) -> None:
        """The steps an earlier daemon made tasks for. Their text and files are
        the relay's to say (_verify)."""
        if self._memory is None:
            return
        plan.saved = self._memory.recall(plan.identity.name)
        plan.steps = [
            Step(
                title="",
                status=s.status,
                title_digest=s.title,
                id_digest=s.agent_id,
                task_id=s.task_id,
                created_at=s.created_at,
                closed=s.closed,
            )
            for s in plan.saved
        ]

    async def _remember(self, plan: Plan) -> None:
        if self._memory is None:
            return
        steps = plan.to_save()
        if steps != plan.saved:
            plan.saved = steps
            await self._memory.remember(plan.identity.name, steps)

    async def _verify(self, plan: Plan) -> bool:
        """Whether the plan's task ids may be used on the connection there is
        now. On a new one, look first at what they name there."""
        waited = 0.0
        while any(s.task_id and not s.closed for s in plan.steps):
            link = plan.conn.connected_since
            if link is None:
                if self._closing or waited >= LINK_WAIT_SECONDS:
                    plan.unsent = True
                    return False
                await asyncio.sleep(LINK_POLL_SECONDS)
                waited += LINK_POLL_SECONDS
                continue
            if plan.link == link:
                return True
            reply = await self._request(plan, "list", include_closed=True)
            if not reply.get("ok"):
                return False
            tasks = {str(t.get("task_id")): t for t in reply.get("tasks") or []}
            for step in plan.steps:
                if step.task_id and not step.closed:
                    _compare(step, tasks.get(step.task_id))
                    # Steps already passed in this round may need a new task.
                    plan.dirty = plan.dirty or step.task_id is None
            plan.link = link
            return True
        plan.link = plan.conn.connected_since
        return True

    # --- the worker ----------------------------------------------------------------

    def _wake(self, plan: Plan) -> None:
        plan.dirty = True
        if self._closing:
            return
        if plan.worker is None or plan.worker.done():
            try:
                plan.worker = asyncio.get_running_loop().create_task(self._run(plan))
            except RuntimeError:  # no loop (a sync caller in a test): nothing to send on
                plan.worker = None

    async def _run(self, plan: Plan) -> None:
        while plan.dirty:
            plan.dirty = plan.unsent = False
            if not await self._round(plan):
                break
        await self._remember(plan)

    async def _round(self, plan: Plan) -> bool:
        """Bring every step up to date. False: stopped before the end."""
        for step in list(plan.steps):
            if self._closing:
                return False
            try:
                if not await self._verify(plan):
                    return False  # no relay to ask: joined() or the plan's next change tries again
                await self._sync(plan, step)
            except Exception:  # noqa: BLE001 - one bad step must not stop the plan
                log.exception("plan step sync failed")
            await self._remember(plan)
        plan.steps = [s for s in plan.steps if not (s.status == "removed" and (s.closed or not s.task_id))]
        return True

    async def _request(self, plan: Plan, op: str, **fields: Any) -> dict[str, Any]:
        reply = await plan.conn.task_request(op, plan.repo_id, **fields)
        plan.unsent = plan.unsent or reply.get("reason") in NO_LINK
        return reply

    async def _sync(self, plan: Plan, step: Step) -> None:
        active = step.status == "in_progress"
        lease = ACTIVE_LEASE_SECONDS if active else IDLE_LEASE_SECONDS
        state = (step.title, tuple(step.files), active)
        if step.task_id is None:
            if step.status == "removed" or step.refused or not step.title:
                return  # (no title: known only by its digest, and its task is gone)
            reply = await self._request(
                plan,
                "create",
                title=step.title,
                files=list(step.files),
                claim=True,
                source="agent_plan",
                lane=plan.lane,
                active=active,
                lease_seconds=lease,
            )
            if not reply.get("ok"):
                step.refused = reply.get("reason") in ("limit", "invalid")
                return
            task = reply.get("task") or {}
            step.task_id = str(task.get("task_id") or "") or None
            step.created_at = float(task.get("created_at") or 0.0)
            step.synced = state
            if step.task_id and step.status == "completed":
                await self._finish(plan, step)
            return
        if step.closed:
            return
        if step.status == "removed":
            reply = await self._request(plan, "cancel", task_id=step.task_id)
            step.closed = reply.get("ok") or reply.get("reason") in ("closed", "not_found", "not_owner")
            return
        if step.status == "completed":
            await self._finish(plan, step)
            return
        if step.synced == state or not step.title:
            return  # (no title: the relay's copy did not open, so it cannot be rewritten)
        if step.synced is None or (active and not step.synced[2]):
            # Becoming the active step, or found open again after a restart:
            # take the claim back if its lease lapsed.
            reply = await self._request(plan, "claim", task_id=step.task_id, lease_seconds=lease)
            if reply.get("reason") == "not_found":
                step.task_id, step.synced = None, None
                await self._sync(plan, step)
                return
        reply = await self._request(
            plan,
            "update",
            task_id=step.task_id,
            title=step.title,
            files=list(step.files),
            active=active,
            lease_seconds=lease,
        )
        if reply.get("ok"):
            step.synced = state
        elif reply.get("reason") == "not_found":
            # The relay forgot it (restarted): make it again.
            step.task_id, step.synced = None, None
            await self._sync(plan, step)
        elif reply.get("reason") in ("closed", "not_owner"):
            step.closed = reply.get("reason") == "closed"
            step.synced = state

    async def _finish(self, plan: Plan, step: Step) -> None:
        reply = await self._request(plan, "done", task_id=step.task_id)
        if reply.get("reason") == "not_claimer":
            # Its lease lapsed: claim it again to close it.
            await self._request(plan, "claim", task_id=step.task_id)
            reply = await self._request(plan, "done", task_id=step.task_id)
        step.closed = bool(reply.get("ok")) or reply.get("reason") in ("closed", "not_found", "claimed", "not_claimer")
