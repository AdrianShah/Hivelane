"""The room's task board, with what a brief needs of it.

A brief's tasks (server/brief.py) arrive, start, go and come back together.
Doing that with TaskBoard's one-task operations could stop halfway and leave
teammates with a task whose dependencies never came, so each call here either
does everything or raises TaskError and does nothing. Who may ask, and
cleaning the text, is the brief's business.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence

try:
    from .models import PlanTask, Task, TaskLanding
    from .tasks import TaskBoard, TaskError, normalize_id
except ImportError:  # Render rootDir=server
    from models import PlanTask, Task, TaskLanding  # type: ignore[no-redef]
    from tasks import TaskBoard, TaskError, normalize_id  # type: ignore[no-redef]

_CLOSED = ("done", "cancelled")
# What a restored task may be called: ids this board could have handed out.
_TASK_ID = re.compile(r"T[1-9][0-9]{0,6}")


def _has_cycle(depends_on: Mapping[str, Iterable[str]]) -> bool:
    """True when following depends_on can lead back to the start. Names that
    are not keys of the mapping depend on nothing here."""
    waiting = {name: {d for d in deps if d in depends_on} for name, deps in depends_on.items()}
    while waiting:
        free = {name for name, deps in waiting.items() if not deps}
        if not free:
            return True
        waiting = {name: deps - free for name, deps in waiting.items() if name not in free}
    return False


def _replaceable(task: Task) -> bool:
    """Published with a brief and still nobody's: a new plan takes its place."""
    return task.plan_rev > 0 and task.status == "open"


def _load(tasks: Iterable[Task]) -> int:
    """What the board's limit counts: unfinished tasks, and finished ones they
    wait for because their code has not landed (those are kept until it has)."""
    by_id = {task.task_id: task for task in tasks}
    unfinished = [task for task in by_id.values() if task.status not in _CLOSED]
    awaited = {
        dep
        for task in unfinished
        for dep in task.depends_on
        if (other := by_id.get(dep)) is not None
        and other.status == "done"
        and other.landing
        and not other.landed
    }
    return len(unfinished) + len(awaited)


