"""Room tasks: a shared task list that members claim under a lease.

A member creates a task (a title, an optional body, the files it covers and
the tasks it depends on). Anyone may claim a *ready* task: open, not a draft,
with every dependency finished (see below). The claim is a lease: it lapses unless renewed,
explicitly or by the claimer's own edits to the task's files (see
Room.queue_edit_check), and a lapsed task is open again. While a task is
claimed its files are *reserved*: another member's edit_check on one of them
is blocked (scope "task", Room.evaluate_edit), unless the claimer is one of
the requester's own names (its daemon's main name or agent lanes).

A task may also reserve whole directories (`areas`), for work whose files do
not exist yet: "api" covers everything under api/. The most specific
reservation of a file decides alone: a task naming the file beats any area,
and an area inside another beats the outer one, so somebody can take one
file or folder out of a teammate's larger area. Of two claims on the very
same area the earlier one holds it; if each blocked the other, neither
could work there.

A disconnect does not release a claim (a daemon reconnects under the same
name); only done, release, cancel or the lease ending does.

Agent-plan tasks (source "agent_plan") are the steps of a coding agent's own
plan, which its daemon creates already claimed and keeps in step with the
agent's todo list (hivelane/plan_tasks.py). They reserve their files only
while `active` (the step the agent is on), and claim-next never offers them.

A task with `landing` set ("push" or "pr") is finished for the tasks that
depend on it only once it has also *landed*: its code is on the shared branch,
so whoever starts next can pull it. The relay cannot see git; the finisher's
daemon (or the creator) says so with `land`. With landing "" done is enough.

A dashboard may create a task and cancel the ones it created (server/task_relay.py
decides who may send what). Its tasks carry a dashboard_tag; the secret key
behind the tag is kept here, never on the Task, and a dashboard's cancel must
present it. A member may cancel or edit a dashboard's task only once it has
claimed it: the name a dashboard gives is the viewer's word, not an identity.

A task with repo_id "" belongs to every repo in the room: it reserves its
files in each, and claim-next offers it in each.

Pure bookkeeping, like file_queue.py: no sockets and no clock of its own.
Room supplies `now` and broadcasts the tasks each call returns.
"""

from __future__ import annotations

import builtins
import hashlib
import hmac
from collections.abc import Iterable, Mapping, Sequence
from typing import NamedTuple, Optional

try:
    from .models import Task, TaskLanding, TaskNote
except ImportError:  # Render rootDir=server
    from models import Task, TaskLanding, TaskNote  # type: ignore[no-redef]

# Open and claimed tasks per room.
MAX_OPEN_TASKS = 200
# Done and cancelled tasks kept for the dashboard, most recent first.
MAX_CLOSED_TASKS = 50
# Notes per task (the oldest are dropped).
MAX_NOTES = 20
# Of the open tasks, how many dashboards may have created: a viewer holding
# only the room code cannot fill the whole list.
MAX_DASHBOARD_OPEN = 50
# Lease bounds (seconds); TaskRequest enforces the same range.
DEFAULT_LEASE_SECONDS = 1800.0
MIN_LEASE_SECONDS = 60.0
MAX_LEASE_SECONDS = 8 * 3600.0
# A lease renewed by the claimer's edits is re-broadcast at most this often,
# so a busy claimer does not turn every edit into a task_update.
RENEW_BROADCAST_SECONDS = 60.0

_CLOSED = ("done", "cancelled")


