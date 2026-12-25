"""Mirrors room tasks to GitHub issues through the user's own `gh` login.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from hivelane.daemon import Daemon


class GithubMirror:
    """Owned by the daemon (one per process); reached through POST /github."""

    def __init__(self, daemon: "Daemon") -> None:
        self.daemon = daemon

    async def op(self, body: dict[str, Any]) -> dict[str, Any]:
        """One operation: body is the request's JSON, with `cwd` and `op`."""
        return {"ok": False, "reason": "unavailable"}
