"""The daemon's side of the room's brief: publish it, keep a copy, tell agents.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from hivelane.daemon import Daemon


class BriefDesk:
    """Owned by the daemon (one per process); reached through POST /brief."""

    def __init__(self, daemon: "Daemon") -> None:
        self.daemon = daemon

    async def op(self, body: dict[str, Any]) -> dict[str, Any]:
        """One operation: body is the request's JSON, with `cwd` and `op`."""
        return {"ok": False, "reason": "unavailable"}
