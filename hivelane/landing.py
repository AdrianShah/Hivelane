"""Whether finished work has reached the shared branch, and how it should.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from hivelane.daemon import Daemon


class LandingWatch:
    """Owned by the daemon (one per process); reached through POST /landing."""

    def __init__(self, daemon: "Daemon") -> None:
        self.daemon = daemon

    async def op(self, body: dict[str, Any]) -> dict[str, Any]:
        """One operation: body is the request's JSON, with `cwd` and `op`."""
        return {"ok": False, "reason": "unavailable"}
