"""What every WebSocket module of the relay shares: reading one frame with a
size cap, the close codes, closing a socket whose peer may be gone, and
reporting a frame that did not validate without echoing what was in it.
"""

from __future__ import annotations

import contextlib
import json
import logging

from fastapi import WebSocket, WebSocketDisconnect
from pydantic import ValidationError

try:
    from . import metrics
    from .sanitize import MAX_FRAME_BYTES
except ImportError:  # Render runs with rootDir=server as a flat module tree
    if __package__:  # imported as server.*: a real missing dependency, not the flat tree
        raise
    import metrics  # type: ignore[no-redef]
    from sanitize import MAX_FRAME_BYTES  # type: ignore[no-redef]

log = logging.getLogger("relay")

# Private-use close code: room code unknown / expired.
WS_CLOSE_ROOM_NOT_FOUND = 4404
# Private-use close code: client protocol too old to coordinate safely.
WS_CLOSE_VERSION_TOO_OLD = 4426
# Private-use close code: too many connection attempts from this IP.
WS_CLOSE_RATE_LIMITED = 4429
# Private-use close code: a join that needed an owner's approval did not get it
# (declined, nobody answered in time, or too many were waiting), or an owner
# revoked the remembered member this socket was connected as.
WS_CLOSE_JOIN_REFUSED = 4403
# Private-use close code: no valid join in time (or too many invalid ones).
WS_CLOSE_HANDSHAKE_TIMEOUT = 4408
# Standard close code (RFC 6455 "message too big"): a frame over MAX_FRAME_BYTES.
WS_CLOSE_FRAME_TOO_LARGE = 1009


class FrameTooLarge(Exception):
    """A frame over MAX_FRAME_BYTES arrived; the socket is closed with 1009."""


async def receive_frame(socket: WebSocket) -> object:
    """The next frame, decoded as JSON. WebSocket.receive_json, plus a size cap.

    Raises FrameTooLarge for a frame over MAX_FRAME_BYTES, and
    WebSocketDisconnect when the peer leaves. A frame that is not JSON comes
    back as None instead of raising, so one bad frame cannot end the session.

    uvicorn has already read the whole frame by now (its own cap is
    --ws-max-size, 16 MiB by default), so this bounds what the relay stores and
    fans out, not what it receives; set --ws-max-size too to bound that.
    """
    message = await socket.receive()
    if message["type"] == "websocket.disconnect":
        raise WebSocketDisconnect(message.get("code", 1000), message.get("reason"))
    text = message.get("text")
    if not MAX_FRAME_BYTES:  # HIVELANE_MAX_FRAME_BYTES=0: uvicorn's cap only
        raw = text if text is not None else message.get("bytes") or b""
        try:
            return json.loads(raw)
        except ValueError:
            return None
    if text is None:
        data = message.get("bytes") or b""
        if len(data) > MAX_FRAME_BYTES:
            raise FrameTooLarge
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            return None
    # A character is 1-4 bytes in UTF-8, so only a long frame needs encoding.
    elif len(text) > MAX_FRAME_BYTES or (
        len(text) * 4 > MAX_FRAME_BYTES and len(text.encode("utf-8")) > MAX_FRAME_BYTES
    ):
        raise FrameTooLarge
    try:
        return json.loads(text)
    except ValueError:
        return None


async def close_quietly(socket: WebSocket, code: int, reason: str) -> None:
    """Close, ignoring a peer that is already gone."""
    with contextlib.suppress(Exception):
        await socket.close(code=code, reason=reason)


async def close_frame_too_large(socket: WebSocket) -> None:
    await close_quietly(
        socket,
        WS_CLOSE_FRAME_TOO_LARGE,
        f"Frame larger than {MAX_FRAME_BYTES // 1024} KB",
    )


def validation_summary(exc: ValidationError) -> str:
    """Which fields failed and why, without the submitted values: str(exc)
    echoes input, and input here is prompts and diffs."""
    problems = [
        f"{'.'.join(str(part) for part in error['loc']) or '<message>'}: {error['msg']}"
        for error in exc.errors(include_url=False, include_input=False)[:5]
    ]
    more = exc.error_count() - len(problems)
    return "; ".join(problems) + (f" (+{more} more)" if more > 0 else "")


def drop_invalid(kind: str, sender: str, exc: ValidationError) -> None:
    metrics.messages_dropped_total.inc("invalid")
    log.warning("Ignoring malformed %s from %s: %s", kind, sender, validation_summary(exc))
