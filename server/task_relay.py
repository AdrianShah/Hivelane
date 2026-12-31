"""The relay side of the shared task list: turn a `task` frame into one
operation on the room's board and answer it.

The board and its rules are server/tasks.py. This module decides who may ask
for what (members, and the narrower set a dashboard gets), validates and
throttles the request, sends the one reply and shows the change to dashboards.
"""

from __future__ import annotations

import logging
import time

from fastapi import WebSocket
from pydantic import ValidationError

try:
    from .models import TaskReply, TaskRequest, TaskUpdate
    from .room import Room
    from .sanitize import cap_task, sanitize_name
    from .tasks import TaskError
    from .ws_frames import _drop_invalid
except ImportError:  # Render runs with rootDir=server as a flat module tree
    if __package__:  # imported as server.*: a real missing dependency, not the flat tree
        raise
    from models import TaskReply, TaskRequest, TaskUpdate  # type: ignore[no-redef]
    from room import Room  # type: ignore[no-redef]
    from sanitize import cap_task, sanitize_name  # type: ignore[no-redef]
    from tasks import TaskError  # type: ignore[no-redef]
    from ws_frames import _drop_invalid  # type: ignore[no-redef]

log = logging.getLogger("relay")

# Task operations per member (list is free): a script cannot churn the board.
TASK_MIN_INTERVAL_SECONDS = 0.2
# A dashboard's task changes (create, cancel): a person clicking, not a script.
DASHBOARD_TASK_MIN_INTERVAL_SECONDS = 1.0


async def _answer_task(room: Room, socket: WebSocket, raw: dict, *, reason: str) -> None:
    """A refused task request still gets its reply (the daemon waits on it)."""
    request_id = raw.get("request_id") if isinstance(raw, dict) else None
    if isinstance(request_id, str) and request_id:
        await room.send(
            socket, TaskReply(request_id=request_id[:128], ok=False, reason=reason)
        )


async def handle_task(room: Room, socket: WebSocket, user_id: str, raw: dict) -> None:
    """One operation on the room's task list (server/tasks.py): reply to the
    sender, and show the changed task on the dashboards."""
    try:
        message = TaskRequest.model_validate(raw)
    except ValidationError as exc:
        _drop_invalid("task", user_id, exc)
        await _answer_task(room, socket, raw, reason="invalid")
        return
    cap_task(message)
    if message.op != "list" and room.is_activity_rate_limited(
        user_id, TASK_MIN_INTERVAL_SECONDS, channel="task", scope=message.repo_id
    ):
        await _answer_task(room, socket, raw, reason="rate_limited")
        return

    if room.settings.e2e and _task_readable(message):
        await _answer_task(room, socket, raw, reason="invalid")
        return

    now = time.time()
    board = room.tasks
    bound = room.is_name_bound(user_id)
    reply = TaskReply(request_id=message.request_id, ok=True)
    try:
        if message.op == "list":
            reply.tasks = board.list(message.repo_id, message.include_closed)
        else:
            if message.op == "create":
                task = board.create(
                    user_id,
                    now,
                    repo_id=message.repo_id,
                    title=message.title,
                    body=message.body,
                    files=message.files,
                    areas=message.areas,
                    depends_on=message.depends_on,
                    e2e=message.e2e,
                    claim=message.claim,
                    lease_seconds=message.lease_seconds,
                    source=message.source,
                    lane=_task_name(message.lane),
                    active=bool(message.active),
                    suggested_for=_task_name(message.suggested_for),
                    check=message.check,
                    landing=message.landing,
                    claim_tag=message.claim_tag,
                    created_bound=bound,
                )
            elif message.op == "update":
                task = board.update(
                    user_id,
                    now,
                    task_id=message.task_id,
                    title=message.title,
                    body=message.body,
                    files=message.files,
                    areas=message.areas if "areas" in message.model_fields_set else None,
                    e2e=message.e2e,
                    active=message.active,
                    lease_seconds=message.lease_seconds,
                    check=message.check,
                    landing=message.landing,
                    author_bound=bound,
                )
            elif message.op == "claim":
                task = board.claim(
                    user_id,
                    now,
                    task_id=message.task_id,
                    next_ready=message.next,
                    repo_id=message.repo_id,
                    lease_seconds=message.lease_seconds,
                    claim_tag=message.claim_tag,
                )
            elif message.op == "renew":
                task = board.renew(
                    user_id, now, task_id=message.task_id, lease_seconds=message.lease_seconds
                )
            elif message.op == "release":
                task = board.release(user_id, now, task_id=message.task_id)
            elif message.op == "done":
                task = board.done(
                    user_id,
                    now,
                    task_id=message.task_id,
                    text=message.text,
                    e2e=message.e2e,
                    branch=message.branch,
                    commit=message.commit,
                    pr=message.pr,
                )
            elif message.op == "land":
                task = board.land(
                    user_id,
                    now,
                    task_id=message.task_id,
                    text=message.text,
                    e2e=message.e2e,
                    branch=message.branch,
                    commit=message.commit,
                    pr=message.pr,
                    landed=message.landed,
                )
            elif message.op == "link":
                task = board.link(
                    user_id, now, task_id=message.task_id, issue=message.issue, pr=message.pr
                )
            else:  # note, cancel
                op = {"note": board.note, "cancel": board.cancel}[message.op]
                task = op(user_id, now, task_id=message.task_id, text=message.text, e2e=message.e2e)
            reply.task = task
    except TaskError as exc:
        reply = TaskReply(request_id=message.request_id, ok=False, reason=exc.reason)
    await room.send(socket, reply)
    if reply.ok and reply.task is not None:
        log.debug("task %s %s by %s", message.op, reply.task.task_id, user_id)
        await room.broadcast(TaskUpdate(task=reply.task), spectators_only=True)
        room.ensure_task_sweeper()