class TaskError(Exception):
    """An operation refused; `reason` is the task_reply reason."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def normalize_id(raw: str) -> str:
    """'t12', ' T12 ' and '12' all mean T12."""
    text = (raw or "").strip().upper()
    if text.isdigit():
        text = f"T{text}"
    return text


def dashboard_tag(key: str) -> str:
    """The public tag of a dashboard's task key: the first 16 hex digits of
    its SHA-256 (the dashboard computes the same to spot its own tasks)."""
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


def _digest(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def _same_repo(task: Task, repo_id: str) -> bool:
    """task belongs to repo_id (a task without a repo belongs to every one)."""
    return not task.repo_id or task.repo_id == repo_id


class Reservation(NamedTuple):
    """A claimed task reserving a file, and the area it does so through
    ("" when the task names the file itself)."""

    task: Task
    area: str = ""


def _covering_area(
    task: Task, path: str, parents: Mapping[str, int]
) -> Optional[tuple[int, str]]:
    """(rank, area) of the task's area nearest to path, or None; a lower rank
    is more specific. parents: the hashes of path's directories by distance
    (an e2e room, where the path itself says nothing). A clear path is matched
    by prefix instead of being split, so that a very deep one costs nothing."""
    best: Optional[tuple[int, str]] = None
    for area in task.areas:
        if parents:
            if area not in parents:
                continue
            rank = parents[area]
        elif area and path.startswith(area) and path[len(area) : len(area) + 1] == "/":
            rank = -len(area)
        else:
            continue
        if best is None or rank < best[0]:
            best = (rank, area)
    return best


def _by_distance(path: str, area_hashes: Sequence[str]) -> dict[str, int]:
    """area_hashes ranked by distance; empty for a clear path, which is
    matched by what it says and not by what its sender claims about it."""
    if not path.startswith("h:"):
        return {}
    return {token: index for index, token in enumerate(area_hashes)}


def _may_change(task: Task, user_id: str) -> bool:
    """The claimer may; so may the creator, unless a dashboard created it
    (its created_by is a name the viewer typed, which anyone could match)."""
    return user_id == task.claimer or (not task.dashboard_tag and user_id == task.created_by)


def _unlanded(task: Task) -> bool:
    """Done, but its code is not on the shared branch yet."""
    return task.status == "done" and bool(task.landing) and not task.landed


class TaskBoard:
    def __init__(
        self,
        *,
        max_open: int = MAX_OPEN_TASKS,
        max_closed: int = MAX_CLOSED_TASKS,
        max_notes: int = MAX_NOTES,
        max_dashboard_open: int = MAX_DASHBOARD_OPEN,
    ) -> None:
        self.max_open = max_open
        self.max_closed = max_closed
        self.max_notes = max_notes
        self.max_dashboard_open = max_dashboard_open
        # Insertion order is creation order: "oldest ready" is the first match.
        self._tasks: dict[str, Task] = {}
        self._lease_seconds: dict[str, float] = {}
        self._announced_lease: dict[str, float] = {}
        # task_id -> SHA-256 of the key of the dashboard that created it.
        self._dashboard_keys: dict[str, str] = {}
        self._next = 1

    # --- reading -------------------------------------------------------------

    def get(self, task_id: str) -> Task:
        task = self._tasks.get(normalize_id(task_id))
        if task is None:
            raise TaskError("not_found")
        return task

    def all(self) -> list[Task]:
        return list(self._tasks.values())

    def list(self, repo_id: Optional[str] = None, include_closed: bool = False) -> list[Task]:
        return [
            task
            for task in self._tasks.values()
            if (repo_id is None or task.repo_id == repo_id or not task.repo_id)
            and (include_closed or task.status not in _CLOSED)
        ]

    def is_ready(self, task: Task) -> bool:
        """Open, not a draft, and nothing it depends on is still to do or
        still to land. A dependency that is gone (pruned once closed) no
        longer holds anything up: _prune_closed keeps those that should."""
        if task.status != "open" or task.draft:
            return False
        for dep in task.depends_on:
            other = self._tasks.get(dep)
            if other is not None and (other.status not in _CLOSED or _unlanded(other)):
                return False
        return True

    def has_claims(self) -> bool:
        return any(task.status == "claimed" for task in self._tasks.values())

    def reservation_for(
        self,
        repo_id: str,
        path: str,
        requester: str,
        exempt: Iterable[str],
        now: float,
        area_hashes: Sequence[str] = (),
    ) -> Optional[Reservation]:
        """The live claimed task reserving path for someone other than the
        requester (or anyone in exempt), or None. An agent's plan step
        reserves only while it is the active one. area_hashes: the hashes of
        path's directories, nearest first, when path is a hash itself."""
        mine = {requester.lower(), *(name.lower() for name in exempt)}
        parents = _by_distance(path, area_hashes)
        best: Optional[Reservation] = None
        best_rank = (0, 0.0)
        own_file = False
        for task in self._tasks.values():
            if (
                task.status != "claimed"
                or not (task.files or task.areas)
                or not _same_repo(task, repo_id)
                or (task.source == "agent_plan" and not task.active)
                or (task.lease_until or 0) <= now
            ):
                continue
            if path in task.files or path in task.areas:
                if (task.claimer or "").lower() not in mine:
                    return Reservation(task)
                own_file = True
            elif task.areas and not own_file:
                covering = _covering_area(task, path, parents)
                if covering is None:
                    continue
                rank = (covering[0], task.claimed_at or 0.0)
                if best is None or rank < best_rank:
                    best, best_rank = Reservation(task, covering[1]), rank
        if own_file or best is None or (best.task.claimer or "").lower() in mine:
            return None
        return best

    # --- writing -------------------------------------------------------------

    def create(
        self,
        user_id: str,
        now: float,
        *,
        repo_id: str = "",
        title: str = "",
        body: str = "",
        files: Iterable[str] = (),
        areas: Iterable[str] = (),
        depends_on: Iterable[str] = (),
        e2e: str = "",
        claim: bool = False,
        lease_seconds: float = DEFAULT_LEASE_SECONDS,
        source: str = "manual",
        lane: str = "",
        active: bool = False,
        suggested_for: str = "",
        dashboard_key: str = "",
        check: str = "",
        landing: TaskLanding = "",
        claim_tag: str = "",
        created_bound: bool = False,
    ) -> Task:
        """A new task; with claim, claimed by user_id at once (an agent's plan
        step). dashboard_key: a dashboard created it (see the module doc).
        created_bound: the relay vouches for user_id's name (the caller's own
        finding, never something the client said)."""
        if not title.strip() and not e2e:
            raise TaskError("invalid")
        open_tasks = self.list()
        # Finished tasks kept only until they land count too, or a room could
        # hold ten of them for every open task.
        if len(open_tasks) + len(self._awaited()) >= self.max_open:
            raise TaskError("limit")
        if dashboard_key and sum(1 for t in open_tasks if t.dashboard_tag) >= self.max_dashboard_open:
            raise TaskError("limit")
        deps: list[str] = []
        for raw in depends_on:
            dep = normalize_id(raw)
            if dep not in self._tasks:
                raise TaskError("not_found")
            if dep not in deps:
                deps.append(dep)
        task = Task(
            task_id=f"T{self._next}",
            repo_id=repo_id,
            title=title.strip(),
            body=body,
            files=list(dict.fromkeys(f for f in files if f)),
            areas=list(dict.fromkeys(a for a in areas if a)),
            depends_on=deps,
            created_by=user_id,
            created_at=now,
            updated_at=now,
            e2e=e2e,
            source="agent_plan" if source == "agent_plan" else "manual",
            lane=lane,
            active=bool(active and claim),
            suggested_for=suggested_for,
            dashboard_tag=dashboard_tag(dashboard_key) if dashboard_key else "",
            check=check,
            landing=landing,
            created_bound=created_bound and not dashboard_key,
        )
        self._next += 1
        self._tasks[task.task_id] = task
        if dashboard_key:
            self._dashboard_keys[task.task_id] = _digest(dashboard_key)
        if claim:
            self._take(task, user_id, now, lease_seconds, claim_tag)
        return task

    def update(
        self,
        user_id: str,
        now: float,
        *,
        task_id: str,
        title: str = "",
        body: str = "",
        files: Iterable[str] = (),
        areas: Optional[Iterable[str]] = None,
        e2e: str = "",
        active: Optional[bool] = None,
        lease_seconds: float = DEFAULT_LEASE_SECONDS,
        check: str = "",
        landing: TaskLanding = "",
        author_bound: bool = False,
    ) -> Task:
        """Replace what an open or claimed task says (title, body, files and
        check together, as one e2e blob carries them) and, when active is
        given, whether it is the step its claimer is on. The claimer's update
        also renews its lease to lease_seconds.

        areas None and landing "" leave those as they are: a client that does
        not know the field must not drop a reservation it cannot see, or
        unlock the tasks waiting for this one's code.

        author_bound: the relay vouches for user_id's name. created_bound
        says whose words these are, so it does not survive an edit by anyone
        but the creator: a claimer could otherwise rewrite a trusted
        teammate's task and release it."""
        task = self.get(task_id)
        if task.status in _CLOSED:
            raise TaskError("closed")
        if not _may_change(task, user_id):
            raise TaskError("not_owner")
        if not title.strip() and not e2e:
            raise TaskError("invalid")
        task.title = title.strip()
        task.body = body
        task.files = list(dict.fromkeys(f for f in files if f))
        if areas is not None:
            task.areas = list(dict.fromkeys(a for a in areas if a))
        task.e2e = e2e
        task.check = check
        if landing:
            task.landing = landing
        task.created_bound = task.created_bound and author_bound and user_id == task.created_by
        if active is not None:
            task.active = bool(active) and task.status == "claimed"
        if task.status == "claimed" and task.claimer == user_id:
            self._set_lease(task, now, lease_seconds)
        task.updated_at = now
        return task

    def claim(
        self,
        user_id: str,
        now: float,
        *,
        task_id: str = "",
        next_ready: bool = False,
        repo_id: str = "",
        lease_seconds: float = DEFAULT_LEASE_SECONDS,
        claim_tag: str = "",
    ) -> Task:
        """Take a ready task, or renew one user_id already holds. claim_tag
        says which of its chats asks: a task held by one tagged chat is
        "claimed" for another, so two chats of one person do not both build
        it. A claim without a tag (a person at a shell) renews as ever."""
        if next_ready:
            task = self._next_ready(user_id, repo_id)
            if task is None:
                raise TaskError("none_ready")
        else:
            task = self.get(task_id)
            if task.status == "claimed" and task.claimer == user_id:
                if claim_tag and task.claim_tag and claim_tag != task.claim_tag:
                    raise TaskError("claimed")
                task.claim_tag = task.claim_tag or claim_tag
                return self.renew(user_id, now, task_id=task.task_id, lease_seconds=lease_seconds)
            if task.status == "claimed":
                raise TaskError("claimed")
            if not self.is_ready(task):
                raise TaskError("not_ready")
        self._take(task, user_id, now, lease_seconds, claim_tag)
        return task

    def renew(
        self, user_id: str, now: float, *, task_id: str, lease_seconds: float = DEFAULT_LEASE_SECONDS
    ) -> Task:
        task = self._claimed_by(user_id, task_id)
        self._set_lease(task, now, lease_seconds)
        task.updated_at = now
        return task

    def release(self, user_id: str, now: float, *, task_id: str) -> Task:
        task = self._claimed_by(user_id, task_id)
        self._reopen(task, now)
        return task

    def done(
        self,
        user_id: str,
        now: float,
        *,
        task_id: str,
        text: str = "",
        e2e: str = "",
        branch: str = "",
        commit: str = "",
        pr: Optional[int] = None,
    ) -> Task:
        task = self._claimed_by(user_id, task_id)
        _locate(task, branch, commit, pr)
        self._close(task, "done", user_id, now, text, e2e)
        return task

    def land(
        self,
        user_id: str,
        now: float,
        *,
        task_id: str,
        text: str = "",
        e2e: str = "",
        branch: str = "",
        commit: str = "",
        pr: Optional[int] = None,
        landed: Optional[bool] = None,
    ) -> Task:
        """The finisher or the creator says where a done task's code is and,
        when landed is given, whether it is on the shared branch (False takes
        it back). A sealed blob is kept as a note, because it is what lets
        members read the hashed branch and commit; repeating a report adds
        nothing."""
        task = self.get(task_id)
        if not _may_change(task, user_id):
            raise TaskError("not_owner")
        if task.status == "cancelled":
            raise TaskError("closed")
        if task.status != "done":
            raise TaskError("not_done")
        changed = _locate(task, branch, commit, pr)
        if landed is not None and landed != task.landed:
            task.landed = landed
            changed = True
        if text.strip() or (e2e and (changed or not (branch or commit))):
            self._add_note(task, TaskNote(user_id=user_id, text=text, timestamp=now, e2e=e2e))
            changed = True
        if changed:
            task.updated_at = now
            self._prune_closed()
        return task

    def link(
        self, user_id: str, now: float, *, task_id: str, issue: Optional[int] = None, pr: Optional[int] = None
    ) -> Task:
        """Attach GitHub numbers (0 removes one). Any member may set the
        issue: one member's machine mirrors everyone's tasks. The pull request
        decides whether the work counts as landed, so only those who may
        change the task may change it."""
        task = self.get(task_id)
        if issue is None and pr is None:
            raise TaskError("invalid")
        if pr is not None and pr != task.pr and not _may_change(task, user_id):
            raise TaskError("not_owner")
        if issue is not None:
            task.issue = issue
        if pr is not None:
            task.pr = pr
        task.updated_at = now
        return task

    def cancel(self, user_id: str, now: float, *, task_id: str, text: str = "", e2e: str = "") -> Task:
        task = self.get(task_id)
        if task.status in _CLOSED:
            raise TaskError("closed")
        if not _may_change(task, user_id):
            raise TaskError("not_owner")
        self._close(task, "cancel", user_id, now, text, e2e)
        return task

    def cancel_from_dashboard(self, dashboard_key: str, now: float, *, task_id: str) -> Task:
        """A dashboard cancels a task it created: it must present the key the
        task was created with."""
        task = self.get(task_id)
        if task.status in _CLOSED:
            raise TaskError("closed")
        stored = self._dashboard_keys.get(task.task_id)
        if not dashboard_key or stored is None or not hmac.compare_digest(stored, _digest(dashboard_key)):
            raise TaskError("not_owner")
        self._close(task, "cancel", task.created_by, now, "", "")
        return task

    def note(self, user_id: str, now: float, *, task_id: str, text: str = "", e2e: str = "") -> Task:
        task = self.get(task_id)
        if not _may_change(task, user_id):
            raise TaskError("not_owner")
        if not text.strip() and not e2e:
            raise TaskError("invalid")
        self._add_note(task, TaskNote(user_id=user_id, text=text, timestamp=now, e2e=e2e))
        task.updated_at = now
        return task

    def renew_on_edit(
        self,
        names: Iterable[str],
        repo_id: str,
        path: str,
        now: float,
        area_hashes: Sequence[str] = (),
    ) -> builtins.list[Task]:
        """The claimer edited one of its task's files, or a file in one of
        its areas: extend the lease. Returns the tasks whose new lease is
        worth announcing."""
        mine = {name.lower() for name in names}
        parents = _by_distance(path, area_hashes)
        announce: list[Task] = []
        for task in self._tasks.values():
            if (
                task.status == "claimed"
                and (task.claimer or "").lower() in mine
                and _same_repo(task, repo_id)
                and (task.lease_until or 0) > now
                and (
                    path in task.files
                    or path in task.areas
                    or _covering_area(task, path, parents) is not None
                )
            ):
                lease = self._lease_seconds.get(task.task_id, DEFAULT_LEASE_SECONDS)
                task.lease_until = max(task.lease_until or 0, now + lease)
                if task.lease_until - self._announced_lease.get(task.task_id, 0) >= RENEW_BROADCAST_SECONDS:
                    task.updated_at = now
                    self._announced_lease[task.task_id] = task.lease_until
                    announce.append(task)
        return announce

    def sweep(self, now: float) -> builtins.list[Task]:
        """Claims whose lease lapsed go back to open; returns them."""
        expired = [
            task
            for task in self._tasks.values()
            if task.status == "claimed" and (task.lease_until or 0) <= now
        ]
        for task in expired:
            self._reopen(task, now)
        return expired

    def next_wakeup(self) -> Optional[float]:
        """When the soonest lease lapses (None with no claims)."""
        leases = [t.lease_until for t in self._tasks.values() if t.status == "claimed" and t.lease_until]
        return min(leases) if leases else None

    # --- internals -------------------------------------------------------------

    def _next_ready(self, user_id: str, repo_id: str) -> Optional[Task]:
        """The oldest ready task of the repo: one suggested for user_id
        first, then one suggested for nobody, then any. Never a step of an
        agent's plan: that is its own to-do list."""
        ready = [
            t
            for t in self._tasks.values()
            if _same_repo(t, repo_id) and t.source != "agent_plan" and self.is_ready(t)
        ]
        me = user_id.lower()
        for task in ready:
            if task.suggested_for.lower() == me:
                return task
        for task in ready:
            if not task.suggested_for:
                return task
        return ready[0] if ready else None

    def _take(
        self, task: Task, user_id: str, now: float, lease_seconds: float, claim_tag: str = ""
    ) -> None:
        task.status = "claimed"
        task.claimer = user_id
        task.claim_tag = claim_tag
        task.claimed_at = now
        task.updated_at = now
        self._set_lease(task, now, lease_seconds)

    def _set_lease(self, task: Task, now: float, lease_seconds: float) -> None:
        lease = _clamp(lease_seconds)
        task.lease_until = now + lease
        self._lease_seconds[task.task_id] = lease
        self._announced_lease[task.task_id] = task.lease_until

    def _claimed_by(self, user_id: str, task_id: str) -> Task:
        task = self.get(task_id)
        if task.status != "claimed" or task.claimer != user_id:
            raise TaskError("not_claimer")
        return task

    def _reopen(self, task: Task, now: float) -> None:
        task.status = "open"
        task.active = False
        task.claimer = None
        task.claim_tag = ""
        task.claimed_at = None
        task.lease_until = None
        task.updated_at = now
        self._lease_seconds.pop(task.task_id, None)
        self._announced_lease.pop(task.task_id, None)

    def _close(self, task: Task, kind: str, user_id: str, now: float, text: str, e2e: str) -> None:
        if text.strip() or e2e:
            self._add_note(task, TaskNote(user_id=user_id, text=text, timestamp=now, kind=kind, e2e=e2e))  # type: ignore[arg-type]
        task.status = "done" if kind == "done" else "cancelled"
        task.active = False
        task.lease_until = None
        task.updated_at = now
        self._lease_seconds.pop(task.task_id, None)
        self._announced_lease.pop(task.task_id, None)
        self._prune_closed()

    def _add_note(self, task: Task, note: TaskNote) -> None:
        task.notes.append(note)
        if len(task.notes) > self.max_notes:
            del task.notes[: len(task.notes) - self.max_notes]

    def _awaited(self) -> set[str]:
        """Done tasks an unfinished one still waits for, because they have
        not landed."""
        return {
            dep
            for task in self._tasks.values()
            if task.status not in _CLOSED
            for dep in task.depends_on
            if (other := self._tasks.get(dep)) is not None and _unlanded(other)
        }

    def _prune_closed(self) -> None:
        closed = sorted(
            (t for t in self._tasks.values() if t.status in _CLOSED), key=lambda t: t.updated_at
        )
        excess = closed[: max(0, len(closed) - self.max_closed)]
        # A dependency that is gone counts as finished (is_ready), so one that
        # is awaited stays past the cap until it lands.
        awaited = self._awaited() if excess else set()
        for task in excess:
            if task.task_id in awaited:
                continue
            del self._tasks[task.task_id]
            self._dashboard_keys.pop(task.task_id, None)


def _locate(task: Task, branch: str, commit: str, pr: Optional[int]) -> bool:
    """Record where the finished work is; what is not given stays. Whether
    anything changed."""
    before = (task.branch, task.commit, task.pr)
    task.branch = branch or task.branch
    task.commit = commit or task.commit
    if pr is not None:
        task.pr = pr
    return (task.branch, task.commit, task.pr) != before


def _clamp(lease_seconds: float) -> float:
    return min(MAX_LEASE_SECONDS, max(MIN_LEASE_SECONDS, float(lease_seconds)))
