"""The HTTP API for rooms: create one, find one by repository, and (for its
owner) check, bind and re-invite. The owner's webhooks are webhooks.py.

Every route is rate-limited per address. POST /rooms needs no credentials;
what changes or reveals a room's access needs its owner token.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Optional

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, model_validator

try:
    from . import config, limits
    from .limits import check_repo_lookup_async, check_room_creation_async, client_ip
    from .models import RoomSettings
    from .room import (
        DEFAULT_SETTINGS,
        Room,
        hash_owner_token,
        new_invite_secret,
        new_owner_token,
        settings_problem,
    )
    from .room_manager import (
        CreatorRoomLimitError,
        RepoAlreadyBoundError,
        RoomManager,
        is_plausible_code,
        is_plausible_repo_key,
        normalize_room_code,
        redact_code,
    )
    from .store import StoreReadError
except ImportError:  # Render runs with rootDir=server as a flat module tree
    if __package__:  # imported as server.*: a real missing dependency, not the flat tree
        raise
    import config  # type: ignore[no-redef]
    import limits  # type: ignore[no-redef]
    from limits import check_repo_lookup_async, check_room_creation_async, client_ip  # type: ignore[no-redef]
    from models import RoomSettings  # type: ignore[no-redef]
    from room import (  # type: ignore[no-redef]
        DEFAULT_SETTINGS,
        Room,
        hash_owner_token,
        new_invite_secret,
        new_owner_token,
        settings_problem,
    )
    from room_manager import (  # type: ignore[no-redef]
        CreatorRoomLimitError,
        RepoAlreadyBoundError,
        RoomManager,
        is_plausible_code,
        is_plausible_repo_key,
        normalize_room_code,
        redact_code,
    )
    from store import StoreReadError  # type: ignore[no-redef]

log = logging.getLogger("relay")

# Whether POST /rooms gives new rooms an invite secret (HIVELANE_INVITE_LINKS,
# on by default). A module constant so a test can patch it.
INVITE_LINKS = config.SETTINGS.invite_links


class CreateRoomRequest(BaseModel):
    """Optional POST /rooms body: start the room with these conflict windows.

    HTTP-only, so it lives here rather than in models.py, whose models are the
    WebSocket frames mirrored in hivelane/protocol.py. Unlike a join, a bad
    request here is refused (422): the caller is waiting on the response and can
    fix it, whereas a join's settings come from a committed file.
    """

    settings: Optional[RoomSettings] = None
    repo_key: Optional[str] = None

    @model_validator(mode="after")
    def _settings_are_enforceable(self) -> CreateRoomRequest:
        if self.settings is not None:
            problem = settings_problem(self.settings)
            if problem is not None:
                raise ValueError(problem)
        if self.repo_key is not None and not is_plausible_repo_key(
            self.repo_key.strip().lower()
        ):
            raise ValueError("Invalid repo_key: expected 64-character sha256 hex digest")
        return self


class BindRepoRequest(BaseModel):
    """POST /rooms/{code}/repo body: bind (or with None unbind) a hashed repo key."""

    repo_key: Optional[str] = None

    @model_validator(mode="after")
    def _repo_key_is_valid(self) -> BindRepoRequest:
        if self.repo_key is not None and not is_plausible_repo_key(
            self.repo_key.strip().lower()
        ):
            raise ValueError("Invalid repo_key: expected 64-character sha256 hex digest")
        return self


def install(app: FastAPI, rooms: Callable[[], RoomManager]) -> None:
    """Add the room routes to app. `rooms` is looked up per request, so tests
    can swap the room manager."""

    @app.post("/rooms")
    async def create_room(
        request: Request, body: Optional[CreateRoomRequest] = None
    ) -> dict[str, object]:
        """Generate a fresh room code. The room code is the shared secret:
        whoever has it can join, same trust model as a Google Docs share link,
        unless an owner turns on join approval or binds the room to a repo.

        The body is optional: no body creates a room on the default windows,
        exactly as before settings existed. The response echoes the windows in
        force so a CLI can show them without joining first.

        The response also carries owner_token, returned this once and never
        stored (the relay keeps its SHA-256). A join presenting it is an owner:
        it may approve joiners and set the room's join policy. And invite_secret,
        the secret a share link carries (`#invite=`): a join presenting it is let
        in without approval, while a join with the code alone waits for an owner.

        Unauthenticated, so it is rate-limited per IP, a room nobody joins is
        evicted (code and all) after HIVELANE_UNCLAIMED_ROOM_TTL_SECONDS
        (room_manager.UNCLAIMED_ROOM_TTL_SECONDS), and with HIVELANE_MAX_ROOMS
        set one IP (or IPv6 /64) holds at most HIVELANE_MAX_ROOMS_PER_CREATOR
        live rooms at once, joined or not (429 past it). Together they stop one
        address from holding HIVELANE_MAX_ROOMS, and bound how fast a script can
        grow an unlimited relay's memory.
        """
        room_manager = rooms()
        # Off the event loop when the limiter is Redis-backed.
        allowance = await check_room_creation_async(request)
        if not allowance.allowed:
            log.warning("Room creation rate-limited for %s", client_ip(request))
            raise HTTPException(
                status_code=429,
                detail="Too many rooms created from this address. Try again later.",
                headers={"Retry-After": str(allowance.retry_after_seconds)},
            )

        settings = body.settings if body is not None else None
        repo_key = body.repo_key if body is not None else None
        try:
            room_id = room_manager.create_room(
                settings, repo_key=repo_key, creator=limits.rate_key(request)
            )
        except RepoAlreadyBoundError as exc:
            raise HTTPException(
                status_code=409,
                detail="This repository already has a room on this relay.",
            ) from exc
        except CreatorRoomLimitError as exc:
            # This caller's share is used up; the relay itself still has room.
            log.warning("Room creation refused for %s: %s", client_ip(request), exc)
            raise HTTPException(status_code=429, detail=str(exc)) from exc
        except RuntimeError as exc:
            # 503 means the relay itself is full, not that this caller is throttled;
            # the dashboard shows different copy for each.
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        owner_token = new_owner_token()
        invite_secret = new_invite_secret() if INVITE_LINKS else None
        room = room_manager.get(room_id)
        if room is not None:
            room.set_owner_hash(hash_owner_token(owner_token))
            if invite_secret is not None:
                room.set_invite_secret(invite_secret, owner_token)
            room_manager.save_access(room_id, room)
        effective = settings if settings is not None else DEFAULT_SETTINGS
        reply: dict[str, object] = {
            "room_id": room_id,
            "settings": effective.model_dump(),
            "owner_token": owner_token,
        }
        if invite_secret is not None:
            reply["invite_secret"] = invite_secret
        if room is not None and room.repo_key is not None:
            reply["repo_key"] = room.repo_key
        return reply

    @app.get("/rooms/by-repo/{repo_key}")
    async def lookup_room_by_repo(repo_key: str, request: Request) -> dict[str, str]:
        """Find a room bound to a hashed repository lookup key.

        Rate-limited like room creation and WebSocket handshakes so public callers
        cannot probe arbitrary repository hashes faster than normal client startup.
        """
        room_manager = rooms()
        allowance = await check_repo_lookup_async(request)
        if not allowance.allowed:
            log.warning("Repo lookup rate-limited for %s", client_ip(request))
            raise HTTPException(
                status_code=429,
                detail="Too many repository lookups from this address. Try again later.",
                headers={"Retry-After": str(allowance.retry_after_seconds)},
            )
        normalized = repo_key.strip().lower()
        if not is_plausible_repo_key(normalized):
            raise HTTPException(status_code=422, detail="Invalid repository lookup key")
        try:
            room_id = room_manager.find_by_repo_key(normalized)
        except StoreReadError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from None
        if room_id is None:
            raise HTTPException(status_code=404, detail="No room found for this repository")
        return {"room_id": room_id}

    @app.get("/rooms/{code}", response_model=None)
    async def room_info(
        code: str,
        request: Request,
        x_hivelane_owner_token: Optional[str] = Header(default=None),
    ) -> JSONResponse | dict[str, object]:
        """Whether a room this caller owns is still alive, and when it expires.

        For the dashboard's "Your rooms" list, which keeps owner tokens for codes
        that may have expired or finished long ago. Owner only, and deliberately
        one answer for every failure: an unknown code, a dead one and a wrong or
        missing token all get the same 404, so the endpoint cannot be used to
        find out which codes exist. Rate-limited with the repository lookups.
        Never revives a room (room_manager.owner_room_expiry reads the store)."""
        room_manager = rooms()
        allowance = await check_repo_lookup_async(request)
        if not allowance.allowed:
            raise HTTPException(
                status_code=429,
                detail="Too many room requests from this address. Try again later.",
                headers={"Retry-After": str(allowance.retry_after_seconds)},
            )
        try:
            expires_at = room_manager.owner_room_expiry(code, x_hivelane_owner_token)
        except StoreReadError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from None
        if expires_at is None:
            # "alive": false, not just a 404: a relay that predates this endpoint
            # also answers 404 (no such route), and the dashboard must not take
            # that for "gone" and throw away owner tokens of rooms that are fine.
            return JSONResponse(status_code=404, content={"detail": "Room not found", "alive": False})
        return {"alive": True, "expires_at": expires_at}

    @app.post("/rooms/{code}/repo")
    async def bind_room_repo(
        code: str,
        body: BindRepoRequest,
        request: Request,
        x_hivelane_owner_token: Optional[str] = Header(default=None),
    ) -> dict[str, object]:
        """Bind or unbind a room's hashed repository lookup key (owner only)."""
        room_manager = rooms()
        allowance = await check_repo_lookup_async(request)
        if not allowance.allowed:
            raise HTTPException(
                status_code=429,
                detail="Too many room requests from this address. Try again later.",
                headers={"Retry-After": str(allowance.retry_after_seconds)},
            )
        normalized = normalize_room_code(code)
        # Turn garbage away before it reaches the store (or its log lines).
        if not is_plausible_code(normalized):
            raise HTTPException(status_code=404, detail="Room not found")
        try:
            room = room_manager.get(normalized)
        except StoreReadError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from None
        if room is None:
            raise HTTPException(status_code=404, detail="Room not found")
        if not room.verify_owner_token(x_hivelane_owner_token):
            raise HTTPException(status_code=403, detail="Owner token required")
        try:
            room_manager.bind_repo(normalized, body.repo_key)
        except RepoAlreadyBoundError as exc:
            raise HTTPException(
                status_code=409,
                detail="This repository already has a room on this relay.",
            ) from exc
        return {
            "room_id": normalized,
            "repo_key": room.repo_key,
        }

    async def _owned_room(
        code: str, request: Request, owner_token: Optional[str]
    ) -> tuple[str, Room]:
        """The room `code` names when owner_token is its owner token. Unknown
        room and wrong token are the same 404, so this cannot be used to probe
        for codes or tokens; rate-limited like repository lookups."""
        room_manager = rooms()
        allowance = await check_repo_lookup_async(request)
        if not allowance.allowed:
            raise HTTPException(
                status_code=429,
                detail="Too many room requests from this address. Try again later.",
                headers={"Retry-After": str(allowance.retry_after_seconds)},
            )
        normalized = normalize_room_code(code)
        if not is_plausible_code(normalized):
            raise HTTPException(status_code=404, detail="Room not found")
        try:
            room = room_manager.get(normalized)
        except StoreReadError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from None
        if room is None or not room.verify_owner_token(owner_token):
            raise HTTPException(status_code=404, detail="Room not found")
        return normalized, room

    @app.get("/rooms/{code}/invite")
    async def get_room_invite(
        code: str,
        request: Request,
        x_hivelane_owner_token: Optional[str] = Header(default=None),
    ) -> dict[str, object]:
        """The room's current invite secret, for its owner (to print the share
        link again). invite_secret is null for a room without invite links."""
        room_id, room = await _owned_room(code, request, x_hivelane_owner_token)
        return {
            "room_id": room_id,
            "invite_required": room.invite_required,
            "invite_secret": room.invite_secret(x_hivelane_owner_token),
        }

    @app.post("/rooms/{code}/invite/rotate")
    async def rotate_room_invite(
        code: str,
        request: Request,
        x_hivelane_owner_token: Optional[str] = Header(default=None),
    ) -> dict[str, object]:
        """Replace the invite secret (owner only): links carrying the old one
        stop admitting and only ask. On a room without invite links, this turns
        them on."""
        room_id, room = await _owned_room(code, request, x_hivelane_owner_token)
        secret = room.rotate_invite(x_hivelane_owner_token)
        rooms().save_access(room_id, room)
        log.info("Room %s invite link rotated", redact_code(room_id))
        await room.send_to_owners(room.access_update())
        return {"room_id": room_id, "invite_required": True, "invite_secret": secret}