def _task_readable(message: TaskRequest) -> bool:
    """Whether a check, branch or commit came in the clear. An encrypted
    room's daemon seals the check and hashes the other two."""
    return bool(message.check) or any(
        ref and not ref.startswith("h:") for ref in (message.branch, message.commit)
    )


def _task_name(raw: str) -> str:
    """A member name carried on a task (lane, suggested_for), or "" when it
    is not one a member could have."""
    try:
        return sanitize_name(raw) if raw.strip() else ""
    except ValueError:
        return ""


async def handle_dashboard_task(room: Room, socket: WebSocket, raw: dict) -> None:
    """A task operation from a dashboard (spectator) socket.

    Any dashboard admitted to the room may create a task and cancel the ones
    it created; nothing else (claims belong to members, whose agents the
    reservation exempts). The task is credited to `as_name`, the name the
    viewer typed, which nobody verifies: the task carries a dashboard_tag so
    everyone can see where it came from, and only the dashboard holding the
    key it was created with (or a member who claims it) may cancel it. In an
    e2e room the text must come sealed: a dashboard without the room key
    cannot add tasks there. A check is left out: agents are told to run it,
    and nobody knows who the viewer is."""
    try:
        message = TaskRequest.model_validate(raw)
    except ValidationError as exc:
        _drop_invalid("task", "dashboard", exc)
        await _answer_task(room, socket, raw, reason="invalid")
        return
    if message.op not in ("create", "cancel"):
        await _answer_task(room, socket, raw, reason="not_allowed")
        return
    cap_task(message)
    if len(message.dashboard_key) < 16:
        await _answer_task(room, socket, raw, reason="invalid")
        return
    if room.is_activity_rate_limited(
        f"dashboard:{id(socket)}", DASHBOARD_TASK_MIN_INTERVAL_SECONDS, channel="task"
    ):
        await _answer_task(room, socket, raw, reason="rate_limited")
        return
    now = time.time()
    board = room.tasks
    try:
        if message.op == "create":
            name = _task_name(message.as_name)
            if not name or (room.settings.e2e and (message.title or message.body or message.check or not message.e2e)):
                raise TaskError("invalid")
            if room.settings.e2e and not all(a.startswith("h:") for a in message.areas):
                raise TaskError("invalid")  # a readable directory name, in a sealed room
            task = board.create(
                name,
                now,
                repo_id=message.repo_id,
                title=message.title,
                body=message.body,
                files=message.files,
                areas=message.areas,
                depends_on=message.depends_on,
                e2e=message.e2e,
                suggested_for=_task_name(message.suggested_for),
                dashboard_key=message.dashboard_key,
                landing=message.landing,
            )
        else:
            task = board.cancel_from_dashboard(message.dashboard_key, now, task_id=message.task_id)
        reply = TaskReply(request_id=message.request_id, ok=True, task=task)
    except TaskError as exc:
        reply = TaskReply(request_id=message.request_id, ok=False, reason=exc.reason)
    await room.send(socket, reply)
    if reply.ok and reply.task is not None:
        log.debug("dashboard task %s %s", message.op, reply.task.task_id)
        await room.broadcast(TaskUpdate(task=reply.task), spectators_only=True)