class PlanBoard(TaskBoard):
    def is_ready(self, task: Task) -> bool:
        """Never while its brief is a draft."""
        return not task.draft and super().is_ready(task)

    def team_tasks(self) -> list[Task]:
        """Every task but the steps of agents' own plans."""
        return [task for task in self._tasks.values() if task.source != "agent_plan"]

    def publish_plan(
        self,
        user_id: str,
        now: float,
        items: Sequence[PlanTask],
        *,
        plan_rev: int,
        repo_id: str = "",
        landing: TaskLanding = "",
        created_bound: bool = False,
    ) -> tuple[list[Task], list[Task]]:
        """Add a brief's tasks as drafts, in place of the earlier plan's tasks
        that nobody has claimed: (added, removed). depends_on may name a key
        of this plan, or the id of a task that stays on the board."""
        kept = {task.task_id: task for task in self._tasks.values() if not _replaceable(task)}
        ids: dict[str, str] = {}
        for item in items:
            if not item.key or item.key in ids or not (item.title.strip() or item.e2e):
                raise TaskError("invalid")
            ids[item.key] = f"T{self._next + len(ids)}"
        depends: dict[str, list[str]] = {}
        for item in items:
            deps = [ids.get(raw) or normalize_id(raw) for raw in item.depends_on]
            if any(dep not in kept and dep not in ids.values() for dep in deps):
                raise TaskError("invalid")
            depends[ids[item.key]] = list(dict.fromkeys(deps))
        if _has_cycle(depends):
            raise TaskError("invalid")
        added = [
            Task(
                task_id=ids[item.key],
                repo_id=repo_id,
                title=item.title.strip(),
                body=item.body,
                files=list(dict.fromkeys(f for f in item.files if f)),
                areas=list(dict.fromkeys(a for a in item.areas if a)),
                check=item.check,
                depends_on=depends[ids[item.key]],
                created_by=user_id,
                created_bound=created_bound,
                created_at=now,
                updated_at=now,
                e2e=item.e2e,
                suggested_for=item.suggested_for,
                plan_rev=plan_rev,
                draft=True,
                landing=landing,
            )
            for item in items
        ]
        if _load([*kept.values(), *added]) > self.max_open:
            raise TaskError("limit")
        removed = self.drop_plan(now)
        self._next += len(added)
        self._tasks.update((task.task_id, task) for task in added)
        return added, removed

    def drop_plan(self, now: float) -> list[Task]:
        """Take a brief's unclaimed tasks off the board. They are returned as
        cancelled, for dashboards that still show them; they are not kept
        among the closed tasks, where they would push out finished work."""
        removed = [task for task in self._tasks.values() if _replaceable(task)]
        for task in removed:
            del self._tasks[task.task_id]
            task.status = "cancelled"
            task.draft = False
            task.updated_at = now
        return removed

    def start_plan(self, now: float) -> list[Task]:
        """The brief was started: its drafts can be claimed. Returns them."""
        drafts = [task for task in self._tasks.values() if task.draft]
        for task in drafts:
            task.draft = False
            task.updated_at = now
        return drafts

    def restore(self, tasks: Sequence[Task], now: float, *, draft: bool) -> list[Task]:
        """Put back the tasks of a room that lost them, as a member remembers
        them; only onto a board without tasks of its own.

        The snapshot is one member's word, so it carries no standing: no
        claim survives (nobody may be working on it any more), created_bound
        is off, and finished work is not landed until somebody who can see it
        says so again. Ids are kept, because people and agents use them,
        unless an agent's plan step took one meanwhile."""
        if self.team_tasks():
            raise TaskError("not_empty")
        offered: dict[str, Task] = {}
        for task in tasks:
            if task.source == "agent_plan":
                continue  # its own daemon mirrors it again
            task_id = normalize_id(task.task_id)
            if not _TASK_ID.fullmatch(task_id) or task_id in offered:
                raise TaskError("invalid")
            if not task.title.strip() and not task.e2e:
                raise TaskError("invalid")
            offered[task_id] = task
        # Not _load: finished work lost its landed mark below, and a plan must
        # not be refused for that. The wire model bounds the snapshot.
        still_open = sum(1 for task in offered.values() if task.status not in _CLOSED)
        if len(self.list()) + still_open > self.max_open:
            raise TaskError("limit")
        after = max([self._next, *(int(task_id[1:]) + 1 for task_id in offered)])
        ids: dict[str, str] = {}
        for task_id in sorted(offered, key=lambda name: int(name[1:])):
            ids[task_id] = task_id
            if task_id in self._tasks:
                ids[task_id] = f"T{after}"
                after += 1
        # A dependency the snapshot no longer has was closed and pruned.
        depends = {
            ids[task_id]: list(
                dict.fromkeys(ids[d] for d in map(normalize_id, task.depends_on) if d in ids)
            )
            for task_id, task in offered.items()
        }
        if _has_cycle(depends):
            raise TaskError("invalid")
        restored: list[Task] = []
        for old_id, new_id in ids.items():
            task = offered[old_id]
            closed = task.status in _CLOSED
            restored.append(
                task.model_copy(
                    update={
                        "task_id": new_id,
                        "status": task.status if closed else "open",
                        "claimer": task.claimer if closed else None,
                        "claimed_at": None,
                        "lease_until": None,
                        "claim_tag": "",
                        "active": False,
                        "lane": "",
                        "depends_on": depends[new_id],
                        "created_bound": False,
                        "draft": draft and not closed and task.plan_rev > 0,
                        "landed": False,
                        "notes": task.notes[-self.max_notes :],
                        "updated_at": now,
                    }
                )
            )
        self._next = after
        self._tasks.update((task.task_id, task) for task in restored)
        self._prune_closed()
        return [task for task in restored if task.task_id in self._tasks]
