"""One live connection to one relay room.

RoomConnection is the relay's view of one member: it joins, keeps the socket
up, asks before an edit and reports after one, and turns what the relay sends
back into answers and notes for the agent. RepoBinding says how one repo's
events are to be handled and which connection carries them.

The daemon (hivelane/daemon.py) decides which connections exist and which one
an event goes to; nothing here knows of it.
"""

from __future__ import annotations

import asyncio
import functools
import hashlib
import json
import os
import random
import re
import sys
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional, Sequence

import websockets
from pydantic import ValidationError
from websockets.asyncio.client import connect as ws_connect

from hivelane import areas, crypto, desktop, gitinfo, provenance, redact, symbols
from hivelane import exploration as explore_mod
from hivelane import merge_order as merge_order_view
from hivelane import pending as pending_work
from hivelane.adapters import base as adapter_base
from hivelane.config import DEFAULT_SHELL_EDITS, ConfigFileError, room_key_env_name
from hivelane.constants import DEFAULT_SERVER
from hivelane.depgraph import DepTracker
from hivelane.edit_content import (
    clean_text,
    edit_symbols,
    is_always_warn_file,
    placed_symbols,
    post_edit_work,
    truncate_utf8,
)
from hivelane.events import EventAck, NormalizedEvent
from hivelane.ignore import IgnoreRules
from hivelane.names import relay_user_id
from hivelane.negotiate import NegotiationInbox
from hivelane.outcome_book import OutcomeBook
from hivelane.protocol import (
    AGENT_KINDS,
    E2E_MAX_CHARS,
    PROTOCOL_VERSION,
    ActivityMessage,
    AgentKind,
    Brief,
    BriefReply,
    BriefRequest,
    BriefUpdate,
    EditCheckRequest,
    EditCheckResponse,
    FileChange,
    FileRequest,
    IntentMessage,
    JoinDecision,
    JoinMessage,
    MemberUpdate,
    MergeOrder,
    MergeOrderRequest,
    NegotiateRequest,
    PeerTouch,
    PendingChanges,
    PendingFile,
    PlanConflicts,
    PlanMessage,
    PlanTask,
    RoomPolicy,
    RoomSettings,
    Task,
    TaskReply,
    TaskRequest,
)
from hivelane.repos import (
    REPO_ROOT_CACHE_SIZE,
    cached_repo_id,
    repo_id_for,
    repo_relative_path,
    repo_root,
    resolve_plan_files,
    resolves_inside,
    tracked_files,
)

BATCH_SECONDS = 1.5
EDIT_CHECK_TIMEOUT = 1.5
# How long `hivelane task ...` waits for the relay's task_reply.
TASK_REPLY_TIMEOUT = 5.0
# How long `hivelane order` waits for the relay's merge_order.
ORDER_REPLY_TIMEOUT = 5.0
# The relay takes one task change per member every 0.2 s: a burst (a script
# adding several tasks) is paced here instead of refused.
TASK_RATE_RETRIES = 8
TASK_RATE_RETRY_SECONDS = 0.25
MAX_BACKOFF = 30.0
# The relay's close code for a room it does not have (server/main.py).
CLOSE_ROOM_NOT_FOUND = 4404
SHUTDOWN_GRACE = 5.0
# How long a stopping connection waits for its outbox to reach the relay
# before closing the socket anyway.
FLUSH_GRACE = 1.0
OLD_CONTENT_CACHE_SIZE = 512
# Total characters of whole-file contents the pre_edit cache may hold; files
# larger than symbols.MAX_SOURCE_BYTES are not cached at all (they would get
# neither symbols nor a diff anyway).
OLD_CONTENT_BUDGET = 32 * 1024 * 1024

# Size caps, kept under the relay's (server/config.py) so it never has to cut
# or refuse what we send. A frame over the relay's 512 KB closes the socket
# (1009), so frames are kept well under it.
MAX_FRAME_BYTES = 400 * 1024
# A prompt or plan summary (the relay keeps 4 KB).
MAX_TEXT_BYTES = 4 * 1024
# Files per activity message (the relay keeps 50).
MAX_FILES_PER_MESSAGE = 50
# The relay drops a member's activity, intent or plan sent less than 0.5 s
# after the previous one of the same kind (server/main.py
# ACTIVITY_MIN_INTERVAL_SECONDS); sends of those kinds are spaced by this.
PACED_KINDS = ("activity", "intent", "plan", "pending_changes", "exploration")
SEND_SPACING = 0.6
# A connection only counts as stable (and the reconnect backoff resets) after
# being admitted for this long; a relay that accepts then drops is backed off.
STABLE_SECONDS = 30.0
BACKOFF_JITTER = 0.2
# A join an owner must approve: the relay holds it for 5 minutes, then answers
# "approval timed out" (server/main.py REASON_APPROVAL_*, short and stable).
# That is not a refusal, so the daemon asks again after APPROVAL_RETRY_SECONDS,
# up to APPROVAL_ATTEMPTS asks in all (about half an hour), and stays "waiting"
# meanwhile. A full approval queue is retried the same way. Only an owner's
# decline, or no answer at all after the last ask, ends the join.
APPROVAL_TIMED_OUT = "approval timed out"
APPROVAL_DECLINED = "an owner declined your request"
APPROVAL_QUEUE_FULL_PREFIX = "too many join requests are waiting"
# An owner revoked the grant this connection was admitted under
# (server/main.py REASON_MEMBER_REVOKED).
MEMBER_REVOKED = "an owner removed you from this room"
APPROVAL_RETRY_SECONDS = 60.0
APPROVAL_ATTEMPTS = 6
# Ordinary (non-priority) messages kept for the relay while it is unreachable,
# per room connection; the oldest is dropped beyond it. HIVELANE_OUTBOX_LIMIT
# overrides it, 0 meaning unlimited (a long outage then grows memory).
DEFAULT_OUTBOX_LIMIT = 500


def _outbox_limit(raw: Optional[str]) -> int:
    try:
        value = int((raw or "").strip())
    except ValueError:
        return DEFAULT_OUTBOX_LIMIT
    return value if value >= 0 else DEFAULT_OUTBOX_LIMIT


OUTBOX_LIMIT = _outbox_limit(os.environ.get("HIVELANE_OUTBOX_LIMIT"))
# Symbol extraction on content larger than this runs in a worker thread.
INLINE_SYMBOLS_BYTES = 40_000
# h:-token -> real name memory for an e2e room (own sends, teammates' blobs).
E2E_NAME_CACHE_SIZE = 4096
# Headroom under the relay's blob limit for JSON and base64 overhead.
# v2 seal pads the plaintext (powers of two to 16 KiB, then 16 KiB steps),
# adding up to 16 KiB before base64 (~21.8 K characters).
E2E_BLOB_BUDGET = E2E_MAX_CHARS - 24 * 1024
# Diffs inside an envelope that would not fit are cut to this many characters.
E2E_DIFF_FALLBACK_CHARS = 4000
# A join request the owner has not answered is forgotten after this long (the
# relay gives up on it well before).
JOIN_REQUEST_TTL = 900.0
# Wait queues. Mirrors server/file_queue.py RELEASE_GRACE_SECONDS: how long
# the relay keeps a released file for us before offering it to the next in
# line, so a file_released older than this no longer means "go".
RELEASE_GRACE = 10.0
# A file_released note is still shown on the session's next pre_edit for this long.
RELEASE_NOTE_TTL = 60.0
# Session-note key for whichever session of a connection asks first.
ANY_SESSION = "*"
# A ping's text as shown in the agent's chat (the relay caps it too).
NUDGE_TEXT_MAX = 280
# Files whose queue state (our place in line, a release) is remembered.
QUEUE_MEMORY = 256
# One POST /wait holds at most this long; `hivelane wait` polls in slices.
WAIT_SLICE_MAX = 30.0
# How long "a teammate is elsewhere in this file" stays said (_mark_told).
TOLD_SECONDS = 30 * 60.0
_HASH_TOKEN = re.compile(r"h:[0-9a-f]{32}")
# An unchanged report of pending work is re-sent only this often (the relay
# keeps it meanwhile).
PENDING_REFRESH_SECONDS = 600.0


def will_ask_again(event: NormalizedEvent, ack: EventAck) -> bool:
    """The hook throws this ack away and asks again once it is its turn
    (hook_fast.wait_turn), so nothing said only once may go out on it."""
    return event.hold == 0 and adapter_base.can_wait_turn(ack.model_dump(include={"decision", "queue_position", "scope"}))


async def _close_quietly(socket: Any) -> None:
    try:
        await asyncio.wait_for(socket.close(), timeout=2.0)
    except Exception:  # noqa: BLE001 - best effort
        pass


class RelayGone(Exception):
    """The relay link a hook's question went out on dropped before the answer
    came: the hook fails open at once instead of waiting out its timeout."""


@dataclass(eq=False)
class RepoBinding:
    """How events from one repo are handled, and which connection carries them.

    `root` is the path-key anchor; None (single-room mode without --root)
    means each event's git root is discovered from its cwd.
    """

    root: Optional[Path]
    connection: RoomConnection
    ignore: IgnoreRules
    share_diffs: bool = True
    # Registered on first sight from a .hivelane.toml rather than explicitly.
    auto: bool = False
    # What it was registered with, so re-registering it unchanged is a no-op.
    spec: tuple[Any, ...] = ()
    # Secret redaction for what this repo sends (`redact`, `redact_patterns`).
    redactor: redact.Redactor = field(default_factory=redact.Redactor)
    # Agents' plans become room tasks (`plan_tasks`, hivelane/plan_tasks.py).
    plan_tasks: bool = True
    # Shell commands as edits (`shell_edits`, hivelane/shell_watch.py).
    shell_edits: str = DEFAULT_SHELL_EDITS
    # Shared exploration memory (`exploration`, hivelane/exploration.py).
    exploration: str = "summaries"
    # Negotiation requests shown in agents' hook output (`negotiation_context`).
    negotiation_context: bool = True


