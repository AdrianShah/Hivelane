"""The relay's HTTP API for rooms, as the CLI uses it: create one, find the one
bound to a repository, bind it, ask whether it still exists, and read or rotate
its invite secret. Knows nothing of the checkout or its config files (that is
hivelane/room_config.py).

Tests replace http_client here; callers in other modules reach it as
`relay_rooms.http_client`.
"""

from __future__ import annotations

from hivelane.cli_common import ConfigError
from hivelane.room_args import normalize_room

# Type checkers treat any name TYPE_CHECKING as True.
TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any, Optional


# Relay HTTP calls (room creation, doctor's probes).
HTTP_TIMEOUT = 10.0


def http_origin(relay: str) -> str:
    """`ws://host:8000/ws` -> `http://host:8000`: where the relay's HTTP API lives."""
    base = relay.strip().rstrip("/")
    if base.endswith("/ws"):
        base = base[: -len("/ws")]
    if base.startswith("wss://"):
        return "https://" + base[len("wss://") :]
    if base.startswith("ws://"):
        return "http://" + base[len("ws://") :]
    return base


def http_client(timeout: float = HTTP_TIMEOUT) -> Any:
    import httpx

    return httpx.Client(timeout=timeout, follow_redirects=True)


def _retry_hint(raw: Optional[str]) -> str:
    try:
        seconds = int(raw or "")
    except ValueError:
        return "Try again later"
    if seconds >= 120:
        return f"Try again in about {round(seconds / 60)} minutes"
    return f"Try again in {seconds} seconds"


def create_room_with_owner(
    relay: str, *, repo_key: Optional[str] = None
) -> tuple[str, Optional[str], Optional[str]]:
    """(room code, owner token or None, invite secret or None) from POST
    /rooms. The token makes whoever holds it the room's owner (join
    approvals); the invite secret goes in the share link and lets whoever
    opens it in without approval. A relay that predates either sends none."""
    import httpx

    origin = http_origin(relay)
    url = f"{origin}/rooms"
    post_kwargs: dict[str, Any] = {"json": {"repo_key": repo_key}} if repo_key else {}
    try:
        with http_client() as client:
            response = client.post(url, **post_kwargs)
    except httpx.TimeoutException:
        raise ConfigError(
            f"the relay at {origin} did not answer within {HTTP_TIMEOUT:.0f}s. "
            "Check your network, or point at another relay with --relay URL."
        ) from None
    except httpx.HTTPError as exc:
        raise ConfigError(
            f"cannot reach the relay at {origin} ({exc.__class__.__name__}: {exc}). "
            "Is it running? Point at another one with --relay URL, or join an "
            "existing room with --room CODE."
        ) from None
    if response.status_code == 429:
        raise ConfigError(
            "the relay is rate-limiting room creation from your address. "
            f"{_retry_hint(response.headers.get('Retry-After'))}, or join a "
            "teammate's room with `hivelane up --room CODE`."
        )
    if response.status_code == 409:
        raise ConfigError(
            "this repository already has a room on the relay; re-run `hivelane up` "
            "to find and join it, or pass `--no-repo-lookup` for a separate room."
        )
    if response.status_code == 503:
        raise ConfigError(
            f"the relay at {origin} is full and cannot create rooms right now. "
            "Try again later, join an existing room with --room CODE, or run "
            "your own relay and pass --relay URL."
        )
    if response.status_code >= 400:
        raise ConfigError(f"the relay at {origin} refused to create a room (HTTP {response.status_code})")
    try:
        body = response.json()
        room = body["room_id"]
    except (ValueError, KeyError, TypeError):
        raise ConfigError(f"unexpected answer from {url}: no room_id in the response") from None
    if not isinstance(room, str):
        raise ConfigError(f"unexpected answer from {url}: room_id is not a string")
    owner = body.get("owner_token") if isinstance(body, dict) else None
    invite = body.get("invite_secret") if isinstance(body, dict) else None
    return (
        normalize_room(room),
        owner if isinstance(owner, str) and owner else None,
        invite if isinstance(invite, str) and invite else None,
    )


