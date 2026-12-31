"""Who may come into a room: its owner, its invite link, the people it
remembers, and the joiners waiting at the door.

Everything the relay checks before it admits a socket is here, with the
hashing and wrapping of the secrets behind it. Tokens and secrets themselves
are never stored: access_record() is what the room store keeps.

Pure bookkeeping apart from a waiting joiner's future: nothing here sends a
frame or awaits. Room owns one AccessControl and tells the owners and members
what changed.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import secrets
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from typing import Optional

from fastapi import WebSocket

try:
    from . import config
    from .knobs import env_number
    from .models import AgentKind, JoinRequest, RememberedMember, RoomAccess, RoomPolicyUpdate
except ImportError:  # Render rootDir=server
    import config  # type: ignore[no-redef]
    from knobs import env_number  # type: ignore[no-redef]
    from models import (  # type: ignore[no-redef]
        AgentKind,
        JoinRequest,
        RememberedMember,
        RoomAccess,
        RoomPolicyUpdate,
    )

# Joiners from one address that may wait for approval at once.
MAX_PENDING_JOINS_PER_IP = int(env_number("HIVELANE_MAX_PENDING_JOINS_PER_IP", 2))

# Joiners that may wait for an owner's approval at once, per room. Bounded so a
# script holding sockets open cannot grow the queue (or the owners' screens).
# HIVELANE_MAX_PENDING_JOINS; 0 = unlimited.
MAX_PENDING_JOINS = config.MAX_PENDING_JOINS

# Bytes of randomness in an owner token (POST /rooms returns it once).
OWNER_TOKEN_BYTES = 32


def new_owner_token() -> str:
    """A fresh owner secret: 32 random bytes, URL-safe base64 (43 characters)."""
    return secrets.token_urlsafe(OWNER_TOKEN_BYTES)


def hash_owner_token(token: str) -> str:
    """What the relay keeps instead of the token: its SHA-256, hex.

    Unsalted on purpose: the token is 256 random bits, so there is nothing to
    precompute, and a stolen hash cannot be replayed as a token.
    """
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


# Invite links (see docs/security.md "Invite links"). The secret rides in a
# share link's URL fragment; the relay keeps its hash to check joins against,
# plus a copy wrapped under the owner token so an owner can be shown the link
# again. Member tokens remember people an owner approved (or who came in by
# invite), so a reconnect does not ask again.
INVITE_SECRET_BYTES = 24  # 192 bits, 32 URL-safe characters
MEMBER_TOKEN_BYTES = 32
# Remembered members per room; the oldest grant no socket is connected under
# is forgotten beyond this (that person is simply asked again).
# HIVELANE_MAX_REMEMBERED_MEMBERS.
MAX_REMEMBERED_MEMBERS = int(env_number("HIVELANE_MAX_REMEMBERED_MEMBERS", 256))
# Names the owner token has bound that a room keeps reserved (newest kept).
MAX_OWNER_NAMES = 16
# Longer than any secret the relay hands out: anything bigger is not one, and
# is not worth hashing.
MAX_SECRET_CHARS = 256
_WRAP_CONTEXT = b"hivelane-invite-wrap\x00"


def new_invite_secret() -> str:
    """A fresh invite secret: 24 random bytes, URL-safe base64."""
    return secrets.token_urlsafe(INVITE_SECRET_BYTES)


def new_member_token() -> str:
    return secrets.token_urlsafe(MEMBER_TOKEN_BYTES)


def _usable_secret(value: Optional[str]) -> Optional[str]:
    if not isinstance(value, str) or not value or len(value) > MAX_SECRET_CHARS:
        return None
    return value


def _keystream(owner_token: str, nonce: bytes, size: int) -> bytes:
    out = b""
    counter = 0
    while len(out) < size:
        out += hashlib.sha256(
            _WRAP_CONTEXT + nonce + counter.to_bytes(4, "big") + owner_token.encode("utf-8")
        ).digest()
        counter += 1
    return out[:size]


def wrap_invite_secret(secret: str, owner_token: str) -> dict[str, str]:
    """The invite secret encrypted under the owner token (a fresh nonce each
    time), for the store: useless without the token, which the relay never
    keeps. Lets an owner who presents the token be shown the link again."""
    nonce = secrets.token_bytes(16)
    data = secret.encode("utf-8")
    stream = _keystream(owner_token, nonce, len(data))
    return {"nonce": nonce.hex(), "ct": bytes(a ^ b for a, b in zip(data, stream)).hex()}


def unwrap_invite_secret(wrapped: object, owner_token: str) -> Optional[str]:
    """wrap_invite_secret undone, or None for a malformed record."""
    if not isinstance(wrapped, dict):
        return None
    try:
        nonce = bytes.fromhex(str(wrapped.get("nonce", "")))
        data = bytes.fromhex(str(wrapped.get("ct", "")))
    except ValueError:
        return None
    if len(nonce) != 16 or not data or len(data) > MAX_SECRET_CHARS:
        return None
    stream = _keystream(owner_token, nonce, len(data))
    try:
        return bytes(a ^ b for a, b in zip(data, stream)).decode("utf-8")
    except UnicodeDecodeError:
        return None


def _settle(decision: asyncio.Future, approve: bool) -> None:
    if not decision.done():
        decision.set_result(approve)


@dataclass
class PendingJoin:
    """Someone held at the door of an approval-required room.

    `decision` resolves True (admit) or False (decline) when an owner answers,
    or True when the policy is switched off (everyone waiting is admitted).
    """

    request_id: str
    name: str
    agent: AgentKind
    created_at: float
    decision: asyncio.Future
    # Where the joiner connects from (bounds pending joins per address).
    ip: str = ""

    def request(self) -> JoinRequest:
        return JoinRequest(
            request_id=self.request_id,
            name=self.name,
            agent=self.agent,
            timestamp=self.created_at,
        )


class AccessControl:
    """One room's access state.

    Rooms created before owner tokens: the code admits anyone who has it.
    Rooms with an owner token can require an owner to approve each new
    joiner. Rooms with an invite secret (every room created since invite
    links) admit a join that presents the secret, the owner token or a
    member token directly, and hold a join with the code alone for approval.
    """

    def __init__(self) -> None:
        # SHA-256 of the owner token POST /rooms returned; None for rooms
        # created before owner tokens, which therefore have no owners.
        self._owner_hash: Optional[str] = None
        self._require_approval = False
        # SHA-256 lookup key when the room is bound to a repository. Because the
        # room code is discoverable from the repo's remote URL via GET /rooms/by-repo,
        # non-owners joining a repo-bound room always wait for owner approval even
        # when require_approval is off.
        self._repo_key: Optional[str] = None
        # Sockets (members or spectators) that presented the owner token.
        self._owner_sockets: set[WebSocket] = set()
        # The owner token itself, in memory only, once an owner presented it
        # (never stored): what unwraps the invite secret for owners.
        self._owner_token: Optional[str] = None
        # Invite links: SHA-256 of the current invite secret, and the secret
        # wrapped under the owner token. None for rooms created before invite
        # links (the code alone admits there, as it always did).
        self._invite_hash: Optional[str] = None
        self._invite_wrap: Optional[dict[str, str]] = None
        # member_id -> {"hash", "name", "bound_name", "kind", "issued_at"}:
        # people this room remembers (a member token was issued to them),
        # oldest first. "name" is the name the token was last used under;
        # "bound_name" the one it was issued under, the only one it can bind.
        self._remembered: OrderedDict[str, dict[str, object]] = OrderedDict()
        # Names the owner token has bound, oldest first: no grant binds them.
        self._owner_names: OrderedDict[str, None] = OrderedDict()
        # Socket -> the member_id it was admitted under (revocation kicks it).
        self._socket_grants: dict[WebSocket, str] = {}
        # The access_record() this copy last loaded from or wrote to the store
        # (None: never). What changed since is this copy's own edit; the rest
        # may be stale (see RoomManager.sync_access).
        self._access_base: Optional[dict[str, object]] = None
        # request_id -> joiner waiting for approval, oldest first.
        self._pending: OrderedDict[str, PendingJoin] = OrderedDict()

    # --- the owner and the join policy ---------------------------------------

    def set_owner_hash(self, owner_hash: Optional[str]) -> None:
        self._owner_hash = owner_hash

    @property
    def has_owner(self) -> bool:
        return self._owner_hash is not None

    def verify_owner_token(self, token: Optional[str]) -> bool:
        """True if token is this room's owner token. Compared as hashes in
        constant time, so timing says nothing about how close a guess was."""
        token = _usable_secret(token)
        if token is None or self._owner_hash is None:
            return False
        if not hmac.compare_digest(hash_owner_token(token), self._owner_hash):
            return False
        self._owner_token = token
        return True

    def add_owner(self, socket: WebSocket) -> None:
        self._owner_sockets.add(socket)

    def is_owner(self, socket: WebSocket) -> bool:
        return socket in self._owner_sockets

    def drop_owner(self, socket: WebSocket) -> None:
        """Stop treating socket as an owner (it stalled or could not be reached)."""
        self._owner_sockets.discard(socket)

    @property
    def owner_sockets(self) -> list[WebSocket]:
        return list(self._owner_sockets)

    @property
    def owner_count(self) -> int:
        return len(self._owner_sockets)

    @property
    def require_approval(self) -> bool:
        return self._require_approval

    @property
    def repo_key(self) -> Optional[str]:
        return self._repo_key

    @property
    def has_repo_binding(self) -> bool:
        return self._repo_key is not None

    def set_repo_key(self, repo_key: Optional[str]) -> None:
        self._repo_key = repo_key or None

    def policy_update(self) -> RoomPolicyUpdate:
        return RoomPolicyUpdate(require_approval=self._require_approval)

    def set_require_approval(self, value: bool) -> Optional[RoomPolicyUpdate]:
        """Change the join policy. Returns the frame to broadcast, or None
        when nothing changed. Switching approval off admits everyone waiting:
        the rule they were held by no longer exists."""
        if value == self._require_approval:
            return None
        self._require_approval = value
        if not value:
            for pending in list(self._pending.values()):
                self.resolve_pending(pending.request_id, True)
        return self.policy_update()

    # --- invite links --------------------------------------------------------

    @property
    def invite_required(self) -> bool:
        """True when a join needs the invite secret (or a token) to skip
        approval: every room created since invite links."""
        return self._invite_hash is not None

    def set_invite_secret(self, secret: str, owner_token: str) -> None:
        """Make secret the room's invite secret (replacing any earlier one)."""
        self._invite_hash = hash_owner_token(secret)
        self._invite_wrap = wrap_invite_secret(secret, owner_token)

    def verify_invite_secret(self, secret: Optional[str]) -> bool:
        """True if secret is the current invite secret (constant time). A
        rotated, wrong or missing one is False, all alike."""
        secret = _usable_secret(secret)
        if secret is None or self._invite_hash is None:
            return False
        return hmac.compare_digest(hash_owner_token(secret), self._invite_hash)

    def invite_secret(self, owner_token: Optional[str] = None) -> Optional[str]:
        """The current invite secret, unwrapped with the owner token (the one
        given, else the one an owner socket presented). None without either,
        or for a room without invite links."""
        token = _usable_secret(owner_token) or self._owner_token
        if token is None or self._invite_hash is None:
            return None
        secret = unwrap_invite_secret(self._invite_wrap, token)
        if secret is None or not self.verify_invite_secret(secret):
            return None
        return secret

    def rotate_invite(self, owner_token: Optional[str] = None) -> Optional[str]:
        """A fresh invite secret replaces the old one, whose links then only
        knock. Remembered members keep their tokens. None without the owner
        token (it wraps the new secret)."""
        token = _usable_secret(owner_token) or self._owner_token
        if token is None or not self.has_owner:
            return None
        secret = new_invite_secret()
        self.set_invite_secret(secret, token)
        return secret

    # --- remembered members --------------------------------------------------

    def verify_member_token(self, token: Optional[str]) -> Optional[str]:
        """The member_id token was issued under, or None (wrong, revoked or
        forgotten). Every grant is compared, in constant time each."""
        token = _usable_secret(token)
        if token is None or not self._remembered:
            return None
        wanted = hash_owner_token(token)
        found: Optional[str] = None
        for member_id, grant in self._remembered.items():
            if hmac.compare_digest(wanted, str(grant.get("hash", ""))):
                found = member_id
        return found

    def remember_member(
        self, name: str, kind: str = "member", now: Optional[float] = None
    ) -> tuple[str, str]:
        """Issue a member token for someone just admitted: (member_id, token).
        Only the token's hash is kept. The oldest grant is forgotten past
        MAX_REMEMBERED_MEMBERS, skipping grants a socket is still connected
        under (and this one): forgetting those would leave a socket an owner
        can no longer see or remove."""
        token = new_member_token()
        member_id = secrets.token_hex(8)
        self._remembered[member_id] = {
            "hash": hash_owner_token(token),
            "name": name,
            "bound_name": name,
            "kind": "dashboard" if kind == "dashboard" else "member",
            "issued_at": time.time() if now is None else now,
        }
        online = set(self._socket_grants.values())
        online.add(member_id)
        while MAX_REMEMBERED_MEMBERS > 0 and len(self._remembered) > MAX_REMEMBERED_MEMBERS:
            victim = next((mid for mid in self._remembered if mid not in online), None)
            if victim is None:
                break  # every grant is in use: keep them all revocable
            del self._remembered[victim]
        return member_id, token

    def rename_member(self, member_id: str, name: str) -> bool:
        """Record the name a remembered member now uses. True if it changed.
        Display only: what the grant binds stays its bound_name."""
        grant = self._remembered.get(member_id)
        if grant is None or grant.get("name") == name:
            return False
        grant["name"] = name
        return True

    def bind_grant(self, socket: WebSocket, member_id: str) -> None:
        self._socket_grants[socket] = member_id

    def forget_socket(self, socket: WebSocket) -> None:
        """socket left: it is no owner any more, and no grant is online through it."""
        self._owner_sockets.discard(socket)
        self._socket_grants.pop(socket, None)

    def grant_of(self, socket: WebSocket) -> Optional[str]:
        """The member_id socket was admitted under, if any."""
        return self._socket_grants.get(socket)

    def revoke_member(self, member_id: str) -> Optional[list[WebSocket]]:
        """Forget a remembered member. Returns the sockets connected under
        that grant (the caller disconnects them), or None for an unknown id."""
        if self._remembered.pop(member_id, None) is None:
            return None
        sockets = [s for s, grant in self._socket_grants.items() if grant == member_id]
        for socket in sockets:
            self._socket_grants.pop(socket, None)
        return sockets

    def remembered_members(self) -> list[RememberedMember]:
        online = set(self._socket_grants.values())
        return [
            RememberedMember(
                member_id=member_id,
                name=str(grant.get("name") or ""),
                kind="dashboard" if grant.get("kind") == "dashboard" else "member",
                issued_at=float(grant.get("issued_at") or 0.0),  # type: ignore[arg-type]
                online=member_id in online,
            )
            for member_id, grant in self._remembered.items()
        ]

    def access_update(self) -> RoomAccess:
        """The owners' view of who may come in (room_access)."""
        return RoomAccess(
            invite_required=self.invite_required,
            invite_secret=self.invite_secret(),
            members=self.remembered_members(),
        )

    # --- names a grant or the owner token binds ------------------------------

    def name_has_grant(self, name: str, *, exclude: str = "") -> bool:
        """True when some remembered grant (other than exclude) uses name,
        or was issued under it."""
        return any(
            member_id != exclude and name in (grant.get("name"), grant.get("bound_name"))
            for member_id, grant in self._remembered.items()
        )

    def grant_bound_name(self, member_id: str) -> Optional[str]:
        """The name a remembered member's grant was issued under (at an
        invite-link join or an owner's approval). Using the token under
        another name later never changes it."""
        grant = self._remembered.get(member_id)
        name = grant.get("bound_name") if grant else None
        return name if isinstance(name, str) else None

    def name_bound_by_grant(self, name: str) -> bool:
        """True when some remembered grant was issued under name."""
        return any(grant.get("bound_name") == name for grant in self._remembered.values())

    def is_owner_name(self, name: str) -> bool:
        """True when the owner token has bound name (reserve_owner_name)."""
        return name in self._owner_names

    def reserve_owner_name(self, name: str) -> bool:
        """Record that the owner token bound name, so no grant can bind it
        later. True if it was new. Keeps the newest MAX_OWNER_NAMES."""
        if name in self._owner_names:
            self._owner_names.move_to_end(name)
            return False
        self._owner_names[name] = None
        while len(self._owner_names) > MAX_OWNER_NAMES:
            self._owner_names.popitem(last=False)
        return True

    # --- the store's record --------------------------------------------------

    def access_record(self) -> dict[str, object]:
        """What the store keeps about access. Never a token or secret itself
        (the invite secret only wrapped under the owner token)."""
        record: dict[str, object] = {
            "owner_hash": self._owner_hash,
            "require_approval": self._require_approval,
        }
        if self._invite_hash is not None:
            record["invite_hash"] = self._invite_hash
            record["invite_wrap"] = dict(self._invite_wrap or {})
        if self._remembered:
            record["members"] = {k: dict(v) for k, v in self._remembered.items()}
        if self._owner_names:
            record["owner_names"] = list(self._owner_names)
        return record

    def load_access(self, record: Optional[dict]) -> None:
        """Restore access_record() output from the store. Tolerates a missing
        or foreign record: a room without one has no owner and no approval."""
        if not isinstance(record, dict):
            self._access_base = self.access_record()
            return
        owner_hash = record.get("owner_hash")
        self._owner_hash = (
            owner_hash if isinstance(owner_hash, str) and owner_hash else None
        )
        # Approval without an owner would hold every joiner until timeout.
        self._require_approval = bool(record.get("require_approval")) and self.has_owner
        # Likewise an invite secret: with no owner, nobody could approve the
        # code-only joins it holds.
        invite_hash = record.get("invite_hash")
        if self.has_owner and isinstance(invite_hash, str) and invite_hash:
            self._invite_hash = invite_hash
            wrap = record.get("invite_wrap")
            self._invite_wrap = (
                {"nonce": str(wrap.get("nonce", "")), "ct": str(wrap.get("ct", ""))}
                if isinstance(wrap, dict)
                else None
            )
        self._remembered = OrderedDict()
        members = record.get("members")
        if self.has_owner and isinstance(members, dict):
            grants: list[tuple[float, str, dict[str, object]]] = []
            for member_id, grant in members.items():
                if not isinstance(member_id, str) or not isinstance(grant, dict):
                    continue
                token_hash = grant.get("hash")
                if not isinstance(token_hash, str) or not token_hash:
                    continue
                raw_issued = grant.get("issued_at")
                issued = (
                    float(raw_issued)
                    if isinstance(raw_issued, (int, float)) and not isinstance(raw_issued, bool)
                    else 0.0
                )
                grants.append(
                    (
                        issued,
                        member_id,
                        {
                            "hash": token_hash,
                            "name": str(grant.get("name") or ""),
                            # Records from before bound_name: the last name.
                            "bound_name": str(
                                grant.get("bound_name", grant.get("name")) or ""
                            ),
                            "kind": "dashboard" if grant.get("kind") == "dashboard" else "member",
                            "issued_at": issued,
                        },
                    )
                )
            for _, member_id, grant in sorted(grants, key=lambda g: g[0]):
                self._remembered[member_id] = grant
        self._owner_names = OrderedDict()
        owner_names = record.get("owner_names")
        if self.has_owner and isinstance(owner_names, list):
            for name in owner_names[-MAX_OWNER_NAMES:]:
                if isinstance(name, str) and name:
                    self._owner_names[name] = None
        self._access_base = self.access_record()

    @property
    def access_base(self) -> Optional[dict[str, object]]:
        """The access record as last loaded or saved (None: never)."""
        return self._access_base

    # --- joiners waiting for approval ----------------------------------------

    def open_pending(
        self,
        name: str,
        agent: AgentKind = "unknown",
        now: Optional[float] = None,
        ip: str = "",
    ) -> Optional[PendingJoin]:
        """Queue a joiner for approval, or None when MAX_PENDING_JOINS wait
        (or MAX_PENDING_JOINS_PER_IP from this joiner's address: one leaked
        code must not let a single host squat every slot)."""
        if MAX_PENDING_JOINS > 0 and len(self._pending) >= MAX_PENDING_JOINS:
            return None
        if (
            ip
            and MAX_PENDING_JOINS_PER_IP > 0
            and sum(1 for p in self._pending.values() if p.ip == ip)
            >= MAX_PENDING_JOINS_PER_IP
        ):
            return None
        pending = PendingJoin(
            request_id=uuid.uuid4().hex,
            name=name,
            agent=agent,
            created_at=time.time() if now is None else now,
            decision=asyncio.get_running_loop().create_future(),
            ip=ip,
        )
        self._pending[pending.request_id] = pending
        return pending

    def resolve_pending(self, request_id: str, approve: bool) -> bool:
        """Answer a pending join. False for an unknown or already-answered id.

        The waiting joiner's future belongs to the loop its socket runs on.
        Under uvicorn that is the only loop; anything else (e.g. a test
        client that gives each socket its own loop) is handed over safely.
        """
        pending = self._pending.get(request_id)
        if pending is None or pending.decision.done():
            return False
        loop = pending.decision.get_loop()
        try:
            running: Optional[asyncio.AbstractEventLoop] = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            _settle(pending.decision, approve)
        else:
            loop.call_soon_threadsafe(_settle, pending.decision, approve)
        return True

    def close_pending(self, request_id: str) -> None:
        pending = self._pending.pop(request_id, None)
        if pending is not None and not pending.decision.done():
            pending.decision.cancel()

    @property
    def pending_count(self) -> int:
        return len(self._pending)

    def pending_requests(self) -> list[JoinRequest]:
        """Unanswered requests, oldest first (an owner's catch-up)."""
        return [
            pending.request()
            for pending in self._pending.values()
            if not pending.decision.done()
        ]
