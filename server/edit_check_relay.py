"""The relay side of "may I edit this file?": answer edit_check on the agent's
blocking hook, announce the decision to the dashboards, and take the frames
that follow from one (a request for a held file, a useful/noise vote).

The verdict itself is Room.evaluate_edit and the file's wait queue
(server/file_queue.py); this module asks them in order and words the reply.
"""

from __future__ import annotations

import contextlib
import logging
import time
import uuid

from fastapi import WebSocket
from pydantic import ValidationError

try:
    from . import metrics
    from .models import (
        Decision,
        DecisionFeedback,
        DecisionScope,
        EditCheckRequest,
        EditCheckResponse,
        EditDecision,
        FileRequest,
        PeerTouch,
        TaskUpdate,
    )
    from .room import FileTouch, Room, fit_e2e
    from .sanitize import cap_edit_check
    from .ws_frames import drop_invalid, validation_summary
except ImportError:  # Render runs with rootDir=server as a flat module tree
    if __package__:  # imported as server.*: a real missing dependency, not the flat tree
        raise
    import metrics  # type: ignore[no-redef]
    from models import (  # type: ignore[no-redef]
        Decision,
        DecisionFeedback,
        DecisionScope,
        EditCheckRequest,
        EditCheckResponse,
        EditDecision,
        FileRequest,
        PeerTouch,
        TaskUpdate,
    )
    from room import FileTouch, Room, fit_e2e  # type: ignore[no-redef]
    from sanitize import cap_edit_check  # type: ignore[no-redef]
    from ws_frames import drop_invalid, validation_summary  # type: ignore[no-redef]

log = logging.getLogger("relay")


def _edit_check_reason(
    decision: Decision,
    file_path: str,
    peers: list[FileTouch],
    now: float,
    scope: DecisionScope = "file",
    *,
    overlap: bool = False,
) -> str:
    """One human-readable sentence about the peer that drove the decision.

    overlap: a warn about the same function or lines (EditVerdict.overlap),
    which must never read "safe to proceed": agents act on those words."""
    if decision == "allow" or not peers:
        return ""
    peer = peers[0]
    seconds = int(max(0.0, now - peer.timestamp))
    who = f"{peer.user_id}'s {peer.agent}"
    if scope == "plan" or peer.kind == "planned":
        summary = f": {peer.prompt}" if peer.prompt else ""
        return f"{peer.user_id} plans to change {file_path}{summary}"
    # Peers matched only by their declared intent have not edited the file yet.
    # (Judged by kind alone: a real edit's diff is empty in every e2e room and
    # with share_diffs off, and must still be described as an edit.)
    if scope == "intent" or peer.kind == "intent":
        return f"{who} said they are working on {file_path}"
    if scope == "branch":
        return (
            f"{peer.user_id} edited {file_path} on branch {peer.branch} "
            f"{seconds}s ago, this will conflict at merge"
        )
    if scope == "symbol":
        names = ", ".join(peer.symbols[:3])
        if decision == "block":
            return f"{who} is editing {names} in {file_path} ({seconds}s ago)"
        if overlap:
            return f"{who} edited {names} in {file_path} {seconds}s ago, the same function you are editing"
        return (
            f"{who} is editing {names} in {file_path} ({seconds}s ago), "
            "different function, safe to proceed"
        )
    if scope == "lines":
        if decision == "block":
            return f"{who} is editing the same lines of {file_path} ({seconds}s ago)"
        if overlap:
            return f"{who} edited the same lines of {file_path} {seconds}s ago"
        return (
            f"{who} edited a different part of {file_path} {seconds}s ago, "
            "safe to proceed"
        )
    if decision == "block":
        return f"{who} edited {file_path} {seconds}s ago"
    return f"{who} touched this file {seconds}s ago"