def lookup_room_by_repo(relay: str, repo_key: str) -> Optional[str]:
    """Ask the relay whether a room is already bound to `repo_key`."""
    import httpx

    origin = http_origin(relay)
    url = f"{origin}/rooms/by-repo/{repo_key}"
    try:
        with http_client() as client:
            response = client.get(url)
    except httpx.TimeoutException:
        raise ConfigError(
            f"the relay at {origin} did not answer within {HTTP_TIMEOUT:.0f}s. "
            "Check your network, or point at another relay with --relay URL."
        ) from None
    except httpx.HTTPError as exc:
        raise ConfigError(
            f"cannot reach the relay at {origin} ({exc.__class__.__name__}: {exc}). "
            "Is it running? Point at another one with --relay URL, or join an "
            "existing room with --room CODE."
        ) from None
    if response.status_code in (404, 405, 501):
        return None
    if response.status_code == 429:
        raise ConfigError(
            "the relay is rate-limiting repository lookups from your address. "
            f"{_retry_hint(response.headers.get('Retry-After'))}, or pass "
            "`hivelane up --room CODE`."
        )
    if response.status_code >= 400:
        raise ConfigError(
            f"the relay at {origin} refused repository lookup (HTTP {response.status_code})"
        )
    try:
        body = response.json()
        room = body["room_id"]
    except (ValueError, KeyError, TypeError):
        raise ConfigError(f"unexpected answer from {url}: no room_id in the response") from None
    if not isinstance(room, str) or not room.strip():
        raise ConfigError(f"unexpected answer from {url}: room_id is not a string")
    return normalize_room(room)


def bind_room_repo(relay: str, room: str, owner_token: str, repo_key: str) -> bool:
    """Tell the relay which repo a room we own belongs to, so a teammate who
    clones it and runs `hivelane up` is pointed at this room instead of
    getting one of their own. Best-effort: the invite link works regardless."""
    import httpx

    try:
        with http_client(timeout=3.0) as client:
            response = client.post(
                f"{http_origin(relay)}/rooms/{room}/repo",
                json={"repo_key": repo_key},
                headers={"X-Hivelane-Owner-Token": owner_token},
            )
    except (httpx.HTTPError, ConfigError):
        return False
    return response.status_code == 200


def owned_room_gone(relay: str, room: str, owner_token: str) -> bool:
    """Whether the relay says a room we own no longer exists (GET
    /rooms/<code>). Only its explicit `"alive": false` counts: a relay that is
    unreachable, asleep, throttling or too old to know must not cost anyone a
    room that is fine."""
    import httpx

    try:
        with http_client(timeout=3.0) as client:
            response = client.get(
                f"{http_origin(relay)}/rooms/{room}", headers={"X-Hivelane-Owner-Token": owner_token}
            )
        body = response.json()
    except (httpx.HTTPError, ValueError, ConfigError):
        return False
    return response.status_code == 404 and isinstance(body, dict) and body.get("alive") is False


def fetch_invite_secret(
    relay: str, room: str, owner_token: str, *, rotate: bool = False
) -> Optional[str]:
    """The room's invite secret from the relay, for its owner (GET
    /rooms/<code>/invite), or a fresh one (POST .../invite/rotate). Reading
    is best-effort (None when the relay cannot say); rotating raises."""
    import httpx

    origin = http_origin(relay)
    url = f"{origin}/rooms/{room}/invite" + ("/rotate" if rotate else "")
    headers = {"X-Hivelane-Owner-Token": owner_token}
    try:
        with http_client(timeout=HTTP_TIMEOUT if rotate else 3.0) as client:
            response = client.post(url, headers=headers) if rotate else client.get(url, headers=headers)
    except httpx.HTTPError as exc:
        if not rotate:
            return None
        raise ConfigError(f"cannot reach the relay at {origin} ({exc.__class__.__name__}: {exc})") from None
    if response.status_code != 200:
        if not rotate:
            return None
        if response.status_code == 404:
            raise ConfigError(
                f"the relay does not know room {room} with this machine's owner token "
                "(the room expired, or another machine owns it)"
            )
        raise ConfigError(f"the relay at {origin} refused to rotate the invite link (HTTP {response.status_code})")
    try:
        secret = response.json().get("invite_secret")
    except (ValueError, AttributeError):
        return None
    return secret if isinstance(secret, str) and secret else None
