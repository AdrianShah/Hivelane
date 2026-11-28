"""The relay side of merge order advice: answer merge_order_request.

The ordering itself is server/merge_order.py (pure); this module only
validates the request, throttles it and sends the one reply, to the
requester only (never through the feed). Any room socket may ask: a member
daemon (`hivelane order`) or a dashboard, both already admitted to the room,
and the answer holds nothing they are not already sent or could not already
work out (dashboards receive every pending_update; members hold the room key
in an e2e room). Off with HIVELANE_MERGE_ORDER=0, which answers "disabled".
"""

from __future__ import annotations

import logging
import os
import time
from typing import Any

from pydantic import ValidationError

try:
    from . import merge_order, metrics
    from .history import RequestThrottle
    from .models import MergeOrder, MergeOrderRequest
except ImportError:  # Render rootDir=server
    if __package__:  # imported as server.*: a real missing dependency, not the flat tree
        raise
    import merge_order  # type: ignore[no-redef]
    import metrics  # type: ignore[no-redef]
    from history import RequestThrottle  # type: ignore[no-redef]
    from models import MergeOrder, MergeOrderRequest  # type: ignore[no-redef]

log = logging.getLogger(__name__)


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


ENABLED = os.environ.get("HIVELANE_MERGE_ORDER", "1").strip().lower() not in ("0", "false", "no", "off")
# One request per socket this often; a request inside it is answered
# "rate_limited" (the dashboard asks again after each pending_update).
REQUEST_INTERVAL_SECONDS = _env_float("HIVELANE_MERGE_ORDER_INTERVAL_SECONDS", 2.0)
MAX_REQUEST_ID_CHARS = 128

request_throttle = RequestThrottle(interval=REQUEST_INTERVAL_SECONDS)


def answer(room: Any, request: MergeOrderRequest, now: float) -> MergeOrder:
    """The merge_order reply for request from room's pending reports."""
    plans = merge_order.plan_room(room.pending_updates(now), request.repo_id)
    return MergeOrder(request_id=request.request_id, plans=plans, timestamp=now)


async def handle_request(room: Any, socket: Any, raw: dict) -> None:
    """Answer a merge_order_request from a member or dashboard socket.
    `room` is a server.room.Room (untyped to keep this module room-free)."""
    request_id = raw.get("request_id") if isinstance(raw.get("request_id"), str) else ""
    request_id = request_id[:MAX_REQUEST_ID_CHARS]
    try:
        request = MergeOrderRequest.model_validate({**raw, "request_id": request_id})
    except ValidationError as exc:
        metrics.messages_dropped_total.inc("invalid")
        log.debug("Malformed merge_order_request (%d error(s))", exc.error_count())
        await room.send(socket, MergeOrder(request_id=request_id, reason="invalid"))
        return
    if not ENABLED:
        await room.send(socket, MergeOrder(request_id=request_id, reason="disabled"))
        return
    if not request_throttle.allow(socket):
        await room.send(socket, MergeOrder(request_id=request_id, reason="rate_limited"))
        return
    reply = answer(room, request, time.time())
    log.debug("merge_order: %d plan(s)", len(reply.plans))
    await room.send(socket, reply)


def reset_throttles() -> None:
    """Forget the per-socket throttle (tests)."""
    request_throttle.reset()