class RoomConnection:
    """One WebSocket to one relay room under one name: the relay socket loop,
    outboxes, pending edit_checks, batches, old-content cache and peers.

    Every repo bound to the same relay, room, name and agent shares one
    connection, because the relay admits a name only once per room; messages
    still carry each repo's own repo_id and path keys.
    """

    # Outcome tracking (hivelane/outcome_book.py), set by the Daemon on every
    # connection it starts; None: not tracked.
    outcomes: Optional[OutcomeBook] = None

    def __init__(
        self,
        room: str,
        name: str,
        *,
        agent: AgentKind = "claude-code",
        server: str = DEFAULT_SERVER,
        batch_seconds: float = BATCH_SECONDS,
        edit_check_timeout: float = EDIT_CHECK_TIMEOUT,
        settings: Optional[RoomSettings] = None,
        rename_hint: str = "Re-run with a different --name.",
        e2e_key: Optional[crypto.RoomKey] = None,
        owner_token: Optional[str] = None,
        via_repo_lookup: bool = False,
        invite_secret: Optional[str] = None,
        member_token: Optional[str] = None,
        remember_tokens: bool = False,
    ) -> None:
        self.room = room
        self.name = name
        self.agent: AgentKind = agent
        # Display-only lane metadata sent on join (see JoinMessage): the lane
        # this subagent belongs to, its type, and the linked worktree it is in.
        self.parent = ""
        self.subagent_type = ""
        self.worktree = ""
        self.server = server
        self.batch_seconds = batch_seconds
        self.edit_check_timeout = edit_check_timeout
        # Team conflict windows from the repo's .hivelane.toml, sent on join.
        self.settings = settings
        self.rename_hint = rename_hint
        self._self_ids = {name, relay_user_id(name)}
        # What teammates' agents read (exploration_update; hivelane/exploration.py).
        self.exploration_peers = explore_mod.PeerExploration()
        # End-to-end encryption: the team's .hivelane.toml says e2e, and this
        # is the key derived from the room passphrase (None: not configured,
        # which is fatal rather than a fallback to cleartext).
        self.e2e_required = bool(settings is not None and settings.e2e)
        self.e2e_key = e2e_key
        # sha256 of the passphrase e2e_key came from (repos sharing this
        # connection must agree on it).
        self.key_fingerprint: Optional[str] = None
        # h:-token -> the name it hashes, learned from our own sends and from
        # teammates' decrypted blobs, so relay reasons read in real names.
        self._names: OrderedDict[str, str] = OrderedDict()
        # e2e repo tokens we sent -> our repo_id (_wire_repo_id).
        self._repo_tokens: dict[str, str] = {}
        # user_id -> that teammate's latest decrypted task (intent or plan).
        self._peer_tasks: dict[str, str] = {}
        # Room ownership (the token POST /rooms returned to whoever created
        # it): an owner socket is asked to approve joins.
        self.owner_token = owner_token
        self.via_repo_lookup = via_repo_lookup
        # The share link's invite secret (lets this join in without an
        # owner's approval) and the member token the relay issued once we were
        # let in (skips approval on every reconnect). remember_tokens: keep an
        # issued token in the personal config, so the next daemon has it too.
        self.invite_secret = invite_secret
        self.member_token = member_token
        self.remember_tokens = remember_tokens
        # As an owner: the relay's latest room_access (invite secret and
        # remembered members).
        self.room_access: Optional[dict[str, Any]] = None
        # Set while the relay holds this join for an owner's approval, and
        # kept between asks when the hold timed out and we ask again.
        self.awaiting_approval: Optional[dict[str, Any]] = None
        # Asks that ended without an answer (approval timed out, queue full).
        self.unanswered_asks = 0
        # Join requests waiting on us as an owner: request_id -> details.
        self.join_requests: OrderedDict[str, dict[str, Any]] = OrderedDict()
        # The room's join policy as last broadcast (None: never heard).
        self.require_approval: Optional[bool] = None

        # Admitted to the room: set on the relay's first ordinary frame after
        # our join (it always sends the joiner its own user_joined), not when
        # the join was merely written, so a join about to be refused or held
        # never reads as connected; cleared on fatal and on disconnect.
        self.connected = False
        self.fatal: Optional[str] = None
        self.fatal_at: Optional[float] = None
        # Set from a relay rate_limited frame; overrides the next backoff.
        self.retry_after = 0.0
        # Unix seconds of the last frame received from, or successfully sent
        # to, the relay. `connected` alone cannot tell a live link from a
        # half-open socket the OS has not noticed is dead yet.
        self.last_relay_contact: Optional[float] = None
        # Unix seconds the current relay connection was established, or None.
        self.connected_since: Optional[float] = None
        # Identity of the repo this connection was opened for, sent on join
        # (re-read from repo_root before every connect: a remote added since
        # changes it).
        self.repo_id = ""
        self.repo_root: Optional[Path] = None

        self._stop = asyncio.Event()
        self._closed = False
        self._task: Optional[asyncio.Task[None]] = None
        self._socket: Any = None
        # edit_check sits on the agent's blocking hook and gives up after
        # edit_check_timeout, so it must not queue behind a backlog of activity.
        self._priority_outbox: asyncio.Queue[str] = asyncio.Queue()
        self._outbox: asyncio.Queue[str] = asyncio.Queue()
        self._outbox_ready = asyncio.Event()
        # Held across a send so a connection drop mid-send re-sends rather than
        # silently losing the payload.
        self._inflight: Optional[str] = None
        self._pending: dict[str, asyncio.Future[EditCheckResponse]] = {}
        # request_id -> the repo-relative path asked about (the reply names it
        # by hash in an e2e room).
        self._pending_paths: dict[str, str] = {}
        # edit_checks whose hook gave up (timed out, link dropped): not sent
        # if still queued (a late one has side effects on the relay's queues).
        self._abandoned: OrderedDict[str, None] = OrderedDict()
        self._peers: set[str] = set()
        self._old_content: OrderedDict[tuple[str, str], str] = OrderedDict()
        self._old_content_chars = 0
        # Kind -> monotonic time of its last send, for SEND_SPACING.
        self._last_sent: dict[str, float] = {}

        # (repo_id, path key) -> latest change. Keyed by repo as well so one
        # flush can split into one activity message per repo.
        self._batch: dict[tuple[str, str], FileChange] = {}
        self._batch_deadline = 0.0
        self._batch_task: Optional[asyncio.Task[None]] = None
        self._last_prompt: Optional[str] = None
        # Prompt blame's local journal (hivelane/provenance.py), shared by a
        # repo's connections; `person` is the human a lane works for.
        self.provenance: Optional[provenance.Recorder] = None
        self.person: Optional[str] = None
        # Local signature-change memory for "you're editing a caller" notes.
        self.deps = DepTracker()
        # repo_id -> (branch, HEAD commit) seen at the last post_edit.
        self._heads: dict[str, tuple[str, str]] = {}
        # Plan events waiting for the relay's plan_conflicts reply, in the
        # order sent: request_id -> (session_id, future, monotonic sent-at).
        # A relay that echoes request_id is paired exactly; one that does not
        # is answered first-in-first-out.
        self._plan_waiters: OrderedDict[
            str, tuple[str, asyncio.Future[PlanConflicts], float]
        ] = OrderedDict()
        # session_id -> notes (plan conflicts, someone waiting for a file we
        # hold) to surface on that session's next pre_edit ack. "*:<repo_id>"
        # holds notes for whichever session in that repo comes first.
        self._session_notes: dict[str, str] = {}
        # Task requests (`hivelane task ...`) waiting for their task_reply.
        self._task_waiters: dict[str, asyncio.Future[TaskReply]] = {}
        # `hivelane order` requests waiting for their merge_order.
        self._order_waiters: dict[str, asyncio.Future[MergeOrder]] = {}
        # One task request at a time per connection, so a burst is paced.
        self._task_lock = asyncio.Lock()
        # Wait queues (server/file_queue.py). (repo_id, path key) -> our place
        # in line for a teammate's file: {"position", "sessions", "since"}.
        self._queued: OrderedDict[tuple[str, str], dict[str, Any]] = OrderedDict()
        # The newest warn/block about this connection's own edits, or a ping
        # from the owner, for the desktop bee and the status line (status()
        # drops it once it is ALERT_FRESH_SECONDS old).
        self.last_alert: Optional[dict[str, Any]] = None
        # Where teammates' activity goes for a ghost merge (hivelane/ghost_merge.py):
        # called with (local repo id, opened activity_update).
        self.ghost_sink: Optional[Any] = None
        # (session, subagent, repo_id, path key, teammate) -> when that session
        # was last told about them in that file (_mark_told).
        self._told: OrderedDict[tuple[str, str, str, str, str], float] = OrderedDict()
        # (repo_id, path key) -> a file_released not yet used: {"at", "sessions"}.
        self._released: OrderedDict[tuple[str, str], dict[str, Any]] = OrderedDict()
        # (repo_id, path key) -> the session that last edited it through us,
        # i.e. who a teammate's file_requested is about.
        self._last_editor: OrderedDict[tuple[str, str], str] = OrderedDict()
        # `hivelane wait` callers: (repo_id, path key) -> futures resolved with
        # how the file came free ("released" or "allowed").
        self._file_waiters: dict[tuple[str, str], list[asyncio.Future[str]]] = {}
        # Pending (unpushed) work reports: repo_id -> (what the last report
        # said, monotonic time sent, the link it went out on), so an
        # unchanged report is not re-sent and a reconnect re-sends it.
        self._pending_sent: dict[str, tuple[tuple, float, Optional[float]]] = {}
        # repo_id -> (base ref, commits behind it, files those commits change)
        # from the last scan, for the pull hint; and the (repo_id, path) pairs
        # already hinted about for that state.
        self._upstream: dict[str, tuple[str, int, frozenset[str]]] = {}
        self._pull_hinted: set[tuple[str, str]] = set()
        # Agent-to-agent negotiation threads (hivelane/negotiate.py).
        self.negotiation = NegotiationInbox(self)
        # Teammate name -> whether the relay binds it (user_joined.name_bound).
        self.peer_bound: dict[str, bool] = {}
        # The room's brief as last heard, opened; None when there is none
        # (hivelane/brief.py).
        self.brief: Optional[Brief] = None
        # Keeps the room's copy of it; set by the Daemon on the connections it
        # starts, not on lanes (one copy per room is enough).
        self.brief_desk: Any = None  # a BriefDesk
        self._brief_waiters: dict[str, asyncio.Future[BriefReply]] = {}

    @property
    def ws_url(self) -> str:
        return f"{self.server.rstrip('/')}/{self.room}"

    @property
    def live(self) -> bool:
        """Joined and admitted: worth asking the relay before an edit."""
        return self.connected and self.awaiting_approval is None and self.fatal is None

    # --- end-to-end encryption -----------------------------------------------

    def _hash(self, value: str) -> str:
        """value's h:-token (remembered, to turn relay reasons back into names)."""
        key = self.e2e_key
        if key is None or not value or value == symbols.IMPORTS:
            return value
        token = key.hash(value)
        self._remember_name(token, value)
        return token

    def content_version(self, content: str) -> str:
        """A fingerprint of one version of a file, sent with line numbers so
        the relay compares them only within one version. Keyed in an e2e room
        (the relay must not be able to confirm a guessed file content)."""
        key = self.e2e_key
        if key is not None:
            return key.hash(content)
        return hashlib.sha256(content.encode("utf-8", "surrogatepass")).hexdigest()[:32]

    def _remember_name(self, token: str, value: str) -> None:
        self._names.pop(token, None)
        self._names[token] = value
        while len(self._names) > E2E_NAME_CACHE_SIZE:
            self._names.popitem(last=False)

    def _wire_repo_id(self, repo_id: str) -> str:
        """repo_id as sent: in an e2e room a keyed token (equality kept, so
        clones still group; a guessed origin URL can no longer be confirmed)."""
        key = self.e2e_key
        token_of = getattr(key, "repo_token", None)
        if key is None or not repo_id or token_of is None:
            return repo_id
        token = token_of(repo_id)
        self._repo_tokens[token] = repo_id
        while len(self._repo_tokens) > REPO_ROOT_CACHE_SIZE:
            self._repo_tokens.pop(next(iter(self._repo_tokens)))
        return token

    def _local_repo_id(self, wire: str) -> str:
        """A repo_id from the relay as our own id, when it is one of our tokens."""
        return self._repo_tokens.get(wire, wire)

    def reveal(self, text: Optional[str]) -> Optional[str]:
        """text with every h:-token we know replaced by its real name."""
        if not text or self.e2e_key is None or "h:" not in text:
            return text
        return _HASH_TOKEN.sub(lambda m: self._names.get(m.group(0), m.group(0)), text)

    def _learn(self, envelope: dict[str, Any]) -> None:
        """Remember the hashes of every name in a decrypted envelope."""
        key = self.e2e_key
        if key is None:
            return
        def listed(value: Any) -> list[Any]:
            return value if isinstance(value, list) else []

        names: list[Any] = []
        for change in listed(envelope.get("changes")):
            if isinstance(change, dict):
                names.append(change.get("file_path"))
                names.extend(listed(change.get("symbols")))
        names.append(envelope.get("file_path"))
        names.extend(listed(envelope.get("files")))
        names.extend(listed(envelope.get("areas")))
        names.extend(listed(envelope.get("symbols")))
        names.append(envelope.get("branch"))
        for name in names:
            if isinstance(name, str) and name and name != symbols.IMPORTS:
                self._remember_name(key.hash(name), name)

    def open_blob(self, blob: str) -> Optional[tuple[str, dict[str, Any]]]:
        """(type, envelope) of a teammate's blob, learning its names; None when
        there is no key or it does not open (a teammate with the wrong key)."""
        if not blob or self.e2e_key is None:
            return None
        try:
            opened = self.e2e_key.open(blob)
        except (crypto.DecryptError, crypto.E2EUnavailable) as exc:
            print(f"hivelane: room {self.room}: cannot decrypt a teammate's message ({exc})", file=sys.stderr)
            return None
        self._learn(opened[1])
        return opened

    def _seal(
        self,
        message: ActivityMessage
        | IntentMessage
        | EditCheckRequest
        | PlanMessage
        | FileRequest
        | TaskRequest
        | PendingChanges
        | NegotiateRequest
        | BriefRequest,
    ) -> Any:
        """The e2e form of message: names hashed, content emptied, the real
        values in its blob. The relay still matches overlaps (equal names hash
        equal) but can read nothing."""
        key = self.e2e_key
        assert key is not None
        if isinstance(message, NegotiateRequest):
            return self.negotiation.seal(key, message)
        if isinstance(message, BriefRequest):
            from hivelane.brief import seal_request  # circular at import time

            return seal_request(self, key, message)
        if isinstance(message, PendingChanges):
            # Paths and symbols hashed like an edit_check's, so the relay can
            # match them; the real ones (for dashboards) only in the blob.
            blob = key.seal(
                "pending",
                {
                    "v": 1,
                    "files": [{"path": f.path, "symbols": list(f.symbols)} for f in message.files],
                    "branch": message.branch,
                    "base": message.base,
                },
            )
            # Config files go without symbols or lines: the relay cannot read
            # their names to judge them whole, so it gets nothing finer.
            files = [
                PendingFile(
                    path=self._hash(f.path),
                    symbols=[] if is_always_warn_file(f.path) else [self._hash(s) for s in f.symbols],
                    since=f.since,
                    line_ranges=[] if is_always_warn_file(f.path) else list(f.line_ranges),
                )
                for f in message.files
            ]
            return message.model_copy(
                update={
                    "files": files,
                    "branch": self._hash(message.branch),
                    "base": self._hash(message.base),
                    "base_rev": self._hash(message.base_rev),
                    "e2e": blob,
                    "repo_id": self._wire_repo_id(message.repo_id),
                }
            )
        if isinstance(message, FileRequest):
            # An edit_check-shaped envelope: the relay copies it onto the
            # file_requested a holder gets, whose daemon opens it like any
            # edit_check blob (no new envelope type for dashboards to learn).
            rel = message.file_path
            blob = key.seal("edit_check", {"v": 1, "file_path": rel, "symbols": [], "branch": ""})
            return message.model_copy(
                update={"file_path": self._hash(rel), "e2e": blob, "repo_id": self._wire_repo_id(message.repo_id)}
            )
        if isinstance(message, TaskRequest):
            # Title, body and note text only in the blob; files hashed so the
            # relay can still match reservations against edit_checks.
            content = (
                message.title or message.body or message.text or message.files
                or message.areas or message.check or message.branch or message.commit
            )
            blob = (
                key.seal(
                    "task",
                    {
                        "v": 1,
                        "title": message.title,
                        "body": message.body,
                        "text": message.text,
                        "files": list(message.files),
                        "areas": list(message.areas),
                        "check": message.check,
                        "branch": message.branch,
                        "commit": message.commit,
                    },
                )
                if content
                else ""
            )
            return message.model_copy(
                update={
                    "title": "",
                    "body": "",
                    "text": "",
                    "check": "",
                    "files": [self._hash(f) for f in message.files],
                    "areas": [self._hash(a) for a in message.areas],
                    "branch": self._hash(message.branch) if message.branch else "",
                    "commit": self._hash(message.commit) if message.commit else "",
                    "e2e": blob,
                    "repo_id": self._wire_repo_id(message.repo_id),
                }
            )
        if isinstance(message, IntentMessage):
            blob = key.seal("intent", {"v": 1, "prompt": message.prompt})
            return message.model_copy(
                update={"prompt": "", "e2e": blob, "repo_id": self._wire_repo_id(message.repo_id)}
            )
        if isinstance(message, EditCheckRequest):
            rel = message.file_path
            names, ranges = list(message.symbols), list(message.line_ranges)
            blob = key.seal(
                "edit_check",
                {"v": 1, "file_path": rel, "symbols": names, "branch": message.branch},
            )
            if is_always_warn_file(rel):
                # The relay cannot see this is a manifest/lockfile: give it
                # nothing finer than the file to judge by.
                names, ranges = [], []
            elif ranges:
                names = placed_symbols(names)
            return message.model_copy(
                update={
                    "file_path": self._hash(rel),
                    "symbol": None,
                    "symbols": [self._hash(s) for s in names],
                    "line_ranges": ranges,
                    "area_hashes": [self._hash(area) for area in areas.parent_dirs(rel)],
                    "branch": self._hash(message.branch),
                    "e2e": blob,
                    "repo_id": self._wire_repo_id(message.repo_id),
                }
            )
        if isinstance(message, PlanMessage):
            blob = key.seal(
                "plan",
                {
                    "v": 1,
                    "summary": message.summary,
                    "files": list(message.files),
                    "symbols": list(message.symbols),
                    "branch": message.branch,
                },
            )
            return message.model_copy(
                update={
                    "summary": "",
                    "files": [self._hash(f) for f in message.files],
                    "symbols": [self._hash(s) for s in message.symbols],
                    "branch": self._hash(message.branch),
                    "e2e": blob,
                    "repo_id": self._wire_repo_id(message.repo_id),
                }
            )
        # ActivityMessage
        blob = _seal_activity(key, message)
        changes = []
        for change in message.changes:
            warn_only = is_always_warn_file(change.file_path)
            changes.append(
                FileChange(
                    file_path=self._hash(change.file_path),
                    diff="",
                    symbols=[] if warn_only else [
                        self._hash(s)
                        for s in (placed_symbols(change.symbols) if change.line_ranges else change.symbols)
                    ],
                    line_ranges=[] if warn_only else list(change.line_ranges),
                    version=change.version,
                )
            )
        return message.model_copy(
            update={
                "prompt": None,
                "changes": changes,
                "branch": self._hash(message.branch),
                "base_commit": self._hash(message.base_commit),
                "e2e": blob,
                "repo_id": self._wire_repo_id(message.repo_id),
            }
        )

    def _open_peer(self, peer: PeerTouch) -> PeerTouch:
        """A relay PeerTouch with the teammate's real task, symbols and branch."""
        opened = self.open_blob(peer.e2e)
        envelope = opened[1] if opened else {}
        task = envelope.get("prompt") or envelope.get("summary") or self._peer_tasks.get(peer.user_id)
        update: dict[str, Any] = {
            "symbols": [self._names.get(s, s) for s in peer.symbols],
            "branch": self._names.get(peer.branch, peer.branch),
            # Opened: the agent's ack needs none of it, and a few teammates'
            # blobs could otherwise push the ack past the hook's size cap.
            "e2e": "",
        }
        if task and not peer.prompt:
            update["prompt"] = str(task)
        return peer.model_copy(update=update)

    def _open_response(self, response: EditCheckResponse, rel: str) -> EditCheckResponse:
        others = [self._open_peer(peer) for peer in response.others]
        return response.model_copy(
            update={
                "file_path": rel,
                "others": others,
                "reason": self.reveal(response.reason) or "",
                "suggestion": self.reveal(response.suggestion) or "",
            }
        )

    def _open_plan_conflicts(self, conflicts: PlanConflicts) -> PlanConflicts:
        opened = []
        for conflict in conflicts.conflicts:
            found = self.open_blob(conflict.e2e)
            envelope = found[1] if found else {}
            summary = envelope.get("summary") or envelope.get("prompt") or conflict.summary
            opened.append(
                conflict.model_copy(
                    update={
                        "file_path": self._names.get(conflict.file_path, conflict.file_path),
                        "summary": str(summary or ""),
                    }
                )
            )
        return conflicts.model_copy(update={"conflicts": opened})

    def _open_feed_event(self, event: dict[str, Any]) -> dict[str, Any]:
        """A feed event (dict) with a teammate's blob opened: real paths and
        diffs for depgraph, and their latest task remembered.

        In an e2e room a teammate's changes and prompt are taken only from a
        blob that opens under the room key. Cleartext ones (no blob, or one
        that does not open) could be the relay's own, so they are dropped
        before depgraph and ghost merge see them."""
        if self.e2e_key is None:
            return event
        user_id = event.get("user_id")
        if isinstance(user_id, str) and user_id in self._self_ids:
            return event
        blob = event.get("e2e")
        opened = self.open_blob(blob) if isinstance(blob, str) and blob else None
        if opened is None:
            return self._without_cleartext_content(event)
        kind, envelope = opened
        task = envelope.get("prompt") or envelope.get("summary")
        if isinstance(user_id, str) and isinstance(task, str) and task:
            self._peer_tasks[user_id] = task[:500]
            while len(self._peer_tasks) > 256:
                self._peer_tasks.pop(next(iter(self._peer_tasks)))
        if kind == "activity" and isinstance(envelope.get("changes"), list):
            opened_event = {**event, "changes": envelope["changes"], "prompt": envelope.get("prompt")}
            for key in ("branch", "base_commit"):
                if isinstance(envelope.get(key), str):
                    opened_event[key] = envelope[key]
            return opened_event
        return self._without_cleartext_content(event)

    @staticmethod
    def _without_cleartext_content(event: dict[str, Any]) -> dict[str, Any]:
        """event without the changes and prompt an e2e room's relay could
        have written (the blob, which it cannot forge, did not supply them)."""
        if "changes" not in event and "prompt" not in event:
            return event
        return {**event, "changes": [], "prompt": None}

    @property
    def queued_events(self) -> int:
        return self._outbox.qsize() + self._priority_outbox.qsize() + len(self._batch)

    def _has_backlog(self) -> bool:
        return (
            self._inflight is not None
            or not self._outbox.empty()
            or not self._priority_outbox.empty()
        )

    # --- event handling ------------------------------------------------------

    @staticmethod
    def _root_for(cwd: str, binding: RepoBinding) -> Optional[Path]:
        return binding.root if binding.root is not None else repo_root(cwd)

    async def repo_id_for_cwd(self, cwd: str, binding: RepoBinding) -> str:
        """repo_id for an event's cwd, so one connection serving agents in
        several repos still labels each message with the right one.

        Cached per root after the first lookup; that first lookup runs git in
        a worker thread so it never stalls the event loop other hooks share.
        """
        root = self._root_for(cwd, binding)
        cached = cached_repo_id(root)
        if cached is not None:
            return cached
        return await asyncio.to_thread(repo_id_for, root)

    async def handle_event(
        self,
        event: NormalizedEvent,
        binding: RepoBinding,
        *,
        same_chat: Sequence[str] = (),
        siblings: Sequence[str] = (),
        own_names: Sequence[str] = (),
    ) -> EventAck:
        """same_chat / siblings: the lanes of this event's own chat, sent on
        an edit_check so the relay leaves a hand-off out of the verdict (see
        AgentLanes.family_names). own_names: every name this machine speaks
        under in the room, whose task reservations never block it."""
        repo_id = await self.repo_id_for_cwd(event.cwd, binding)
        if event.kind == "intent":
            return self._handle_intent(event, repo_id, binding.redactor)
        root = self._root_for(event.cwd, binding)
        if event.kind == "plan":
            return await self._handle_plan(event, root, binding, repo_id)
        if not event.file_path:
            return EventAck()
        rel = repo_relative_path(event.file_path, event.cwd, binding.root)
        if binding.ignore.matches(rel):
            return EventAck(file_path=rel)
        head = gitinfo.head_for(root)
        if event.kind == "pre_edit":
            branch = (head.branch or "") if head else ""
            ack = await self._handle_pre_edit(
                event, rel, repo_id, branch=branch, same_chat=same_chat, siblings=siblings,
                own_names=own_names, root=root, primary=binding.connection,
            )
            if will_ask_again(event, ack):
                return ack  # the notes go on the answer the agent will read
            ack = self._mark_told(event, repo_id, rel, ack)
            for note in (
                self._release_note(repo_id, rel, event.session_id, ack),
                self.deps.note_for(
                    rel, event.old_content, repo_id, session=f"{event.session_id}/{event.subagent_id or ''}",
                    editing=lambda: edit_symbols(rel, event.old_content, event.edit_hints)[0],
                ),
                self._take_session_notes(event.session_id, repo_id),
            ):
                if note:
                    ack = with_note(ack, note)
            return ack
        if root is not None and not resolves_inside(event.file_path, event.cwd, root):
            # Outside the repo (a symlink out of it, or a stray absolute
            # path): its contents are not the room's business.
            return EventAck(file_path=rel)
        if head is not None:
            self._heads[repo_id] = (head.branch or "", head.commit or "")
        self._remember_bounded(self._last_editor, (repo_id, rel), event.session_id)
        if self.outcomes is not None:
            self.outcomes.observe_edit(root, rel, event.session_id)
        return await self._handle_post_edit(
            event, rel, repo_id, binding.share_diffs, binding.redactor
        )

    def _mark_told(self, event: NormalizedEvent, repo_id: str, rel: str, ack: EventAck) -> EventAck:
        """A harmless warn the session already had (same teammate, same file,
        not long ago) says nothing new: marked, so the agent is not told on
        every edit. Where in the file the teammate is may have changed, but if
        it comes near this agent's edit the answer is no longer harmless."""
        if not ack.others or not adapter_base.is_safe(ack.model_dump(include={"decision", "scope", "reason"})):
            return ack
        key = (event.session_id, event.subagent_id or "", repo_id, rel, ack.others[0].user_id)
        now = time.monotonic()
        told = self._told.get(key)
        if told is not None and now - told < TOLD_SECONDS:
            return ack.model_copy(update={"told": True})
        self._remember_bounded(self._told, key, now)
        return ack

    def _handle_intent(
        self, event: NormalizedEvent, repo_id: str = "", redactor: Optional[redact.Redactor] = None
    ) -> EventAck:
        if not event.prompt:
            return EventAck()
        # Redacted (and capped, and made encodable) before it is remembered:
        # the prompt rides on every later activity message too, so one huge
        # or unencodable prompt would otherwise break each of those as well.
        prompt = (redactor or redact.DEFAULT).text(clean_text(event.prompt)) or ""
        prompt = truncate_utf8(prompt, MAX_TEXT_BYTES)
        if self._send(IntentMessage(user_id=self.name, prompt=prompt, repo_id=repo_id)):
            self._last_prompt = prompt
        return EventAck()

    async def _handle_plan(
        self, event: NormalizedEvent, root: Optional[Path], binding: RepoBinding, repo_id: str
    ) -> EventAck:
        """Send the agent's plan; the relay answers with the planned files
        teammates are editing or planning. Those come back on this ack as
        context (adapters never turn a plan ack into a permission decision);
        a reply that misses the ack is kept for the session's next ack."""
        summary = (event.summary or "").strip()
        if not self.live or (not summary and not event.files):
            return EventAck()
        summary = truncate_utf8(binding.redactor.text(clean_text(summary)) or "", MAX_TEXT_BYTES)
        tracked = await asyncio.to_thread(tracked_files, root) if root is not None else []
        files = [
            f for f in resolve_plan_files(event.files or [], tracked) if not binding.ignore.matches(f)
        ]
        # Symbols are backticked text from the same plan: one that redaction
        # would change is a secret, not an identifier, so it is dropped.
        names = [clean_text(s) or "" for s in (event.symbols or [])]
        names = [s for s in names if binding.redactor.text(s) == s][:50]
        if not files and not names:
            return EventAck()
        head = gitinfo.head_for(root)
        future: asyncio.Future[PlanConflicts] = asyncio.get_running_loop().create_future()
        request_id = uuid.uuid4().hex
        fields: dict[str, Any] = {
            "user_id": self.name,
            "summary": summary[:2000],
            "files": files,
            "symbols": names,
            "repo_id": repo_id,
            "branch": (head.branch or "") if head else "",
        }
        if "request_id" in PlanMessage.model_fields:
            # The relay echoes it on plan_conflicts, so replies pair exactly
            # even when one is never sent (rate-limited, invalid plan).
            fields["request_id"] = request_id
        self._prune_plan_waiters()
        self._plan_waiters[request_id] = (event.session_id, future, time.monotonic())
        if not self._send(PlanMessage(**fields)):
            self._plan_waiters.pop(request_id, None)
            return EventAck()
        try:
            conflicts = await asyncio.wait_for(asyncio.shield(future), timeout=self.edit_check_timeout)
        except asyncio.TimeoutError:
            future.cancel()  # tells _on_plan_conflicts to keep the note for later
            return EventAck()
        except RelayGone:
            return EventAck()
        note = plan_conflict_note(conflicts)
        return EventAck(decision="warn", reason=note) if note else EventAck()

    async def _handle_pre_edit(
        self,
        event: NormalizedEvent,
        rel: str,
        repo_id: str = "",
        branch: str = "",
        *,
        same_chat: Sequence[str] = (),
        siblings: Sequence[str] = (),
        own_names: Sequence[str] = (),
        root: Optional[Path] = None,
        primary: Optional["RoomConnection"] = None,
    ) -> EventAck:
        if event.old_content is not None:
            self._remember_old(event.session_id, rel, event.old_content)

        if event.hold:
            await self._wait_turn(rel, repo_id, min(event.hold, WAIT_SLICE_MAX))
        if not self.live:
            return EventAck(file_path=rel)

        old = event.old_content
        if old is not None and event.edit_hints and len(old) > INLINE_SYMBOLS_BYTES:
            names, ranges = await asyncio.to_thread(edit_symbols, rel, old, event.edit_hints)
        else:
            names, ranges = edit_symbols(rel, old, event.edit_hints)
        request_id = uuid.uuid4().hex
        future: asyncio.Future[EditCheckResponse] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        self._pending_paths[request_id] = rel
        sent = self._send(
            EditCheckRequest(
                request_id=request_id,
                file_path=rel,
                repo_id=repo_id,
                symbols=names,
                line_ranges=ranges,
                branch=branch,
                same_chat=list(same_chat),
                siblings=list(siblings),
                own_names=list(own_names),
                base_version=self.content_version(old) if old is not None else "",
            )
        )
        if not sent:
            self._pending.pop(request_id, None)
            self._pending_paths.pop(request_id, None)
            return EventAck(file_path=rel)
        try:
            response = await asyncio.wait_for(future, timeout=self.edit_check_timeout)
        except (asyncio.TimeoutError, RelayGone):
            self._pending.pop(request_id, None)
            self._pending_paths.pop(request_id, None)
            self._abandon(request_id)
            return EventAck(file_path=rel)
        key = (repo_id, rel)
        area = areas.deciding_area(response.reason, rel) if response.scope == "task" else ""
        if area and response.decision == "block" and self.e2e_key is not None and is_always_warn_file(rel):
            # A manifest or lockfile in someone's area only warns. The relay
            # of an encrypted room cannot see that this is one, so it is
            # decided here rather than telling the relay which hashes are.
            response = response.model_copy(update={"decision": "warn"})
        if response.decision == "block":
            if response.queue_position > 0:
                queued = self._queued.get(key) or {"sessions": set(), "since": time.time()}
                queued["sessions"].add(event.session_id)
                queued["position"] = response.queue_position
                self._remember_bounded(self._queued, key, queued)
        else:
            # Ours now (or never contested): out of line, and anyone running
            # `hivelane wait` on it can stop.
            self._queued.pop(key, None)
            self._resolve_file_waiters(key, "allowed")
        suggestion = response.suggestion
        if response.scope == "task" and response.decision == "block":
            # Reserved by a claimed task: no line to wait in. In an area, the
            # files next to this one are taken as well.
            suggestion = (
                f"pick other work{f' outside {area}/' if area else ''}: `hivelane task list` shows open tasks, "
                "`hivelane task claim --next` takes the oldest ready one"
            )
        ack = EventAck(
            decision=response.decision,
            reason=self.reveal(response.reason) or "",
            file_path=response.file_path or rel,
            others=response.others,
            queue_position=response.queue_position,
            suggestion=suggestion,
            scope=response.scope,
        )
        if self.outcomes is not None and response.decision != "allow":
            # Recorded locally for outcome labels; may calibrate a warn.
            ack = self.outcomes.observe_decision(
                ack, conn=self, primary=primary or self, root=root, rel=rel, repo_id=repo_id,
                branch=branch, session_id=event.session_id, symbols=list(names),
                line_ranges=[list(r) for r in ranges], decision_id=response.decision_id,
            )
        return ack

    # --- wait queues -----------------------------------------------------------

    @staticmethod
    def _remember_bounded(table: OrderedDict, key: Any, value: Any) -> None:
        table.pop(key, None)
        table[key] = value
        while len(table) > QUEUE_MEMORY:
            table.popitem(last=False)

    def _add_session_note(self, session_id: str, note: str) -> None:
        existing = self._session_notes.get(session_id)
        if existing and note in existing:
            return
        self._session_notes[session_id] = f"{existing}; {note}" if existing else note
        while len(self._session_notes) > 256:
            self._session_notes.pop(next(iter(self._session_notes)))

    def _take_session_notes(self, session_id: str, repo_id: str) -> Optional[str]:
        notes = [
            note
            for note in (
                self._session_notes.pop(session_id, None),
                self._session_notes.pop(f"*:{repo_id}", None),
                # Notes for whichever session of this connection comes first,
                # in any repo (a ping from the room owner).
                self._session_notes.pop(ANY_SESSION, None),
            )
            if note
        ]
        return "; ".join(notes) or None

    def _release_note(
        self, repo_id: str, rel: str, session_id: str, ack: EventAck
    ) -> Optional[str]:
        """The "it's your turn" note for the first pre_edit of a file the relay released
        to us, by a session that was waiting for it (any session, when the
        release answered a `hivelane wait`). Used up either way; a block means
        a holder came back, and the relay's answer stands."""
        key = (repo_id, rel)
        released = self._released.get(key)
        if released is None:
            return None
        sessions = released["sessions"]
        if sessions and session_id not in sessions:
            return None
        self._released.pop(key, None)
        if ack.decision == "block" or time.time() - released["at"] > RELEASE_NOTE_TTL:
            return None
        if released.get("reason") == "owner":
            return f"the room owner let you go first on {rel}, it's your turn"
        return f"{rel} was released to you, it's your turn"

    def _resolve_file_waiters(self, key: tuple[str, str], how: str) -> None:
        for future in self._file_waiters.pop(key, []):
            if not future.done():
                future.set_result(how)

    def _frame_path(self, data: dict[str, Any]) -> str:
        """A queue frame's file_path as a repo-relative path: in an e2e room
        it is a hash, which our own sends (or the requester's blob) explain."""
        path = str(data.get("file_path") or "")
        if self.e2e_key is not None:
            blob = data.get("e2e")
            if isinstance(blob, str) and blob:
                self.open_blob(blob)
            path = self._names.get(path, path)
        return path

    def _on_file_released(self, data: dict[str, Any]) -> None:
        rel = self._frame_path(data)
        if not rel:
            return
        key = (self._local_repo_id(str(data.get("repo_id") or "")), rel)
        queued = self._queued.pop(key, None)
        sessions = set(queued["sessions"]) if queued else set()
        reason = str(data.get("reason") or "")
        self._remember_bounded(
            self._released, key, {"at": time.time(), "sessions": sessions, "reason": reason}
        )
        self._resolve_file_waiters(key, "released")
        place = f" (you were #{queued['position']} in line)" if queued and queued.get("position") else ""
        who = " (the room owner let you go first)" if reason == "owner" else ""
        print(f"hivelane: room {self.room}: {rel} is free, your turn{place}{who}")

    def _on_file_requested(self, data: dict[str, Any]) -> None:
        rel = self._frame_path(data)
        if not rel:
            return
        repo_id = self._local_repo_id(str(data.get("repo_id") or ""))
        by = str(data.get("by") or "a teammate")
        agent = str(data.get("agent") or "unknown")
        session = self._last_editor.get((repo_id, rel))
        self._add_session_note(
            session or f"*:{repo_id}",
            f"{by}'s agent is waiting for {rel}, finish up or hand it off",
        )
        print(f"hivelane: room {self.room}: {by} ({agent}) is waiting for {rel}")

    def _on_nudged(self, data: dict[str, Any]) -> None:
        """A room owner pinged this agent from the dashboard: shown in the
        agent's next hook output (whichever session asks first), in this
        log, and as a desktop notification."""
        text = (clean_text(str(data.get("text") or "")) or "").strip()[:NUDGE_TEXT_MAX]
        by = str(data.get("by") or "room owner")[:64]
        note = f"the {by} pinged you" + (f": {text}" if text else "")
        self._add_session_note(ANY_SESSION, note)
        self.last_alert = {"kind": "nudge", "text": note, "at": time.time()}
        print(f"hivelane: room {self.room}: {note}")
        desktop.notify(f"Hivelane · {self.room}", note[0].upper() + note[1:])

    # --- room tasks ----------------------------------------------------------------

    async def task_request(self, op: str, repo_id: str, **fields: Any) -> dict[str, Any]:
        """Send one task operation (server/tasks.py) and wait for its
        task_reply. The answer as plain JSON, with e2e blobs opened. A
        rate-limited request is retried a few times before giving up."""
        async with self._task_lock:
            for _ in range(TASK_RATE_RETRIES):
                answer = await self._task_request_once(op, repo_id, **fields)
                if answer.get("reason") != "rate_limited":
                    return answer
                await asyncio.sleep(TASK_RATE_RETRY_SECONDS)
            return answer

    async def _task_request_once(self, op: str, repo_id: str, **fields: Any) -> dict[str, Any]:
        if not self.live:
            return {"ok": False, "reason": "offline"}
        request_id = uuid.uuid4().hex
        try:
            request = TaskRequest(request_id=request_id, op=op, repo_id=repo_id, **fields)  # type: ignore[arg-type]
        except ValueError as exc:
            return {"ok": False, "reason": "invalid", "detail": str(exc)}
        future: asyncio.Future[TaskReply] = asyncio.get_running_loop().create_future()
        self._task_waiters[request_id] = future
        if not self._send(request):
            self._task_waiters.pop(request_id, None)
            return {"ok": False, "reason": "not_sent"}
        try:
            reply = await asyncio.wait_for(future, timeout=TASK_REPLY_TIMEOUT)
        except asyncio.TimeoutError:
            self._task_waiters.pop(request_id, None)
            return {"ok": False, "reason": "timeout"}
        except RelayGone:
            return {"ok": False, "reason": "offline"}
        answer: dict[str, Any] = {"ok": reply.ok, "reason": reply.reason, "me": self.name}
        if reply.task is not None:
            answer["task"] = self._open_task(reply.task).model_dump()
        answer["tasks"] = [self._open_task(task).model_dump() for task in reply.tasks]
        return answer

    # --- the brief (server/brief.py) -------------------------------------------------

    async def brief_request(
        self,
        op: str,
        repo_id: str,
        *,
        base_rev: int = 0,
        brief: Optional[Brief] = None,
        tasks: "list[PlanTask] | None" = None,
        snapshot: "list[Task] | None" = None,
    ) -> dict[str, Any]:
        """Send one operation on the room's brief and wait for its
        brief_reply. The answer as plain JSON, with e2e blobs opened."""
        if not self.live:
            return {"ok": False, "reason": "offline"}
        request_id = uuid.uuid4().hex
        try:
            request = BriefRequest(
                request_id=request_id, op=op, repo_id=repo_id,  # type: ignore[arg-type]
                base_rev=base_rev, brief=brief, tasks=tasks or [], snapshot=snapshot or [],
            )
        except ValueError as exc:
            return {"ok": False, "reason": "invalid", "detail": str(exc)}
        future: asyncio.Future[BriefReply] = asyncio.get_running_loop().create_future()
        self._brief_waiters[request_id] = future
        if not self._send(request):
            self._brief_waiters.pop(request_id, None)
            return {"ok": False, "reason": "not_sent"}
        try:
            reply = await asyncio.wait_for(future, timeout=TASK_REPLY_TIMEOUT)
        except asyncio.TimeoutError:
            self._brief_waiters.pop(request_id, None)
            return {"ok": False, "reason": "timeout"}
        except RelayGone:
            return {"ok": False, "reason": "offline"}
        opened = self._open_brief(reply.brief)
        return {
            "ok": reply.ok,
            "reason": reply.reason,
            "me": self.name,
            "brief": opened.model_dump() if opened is not None else None,
            "tasks": [self._open_task(task).model_dump() for task in reply.tasks],
        }

    def _open_brief(self, brief: Optional[Brief]) -> Optional[Brief]:
        """brief readable: in an e2e room its text comes out of the blob."""
        from hivelane.brief import open_brief  # circular at import time

        return open_brief(self, brief)

    def _on_brief_update(self, data: dict[str, Any]) -> None:
        """The brief as it is now (None: cleared). A pause arrives this way, so
        one that cannot be read must not take the rest of its batch along."""
        try:
            self.brief = self._open_brief(BriefUpdate.model_validate(data).brief)
        except ValidationError as exc:
            print(f"hivelane: ignoring a malformed brief update ({exc.error_count()} problem(s))", file=sys.stderr)
            return
        if self.brief_desk is not None:
            self.brief_desk.heard(self)

    # --- merge order advice (server/merge_order.py) ---------------------------------

    async def merge_order_request(self, repo_id: str) -> dict[str, Any]:
        """Ask the relay for a landing order of repo_id's unpushed work ("" =
        every repo) and wait for it. The answer as plain JSON, e2e hashes
        turned back into names wherever a step's blob opens."""
        if not self.live:
            return {"ok": False, "reason": "offline"}
        request_id = uuid.uuid4().hex
        wire_repo = self._wire_repo_id(repo_id) if repo_id else ""
        future: asyncio.Future[MergeOrder] = asyncio.get_running_loop().create_future()
        self._order_waiters[request_id] = future
        if not self._send(MergeOrderRequest(request_id=request_id, repo_id=wire_repo)):
            self._order_waiters.pop(request_id, None)
            return {"ok": False, "reason": "not_sent"}
        try:
            order = await asyncio.wait_for(future, timeout=ORDER_REPLY_TIMEOUT)
        except asyncio.TimeoutError:
            self._order_waiters.pop(request_id, None)
            return {"ok": False, "reason": "timeout"}
        except RelayGone:
            return {"ok": False, "reason": "offline"}
        answer = order.model_dump()
        if self.e2e_key is not None:
            for plan in order.plans:
                for step in plan.steps:
                    opened = self.open_blob(step.e2e) if step.e2e else None
                    if opened is not None:
                        for value in merge_order_view.pending_names(opened[1]):
                            self._hash(value)
            answer = merge_order_view.reveal(
                answer,
                name=lambda token: self._names.get(token, token),
                text=lambda value: self.reveal(value) or "",
                repo=self._local_repo_id,
            )
        else:
            answer = merge_order_view.reveal(answer, name=lambda v: v, text=lambda v: v)
        answer.update({"ok": not order.reason, "me": self.name, "e2e": self.e2e_key is not None})
        return answer

    def _open_task(self, task: Task) -> Task:
        """task readable: in an e2e room its title, body, files and note text
        come out of their blobs (hashes we cannot open stay as they are)."""
        if self.e2e_key is None:
            return task
        update: dict[str, Any] = {"repo_id": self._repo_tokens.get(task.repo_id, task.repo_id)}
        opened = self.open_blob(task.e2e) if task.e2e else None
        if opened is not None:
            envelope = opened[1]
            update["title"] = str(envelope.get("title") or "")
            update["body"] = str(envelope.get("body") or "")
            update["check"] = str(envelope.get("check") or "")
            for area in envelope.get("areas") or []:
                self._hash(str(area))  # remembered, so the hashes below open
        else:
            # Members seal their tasks here, so readable text did not come from
            # one: neither a person nor autopilot may take it for a teammate's.
            update.update(title="", body="", check="")
        update["files"] = [self._names.get(f, f) for f in task.files]
        update["areas"] = [self._names.get(a, a) for a in task.areas]
        notes = []
        for note in task.notes:
            opened_note = self.open_blob(note.e2e) if note.e2e else None
            text = str(opened_note[1].get("text") or "") if opened_note is not None else note.text
            notes.append(note.model_copy(update={"text": text, "e2e": ""}))
            for name in ("branch", "commit"):
                if opened_note is not None and opened_note[1].get(name):
                    self._hash(str(opened_note[1][name]))
        update["notes"] = notes
        update["branch"] = self._names.get(task.branch, task.branch)
        update["commit"] = self._names.get(task.commit, task.commit)
        update["e2e"] = ""
        return task.model_copy(update=update)

    async def _wait_turn(self, rel: str, repo_id: str, timeout: float) -> None:
        """Wait until the relay releases a file we are in line for, at most
        `timeout`. Quieter than wait_for_file: being blocked already put us in
        line, and the holder is not told again by a file_request."""
        key = (repo_id, rel)
        released = self._released.get(key)
        if key not in self._queued or (released is not None and time.time() - released["at"] <= RELEASE_GRACE):
            return
        future: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        self._file_waiters.setdefault(key, []).append(future)
        try:
            await asyncio.wait_for(future, timeout=timeout)
        except asyncio.TimeoutError:
            # Still taken: the edit check that follows gives the answer.
            pass
        finally:
            self._forget_file_waiter(key, future)

    def _forget_file_waiter(self, key: tuple[str, str], future: "asyncio.Future[str]") -> None:
        waiters = self._file_waiters.get(key)
        if waiters is not None and future in waiters:
            waiters.remove(future)
            if not waiters:
                del self._file_waiters[key]

    async def wait_for_file(self, rel: str, repo_id: str, timeout: float) -> dict[str, Any]:
        """One slice of `hivelane wait`: ask the relay for the file (it answers
        file_released when the file is, or becomes, ours to take) and wait up
        to timeout for that, or for one of our edit checks on it to pass.

        Every slice re-sends the file_request: the relay keeps our place and
        restarts its expiry, and a request lost to a reconnect is renewed."""
        key = (repo_id, rel)
        result: dict[str, Any] = {"file_path": rel, "room": self.room}
        if not self.live:
            # Fail open, like every hook: edits are not checked right now.
            return {**result, "free": True, "state": "offline"}
        released = self._released.get(key)
        if released is not None and time.time() - released["at"] <= RELEASE_GRACE:
            return {**result, "free": True, "state": "released"}
        future: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        self._file_waiters.setdefault(key, []).append(future)
        self._send(FileRequest(file_path=rel, repo_id=repo_id))
        try:
            state = await asyncio.wait_for(asyncio.shield(future), timeout=max(0.0, timeout))
        except asyncio.TimeoutError:
            queued = self._queued.get(key) or {}
            return {
                **result,
                "free": False,
                "state": "waiting",
                "queue_position": int(queued.get("position") or 0),
            }
        finally:
            self._forget_file_waiter(key, future)
        return {**result, "free": True, "state": state}

    async def _handle_post_edit(
        self,
        event: NormalizedEvent,
        rel: str,
        repo_id: str = "",
        share_diffs: bool = True,
        redactor: Optional[redact.Redactor] = None,
    ) -> EventAck:
        old = event.old_content
        known_old = old is not None or (event.session_id, rel) in self._old_content
        if old is None:
            old = self._forget_old((event.session_id, rel)) or ""
        else:
            self._forget_old((event.session_id, rel))
        new = event.new_content or ""
        # Which definitions changed. Without a known old version every line
        # would count as changed, which says nothing, so nothing is sent.
        if old == new:
            return EventAck(file_path=rel)
        # Symbols, the diff and its redaction are CPU work (difflib is about
        # quadratic): above a small size it all runs in a worker thread, so a
        # big file never stalls the loop every other hook and the relay
        # keepalive share. Content past the caps goes out path-only.
        work = functools.partial(
            post_edit_work,
            rel,
            old,
            new,
            known_old,
            share_diffs,
            redactor or redact.DEFAULT,
            self.deps,
            repo_id,
        )
        if max(len(old), len(new)) > INLINE_SYMBOLS_BYTES:
            names, ranges, diff = await asyncio.to_thread(work)
        else:
            names, ranges, diff = work()
        previous = self._batch.get((repo_id, rel))
        if previous is not None:
            # Two edits to one file inside a batch: report both edits' symbols.
            names = list(dict.fromkeys([*previous.symbols, *names]))[: symbols.MAX_SYMBOLS]
        if self.provenance is not None:
            self.provenance.note_change(
                event, user=self.person or self.name, new=new, ranges=ranges, symbols=names,
                known_old=known_old, redactor=redactor,
            )
        self._batch[(repo_id, rel)] = FileChange(
            file_path=rel, diff=diff, symbols=names, line_ranges=ranges,
            # The version these line ranges are numbered in: the file now.
            version=self.content_version(new) if known_old else "",
        )
        self._schedule_flush()
        return EventAck(file_path=rel)

    def _remember_old(self, session_id: str, rel: str, content: str) -> None:
        key = (session_id, rel)
        self._forget_old(key)
        if len(content) > symbols.MAX_SOURCE_BYTES:
            # Too big for symbols, and its diff would be skipped too: caching
            # it only costs memory (a pre_edit with no post_edit never frees it).
            return
        self._old_content[key] = content
        self._old_content_chars += len(content)
        while self._old_content and (
            len(self._old_content) > OLD_CONTENT_CACHE_SIZE
            or self._old_content_chars > OLD_CONTENT_BUDGET
        ):
            _, dropped = self._old_content.popitem(last=False)
            self._old_content_chars -= len(dropped)

    def _forget_old(self, key: tuple[str, str]) -> Optional[str]:
        content = self._old_content.pop(key, None)
        if content is not None:
            self._old_content_chars -= len(content)
        return content

    # --- post_edit batching --------------------------------------------------

    def _schedule_flush(self) -> None:
        self._batch_deadline = time.monotonic() + self.batch_seconds
        if self._batch_task is None or self._batch_task.done():
            self._batch_task = asyncio.create_task(self._flush_when_idle())

    async def _flush_when_idle(self) -> None:
        while True:
            remaining = self._batch_deadline - time.monotonic()
            if remaining <= 0:
                break
            await asyncio.sleep(remaining)
        self.flush_batch()

    def flush_batch(self) -> None:
        """Send the pending changes, one activity message per repo: repo_id is
        per message, and a path only means something next to its repo."""
        if not self._batch:
            return
        by_repo: dict[str, list[FileChange]] = {}
        for (repo_id, _), change in self._batch.items():
            by_repo.setdefault(repo_id, []).append(change)
        self._batch.clear()
        prompt = self._last_prompt
        budget = MAX_FRAME_BYTES - 4096 - len((prompt or "").encode("utf-8", "replace")) * 2
        for repo_id, changes in by_repo.items():
            branch, commit = self._heads.get(repo_id, ("", ""))
            for chunk in _chunk_changes(changes, budget):
                self._send(
                    ActivityMessage(
                        user_id=self.name,
                        prompt=prompt,
                        changes=chunk,
                        agent=self.agent,
                        repo_id=repo_id,
                        branch=branch,
                        base_commit=commit,
                    )
                )

    # --- relay socket --------------------------------------------------------

    def _send(
        self,
        message: ActivityMessage
        | IntentMessage
        | EditCheckRequest
        | PlanMessage
        | FileRequest
        | JoinDecision
        | RoomPolicy
        | TaskRequest
        | PendingChanges
        | MemberUpdate
        | NegotiateRequest
        | BriefRequest,
    ) -> bool:
        """Queue message for the relay; False when it cannot go (an e2e room
        without a key, or a message that cannot be encoded or made to fit a
        frame). Never raises: a caller's batch must not die with one message."""
        sealable = (
            ActivityMessage, IntentMessage, EditCheckRequest, PlanMessage, FileRequest, TaskRequest, PendingChanges,
            NegotiateRequest, BriefRequest,
        )
        if self.e2e_required and self.e2e_key is None and isinstance(message, sealable):
            # An e2e room without a key: never fall back to cleartext.
            return False
        try:
            payload = self._encode(message)
        except Exception as exc:  # noqa: BLE001 - one bad message, not the connection
            print(
                f"hivelane: room {self.room}: not sending a {getattr(message, 'type', '?')} message ({exc!r})",
                file=sys.stderr,
            )
            return False
        if payload is None:
            print(
                f"hivelane: room {self.room}: not sending a {getattr(message, 'type', '?')} message "
                f"larger than {MAX_FRAME_BYTES} bytes",
                file=sys.stderr,
            )
            return False
        # A plan ack, like an edit_check, has an agent hook waiting on it; an
        # owner's decision has a teammate waiting at the door; a file_request
        # has `hivelane wait` (and so an agent) waiting on it.
        if isinstance(
            message,
            (EditCheckRequest, PlanMessage, FileRequest, JoinDecision, RoomPolicy, TaskRequest, NegotiateRequest, BriefRequest),
        ):
            self._priority_outbox.put_nowait(payload)
        else:
            if OUTBOX_LIMIT > 0 and self._outbox.qsize() >= OUTBOX_LIMIT:
                self._outbox.get_nowait()
            self._outbox.put_nowait(payload)
        self._outbox_ready.set()
        return True

    def _encode(self, message: Any) -> Optional[str]:
        """message as the JSON frame to send (sealed in an e2e room), or None
        when even its slimmest form is over MAX_FRAME_BYTES."""
        sealable = (
            ActivityMessage, IntentMessage, EditCheckRequest, PlanMessage, FileRequest, TaskRequest, PendingChanges,
            NegotiateRequest, BriefRequest,
        )
        if isinstance(message, PendingChanges):
            return self._encode_pending(message)
        sealed = self._seal(message) if self.e2e_key is not None and isinstance(message, sealable) else message
        payload = sealed.model_dump_json()
        if len(payload) <= MAX_FRAME_BYTES // 4 or len(payload.encode("utf-8")) <= MAX_FRAME_BYTES:
            return payload
        if isinstance(message, ActivityMessage):
            # Path-only, with a short prompt: overlaps are still detected.
            slim = message.model_copy(
                update={
                    "prompt": truncate_utf8(message.prompt or "", 500) or None,
                    "changes": [c.model_copy(update={"diff": ""}) for c in message.changes],
                }
            )
            sealed = self._seal(slim) if self.e2e_key is not None else slim
            payload = sealed.model_dump_json()
            if len(payload.encode("utf-8")) <= MAX_FRAME_BYTES:
                return payload
        return None

    def _encode_pending(self, message: PendingChanges) -> Optional[str]:
        """A pending report that fits a frame (and, sealed, the relay's blob
        cap): as is, then without symbols, then with fewer files."""
        files = list(message.files)
        slim = [f.model_copy(update={"symbols": [], "line_ranges": []}) for f in files]
        candidates = [message, message.model_copy(update={"files": slim})]
        for keep in (len(files) // 2, len(files) // 4, 20):
            if 0 < keep < len(files):
                candidates.append(
                    message.model_copy(
                        update={"files": slim[:keep], "truncated": True}
                    )
                )
        for candidate in candidates:
            sealed = self._seal(candidate) if self.e2e_key is not None else candidate
            if len(sealed.e2e) > E2E_MAX_CHARS:
                continue
            payload = sealed.model_dump_json()
            if len(payload.encode("utf-8")) <= MAX_FRAME_BYTES:
                return payload
        return None

    # --- pending (unpushed) work ------------------------------------------------

    def report_pending(
        self, repo_id: str, snapshot: pending_work.PendingSnapshot, *, now: Optional[float] = None
    ) -> bool:
        """Tell the relay this repo's unpushed files when that changed since
        the last report on this link (or PENDING_REFRESH_SECONDS passed).
        Also remembers what upstream has that we have not pulled, for the
        pull hint. True when a report was queued."""
        upstream = (
            snapshot.base,
            snapshot.behind,
            frozenset(snapshot.upstream_files) if snapshot.behind else frozenset(),
        )
        if self._upstream.get(repo_id) != upstream:
            self._upstream[repo_id] = upstream
            self._pull_hinted = {key for key in self._pull_hinted if key[0] != repo_id}
            while len(self._upstream) > REPO_ROOT_CACHE_SIZE:
                self._upstream.pop(next(iter(self._upstream)))
        if not self.live:
            return False
        now = time.monotonic() if now is None else now
        signature = snapshot.signature()
        last = self._pending_sent.get(repo_id)
        if (
            last is not None
            and last[0] == signature
            and last[2] == self.connected_since
            and now - last[1] < PENDING_REFRESH_SECONDS
        ):
            return False
        if last is None and not snapshot.files:
            # Nothing pending and nothing ever reported: nothing to clear.
            self._pending_sent[repo_id] = (signature, now, self.connected_since)
            return False
        message = PendingChanges(
            user_id=self.name,
            repo_id=repo_id,
            branch=snapshot.branch,
            base=snapshot.base,
            base_rev=snapshot.base_rev,
            files=[
                PendingFile(
                    path=path,
                    symbols=list(names),
                    since=round(since, 3),
                    line_ranges=list(snapshot.line_ranges.get(path, ())),
                )
                for path, since, names in snapshot.files
            ],
            truncated=snapshot.truncated,
        )
        if not self._send(message):
            return False
        self._pending_sent[repo_id] = (signature, now, self.connected_since)
        return True

    def pull_note(self, repo_id: str, rel: str) -> Optional[str]:
        """A one-time hint when upstream has commits we have not pulled that
        change rel (seen in the last scan; a fetch must have brought them)."""
        base, behind, files = self._upstream.get(repo_id, ("", 0, frozenset()))
        if not behind or rel not in files or (repo_id, rel) in self._pull_hinted:
            return None
        self._pull_hinted.add((repo_id, rel))
        if len(self._pull_hinted) > QUEUE_MEMORY:
            self._pull_hinted.clear()
        commits = "commit" if behind == 1 else "commits"
        return (
            f"{base} has {behind} {commits} you have not pulled that change {rel}; "
            "pull (or rebase) before editing it to avoid a merge conflict"
        )

    def _join_payload(self) -> str:
        payload = JoinMessage(
            name=self.name,
            agent=self.agent,
            repo_id=self._wire_repo_id(self.repo_id),
            settings=self.settings,
            owner_token=self.owner_token,
            via_repo_lookup=self.via_repo_lookup,
            invite_secret=self.invite_secret,
            member_token=self.member_token,
            parent=self.parent[:64],
            subagent_type=self.subagent_type[:48],
            worktree=self._wire_worktree(),
        ).model_dump(mode="json")
        for label in ("parent", "subagent_type", "worktree"):
            if not payload.get(label):
                payload.pop(label, None)
        settings = payload.get("settings")
        if isinstance(settings, dict) and not settings.get("e2e"):
            # Only ever switch e2e on. A teammate on an older .hivelane.toml
            # (no e2e line) must not turn the room's encryption flag off for
            # everyone; the relay keeps the room's flag when the join omits it.
            settings.pop("e2e", None)
        if (
            isinstance(settings, dict)
            and self.settings is not None
            and "history_hours" not in self.settings.model_fields_set
        ):
            # Sent only when the .hivelane.toml sets it: the relay then keeps
            # the room's history setting (and what it has kept) as it was.
            settings.pop("history_hours", None)
        for secret in ("owner_token", "invite_secret", "member_token"):
            if payload.get(secret) is None:
                payload.pop(secret, None)
        if not payload.get("via_repo_lookup"):
            payload.pop("via_repo_lookup", None)
        return json.dumps(payload, separators=(",", ":"))

    def _wire_worktree(self) -> str:
        """The worktree name as the relay may see it: never in an end-to-end
        encrypted room, where a directory name can say what the work is."""
        if self.e2e_required or self.e2e_key is not None:
            return ""
        return self.worktree[:48]

    def describe_as(self, agent: str, worktree: str = "") -> None:
        """Relabel this member: the agent that turned out to be using it (a
        daemon joins before any hook has said which), and its worktree. The
        next join carries the new values; a live connection tells the relay
        now. Unknown never replaces a known agent."""
        agent = agent if agent in AGENT_KINDS else "unknown"
        new_agent = self.agent if agent == "unknown" else agent
        if new_agent == self.agent and worktree == self.worktree:
            return
        self.agent = new_agent  # type: ignore[assignment]
        self.worktree = worktree
        if self.live:
            self._send(MemberUpdate(agent=self.agent, worktree=self._wire_worktree()))

    # --- room ownership ------------------------------------------------------

    def decide_join(self, request_id: str, approve: bool) -> bool:
        """Answer a pending join request as the room's owner. False when this
        connection has no such request (or is not an owner)."""
        if not self.owner_token or request_id not in self.join_requests:
            return False
        self.join_requests.pop(request_id, None)
        self._send(JoinDecision(request_id=request_id, approve=approve))
        return True

    def set_policy(self, require_approval: bool) -> bool:
        if not self.owner_token:
            return False
        self._send(RoomPolicy(require_approval=require_approval))
        return True

    def pending_join_requests(self, now: Optional[float] = None) -> list[dict[str, Any]]:
        now = time.time() if now is None else now
        for request_id, request in list(self.join_requests.items()):
            if now - request["received_at"] > JOIN_REQUEST_TTL:
                del self.join_requests[request_id]
        return list(self.join_requests.values())

    def _e2e_problem(self) -> Optional[str]:
        """Why this e2e room cannot be joined, or None."""
        if not self.e2e_required:
            return None
        if self.e2e_key is None:
            return (
                f"room {self.room} is end-to-end encrypted (e2e = true in .hivelane.toml) but no "
                "room key is configured on this machine. Get the key from a teammate and run "
                f"`hivelane key set {self.room}` (or set {room_key_env_name(self.room)}), then `hivelane up` again"
            )
        if not crypto.available():
            return f"room {self.room} is end-to-end encrypted, which needs the e2e extra: {crypto.INSTALL_HINT}"
        return None

    def start(self) -> asyncio.Task[None]:
        """Start the relay loop on the running event loop (idempotent)."""
        if self._task is None:
            self._task = asyncio.create_task(self._relay_loop(), name=f"relay:{self.room}")
            self._task.add_done_callback(self._relay_loop_done)
        return self._task

    def _relay_loop_done(self, task: asyncio.Task[None]) -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None and self.fatal is None:
            self._set_fatal(f"internal error in the relay connection: {exc!r}")

    def _approval_unanswered(self, reason: str) -> bool:
        """A held join ended without an owner's answer (the hold timed out, or
        too many joins were waiting). Ask again later instead of giving up,
        still showing as waiting; after APPROVAL_ATTEMPTS asks, stop with a
        message that says what happened. True when the frame was handled."""
        if reason != APPROVAL_TIMED_OUT and not reason.startswith(APPROVAL_QUEUE_FULL_PREFIX):
            return False
        self.unanswered_asks += 1
        if self.unanswered_asks >= APPROVAL_ATTEMPTS:
            self.awaiting_approval = None
            self._set_fatal(
                f"no owner of room {self.room} answered the join request "
                f"(asked {self.unanswered_asks} times).\n"
                "Ask them to let you in, then run `hivelane up` again."
            )
            return True
        if self.awaiting_approval is None:
            self.awaiting_approval = {"request_id": "", "reason": "", "since": time.time()}
        self.awaiting_approval["reason"] = "no answer yet; asking again shortly"
        self.retry_after = max(self.retry_after, APPROVAL_RETRY_SECONDS)
        print(f"hivelane: room {self.room}: {reason}; asking the owner again in {APPROVAL_RETRY_SECONDS:.0f}s")
        return True

    def _set_fatal(self, message: str) -> None:
        self.fatal = message
        self.fatal_at = time.monotonic()
        # Not connected from this moment, though the socket still closes.
        self.connected = False
        self._fail_open_waiters()

    def _set_room_gone(self) -> None:
        self._set_fatal(
            f"Room not found: {self.room} is not on this relay. Rooms end when the relay "
            "restarts or nobody is in them for a while.\n"
            "If you started it, run `hivelane up` to get a new room. Otherwise ask whoever "
            "did for the new invite link and run `hivelane up --room <link>`."
        )

    def fail(self, message: str) -> None:
        """Go fatal now, closing the socket if one is open (a frame-driven
        fatal ends the receive loop by itself; this one may not get a frame)."""
        self._set_fatal(message)
        socket = self._socket
        if socket is not None:
            asyncio.get_running_loop().create_task(_close_quietly(socket))

    def _fail_open_waiters(self) -> None:
        """Answer every hook still waiting on the relay with "allow" now
        rather than at its timeout: the link they were asked over is gone."""
        for request_id, future in list(self._pending.items()):
            self._abandon(request_id)
            if not future.done():
                future.set_exception(RelayGone())
        self._pending.clear()
        self._pending_paths.clear()
        for _session, plan_future, _at in self._plan_waiters.values():
            if not plan_future.done():
                plan_future.set_exception(RelayGone())
        self._plan_waiters.clear()
        for task_future in self._task_waiters.values():
            if not task_future.done():
                task_future.set_exception(RelayGone())
        self._task_waiters.clear()
        for brief_future in self._brief_waiters.values():
            if not brief_future.done():
                brief_future.set_exception(RelayGone())
        self._brief_waiters.clear()
        for order_future in self._order_waiters.values():
            if not order_future.done():
                order_future.set_exception(RelayGone())
        self._order_waiters.clear()
        self.negotiation.fail_waiters(RelayGone())

    async def _relay_loop(self) -> None:
        problem = self._e2e_problem()
        if problem:
            self._set_fatal(problem)
            return
        backoff = 1.0
        while not self._stop.is_set():
            admitted_since: Optional[float] = None
            try:
                if self.repo_root is not None:
                    # A remote added (or a first commit made) since the last
                    # join changes the identity teammates' clones compute.
                    self.repo_id = await asyncio.to_thread(repo_id_for, self.repo_root)
                async with ws_connect(self.ws_url) as socket:
                    self._socket = socket
                    # A fresh join: any approval wait belonged to the old socket,
                    # and so did our places in the relay's wait queues.
                    self.awaiting_approval = None
                    self._queued.clear()
                    self._released.clear()
                    await socket.send(self._join_payload())
                    # Not `connected` yet: that waits for the relay's first
                    # ordinary frame (_admit), so a join it is about to refuse
                    # or hold never reads as connected.
                    self.last_relay_contact = time.time()
                    drain = asyncio.create_task(self._drain(socket))
                    try:
                        async for raw in socket:
                            self._handle_frame(raw)
                            if self.connected_since is not None:
                                admitted_since = self.connected_since
                            if self.fatal:
                                break
                    finally:
                        drain.cancel()
                        await asyncio.gather(drain, return_exceptions=True)
            except websockets.exceptions.InvalidURI as exc:
                self._set_fatal(f"invalid relay URL {self.server!r}: {exc}")
            except (OSError, websockets.exceptions.WebSocketException) as exc:
                closed = getattr(exc, "rcvd", None)
                if closed is not None and closed.code == CLOSE_ROOM_NOT_FOUND and self.fatal is None:
                    # The relay refuses an unknown room and hangs up at once,
                    # often before our join is sent: that send then fails and
                    # the room_rejected frame is never read. The code says it.
                    self._set_room_gone()
                elif self.connected:
                    print(
                        f"hivelane: relay connection lost for room {self.room} ({exc})",
                        file=sys.stderr,
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - a bug must cost a reconnect, not the room
                print(
                    f"hivelane: room {self.room}: internal error in the relay connection ({exc!r}); reconnecting",
                    file=sys.stderr,
                )
            finally:
                self._socket = None
                self.connected = False
                self.connected_since = None
                # Hooks still waiting on the dropped link fail open now.
                self._fail_open_waiters()

            if self.fatal or self._stop.is_set():
                return
            if admitted_since is not None and time.time() - admitted_since >= STABLE_SECONDS:
                # Only a link that held reset the backoff: a relay (or proxy)
                # that admits and then drops at once must not get hammered.
                backoff = 1.0
            if self.retry_after > 0:
                backoff = max(backoff, self.retry_after)
                self.retry_after = 0.0
            # Jittered, so a relay restart is not met by every daemon at once.
            delay = backoff * random.uniform(1 - BACKOFF_JITTER, 1 + BACKOFF_JITTER)
            print(
                f"hivelane: reconnecting to room {self.room} in {delay:.0f}s",
                file=sys.stderr,
            )
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass
            backoff = min(backoff * 2, MAX_BACKOFF)

    def _admit(self) -> None:
        """The relay answered our join with room traffic: we are in."""
        if self.connected or self._socket is None or self.fatal is not None:
            return
        self.connected = True
        self.connected_since = time.time()
        # Known again from this link's catch-up, if the room still has one.
        self.brief = None
        if self.brief_desk is not None:
            self.brief_desk.joined(self)
        print(f"hivelane: connected to room {self.room} as {self.name}")

    def _not_before(self, payload: str) -> float:
        """Monotonic time payload may go out: the relay silently drops an
        activity, intent or plan sent within 0.5 s of the previous one of its
        kind, so those are spaced SEND_SPACING apart (a reconnect's backlog
        then arrives whole instead of mostly dropped)."""
        kind = _payload_kind(payload)
        if kind not in PACED_KINDS:
            return 0.0
        last = self._last_sent.get(kind)
        return 0.0 if last is None else last + SEND_SPACING

    def _is_stale(self, payload: str) -> bool:
        """An edit_check whose hook already gave up: sending it late would
        still queue us behind (or claim) a file teammates wait for."""
        if _payload_kind(payload) != "edit_check":
            return False
        try:
            request_id = json.loads(payload).get("request_id")
        except (ValueError, AttributeError):
            return False
        return isinstance(request_id, str) and request_id in self._abandoned

    def _abandon(self, request_id: str) -> None:
        self._abandoned[request_id] = None
        while len(self._abandoned) > QUEUE_MEMORY:
            self._abandoned.popitem(last=False)

    async def _next_payload(self) -> str:
        """Next payload to send: any retained in-flight one, then priority, then bulk.

        A queue whose head is not due yet (SEND_SPACING) is skipped until it
        is, keeping each queue's order. The ready event is cleared before the
        queues are polled so a put landing during the poll either shows up in
        the poll or leaves the event set.
        """
        while True:
            if self._inflight is not None:
                return self._inflight
            self._outbox_ready.clear()
            now = time.monotonic()
            wake: Optional[float] = None
            for queue in (self._priority_outbox, self._outbox):
                while not queue.empty():
                    head = _peek(queue)
                    if head is not None and self._is_stale(head):
                        queue.get_nowait()
                        continue
                    due = self._not_before(head) if head is not None else 0.0
                    if due > now:
                        wake = due if wake is None else min(wake, due)
                        break
                    return queue.get_nowait()
            if wake is None:
                await self._outbox_ready.wait()
            else:
                try:
                    await asyncio.wait_for(self._outbox_ready.wait(), timeout=wake - now)
                except asyncio.TimeoutError:
                    pass

    async def _drain(self, socket: Any) -> None:
        while True:
            payload = await self._next_payload()
            self._inflight = payload
            await socket.send(payload)
            self._inflight = None
            kind = _payload_kind(payload)
            if kind in PACED_KINDS:
                self._last_sent[kind] = time.monotonic()
            self.last_relay_contact = time.time()

    async def close(self, grace: float = SHUTDOWN_GRACE) -> None:
        """Stop for good: flush debounced edits, give the outbox a moment to
        reach the relay, then close the socket and end the relay loop."""
        if self._closed:
            if self._task is not None:
                await asyncio.gather(self._task, return_exceptions=True)
            return
        self._closed = True
        self._stop.set()
        self.flush_batch()
        if self._batch_task is not None:
            self._batch_task.cancel()
        task = self._task
        if task is None:
            return
        if self._socket is None:
            # Connecting or backing off: there is nothing to deliver over a
            # socket that does not exist, so do not wait out a connect timeout.
            task.cancel()
        else:
            deadline = time.monotonic() + min(grace, FLUSH_GRACE)
            while self._socket is not None and self._has_backlog() and time.monotonic() < deadline:
                await asyncio.sleep(0.02)
            socket = self._socket
            if socket is not None:
                try:
                    await asyncio.wait_for(socket.close(), timeout=min(grace, 2.0))
                except Exception:  # noqa: BLE001 - closing is best effort
                    pass
        done, _ = await asyncio.wait({task}, timeout=grace)
        if not done:
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    def _handle_frame(self, raw: str | bytes) -> None:
        """Dispatch one relay frame.

        A bad frame must not kill the connection: every hook would then fail
        open and the user would lose coordination with no signal that it
        happened.
        """
        # Any frame, even one we cannot parse, proves the link is alive.
        self.last_relay_contact = time.time()
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError):
            print("hivelane: ignoring unparseable relay frame", file=sys.stderr)
            return
        if not isinstance(data, dict):
            return
        try:
            self._dispatch_frame(data)
        except ValidationError as exc:
            print(f"hivelane: ignoring malformed relay frame: {exc}", file=sys.stderr)
        except Exception as exc:  # noqa: BLE001 - see above: one frame, never the link
            kind = data.get("type")
            print(
                f"hivelane: ignoring a relay frame that could not be handled "
                f"({kind if isinstance(kind, str) else '?'}: {exc!r})",
                file=sys.stderr,
            )

    def _prune_plan_waiters(self) -> None:
        """Forget plans whose reply is long overdue (the relay sends none for a
        rate-limited or invalid plan), so the FIFO fallback stays in step and
        the table stays small."""
        cutoff = time.monotonic() - max(self.edit_check_timeout * 4, 30.0)
        for request_id, (_session, future, sent_at) in list(self._plan_waiters.items()):
            if sent_at < cutoff:
                self._plan_waiters.pop(request_id, None)
                if not future.done():
                    future.cancel()
        while len(self._plan_waiters) > 64:
            _, (_session, future, _at) = self._plan_waiters.popitem(last=False)
            if not future.done():
                future.cancel()

    def _on_plan_conflicts(self, conflicts: PlanConflicts, request_id: Optional[str] = None) -> None:
        """Pair a reply with its plan: by the request_id the relay echoes, or
        (a relay that does not) the oldest plan still waiting. One whose plan
        ack is still waiting goes on that ack; otherwise it is kept as a note
        for the session's next pre_edit ack."""
        if request_id:
            waiter = self._plan_waiters.pop(request_id, None)
            if waiter is None:
                return
        else:
            self._prune_plan_waiters()
            if not self._plan_waiters:
                return
            _, waiter = self._plan_waiters.popitem(last=False)
        session_id, future, _sent_at = waiter
        if self.e2e_key is not None:
            conflicts = self._open_plan_conflicts(conflicts)
        if not future.done():
            future.set_result(conflicts)
            return
        note = plan_conflict_note(conflicts)
        if note:
            self._add_session_note(session_id, note)

    def _note_feedback(self, event: dict[str, Any]) -> None:
        """A dashboard's useful/noise tally (OutcomeBook ignores it: room-wide
        and unattributed, so not a label for our own decision)."""
        if self.outcomes is None:
            return
        try:
            self.outcomes.observe_feedback(
                str(event.get("decision_id") or ""),
                int(event.get("useful_count") or 0),
                int(event.get("noise_count") or 0),
            )
        except (TypeError, ValueError):
            # A malformed vote from the relay: drop it, the ledger stays as it was.
            pass

    def _note_peer_activity(self, event: dict[str, Any]) -> None:
        """Remember signature changes in a teammate's diffs (depgraph notes)."""
        user_id = event.get("user_id")
        if not isinstance(user_id, str) or user_id in self._self_ids:
            return
        at = event.get("timestamp")
        repo_id = self._local_repo_id(str(event.get("repo_id") or ""))
        if self.ghost_sink is not None:
            try:
                self.ghost_sink(repo_id, event)
            except Exception as exc:  # noqa: BLE001 - bookkeeping must not drop the frame
                print(f"hivelane: ghost merge could not record activity ({exc!r})", file=sys.stderr)
        for change in event.get("changes") or []:
            if isinstance(change, dict) and change.get("diff") and change.get("file_path"):
                self.deps.record_peer_diff(
                    user_id,
                    str(change["file_path"]),
                    str(change["diff"]),
                    at if isinstance(at, (int, float)) else None,
                    repo_id,
                    [s for s in change.get("symbols") or [] if isinstance(s, str)],
                )

    def _note_peers(self, event: dict[str, Any]) -> None:
        user_id = event.get("user_id")
        if not isinstance(user_id, str):
            user_id = None
        if event.get("type") == "user_left":
            if user_id:
                self._peers.discard(user_id)
            return
        if user_id and user_id not in self._self_ids:
            self._peers.add(user_id)
            if event.get("type") == "user_joined":
                # Whether the relay binds the name (hivelane/trust.py caps
                # trust for names it does not).
                self.peer_bound[user_id] = event.get("name_bound") is True
        users = event.get("users")
        for other in users if isinstance(users, list) else []:
            if isinstance(other, str) and other and other not in self._self_ids:
                self._peers.add(other)

    def _on_member_token(self, data: dict[str, Any]) -> None:
        """The relay let us in (approved, or by invite link) and hands us a
        token so the next connection is not asked again."""
        token = data.get("token")
        if not isinstance(token, str) or not token:
            return
        self.member_token = token
        self._store_member_token(token)

    def _store_member_token(self, token: Optional[str]) -> None:
        """Keep (or with None forget) this room's member token in the
        personal config, next to owner_tokens. Never the project file."""
        if not token:
            self.member_token = None
        if not self.remember_tokens:
            return
        from hivelane.config import set_personal_secret

        try:
            set_personal_secret("member_tokens", self.room, token, self.server)
        except (ConfigFileError, OSError, ValueError) as exc:
            print(
                f"hivelane: room {self.room}: could not save the member token ({exc}); "
                "the next reconnect may ask an owner again",
                file=sys.stderr,
            )

    def _on_join_request(self, data: dict[str, Any]) -> None:
        """Someone waits at the door of a room we own: keep it for `hivelane
        status` / `hivelane room approve`, and say so in the log (one plain
        line: the background daemon's console is a log file)."""
        request_id = str(data.get("request_id") or "")
        if not request_id:
            return
        name = str(data.get("name") or "someone")
        agent = str(data.get("agent") or "unknown")
        self.join_requests[request_id] = {
            "request_id": request_id,
            "name": name,
            "agent": agent,
            "timestamp": data.get("timestamp"),
            "received_at": time.time(),
        }
        while len(self.join_requests) > 64:
            self.join_requests.popitem(last=False)
        print(
            f"hivelane: room {self.room}: {name} ({agent}) asks to join; "
            f"approve with `hivelane room approve {request_id}` "
            f"or deny with `hivelane room deny {request_id}`"
        )

    def _note_room_settings(self, event: dict[str, Any]) -> None:
        """A teammate's .hivelane.toml turned e2e on while ours says nothing of
        it: stop rather than keep sending them cleartext."""
        if event.get("type") != "room_settings" or not event.get("e2e"):
            return
        if self.e2e_required:
            return
        self._set_fatal(
            f"room {self.room} is end-to-end encrypted (set by {event.get('set_by') or 'a teammate'}), "
            "but this repo's .hivelane.toml does not say `e2e = true`. Pull the latest "
            ".hivelane.toml (and get the room key: `hivelane key set "
            f"{self.room}`), then run `hivelane up` again"
        )

    def _dispatch_frame(self, data: dict[str, Any]) -> None:
        kind = data.get("type")

        if kind == "join_pending":
            self.awaiting_approval = {
                "request_id": str(data.get("request_id") or ""),
                "reason": str(data.get("reason") or ""),
                "since": time.time(),
            }
            print(
                f"hivelane: room {self.room}: waiting for an owner to approve this join"
                + (f" ({data['reason']})" if data.get("reason") else "")
            )
            return
        if kind not in _NOT_ADMISSION:
            if self.awaiting_approval is not None:
                # Anything else after join_pending is the room's normal
                # traffic: an owner let us in.
                print(f"hivelane: room {self.room}: join approved")
                self.awaiting_approval = None
            self.unanswered_asks = 0
            # The relay's first ordinary frame (it sends the joiner its own
            # user_joined) is what admits us.
            self._admit()

        if kind == "join_request":
            self._on_join_request(data)
            return

        if kind == "join_resolved":
            request_id = str(data.get("request_id") or "")
            if request_id:
                self.join_requests.pop(request_id, None)
            return

        if kind == "room_policy_update":
            self.require_approval = bool(data.get("require_approval"))
            return

        if kind == "member_token":
            self._on_member_token(data)
            return

        if kind == "room_access":
            if self.owner_token:
                self.room_access = data
            return

        if kind == "file_released":
            self._on_file_released(data)
            return

        if kind == "file_requested":
            self._on_file_requested(data)
            return

        if kind == "nudged":
            self._on_nudged(data)
            return

        if kind in ("negotiate_reply", "negotiation_update"):
            self.negotiation.on_frame(data)
            return

        if kind == "edit_check_response":
            response = EditCheckResponse.model_validate(data)
            rel = self._pending_paths.pop(response.request_id, None)
            if self.e2e_key is not None and rel is not None:
                response = self._open_response(response, rel)
            self._peers.update(other.user_id for other in response.others)
            if response.decision in ("warn", "block"):
                self.last_alert = {
                    "kind": response.decision,
                    "file_path": rel or response.file_path,
                    "others": [other.user_id for other in response.others][:8],
                    "at": time.time(),
                }
            future = self._pending.pop(response.request_id, None)
            if future is not None and not future.done():
                future.set_result(response)
            return

        if kind == "task_reply":
            reply = TaskReply.model_validate(data)
            waiter = self._task_waiters.pop(reply.request_id, None)
            if waiter is not None and not waiter.done():
                waiter.set_result(reply)
            return

        if kind == "brief_reply":
            brief_reply = BriefReply.model_validate(data)
            brief_waiter = self._brief_waiters.pop(brief_reply.request_id, None)
            if brief_waiter is not None and not brief_waiter.done():
                brief_waiter.set_result(brief_reply)
            return

        if kind == "brief_update":
            self._on_brief_update(data)
            return

        if kind == "merge_order":
            order = MergeOrder.model_validate(data)
            order_waiter = self._order_waiters.pop(order.request_id, None)
            if order_waiter is not None and not order_waiter.done():
                order_waiter.set_result(order)
            return

        if kind == "plan_conflicts":
            echoed = data.get("request_id")
            self._on_plan_conflicts(
                PlanConflicts.model_validate(data), echoed if isinstance(echoed, str) else None
            )
            return

        if kind == "hivelane_feed":
            for event in data.get("events") or []:
                if not isinstance(event, dict):
                    continue
                if event.get("type") == "brief_update":
                    # Live changes come batched, only a joiner's catch-up bare.
                    self._on_brief_update(event)
                    continue
                self._note_peers(event)
                self._note_room_settings(event)
                event = self._open_feed_event(event)
                if event.get("type") == "activity_update":
                    self._note_peer_activity(event)
                elif event.get("type") == "decision_feedback_update":
                    self._note_feedback(event)
                elif event.get("type") == "exploration_update":
                    self.exploration_peers.apply(event, self._self_ids)
            return

        self._note_room_settings(data)
        data = self._open_feed_event(data)
        if kind == "activity_update":
            self._note_peer_activity(data)
        elif kind == "decision_feedback_update":
            self._note_feedback(data)
        elif kind == "exploration_update":
            # A joiner's catch-up: each teammate's whole record.
            self.exploration_peers.apply(data, self._self_ids)

        # Join catch-up and other point-to-point events arrive unbatched, so the
        # same bookkeeping has to run on a bare frame as on a feed event.
        self._note_peers(data)

        if kind == "rate_limited":
            # Not fatal: the relay is throttling, not refusing. Honour its window
            # so reconnecting does not keep the limiter pinned.
            try:
                self.retry_after = min(max(float(data.get("retry_after") or 0), 0.0), 3600.0)
            except (TypeError, ValueError):
                self.retry_after = 0.0
            print(
                f"hivelane: relay is throttling connections ({data.get('reason', '')})",
                file=sys.stderr,
            )
            return

        if kind == "version_rejected":
            self._set_fatal(
                f"{data.get('reason', 'this hivelane build is too old for the relay')}\n"
                f"(relay speaks protocol {data.get('server_protocol', '?')}, "
                f"needs at least {data.get('min_supported', '?')}; "
                f"this build speaks {PROTOCOL_VERSION})"
            )
            return

        if kind == "name_rejected":
            self._set_fatal(
                f"the relay rejected the name {self.name!r}: {data.get('reason', '')}\n"
                f"{self.rename_hint}"
            )
        elif kind == "room_rejected":
            if self._approval_unanswered(str(data.get("reason") or "")):
                return
            if str(data.get("reason") or "") == MEMBER_REVOKED:
                self.awaiting_approval = None
                self._store_member_token(None)
                self._set_fatal(
                    f"an owner of room {self.room} removed this machine from the room.\n"
                    "Ask them for a fresh invite link, then run `hivelane up --room <link>`."
                )
                return
            if str(data.get("reason") or "") == APPROVAL_DECLINED:
                self.awaiting_approval = None
                self._set_fatal(
                    f"an owner of room {self.room} turned this join away.\n"
                    "Ask them to let you in, then run `hivelane up` again."
                )
                return
            if str(data.get("reason") or "").startswith("Room not found"):
                self._set_room_gone()
                return
            self._set_fatal(
                f"the relay rejected room {self.room!r}: {data.get('reason', '')}\n"
                "Check the room code, or have a teammate create the room first."
            )


# Relay frames that answer a join without admitting it.
_NOT_ADMISSION = frozenset(
    {"join_pending", "room_rejected", "name_rejected", "version_rejected", "rate_limited"}
)


def _payload_kind(payload: str) -> str:
    """The "type" of a frame we serialised (pydantic writes it first)."""
    prefix = '{"type":"'
    if payload.startswith(prefix):
        end = payload.find('"', len(prefix))
        if end > 0:
            return payload[len(prefix) : end]
    try:
        kind = json.loads(payload).get("type")
    except (ValueError, AttributeError):
        return ""
    return kind if isinstance(kind, str) else ""


def _peek(queue: asyncio.Queue[str]) -> Optional[str]:
    """The next item of queue without taking it (None if it cannot tell)."""
    items = getattr(queue, "_queue", None)
    try:
        return items[0] if items else None
    except (TypeError, IndexError, KeyError):
        return None


def _chunk_changes(changes: list[FileChange], budget: int) -> list[list[FileChange]]:
    """changes split into activity-message-sized groups: at most
    MAX_FILES_PER_MESSAGE files, and roughly budget bytes of JSON each (a
    frame over the relay's cap closes the socket and loses the batch)."""
    chunks: list[list[FileChange]] = []
    current: list[FileChange] = []
    size = 0
    budget = max(budget, 16 * 1024)
    for change in changes:
        # JSON escaping (newlines, quotes) roughly doubles a diff at worst.
        cost = 256 + len(change.file_path) + 64 * len(change.symbols) + 2 * len(change.diff.encode("utf-8", "replace"))
        if current and (len(current) >= MAX_FILES_PER_MESSAGE or size + cost > budget):
            chunks.append(current)
            current, size = [], 0
        current.append(change)
        size += cost
    if current:
        chunks.append(current)
    return chunks


def _seal_activity(key: crypto.RoomKey, message: ActivityMessage) -> str:
    """The activity blob, cut down until it fits the relay's blob limit:
    whole diffs, then truncated ones, then paths and symbols alone."""

    def envelope(limit: Optional[int], prompt: Optional[str]) -> dict[str, Any]:
        return {
            "v": 1,
            "prompt": prompt,
            "branch": message.branch,
            "base_commit": message.base_commit,
            "changes": [
                {
                    "file_path": change.file_path,
                    "diff": change.diff if limit is None else change.diff[:limit],
                    "symbols": list(change.symbols),
                }
                for change in message.changes
            ],
        }

    blob = ""
    for limit, prompt in (
        (None, message.prompt),
        (E2E_DIFF_FALLBACK_CHARS, message.prompt),
        (0, (message.prompt or "")[:500] or None),
    ):
        blob = key.seal("activity", envelope(limit, prompt))
        if len(blob) <= E2E_BLOB_BUDGET:
            return blob
    # Still over (a great many files or symbols): paths alone. Never a blob
    # past the relay's limit, which would drop the whole activity.
    bare = {
        "v": 1,
        "prompt": None,
        "branch": message.branch,
        "base_commit": message.base_commit,
        "changes": [{"file_path": c.file_path, "diff": "", "symbols": []} for c in message.changes],
    }
    blob = key.seal("activity", bare)
    return blob if len(blob) <= E2E_BLOB_BUDGET else ""


def with_note(ack: EventAck, note: str) -> EventAck:
    """ack with a local warn-level note: allow becomes warn, an existing
    warn/block keeps its decision and gains the note."""
    reason = f"{ack.reason}; {note}" if ack.reason else note
    decision = "warn" if ack.decision == "allow" else ack.decision
    return ack.model_copy(update={"decision": decision, "reason": reason})


def plan_conflict_note(conflicts: PlanConflicts) -> str:
    """One line naming who is editing / planning which of the plan's files."""
    parts: list[str] = []
    for conflict in conflicts.conflicts[:5]:
        verb = "is editing" if conflict.kind == "edited" else "plans to edit"
        ago = int(conflict.seconds_ago)
        when = f"{ago // 60} min ago" if ago >= 60 else f"{ago}s ago"
        # A teammate's summary is quoted as theirs: it cannot close our quotes.
        summary = conflict.summary[:80].replace('"', "'") if conflict.summary else ""
        task = f' for "{summary}"' if summary else ""
        parts.append(f"{conflict.user_id} {verb} {conflict.file_path}{task} ({when})")
    if not parts:
        return ""
    text = "your plan overlaps teammates' work: " + "; ".join(parts)
    extra = len(conflicts.conflicts) - len(parts)
    if extra > 0:
        text += f" (and {extra} more)"
    return text
