"""What an operator or a host asks the relay about itself: /health (is it up),
/readyz (which build and configuration is serving) and /metrics.

Unauthenticated, so nothing here names a room or a person.
"""

from __future__ import annotations

import os
from collections.abc import Callable

from fastapi import FastAPI
from fastapi.responses import PlainTextResponse

try:
    from . import config, limits, metrics, room_routes
    from .models import MIN_SUPPORTED_PROTOCOL, PROTOCOL_VERSION
    from .room_manager import RoomManager
    from .store import store_kind
except ImportError:  # Render runs with rootDir=server as a flat module tree
    if __package__:  # imported as server.*: a real missing dependency, not the flat tree
        raise
    import config  # type: ignore[no-redef]
    import limits  # type: ignore[no-redef]
    import metrics  # type: ignore[no-redef]
    import room_routes  # type: ignore[no-redef]
    from models import MIN_SUPPORTED_PROTOCOL, PROTOCOL_VERSION  # type: ignore[no-redef]
    from room_manager import RoomManager  # type: ignore[no-redef]
    from store import store_kind  # type: ignore[no-redef]


def _relay_version() -> str:
    """The hivelane release this relay runs, for /readyz. The flat Render tree
    (rootDir=server) has no hivelane package, so fall back to the installed
    distribution's metadata, then to ""."""
    try:
        from hivelane import __version__

        return str(__version__)
    except ImportError:
        pass
    try:
        from importlib.metadata import version

        return version("hivelane")
    except Exception:
        return ""


RELAY_VERSION = _relay_version()
# The commit this build was made from, when the deploy says (HIVELANE_COMMIT,
# or Render's RENDER_GIT_COMMIT).
RELAY_COMMIT = (
    os.environ.get("HIVELANE_COMMIT") or os.environ.get("RENDER_GIT_COMMIT") or ""
).strip()


def install(app: FastAPI, rooms: Callable[[], RoomManager]) -> None:
    """Add the status routes to app. `rooms` is looked up per request, so tests
    can swap the room manager."""

    @app.get("/health")
    async def health() -> dict[str, object]:
        return {"status": "ok", "rooms": rooms().room_count}

    @app.get("/metrics")
    async def prometheus_metrics() -> PlainTextResponse:
        """Prometheus text exposition of this process's counters and gauges.

        Unauthenticated like /health: it reports only aggregate counts, never room
        codes or names, so exposing it leaks nothing a room code would protect.
        """
        return PlainTextResponse(metrics.render(), media_type=metrics.CONTENT_TYPE)

    @app.get("/readyz")
    async def readyz() -> dict[str, object]:
        """Readiness: configuration this deploy needs before it can serve a
        dashboard. /health stays a cheap liveness ping."""
        return {
            "status": "ready",
            # Which build is serving: the hivelane version and, when the deploy
            # sets HIVELANE_COMMIT, the commit ("" otherwise).
            "version": RELAY_VERSION,
            "commit": RELAY_COMMIT,
            "env": config.ENV,
            "cors_origins_configured": len(config.CORS_ORIGINS),
            "cors_origin_regex_configured": config.CORS_ORIGIN_REGEX is not None,
            "trust_proxy_header": config.TRUST_PROXY_HEADER,
            # Which header client_ip reads first; "socket" alone means none.
            "client_ip_from": limits.client_ip_source(),
            "room_message_limit_per_minute": config.ROOM_MESSAGE_LIMIT,
            # Whether new rooms get invite links (a code alone then only knocks).
            "invite_links": room_routes.INVITE_LINKS,
            "protocol_version": PROTOCOL_VERSION,
            "min_supported_protocol": MIN_SUPPORTED_PROTOCOL,
            "rooms": rooms().room_count,
            # "memory" means per-instance limits: fine for one relay, a speed bump
            # only when several run behind a load balancer (see limits.py).
            "rate_limit_backend": limits.BACKEND,
            # Where room codes live: "sqlite", "memory" (lost on restart) or "redis".
            "room_store": store_kind(getattr(rooms(), "_store", None)),
            # Capacity and rate limits in force, 0 meaning unlimited.
            "limits": config.limits_summary(),
        }