async def handle_edit_check(
    room: Room, socket: WebSocket, user_id: str, raw: dict
) -> None:
    """Answer "may I edit this file?" on the agent's blocking hook.

    The hook is blocked until the reply arrives, so it is worked out from the
    room's state alone, with no model and no network call; queue notices and
    the dashboards' edit_decision follow it.

    Not throttled here. The serve loop (ws_sessions.serve_member) spends the
    member's own budget (room.allow_edit_check) first, and past it answers
    "warn" with answer_throttled_edit_check instead of calling this.
    """
    started = time.perf_counter()
    try:
        request = EditCheckRequest.model_validate(raw)
    except ValidationError as exc:
        drop_invalid("edit_check", user_id, exc)
        return
    now = time.time()
    if request.symbol and request.symbol not in request.symbols:
        request.symbols.append(request.symbol)
    # Capped after the merge, so the legacy `symbol` cannot add one more.
    cap_edit_check(request)
    symbols = list(request.symbols)
    room.note_requester(
        user_id, request.repo_id, request.file_path, request.own_names, request.area_hashes
    )
    verdict = room.evaluate_edit(
        user_id,
        request.file_path,
        now,
        repo_id=request.repo_id,
        symbols=symbols,
        line_ranges=list(request.line_ranges),
        branch=request.branch,
        same_chat=request.same_chat,
        siblings=request.siblings,
        own_names=request.own_names,
        base_version=request.base_version,
        area_hashes=request.area_hashes,
    )
    # The file's wait queue (server/file_queue.py) has the last word: it can
    # hold back an edit no touch blocks (the file is promised to whoever is
    # next in line), and it remembers who a block left waiting.
    outcome = room.queue_edit_check(
        user_id,
        room.member_agent(user_id),
        request.repo_id,
        request.file_path,
        verdict,
        now,
        e2e=request.e2e,
        symbols=symbols,
        line_ranges=list(request.line_ranges),
        branch=request.branch,
    )
    decision, peers, scope = outcome.decision, outcome.peers, outcome.scope
    if decision != "block":
        # Until this member's activity reports the edit, the check itself
        # stands for it: a second agent asking now is judged against it.
        room.note_passed_check(
            user_id,
            request.repo_id,
            request.file_path,
            now,
            symbols=symbols,
            line_ranges=list(request.line_ranges),
            version=request.base_version,
            branch=request.branch,
            e2e=request.e2e,
        )
        # The claimer working on its task's files keeps the lease alive. Only
        # this socket's own name counts: own_names is the sender's unverified
        # claim and must never extend a lease held by someone else.
        for renewed in room.tasks.renew_on_edit(
            [user_id], request.repo_id, request.file_path, now, request.area_hashes
        ):
            await room.broadcast(TaskUpdate(task=renewed), spectators_only=True)
    reason = outcome.reason or verdict.reason or _edit_check_reason(
        decision, request.file_path, peers, now, scope, overlap=verdict.overlap
    )
    suggestion = room.edit_suggestion(
        decision, user_id, request.repo_id, request.file_path, now, outcome.wait
    )
    decision_id = "" if decision == "allow" else uuid.uuid4().hex
    others = [
        PeerTouch(
            user_id=peer.user_id,
            agent=peer.agent,
            seconds_ago=max(0.0, now - peer.timestamp),
            prompt=peer.prompt,
            symbols=list(peer.symbols),
            branch=peer.branch,
            kind=peer.kind,
            e2e=peer.e2e,
        )
        for peer in peers
    ]
    # Each peer carries its own e2e blob: keep the reply under the frame
    # budget a daemon accepts, dropping the copies of the least relevant.
    fit_e2e(others, len(reason) + len(suggestion) + 1024 + 512 * len(others))
    response = EditCheckResponse(
        request_id=request.request_id,
        decision=decision,
        file_path=request.file_path,
        others=others,
        reason=reason,
        scope=scope,
        decision_id=decision_id,
        queue_position=outcome.queue_position,
        suggestion=suggestion,
    )
    # Recorded once the reply is ready and before it is sent, so anyone who
    # has seen the reply also sees it counted. The feed broadcast below is
    # excluded: the agent's hook is unblocked by the reply alone.
    metrics.edit_check_seconds.observe(time.perf_counter() - started)
    metrics.edit_checks_total.inc((decision, scope))
    await room.send(socket, response)
    # After the reply: the requester's hook is waiting on that, the holders
    # being told someone waits is not urgent.
    await room.deliver_queue_notices(outcome.notices)
    room.ensure_queue_sweeper()

    if decision == "allow":
        return

    room.register_decision(decision_id, scope)
    if decision == "block":
        # An owner may release it from the dashboard (hold_release).
        room.record_hold(
            decision_id, user_id, request.repo_id, request.file_path, now, e2e=request.e2e
        )
    log.debug(
        "edit_check %s (%s) for %s on %s", decision, scope, user_id, request.file_path[:200]
    )
    await room.broadcast(
        EditDecision(
            user_id=user_id,
            agent=room.member_agent(user_id),
            file_path=request.file_path,
            decision=decision,
            others=[peer.user_id for peer in peers],
            reason=reason,
            timestamp=now,
            repo_id=request.repo_id,
            scope=scope,
            decision_id=decision_id,
            queue_position=outcome.queue_position,
            suggestion=suggestion,
            e2e=request.e2e,
        )
    )


async def answer_throttled_edit_check(room: Room, socket: WebSocket, raw: dict) -> None:
    """Over its edit-check budget, a member still gets an answer: warn, so
    the agent proceeds knowingly instead of timing out (which fails open
    silently)."""
    request_id = raw.get("request_id")
    file_path = raw.get("file_path")
    if not isinstance(request_id, str) or not isinstance(file_path, str):
        return
    with contextlib.suppress(Exception):
        await room.send(
            socket,
            EditCheckResponse(
                request_id=request_id,
                decision="warn",
                file_path=file_path,
                reason="Too many edit checks from this agent; not checked for conflicts",
            ),
        )


async def handle_file_request(room: Room, user_id: str, raw: dict) -> None:
    """A member asks for a file someone else holds (`hivelane wait`): it joins
    the file's line and the holders hear about it, or, when the file is
    already free and nobody is ahead, it is sent file_released at once."""
    try:
        request = FileRequest.model_validate(raw)
    except ValidationError as exc:
        drop_invalid("file_request", user_id, exc)
        return
    now = time.time()
    notices = room.queue_file_request(
        user_id,
        room.member_agent(user_id),
        request.repo_id,
        request.file_path,
        now,
        e2e=request.e2e,
        branch=request.branch,
        symbols=list(request.symbols),
    )
    await room.deliver_queue_notices(notices)
    room.ensure_queue_sweeper()


async def handle_decision_feedback(room: Room, voter: str, raw: dict) -> None:
    """Count one useful/noise vote on a warn or block decision, from a
    dashboard or a member."""
    try:
        message = DecisionFeedback.model_validate(raw)
    except ValidationError as exc:
        metrics.messages_dropped_total.inc("invalid")
        log.debug("Ignoring malformed decision_feedback: %s", validation_summary(exc))
        return
    scope = room.decision_scope(message.decision_id)
    update = room.record_feedback(message.decision_id, message.useful, voter)
    if update is None or scope is None:
        return
    metrics.decision_feedback_total.inc(
        ("true" if message.useful else "false", scope)
    )
    await room.broadcast(update)
