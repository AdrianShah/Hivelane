"""Autopilot: what an agent does next when it finishes its turn.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from hivelane.events import EventAck, NormalizedEvent

if TYPE_CHECKING:
    from hivelane.daemon import Daemon, RepoBinding


class Autopilot:
    """Owned by the daemon (one per process); reached through POST /autopilot."""

    def __init__(self, daemon: "Daemon") -> None:
        self.daemon = daemon

    async def op(self, body: dict[str, Any]) -> dict[str, Any]:
        """One operation: body is the request's JSON, with `cwd` and `op`."""
        return {"ok": False, "reason": "unavailable"}

    async def turn_end(self, event: NormalizedEvent, binding: "RepoBinding") -> EventAck:
        """The agent is about to go idle. An ack with continue_with set keeps
        it working; an empty one lets it stop."""
        return EventAck()
