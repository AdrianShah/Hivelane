"""Relay server: accepts WebSocket connections from hivelane daemons (named room
members, one per agent) and dashboards (spectators), keeps per-room state in
memory, answers pre-edit checks point-to-point, and broadcasts activity to the
room as a debounced feed.

This module is the app: middleware, the one RoomManager and webhook service of
this process, the gauges read from them, and which module serves what:

    room_routes.py, status_routes.py, webhooks.py   the HTTP routes
    ws_sessions.py                                  one WebSocket connection
    join_handshake.py                               who may join, and as whom
    *_relay.py, brief.py, history.py, ...           one module per message family

Run from the repo root:
    uvicorn server.main:app --host 0.0.0.0 --port 8000 --reload
To share a local relay with teammates, expose it with e.g. `ngrok http 8000`;
deployed relays run from the Dockerfile image.
"""

from __future__ import annotations

import logging

from fastapi import FastAPI, WebSocket
from fastapi.middleware.cors import CORSMiddleware

try:
    from . import (
        config,
        dashboard,
        directory,
        limits,
        logging_config,
        metrics,
        room_routes,
        status_routes,
        webhooks,
        ws_sessions,
    )
    from .headers import SecurityHeadersMiddleware
    from .room import add_event_sink
    from .room_manager import RoomManager
except ImportError:  # Render runs with rootDir=server as a flat module tree
    # Imported as server.main (installed, or from the repo root), an
    # ImportError is a genuinely missing dependency. Falling through would
    # import whatever top-level `config` module happens to be on sys.path.
    if __package__:
        raise
    import config  # type: ignore[no-redef]
    import dashboard  # type: ignore[no-redef]
    import directory  # type: ignore[no-redef]
    import limits  # type: ignore[no-redef]
    import logging_config  # type: ignore[no-redef]
    import metrics  # type: ignore[no-redef]
    import room_routes  # type: ignore[no-redef]
    import status_routes  # type: ignore[no-redef]
    import webhooks  # type: ignore[no-redef]
    import ws_sessions  # type: ignore[no-redef]
    from headers import SecurityHeadersMiddleware  # type: ignore[no-redef]
    from room import add_event_sink  # type: ignore[no-redef]
    from room_manager import RoomManager  # type: ignore[no-redef]

logging_config.configure()
log = logging.getLogger("relay")

app = FastAPI(
    title="Hivelane relay",
    # The interactive API docs serve nothing a client needs, and the
    # dashboard CSP breaks them anyway: off in production.
    docs_url=None if config.IS_PRODUCTION else "/docs",
    redoc_url=None if config.IS_PRODUCTION else "/redoc",
    openapi_url=None if config.IS_PRODUCTION else "/openapi.json",
    # With several relay instances, keep this one's room leases alive while it
    # runs and hand them back at shutdown (see directory.py). A single instance
    # holds no leases, and this does nothing.
    lifespan=lambda _app: directory.maintain_leases(lambda: room_manager),
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=list(config.CORS_ORIGINS),
    allow_origin_regex=config.CORS_ORIGIN_REGEX,
    allow_credentials=False,
    # DELETE: the dashboard's webhook panel. The owner-token header: that
    # panel, and checking which of "your rooms" are still alive.
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", webhooks.OWNER_TOKEN_HEADER],
)
# Added after CORS so it wraps it: preflights and error responses get the
# headers too. See headers.py for what is sent and why.
app.add_middleware(SecurityHeadersMiddleware, hsts=config.HSTS_ENABLED)
# Outermost: an upgrade for a room another instance owns is answered with
# fly-replay (on Fly.io) before any route accepts it. Looked up per call so
# tests can swap room_manager.
app.add_middleware(directory.RoomAffinityMiddleware, router=lambda: room_manager)
# The bundled dashboard (Docker image, `hivelane relay`), when
# HIVELANE_STATIC_DIR points at a build. Only answers what no route matches.
dashboard.install(app)

log.info(
    "Hivelane relay configured: env=%s cors_origins=%s cors_origin_regex=%s "
    "trust_proxy_header=%s client_ip_from=%s room_message_limit=%s/min hsts=%s "
    "max_rooms=%s max_members=%s",
    config.ENV,
    ", ".join(config.CORS_ORIGINS),
    config.CORS_ORIGIN_REGEX or "-",
    config.TRUST_PROXY_HEADER,
    limits.client_ip_source(),
    config.ROOM_MESSAGE_LIMIT or "unlimited",
    config.HSTS_ENABLED,
    config.MAX_ROOMS or "unlimited",
    config.MAX_MEMBERS or "unlimited",
)

# Annotated because the callbacks above refer to it before this line.
room_manager: RoomManager = RoomManager()

# --- owner webhooks (server/webhooks.py) ----------------------------------------
# Looked up through room_manager on every call, so tests can swap it.
webhook_service = webhooks.WebhookService(
    load=lambda code: room_manager.load_webhooks(code),
    save=lambda code, record: room_manager.save_webhooks(code, record),
    owner_check=lambda code, token: room_manager.verify_owner_token(code, token),
)
webhooks.install(app, lambda: webhook_service)
add_event_sink(lambda room, payload: webhook_service.observe(room, payload))
# An evicted room's cached webhooks and notice budget go with it.
room_manager.evict_listeners.append(lambda code: webhook_service.forget(code))

metrics.register_gauge(
    "hivelane_rooms_live",
    "Rooms with in-memory state in this process.",
    lambda: room_manager.room_count,
)
metrics.register_gauge(
    "hivelane_rooms_durable",
    "Valid room codes in the room store, live or not.",
    lambda: room_manager.durable_room_count,
    # A store round trip (Redis/SQLite) per scrape: cached.
    cache_seconds=15,
)
metrics.register_gauge(
    "hivelane_members",
    "Named agents connected across all rooms.",
    lambda: room_manager.member_count,
)
metrics.register_gauge(
    "hivelane_spectators",
    "Dashboards connected across all rooms.",
    lambda: room_manager.spectator_count,
)
metrics.register_gauge(
    "hivelane_room_leases",
    "Rooms this instance owns in the shared room directory (0 without Redis).",
    lambda: room_manager.leases_held,
)

room_routes.install(app, lambda: room_manager)
status_routes.install(app, lambda: room_manager)


@app.websocket("/ws/{room_id}")
async def websocket_endpoint(socket: WebSocket, room_id: str) -> None:
    await ws_sessions.serve_connection(room_manager, socket, room_id)
