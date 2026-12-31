"""The Hivelane daemon: one asyncio process per machine that is both a relay
room member for every repo it coordinates and a loopback HTTP endpoint for the
agent hooks running in those repos.

Each repo, keyed by its root path, is bound to a RoomConnection: one WebSocket
to one relay room under one display name. Hooks only report their cwd, so the
HTTP side routes every event to the repo containing that cwd, registering a
repo on first sight when it carries a `.hivelane.toml`.

`Daemon(room, name)` is the single-room form behind `hivelane join`: one
connection that every event falls through to whatever its cwd, as before
there was more than one repo to serve. `Daemon()` is the per-machine form
behind `hivelane serve` / the background service.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import hashlib
import hmac
import os
import re
import signal
import sys
import threading
import time
from collections import OrderedDict
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Optional

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from pydantic import ValidationError

from hivelane import __version__, areas, auth, crypto, ghost_merge, gitinfo, provenance, redact
from hivelane import exploration as explore_mod
from hivelane import pending as pending_work
from hivelane.adapters import base as adapter_base
from hivelane.config import DEFAULT_SHELL_EDITS, PROJECT_FILE, SHELL_EDIT_MODES, transport_problem
from hivelane.constants import DEFAULT_SERVER
from hivelane.events import EventAck, NormalizedEvent
from hivelane.gitinfo import run_git as _git  # noqa: F401 - hivelane/brief.py imports it from here
from hivelane.hook_wait import while_connected
from hivelane.ignore import IgnoreRules
from hivelane.local_api import (
    ApprovalOp,
    ExplorationOp,
    JoinAnswer,
    LocalGuard,
    NegotiateOp,
    OrderQuery,
    OutcomeFeedback,
    PolicyChange,
    RepoRef,
    RepoRegistration,
    TaskOp,
    WaitRequest,
    reject_cross_origin,
)
from hivelane.names import default_name, lane_name, lane_suffix, relay_user_id
from hivelane.outcome_book import OutcomeBook
from hivelane.plan_tasks import PlanTasks
from hivelane.protocol import AGENT_KINDS, AgentKind, PeerTouch, RoomSettings
from hivelane.repos import (
    cached_repo_id,
    discover_repo,
    find_nested_project,
    linked_worktree,
    relative_path,
    repo_id_for,
    repo_relative_path,
    repo_root,
)
from hivelane.room_connection import (
    BATCH_SECONDS,
    EDIT_CHECK_TIMEOUT,
    SHUTDOWN_GRACE,
    RepoBinding,
    RoomConnection,
    will_ask_again,
    with_note,
)
from hivelane.shell_watch import ShellWatch
from hivelane.text_budget import TextBudget

LOOPBACK = "127.0.0.1"
DEFAULT_PORT = 4600

ROUTE_CACHE_SIZE = 256
# A cwd with no project config is re-checked at most this often, so repos that
# never opted in do not pay a filesystem walk (and a TOML parse) on every edit,
# while one that just ran `hivelane init` is picked up within half a minute.
NEGATIVE_CACHE_SECONDS = 30.0
# An auto-registered repo whose room turned it away (room not created yet,
# name taken by a session that has since left) is retried after this long.
FATAL_RETRY_SECONDS = 300.0

# --- agent lanes -------------------------------------------------------------
# The relay knows one member per WebSocket, and every member is one agent
# (one lane on the dashboard, one party to conflict checks). A person often
# runs several agents at once: two chats, Claude Code beside Cursor, and the
# subagents each of those spawns. Each gets a lane: its own relay member,
# named after the person (`adrian-cursor`, `adrian-explore-3f2a`). The repo's
# own connection is the person's first main session; further lanes are opened
# on demand and closed once idle. HIVELANE_LANES=0 turns this off (every agent
# shares the one connection, as before).
LANES_ENABLED = os.environ.get("HIVELANE_LANES", "1").strip().lower() not in ("0", "false", "no", "off")
# A lane nobody has used for this long is closed (and the primary connection
# is free for the next chat to claim).
LANE_IDLE_SECONDS = 15 * 60.0
# A subagent's lane outlives its SubagentStop by this long, so its last
# batched edits still go out under its own name.
LANE_END_GRACE = 8.0
# How long a new lane's first event waits for the relay to admit it before
# falling back to the primary connection for that event.
LANE_JOIN_WAIT = 2.5
# A lane the relay would not admit (approval room, name taken, room full) is
# not retried for this long: its agent rides the primary connection meanwhile.
LANE_RETRY_SECONDS = 120.0
MAX_LANES_PER_CONNECTION = 16
LANE_SWEEP_SECONDS = 5.0
# Subagent tasks (delegate events) waiting for their subagent to start.
DELEGATION_TTL = 600.0
MAX_DELEGATIONS = 32
# An intent from a cwd no repo claims yet (the chat started above the repo
# folder) is held this long for the session's first routed event.
PENDING_INTENT_TTL = 600.0
MAX_PENDING_INTENTS = 64
# session_id -> the repo its last routed event belonged to.
SESSION_ROOT_MEMORY = 512

# Pending (unpushed) work, see hivelane/pending.py: each repo's primary
# connection reports the files its user changed but has not pushed. Scanned
# this often, and this soon after an edit (debounced); an unchanged report is
# re-sent only every PENDING_REFRESH_SECONDS (the relay keeps it meanwhile).
PENDING_ENABLED = os.environ.get("HIVELANE_PENDING", "1").strip().lower() not in ("0", "false", "no", "off")
PENDING_SCAN_SECONDS = 45.0
# How often the ghost-merge loop looks for due repos (each repo's own
# interval_seconds bounds how often a round actually runs).
GHOST_MERGE_TICK = 5.0
PENDING_EDIT_DELAY = 5.0


def _existing_dir(path: Path) -> Optional[Path]:
    """path, or its nearest existing ancestor (a Write may create folders)."""
    try:
        for candidate in (path, *path.parents):
            if candidate.is_dir():
                return candidate
    except (OSError, ValueError):
        return None
    return None


def _bounded_put(table: OrderedDict, key: Any, value: Any, limit: int) -> None:
    table.pop(key, None)
    table[key] = value
    while len(table) > limit:
        table.popitem(last=False)


# How long a warn/block/ping keeps the desktop bee amber or red.
ALERT_FRESH_SECONDS = 90.0


def fresh_alert(alert: Optional[dict[str, Any]], now: float) -> Optional[dict[str, Any]]:
    """alert while it is younger than ALERT_FRESH_SECONDS, else None."""
    if not alert or now - float(alert.get("at", 0)) > ALERT_FRESH_SECONDS:
        return None
    return alert


@dataclass(eq=False)
class Lane:
    """One agent's own relay member (see LANES_ENABLED).

    `conn` is the connection its events go out on: its own (`owned`), or
    the repo's primary connection when it holds the primary claim or when
    no own connection could be admitted (`retry_at` then says when to try
    again)."""

    agent: str
    session_id: str
    subagent_id: str
    subagent_type: str
    conn: RoomConnection
    primary: RoomConnection
    owned: bool = False
    last_used: float = field(default_factory=time.monotonic)
    ended_at: Optional[float] = None
    retry_at: Optional[float] = None

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.agent, self.session_id, self.subagent_id)

    def describe(self) -> dict[str, Any]:
        return {
            "name": self.conn.name,
            "agent": self.agent,
            "session": self.session_id[:12],
            "subagent": self.subagent_type or (self.subagent_id[:12] if self.subagent_id else None),
            "own_connection": self.owned,
            "connected": self.conn.live,
        }


# Set while hivelane/shell_watch.py checks or reports a shell command's files
# (its background reporting task inherits it): those pre_edit / post_edit
# events have no hook output of their own to carry negotiation context.
_IN_SHELL_WATCH: contextvars.ContextVar[bool] = contextvars.ContextVar("hivelane_in_shell_watch", default=False)


def negotiation_context_events(agent: str) -> tuple[str, ...]:
    """The event kinds agent's adapter renders context on (none for an
    agent without an adapter)."""
    try:
        from hivelane import adapters

        return tuple(getattr(adapters.load(agent), "context_events", ()))
    except Exception:  # noqa: BLE001 - unknown agent: nothing to render with
        return ()


_UNROUTED = object()

# Single-room compatibility: on Daemon(room, name) these read and write the one
# connection, as they did when the daemon was that connection.
_DELEGATED = (
    "room",
    "name",
    "agent",
    "connected",
    "fatal",
    "retry_after",
    "last_relay_contact",
    "connected_since",
    "repo_id",
    "ws_url",
    "_priority_outbox",
    "_outbox",
    "_outbox_ready",
    "_inflight",
    "_pending",
    "_peers",
    "_old_content",
    "_batch",
    "_last_prompt",
    "_send",
    "_next_payload",
    "_drain",
    "_handle_frame",
    "_dispatch_frame",
    "_note_peers",
    "_remember_old",
    "flush_batch",
)


class Daemon:
    """The loopback HTTP endpoint for agent hooks, routing each event by its
    cwd to the repo it belongs to.

    Daemon(room, name, ...) is single-room mode (`hivelane join`): one
    connection that every event falls through to whatever its cwd, with the
    old exit-on-fatal behaviour. Daemon() is multi-repo mode (`hivelane serve`):
    repos are registered over POST /repos or on first sight of a .hivelane.toml,
    and a repo the relay turns away is reported in /status, not fatal to the
    daemon. Explicit registrations work in both modes.
    """

    def __init__(
        self,
        room: Optional[str] = None,
        name: Optional[str] = None,
        *,
        agent: AgentKind = "claude-code",
        server: str = DEFAULT_SERVER,
        port: int = DEFAULT_PORT,
        batch_seconds: float = BATCH_SECONDS,
        edit_check_timeout: float = EDIT_CHECK_TIMEOUT,
        root: Optional[str] = None,
        settings: Optional[dict[str, float] | RoomSettings] = None,
        ignore: Iterable[str] = (),
        share_diffs: bool = True,
        auto_register: Optional[bool] = None,
        token: Optional[str] = None,
        room_key: Optional[str] = None,
        owner_token: Optional[str] = None,
        redact: bool = True,
        redact_patterns: Iterable[str] = (),
        invite_secret: Optional[str] = None,
    ) -> None:
        if (room is None) != (name is None):
            raise ValueError("room and name go together: both for single-room mode, neither for multi-repo")
        self.port = port
        self.server = server
        # The secret every HTTP caller presents (hivelane.auth). None until the
        # daemon serves: run() loads or creates HIVELANE_HOME/token then, so
        # tests driving handle_event directly never touch the file.
        self.token: Optional[str] = token
        self._token_pinned = token is not None
        self._token_path: Optional[Path] = None
        self._timing = {"batch_seconds": batch_seconds, "edit_check_timeout": edit_check_timeout}
        # Explicit project root (--root). Replaces git discovery for path keys:
        # outside a repo it is the only anchor teammates can share.
        self.root: Optional[Path] = Path(root).expanduser().resolve() if root else None

        # Prompt blame: every connection journals its edits through this.
        self.provenance = provenance.Recorder()
        self._default: Optional[RepoBinding] = None
        if room is not None and name is not None:
            room_settings = _room_settings(settings)
            connection = RoomConnection(
                room,
                name,
                agent=agent,
                server=server,
                batch_seconds=batch_seconds,
                edit_check_timeout=edit_check_timeout,
                settings=room_settings,
                e2e_key=_room_key(room_settings, room_key, room),
                owner_token=owner_token,
                invite_secret=invite_secret,
            )
            connection.provenance = self.provenance
            self._default = RepoBinding(
                root=self.root,
                connection=connection,
                ignore=IgnoreRules(ignore),
                share_diffs=share_diffs,
                redactor=_redactor(redact, redact_patterns),
            )
        # Single-room mode sends everything to its room, as it always has; only
        # the per-machine daemon adopts repos from their .hivelane.toml.
        self.auto_register = (self._default is None) if auto_register is None else auto_register

        self._bindings: dict[Path, RepoBinding] = {}
        self._route_cache: dict[str, Any] = {}
        self._negative: dict[str, float] = {}
        # Roots explicitly disconnected: never re-adopted from their config
        # until registered again, or `hivelane disconnect` would not stick.
        self._disabled: set[Path] = set()
        self._discovering: dict[str, asyncio.Task[Optional[RepoBinding]]] = {}
        # Where single-room mode was started, for display in /status.
        self._anchor: Optional[Path] = None

        # Agent lanes (see LANES_ENABLED): (id(primary), lane key) -> Lane,
        # and which lane holds each primary connection.
        self.lanes_enabled = LANES_ENABLED
        self._lanes: dict[tuple[int, tuple[str, str, str]], Lane] = {}
        self._primary_holder: dict[int, Lane] = {}
        self._lane_locks: dict[tuple[int, tuple[str, str, str]], asyncio.Lock] = {}
        self._closing: set[asyncio.Task[Any]] = set()
        self._lane_sweeper: Optional[asyncio.Task[None]] = None
        # session_id -> [(subagent type asked for, task text, monotonic)].
        self._delegations: OrderedDict[str, list[tuple[str, str, float]]] = OrderedDict()
        # Agents' plans mirrored as room tasks (hivelane/plan_tasks.py).
        self.plan_tasks = PlanTasks()
        # One idea to agents that split the work: the brief, whether finished
        # work has landed, what an agent does next, and the GitHub mirror.
        # Imported here: these four name this module's classes in their types.
        from hivelane.autopilot import Autopilot
        from hivelane.brief import BriefDesk
        from hivelane.github_mirror import GithubMirror
        from hivelane.landing import LandingWatch

        self.briefs = BriefDesk(self)
        self.landing = LandingWatch(self)
        self.autopilot = Autopilot(self)
        # A brief this person approved for autopilot may reach their agents.
        self.briefs.approved = lambda relay, room, digest: self.autopilot.approvals().brief_ok(relay, room, digest)
        self.github = GithubMirror(self)
        # Warn/block outcomes, calibration and the ledger (hivelane/outcome_book.py).
        self.outcomes = OutcomeBook()
        # Shell commands' snapshots, waiting for the command to finish.
        self.shell = ShellWatch()
        # Shared exploration memory (hivelane/exploration.py).
        self.exploration = explore_mod.Exploration()
        # Repo routing beyond the cwd (agents started above their repo):
        # session_id -> repo root, intents waiting for one, nested lookups.
        self._session_roots: OrderedDict[str, Path] = OrderedDict()
        # What our own text has cost each chat, which limits shared notes.
        self.text_budget = TextBudget()
        # Sessions already told that their repo is coordinated (_with_status).
        self._status_told: OrderedDict[str, bool] = OrderedDict()
        self._pending_intents: OrderedDict[str, tuple[NormalizedEvent, float]] = OrderedDict()
        self._nested: dict[str, tuple[float, Optional[Path]]] = {}
        # Pending (unpushed) work: one scanner per repo root, the task that
        # runs them, and the monotonic time an edit asked for an early scan.
        self.pending_enabled = PENDING_ENABLED
        self._pending_scanners: dict[Path, pending_work.PendingScanner] = {}
        self._pending_task: Optional[asyncio.Task[None]] = None
        self._pending_due: Optional[float] = None
        # Ghost merges (hivelane/ghost_merge.py): off unless a repo's
        # .hivelane.toml turns them on; rounds run in a worker thread.
        self.ghost = ghost_merge.GhostMerge()
        self._ghost_task: Optional[asyncio.Task[None]] = None

        self._stopping = asyncio.Event()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._running = False

        self.app = self._build_app()

    # --- single-room compatibility ---------------------------------------------

    @property
    def connection(self) -> RoomConnection:
        """The single-room connection (Daemon(room, name) only)."""
        if self._default is None:
            raise AttributeError("a multi-repo daemon has no single connection")
        return self._default.connection

    @property
    def batch_seconds(self) -> float:
        if self._default is not None:
            return self._default.connection.batch_seconds
        return self._timing["batch_seconds"]

    @batch_seconds.setter
    def batch_seconds(self, value: float) -> None:
        self._timing["batch_seconds"] = value
        if self._default is not None:
            self._default.connection.batch_seconds = value

    @property
    def edit_check_timeout(self) -> float:
        if self._default is not None:
            return self._default.connection.edit_check_timeout
        return self._timing["edit_check_timeout"]

    @edit_check_timeout.setter
    def edit_check_timeout(self, value: float) -> None:
        self._timing["edit_check_timeout"] = value
        if self._default is not None:
            self._default.connection.edit_check_timeout = value

    # --- local HTTP ----------------------------------------------------------

    def allowed_hosts(self) -> tuple[bytes, ...]:
        """Host header values LocalGuard accepts (lowercase)."""
        port = str(self.port).encode("ascii")
        return (b"127.0.0.1:" + port, b"localhost:" + port)

    def ensure_token(self) -> str:
        if self.token is None:
            # Pinned at first use: the file this daemon trusts does not move
            # if HIVELANE_HOME changes under it later.
            self._token_path = auth.token_path()
            self.token = auth.ensure_token(self._token_path)
        return self.token

    def current_token(self) -> str:
        """The token to prove: the one on disk, so a token regenerated while
        the daemon runs heals here too (as in token_matches)."""
        token = self.ensure_token()
        if self._token_pinned:
            return token
        fresh = auth.read_token(self._token_path)
        if fresh and fresh != token:
            print("hivelane: the token file changed on disk; using the new token")
            self.token = fresh
            return fresh
        return token

    def token_matches(self, presented: bytes) -> bool:
        """Constant-time check of a request's X-Hivelane-Token."""
        expected = self.ensure_token().encode("ascii")
        if presented and hmac.compare_digest(presented, expected):
            return True
        if not presented or self._token_pinned:
            return False
        fresh = auth.read_token(self._token_path)
        if fresh is None or fresh == self.token:
            return False
        if hmac.compare_digest(presented, fresh.encode("ascii")):
            print("hivelane: the token file changed on disk; using the new token")
            self.token = fresh
            return True
        return False

    def _build_app(self) -> FastAPI:
        app = FastAPI(title="hivelane-daemon", docs_url=None, redoc_url=None)
        app.add_middleware(LocalGuard, daemon=self)

        @app.get("/health")
        async def health(nonce: Optional[str] = None) -> dict[str, Any]:
            # Unauthenticated, so it says nothing beyond "a hivelane daemon is
            # here": enough for `is_running` and for a client to tell a token
            # problem from a dead port. With a nonce it also proves this is the
            # install's daemon (auth.daemon_proof), so clients never hand their
            # token or content to another process on this port.
            body: dict[str, Any] = {"ok": True, "service": "hivelane-daemon"}
            if nonce is not None and auth.NONCE_RE.fullmatch(nonce):
                body["proof"] = auth.daemon_proof(self.current_token(), nonce)
            return body

        @app.get("/status")
        async def status() -> dict[str, Any]:
            return self.status()

        @app.get("/bee")
        async def bee() -> dict[str, Any]:
            # The desktop bee's whole view (hivelane/bee.py): small, so the
            # badge can poll it every couple of seconds.
            from hivelane.bee import bee_state

            # The snapshot is taken here, on the loop; building the view may
            # probe a local relay for its dashboard (hivelane/links.py), so
            # that runs off the loop and never stalls a hook.
            return await asyncio.to_thread(bee_state, self.status())

        @app.post("/events")
        async def events(event: NormalizedEvent, request: Request) -> EventAck:
            if event.kind == "turn_end":
                ack = await while_connected(request.is_disconnected, self.handle_event(event)) or EventAck()
            else:
                ack = await self.handle_event(event)
            if not will_ask_again(event, ack):
                self.text_budget.charge(event, ack)
            return ack

        @app.post("/repos")
        async def add_repo(body: RepoRegistration, request: Request) -> dict[str, Any]:
            reject_cross_origin(request)
            try:
                binding = await self.register(
                    body.root,
                    body.room,
                    relay=body.relay,
                    name=body.name,
                    agent=body.agent,
                    settings=body.settings,
                    ignore=body.ignore,
                    share_diffs=body.share_diffs,
                    plan_tasks=body.plan_tasks,
                    shell_edits=body.shell_edits,
                    exploration=body.exploration,

                    negotiation_context=body.negotiation_context,
                    redact=body.redact,
                    redact_patterns=body.redact_patterns,
                    room_key=body.room_key,
                    owner_token=body.owner_token,
                    via_repo_lookup=body.via_repo_lookup,
                    invite_secret=body.invite_secret,
                    member_token=body.member_token,
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from None
            return self._binding_status(binding)

        @app.post("/repos/remove")
        async def remove_repo(body: RepoRef, request: Request) -> dict[str, Any]:
            reject_cross_origin(request)
            return {"removed": await self.unregister(body.root)}

        @app.post("/rooms/decide")
        async def decide(body: JoinAnswer, request: Request) -> dict[str, Any]:
            reject_cross_origin(request)
            for conn in self._connections():
                if body.request_id in conn.join_requests:
                    if not conn.decide_join(body.request_id, body.approve):
                        break
                    return {"sent": True, "room": conn.room, "approve": body.approve}
            raise HTTPException(
                status_code=404,
                detail=f"no pending join request {body.request_id!r} in a room this machine owns "
                "(see `hivelane status`; requests expire)",
            )

        @app.post("/rooms/policy")
        async def policy(body: PolicyChange, request: Request) -> dict[str, Any]:
            reject_cross_origin(request)
            binding = await self.binding_for(body.root)
            if binding is None:
                raise HTTPException(status_code=404, detail=f"{body.root} is not connected to a room")
            conn = binding.connection
            if not conn.owner_token:
                raise HTTPException(
                    status_code=409,
                    detail=f"this machine has no owner token for room {conn.room} "
                    "(only the machine that created the room holds one)",
                )
            if not conn.live:
                raise HTTPException(status_code=409, detail=f"room {conn.room} is not connected right now")
            conn.set_policy(body.require_approval)
            return {"sent": True, "room": conn.room, "require_approval": body.require_approval}

        @app.post("/tasks")
        async def tasks(body: TaskOp, request: Request) -> dict[str, Any]:
            reject_cross_origin(request)
            return await self.task_op(body)

        @app.post("/brief")
        async def brief(body: dict[str, Any], request: Request) -> dict[str, Any]:
            reject_cross_origin(request)
            return await self.briefs.op(body)

        @app.post("/landing")
        async def landing(body: dict[str, Any], request: Request) -> dict[str, Any]:
            reject_cross_origin(request)
            return await self.landing.op(body)

        @app.post("/autopilot")
        async def autopilot(body: dict[str, Any], request: Request) -> dict[str, Any]:
            reject_cross_origin(request)
            return await self.autopilot.op(body)

        @app.post("/github")
        async def github(body: dict[str, Any], request: Request) -> dict[str, Any]:
            reject_cross_origin(request)
            return await self.github.op(body)

        @app.post("/order")
        async def order(body: OrderQuery, request: Request) -> dict[str, Any]:
            reject_cross_origin(request)
            return await self.merge_order(body)
        @app.post("/exploration")
        async def exploration(body: ExplorationOp, request: Request) -> dict[str, Any]:
            reject_cross_origin(request)
            return await self.exploration_op(body)

        @app.post("/negotiate")
        async def negotiate(body: NegotiateOp, request: Request) -> dict[str, Any]:
            reject_cross_origin(request)
            return await self.negotiate_op(body)

        @app.post("/approvals")
        async def approvals(body: ApprovalOp, request: Request) -> dict[str, Any]:
            reject_cross_origin(request)
            return await self.approval_op(body)

        @app.post("/wait")
        async def wait(body: WaitRequest, request: Request) -> dict[str, Any]:
            reject_cross_origin(request)
            return await self.wait_for_file(body.cwd, body.file_path, body.timeout)

        @app.post("/outcomes/feedback")
        async def outcome_feedback(body: OutcomeFeedback, request: Request) -> dict[str, Any]:
            reject_cross_origin(request)
            return self.outcomes.feedback(body.ref, body.useful, body.root or None)

        @app.post("/outcomes/probe")
        async def outcome_probe(body: RepoRef, request: Request) -> dict[str, Any]:
            reject_cross_origin(request)
            return await self.outcomes.probe_now(body.root)

        @app.post("/shutdown")
        async def shutdown(request: Request) -> dict[str, Any]:
            reject_cross_origin(request)
            # After this response is on its way, not before.
            asyncio.get_running_loop().call_soon(self.stop)
            return {"stopping": True, "pid": os.getpid()}

        return app

    # --- hivelane wait -------------------------------------------------------------

    @staticmethod
    def _wait_path(file_path: str, cwd: str, binding: RepoBinding) -> str:
        """The path key for a path typed at a shell: absolute, relative to the
        cwd when that names a file, else relative to the repo root (the form
        block messages print, so it works from any directory of the repo)."""
        candidate = Path(file_path)
        if not candidate.is_absolute():
            local = Path(cwd) / candidate
            if local.exists():
                candidate = local
            else:
                root = binding.root if binding.root is not None else repo_root(cwd)
                if root is None:
                    return relative_path(str(local), cwd)
                candidate = root / candidate
        return repo_relative_path(str(candidate), cwd, binding.root)

    def _area_path(self, raw: str, cwd: str, binding: RepoBinding) -> str:
        """A directory typed for a task's areas as its path key, or "" when it
        cannot be reserved: the whole repo, outside it, or ignored."""
        typed = raw.strip().replace("\\", "/")
        while typed.endswith(("/*", "/**")):
            typed = typed.rpartition("/")[0]
        if not typed:
            return ""
        rel = self._wait_path(typed, cwd, binding)
        if PurePosixPath(rel).is_absolute() or PureWindowsPath(rel).is_absolute():
            return ""
        area = areas.clean_area(rel)
        return "" if area and binding.ignore.matches(area) else area

    async def task_op(self, body: TaskOp) -> dict[str, Any]:
        """A task operation for the repo body.cwd is in, sent on that repo's
        main connection (tasks are claimed under the person's main name)."""
        binding = await self.binding_for(body.cwd)
        if binding is None:
            return {"ok": False, "reason": "uncoordinated"}
        conn = binding.connection
        repo_id = await conn.repo_id_for_cwd(body.cwd, binding)
        files: list[str] = []
        ignored: list[str] = []
        for raw in body.files:
            rel = self._wait_path(raw, body.cwd, binding)
            (ignored if binding.ignore.matches(rel) else files).append(rel)
        # Free text is redacted here, before framing and E2E sealing, like
        # every other outbound path (intents, plans, exploration summaries).
        red = binding.redactor
        reserved: list[str] = []
        ignored_areas: list[str] = []
        for raw in body.areas:
            area = self._area_path(raw, body.cwd, binding)
            (reserved if area else ignored_areas).append(area or raw)
        where: dict[str, Any] = {"branch": body.branch, "commit": body.commit, "pr": body.pr}
        landing_note = ""
        if body.op == "done":
            where, landing_note = await self.landing.where(binding, repo_id, body.cwd, body.task_id, where)
        answer = await conn.task_request(
            body.op,
            repo_id,
            task_id=body.task_id,
            next=body.next,
            title=red.text(body.title) or "",
            body=red.text(body.body) or "",
            files=files,
            depends_on=body.depends_on,
            lease_seconds=body.lease_seconds,
            text=red.text(body.text) or "",
            include_closed=body.include_closed,
            suggested_for=body.suggested_for,
            areas=list(dict.fromkeys(reserved)),
            check=red.text(body.check) or "",
            landing=body.landing,
            **where,
            landed=body.landed,
            issue=body.issue,
            claim_tag=body.claim_tag,
        )
        if body.op == "done" and answer.get("ok"):
            self.landing.finished(binding, repo_id)
            if landing_note:
                answer["landing_note"] = landing_note
        if ignored:
            answer["ignored_files"] = ignored
        if ignored_areas:
            answer["ignored_areas"] = ignored_areas
        if body.op != "list" and answer.get("ok"):
            self.briefs.touch(conn)
        return answer

    async def merge_order(self, body: OrderQuery) -> dict[str, Any]:
        """The relay's suggested landing order for the repo body.cwd is in,
        asked on that repo's main connection."""
        binding = await self.binding_for(body.cwd)
        if binding is None:
            return {"ok": False, "reason": "uncoordinated"}
        conn = binding.connection
        repo_id = "" if body.all_repos else await conn.repo_id_for_cwd(body.cwd, binding)
        answer = await conn.merge_order_request(repo_id)
        answer["repo_id"] = repo_id
        answer["root"] = str(binding.root) if binding.root is not None else ""
        return answer
    def _negotiation_conns(self, binding: RepoBinding) -> list[RoomConnection]:
        """The repo's connection and its agents' own lane connections: a
        request may have reached any of them."""
        primary = binding.connection
        conns = [primary]
        conns.extend(lane.conn for lane in self._lanes_of(primary) if lane.owned and lane.conn is not primary)
        return list({id(c): c for c in conns}.values())

    async def negotiate_op(self, body: NegotiateOp) -> dict[str, Any]:
        """A negotiation operation (hivelane/negotiate.py) on the connection
        it belongs to: an answer on the one the request reached, an ask on
        the one waiting for the file (the repo's main one otherwise)."""
        binding = await self.binding_for(body.cwd)
        if binding is None:
            return {"ok": False, "reason": "uncoordinated"}
        primary = binding.connection
        conns = self._negotiation_conns(binding)
        repo_id = await primary.repo_id_for_cwd(body.cwd, binding)
        # Redacted before the request is framed or sealed for E2E rooms.
        text = binding.redactor.text(body.text) or ""
        if body.op == "list":
            threads: dict[str, dict[str, Any]] = {}
            reasons = []
            for conn in conns:
                answer = await conn.negotiation.request("list")
                if not answer.get("ok"):
                    reasons.append(str(answer.get("reason") or ""))
                for thread in answer.get("threads") or conn.negotiation.status():
                    threads[thread["thread_id"]] = thread
            ordered = sorted(threads.values(), key=lambda t: float(t.get("updated_at") or 0), reverse=True)
            return {"ok": bool(threads) or not reasons, "reason": reasons[0] if reasons and not threads else "",
                    "room": primary.room, "me": primary.name, "threads": ordered}
        if body.op in ("reply", "yield", "cancel"):
            for conn in conns:
                thread_id = conn.negotiation.resolve(body.thread_id)
                if thread_id in conn.negotiation.threads:
                    break
            else:
                conn, thread_id = primary, body.thread_id
            return await conn.negotiation.request(body.op, thread_id=thread_id, text=text)
        if body.op != "ask":
            return {"ok": False, "reason": "invalid"}
        if not body.file_path:
            return {"ok": False, "reason": "invalid", "detail": "a file is required"}
        rel = self._wait_path(body.file_path, body.cwd, binding)
        if binding.ignore.matches(rel):
            return {"ok": False, "reason": "ignored", "file_path": rel}
        waiting = [c for c in conns if (repo_id, rel) in c._queued]
        conn = waiting[0] if waiting else primary
        return await conn.negotiation.request(
            "ask",
            repo_id=repo_id,
            file_path=rel,
            symbols=body.symbols,
            text=text,
            to_user_id=relay_user_id(body.to) if body.to else "",
            session_id=body.session_id,
            own_names=self._own_names(primary),
        )

    async def approval_op(self, body: ApprovalOp) -> dict[str, Any]:
        """The user's side of negotiation trust: list held messages (with
        their content), approve or deny one, or list teammates and whether
        the relay binds their names."""
        binding = await self.binding_for(body.cwd)
        if binding is None:
            return {"ok": False, "reason": "uncoordinated"}
        conns = self._negotiation_conns(binding)
        primary = binding.connection
        info = {"room": primary.room, "relay": primary.server, "me": primary.name}
        if body.op == "list":
            return {"ok": True, **info, "held": [h for c in conns for h in c.negotiation.pending()]}
        if body.op == "senders":
            bound: dict[str, bool] = {}
            for c in conns:
                bound.update(c.peer_bound)
                for thread in c.negotiation.threads.values():
                    if thread.get("incoming"):
                        bound[thread["from_user"]] = bool(thread.get("from_bound"))
                    else:
                        bound[thread["to_user"]] = bool(thread.get("to_bound"))
            own = set(self._own_names(primary))
            return {"ok": True, **info, "senders": {n: b for n, b in sorted(bound.items()) if n not in own}}
        if body.op not in ("approve", "deny"):
            return {"ok": False, "reason": "invalid"}
        for conn in conns:
            tid = conn.negotiation.resolve(body.thread_id)
            if tid in conn.negotiation.held:
                if body.op == "approve":
                    return {"ok": True, **info, "thread": conn.negotiation.approve(tid)}
                denied = await conn.negotiation.deny(tid)
                return {"ok": True, **info, **(denied or {})}
        return {"ok": False, "reason": "not_held", **info}

    async def wait_for_file(self, cwd: str, file_path: str, timeout: float) -> dict[str, Any]:
        binding = await self.binding_for(cwd)
        if binding is None:
            return {"free": True, "state": "uncoordinated", "file_path": file_path}
        rel = self._wait_path(file_path, cwd, binding)
        if binding.ignore.matches(rel):
            return {"free": True, "state": "ignored", "file_path": rel}
        conn = binding.connection
        repo_id = await conn.repo_id_for_cwd(cwd, binding)
        return await conn.wait_for_file(rel, repo_id, timeout)

    # --- status ----------------------------------------------------------------

    def _all_bindings(self) -> list[RepoBinding]:
        bindings = list(self._bindings.values())
        if self._default is not None:
            bindings.insert(0, self._default)
        return bindings

    def _connections(self) -> list[RoomConnection]:
        seen: dict[int, RoomConnection] = {}
        for binding in self._all_bindings():
            seen.setdefault(id(binding.connection), binding.connection)
        return list(seen.values())

    def _binding_repo_id(self, binding: RepoBinding) -> str:
        if binding is self._default:
            # The identity it joined with (run() resolves it from its cwd).
            return binding.connection.repo_id
        return cached_repo_id(binding.root) or ""

    def _binding_status(self, binding: RepoBinding) -> dict[str, Any]:
        conn = binding.connection
        root = binding.root if binding.root is not None else self._anchor
        return {
            "root": str(root) if root is not None else None,
            "room": conn.room,
            "relay": conn.server,
            "server": conn.ws_url,
            "name": conn.name,
            "agent": conn.agent,
            "connected": conn.live,
            "last_relay_contact": conn.last_relay_contact,
            "connected_since": conn.connected_since,
            "peers": sorted(conn._peers),
            "queued_events": conn.queued_events,
            # Files this connection is waiting in line for (held edits).
            "held": len(conn._queued),
            # The newest warn/block/ping, while it is fresh (the desktop bee).
            "alert": fresh_alert(conn.last_alert, time.time()),
            "repo_id": self._binding_repo_id(binding),
            "fatal": conn.fatal,
            # What the team's file set (history_hours only when it says so).
            "settings": (
                conn.settings.model_dump(exclude_unset=True)
                if conn.settings is not None
                else None
            ),
            "ignore": list(binding.ignore.patterns),
            "share_diffs": binding.share_diffs,
            "shell_edits": binding.shell_edits,
            # Shared exploration memory: the setting and what it saved.
            "exploration": {"mode": binding.exploration, **self.exploration.stats_for(conn)},
            "auto": binding.auto,
            "redact": binding.redactor.enabled,
            # Whether, never what: the key and the owner token stay in here.
            "e2e": conn.e2e_required,
            "e2e_key": conn.e2e_key is not None,
            "owner": bool(conn.owner_token),
            "require_approval": conn.require_approval,
            "awaiting_approval": dict(conn.awaiting_approval) if conn.awaiting_approval else None,
            "join_requests": [
                {k: v for k, v in request.items() if k != "received_at"}
                for request in conn.pending_join_requests()
            ],
            # Every agent on this machine working in the repo (see Lane).
            "lanes": [lane.describe() for lane in self._lanes_of(conn)],
            # Negotiation threads this repo's agents are party to
            # (hivelane/negotiate.py): what `hivelane status` shows, and the
            # only place an agent that cannot take hook context sees them.
            "negotiations": [
                thread
                for c in self._negotiation_conns(binding)
                for thread in c.negotiation.status()
            ][:20],
            # Teammates' messages held for the user's approval: a count only
            # (the content is shown by `hivelane requests` on a terminal).
            "approvals_pending": sum(len(c.negotiation.held) for c in self._negotiation_conns(binding)),
            # Teammates' files this connection is waiting in line for.
            "queued": [
                {"file_path": rel, "position": queued.get("position", 0)}
                for (_, rel), queued in conn._queued.items()
            ],
            # Rehearsed merges with teammates' in-flight work (None: off).
            "ghost_merge": self.ghost.status_for(
                (cached_repo_id(root) if root is not None else None) or self._binding_repo_id(binding), root
            ),
        }

    def status(self) -> dict[str, Any]:
        bindings = self._all_bindings()
        result: dict[str, Any] = {
            "version": __version__,
            "pid": os.getpid(),
            "port": self.port,
            "mode": "single-room" if self._default is not None else "multi-repo",
            "repos": [self._binding_status(binding) for binding in bindings],
        }
        if len(bindings) == 1:
            # The pre-multi-repo shape, for callers written against one room.
            binding = bindings[0]
            conn = binding.connection
            result.update(
                {
                    "connected": conn.live,
                    "room": conn.room,
                    "name": conn.name,
                    "agent": conn.agent,
                    "server": conn.ws_url,
                    "peers": sorted(conn._peers),
                    "queued_events": conn.queued_events,
                    "last_relay_contact": conn.last_relay_contact,
                    "connected_since": conn.connected_since,
                    "root": str(binding.root) if binding.root is not None else None,
                    "repo_id": self._binding_repo_id(binding),
                    "fatal": conn.fatal,
                }
            )
        return result

    # --- routing ---------------------------------------------------------------

    def _lookup_root(self, cwd: str) -> Optional[Path]:
        try:
            current = Path(cwd).resolve()
        except (OSError, ValueError):
            return None
        for candidate in (current, *current.parents):
            if candidate in self._bindings:
                return candidate
        return None

    def _registered_for(self, cwd: str) -> Optional[RepoBinding]:
        """The deepest registered repo containing cwd (cached per cwd string:
        hooks from one agent repeat the same cwd on every event)."""
        if not self._bindings or not cwd:
            return None
        key = self._route_cache.get(cwd, _UNROUTED)
        if key is _UNROUTED:
            key = self._lookup_root(cwd)
            if len(self._route_cache) > ROUTE_CACHE_SIZE:
                self._route_cache.clear()
            self._route_cache[cwd] = key
        return self._bindings.get(key) if key is not None else None

    async def binding_for(self, cwd: str) -> Optional[RepoBinding]:
        """The repo an event from cwd belongs to, registering it from its
        .hivelane.toml if need be; None means nobody coordinates it."""
        binding = self._registered_for(cwd)
        if binding is not None:
            conn = binding.connection
            if not (
                binding.auto
                and conn.fatal_at is not None
                and time.monotonic() - conn.fatal_at > FATAL_RETRY_SECONDS
            ):
                return binding
            # Turned away a while ago; the room may exist by now.
            await self._unbind(binding)
        if self._default is not None:
            return self._default
        if not self.auto_register or not cwd:
            return None
        return await self._discover(cwd)

    async def _discover(self, cwd: str) -> Optional[RepoBinding]:
        expiry = self._negative.get(cwd)
        if expiry is not None:
            if expiry > time.monotonic():
                return None
            del self._negative[cwd]
        task = self._discovering.get(cwd)
        if task is None:
            task = asyncio.create_task(self._discover_and_register(cwd))
            self._discovering[cwd] = task
            task.add_done_callback(lambda _t, cwd=cwd: self._discovering.pop(cwd, None))
        # Shielded: a hook that gives up must not cancel the registration the
        # next hook from the same repo will want.
        return await asyncio.shield(task)

    def _remember_unconfigured(self, cwd: str) -> None:
        if len(self._negative) > ROUTE_CACHE_SIZE:
            self._negative.clear()
        self._negative[cwd] = time.monotonic() + NEGATIVE_CACHE_SECONDS

    async def _discover_and_register(self, cwd: str) -> Optional[RepoBinding]:
        found = await asyncio.to_thread(discover_repo, cwd)
        if found is None:
            self._remember_unconfigured(cwd)
            return None
        config, name = found
        assert config.root is not None and config.room is not None
        key = config.root.resolve()
        if key in self._disabled:
            self._remember_unconfigured(cwd)
            return None
        existing = self._bindings.get(key)
        if existing is not None:
            self._route_cache.clear()
            return existing
        settings: Optional[RoomSettings] = None
        if (key / PROJECT_FILE).is_file():
            try:
                settings = RoomSettings.model_validate(config.room_settings())
            except ValidationError as exc:
                # The team's windows are out of the relay's bounds: coordinate
                # under the room's current windows rather than not at all.
                print(f"hivelane: ignoring settings in {config.root}: {exc}", file=sys.stderr)
                settings = None
        elif config.e2e:
            settings = RoomSettings(e2e=True)
        # Which agent uses this repo is learned from its hooks (see
        # Daemon._open_lane), never configured: a person may switch tools.
        agent = "unknown"
        if transport_problem(config.relay, config.insecure):
            print(
                f"hivelane: not coordinating {config.root}: {transport_problem(config.relay, config.insecure)}",
                file=sys.stderr,
            )
            self._remember_unconfigured(cwd)
            return None
        try:
            return await self.register(
                key,
                config.room,
                relay=config.relay,
                name=name,
                agent=agent,  # type: ignore[arg-type]
                settings=settings,
                ignore=config.ignore,
                share_diffs=config.share_diffs,
                plan_tasks=config.plan_tasks,
                shell_edits=config.shell_edits,
                exploration=config.exploration,
                negotiation_context=config.negotiation_context,
                redact=config.redact,
                redact_patterns=config.redact_patterns,
                # Never the bare HIVELANE_ROOM_KEY of whoever started the
                # daemon: it is one room's key, and this may be another room.
                room_key=config.room_key(generic_env=False),
                owner_token=config.owner_token(),
                invite_secret=config.invite_secret(),
                member_token=config.member_token(),
                auto=True,
            )
        except ValueError as exc:
            print(f"hivelane: not coordinating {config.root}: {exc}", file=sys.stderr)
            self._remember_unconfigured(cwd)
            return None

    # --- registration ------------------------------------------------------------

    def _shared_connection(
        self, server: str, room: str, name: str, agent: str
    ) -> Optional[RoomConnection]:
        """A live connection the relay already knows this name by, in this room."""
        ws_url = f"{server.rstrip('/')}/{room}"
        for conn in self._connections():
            if (
                conn.ws_url == ws_url
                and conn.name == name
                and conn.fatal is None
                and not conn._closed
            ):
                return conn
        return None

    async def register(
        self,
        root: str | Path,
        room: str,
        *,
        relay: str = DEFAULT_SERVER,
        name: Optional[str] = None,
        agent: AgentKind = "claude-code",
        settings: Optional[dict[str, Any] | RoomSettings] = None,
        ignore: Iterable[str] = (),
        share_diffs: bool = True,
        auto: bool = False,
        redact: bool = True,
        redact_patterns: Iterable[str] = (),
        room_key: Optional[str] = None,
        owner_token: Optional[str] = None,
        via_repo_lookup: bool = False,
        plan_tasks: bool = True,
        negotiation_context: bool = True,
        invite_secret: Optional[str] = None,
        member_token: Optional[str] = None,
        shell_edits: str = DEFAULT_SHELL_EDITS,
        exploration: str = "summaries",
    ) -> RepoBinding:
        """Coordinate the repo at root in room (replacing any earlier
        registration of it). Raises ValueError for an unusable registration.

        `room_key` is the e2e passphrase (used only when settings say e2e);
        `owner_token` marks this machine as the room's owner on join;
        `invite_secret` (from a share link) and `member_token` (issued after an
        earlier admission) let the join in without an owner's approval. Those
        two are not part of the registration's identity: a token the daemon
        itself saved must not make the next `hivelane up` bounce the link."""
        try:
            key = Path(root).expanduser().resolve()
        except (OSError, ValueError) as exc:
            raise ValueError(f"bad repo root {root!r}: {exc}") from None
        room = (room or "").strip()
        if not room:
            raise ValueError("a room is required")
        if agent not in AGENT_KINDS:
            raise ValueError(f"unknown agent {agent!r}")
        if shell_edits not in SHELL_EDIT_MODES:
            raise ValueError(f"shell_edits must be one of {', '.join(SHELL_EDIT_MODES)}")
        try:
            room_settings = _room_settings(settings)
        except ValidationError as exc:
            raise ValueError(f"invalid settings: {exc}") from None
        relay = (relay or DEFAULT_SERVER).strip()
        if not name:
            name = await asyncio.to_thread(default_name, key)
            if not name:
                raise ValueError("no display name: set `name` in ~/.hivelane/config.toml")
        ignore = tuple(ignore)
        redact_patterns = tuple(redact_patterns)
        redactor = _redactor(redact, redact_patterns)
        # Off the event loop: the v2 KDF stretches the passphrase (~0.5 s
        # the first time per room), and every hook shares this loop.
        e2e_key = await asyncio.to_thread(_room_key, room_settings, room_key, room)
        # Warm the per-root identity cache off the event loop, so neither the
        # join nor the first hook from this repo waits on git.
        repo_id = await asyncio.to_thread(repo_id_for, key)

        spec = (
            relay,
            room,
            name,
            agent,
            room_settings.model_dump_json() if room_settings is not None else None,
            ignore,
            share_diffs,
            redact,
            redact_patterns,
            # Fingerprints, so a changed key or token re-registers; the
            # secrets themselves are kept only on the connection.
            hashlib.sha256(room_key.encode("utf-8")).hexdigest() if room_key else None,
            hashlib.sha256(owner_token.encode("utf-8")).hexdigest() if owner_token else None,
            via_repo_lookup,
            plan_tasks,
            shell_edits,
            exploration,
            negotiation_context,
        )
        existing = self._bindings.get(key)
        if existing is not None and existing.spec == spec and existing.connection.fatal is None:
            # Re-running `hivelane connect` must not bounce a healthy connection.
            existing.auto = existing.auto and auto
            return existing
        if existing is not None:
            await self._unbind(existing)
        self._disabled.discard(key)

        key_fingerprint = (
            hashlib.sha256(room_key.encode("utf-8")).hexdigest() if e2e_key is not None and room_key else None
        )
        conn = self._shared_connection(relay, room, name, agent)
        if conn is not None:
            # One socket per name per room: a repo joining it brings what it
            # knows (e2e, a key for the same room, an owner token) to the
            # shared link. Encryption is per room, so it is only ever turned
            # on here: one repo's e2e = true covers every repo on the link,
            # never cleartext because another repo registered first.
            if (
                key_fingerprint is not None
                and conn.key_fingerprint is not None
                and conn.key_fingerprint != key_fingerprint
            ):
                raise ValueError(
                    f"room {room} is already joined on this machine with a different room key; "
                    f"run `hivelane key set {room}` with the team's key so every repo uses the same one"
                )
            if conn.e2e_key is None and e2e_key is not None:
                conn.e2e_key = e2e_key
                conn.key_fingerprint = key_fingerprint
            if room_settings is not None and room_settings.e2e and not conn.e2e_required:
                conn.e2e_required = True
                conn.settings = room_settings
            problem = conn._e2e_problem()
            if problem:
                conn.fail(problem)
            conn.owner_token = conn.owner_token or owner_token
            conn.via_repo_lookup = conn.via_repo_lookup or via_repo_lookup
            conn.invite_secret = invite_secret or conn.invite_secret
            conn.member_token = conn.member_token or member_token
        if conn is None:
            conn = RoomConnection(
                room,
                name,
                agent=agent,
                server=relay,
                batch_seconds=self._timing["batch_seconds"],
                edit_check_timeout=self._timing["edit_check_timeout"],
                settings=room_settings,
                rename_hint=(
                    "Pick another name (`name` in ~/.hivelane/config.toml or "
                    "HIVELANE_NAME) and reconnect the repo."
                ),
                e2e_key=e2e_key,
                owner_token=owner_token,
                via_repo_lookup=via_repo_lookup,
                invite_secret=invite_secret,
                member_token=member_token,
                remember_tokens=True,
            )
            conn.repo_id = repo_id
            conn.repo_root = key
            conn.key_fingerprint = key_fingerprint
            conn.provenance = self.provenance
            if self._running:
                self._start_connection(conn)
        binding = RepoBinding(
            root=key,
            connection=conn,
            ignore=IgnoreRules(ignore),
            share_diffs=share_diffs,
            auto=auto,
            spec=spec,
            redactor=redactor,
            plan_tasks=plan_tasks,
            shell_edits=shell_edits,
            exploration=exploration,
            negotiation_context=negotiation_context,
        )
        self._bindings[key] = binding
        self._route_cache.clear()
        self._negative.clear()
        how = "found" if auto else "registered"
        extras = " (end-to-end encrypted)" if conn.e2e_required else ""
        print(f"hivelane: {how} {key}: room {room} as {name} via {relay}{extras}")
        return binding

    async def unregister(self, root: str | Path) -> bool:
        """Stop coordinating the repo at root; True if it was registered."""
        try:
            key = Path(root).expanduser().resolve()
        except (OSError, ValueError):
            return False
        self._disabled.add(key)
        binding = self._bindings.get(key)
        if binding is None:
            return False
        await self._unbind(binding)
        print(f"hivelane: stopped coordinating {key}")
        return True

    async def _unbind(self, binding: RepoBinding) -> None:
        if binding.root is not None and self._bindings.get(binding.root) is binding:
            del self._bindings[binding.root]
        self._route_cache.clear()
        conn = binding.connection
        if all(other.connection is not conn for other in self._all_bindings()):
            for index, lane in list(self._lanes.items()):
                if lane.primary is conn:
                    self._drop_lane(index, lane)
            await conn.close()

    def _start_connection(self, conn: RoomConnection) -> None:
        conn.ghost_sink = self.ghost.record
        conn.outcomes = self.outcomes
        conn.brief_desk = self.briefs
        task = conn.start()
        if self._default is None or conn is not self._default.connection:
            task.add_done_callback(lambda _t, conn=conn: self._report_fatal(conn))

    @staticmethod
    def _report_fatal(conn: RoomConnection) -> None:
        if conn.fatal:
            print(f"hivelane: room {conn.room}: {conn.fatal}", file=sys.stderr)

    # --- events ----------------------------------------------------------------

    async def handle_event(self, event: NormalizedEvent) -> EventAck:
        self._sweep_lanes()
        # Before routing: a session's first prompt often comes before the
        # event that reveals its repo, and prompt blame needs it then.
        self.provenance.observe(event)
        if event.kind == "intent":
            self.autopilot.note_prompt(event)
        self.autopilot.note_activity(event)
        if event.kind in ("pre_shell", "post_shell"):
            return await self._handle_shell(event)
        binding = await self._route(event)
        if binding is None:
            # Nobody coordinates this repo (yet): fail open. An intent is
            # held, since the session's first edit may reveal its repo.
            if event.kind == "intent":
                self._hold_intent(event)
            elif event.kind == "delegate":
                self._note_delegation(event)
            return EventAck()
        if binding.root is not None and event.session_id:
            _bounded_put(self._session_roots, event.session_id, binding.root, SESSION_ROOT_MEMORY)
        if event.kind == "post_edit" and event.file_path:
            self.shell.note_edit(binding.root or repo_root(event.cwd), event.file_path)
        if event.kind == "delegate":
            # The task travels to the subagent's own lane once it starts.
            self._note_delegation(event)
            return EventAck()
        if event.kind == "turn_end":
            return await self.autopilot.turn_end(event, binding)
        if event.kind == "explore":
            # Reads and searches: answered from memory, never a relay round-trip.
            return await self._handle_explore(event, binding)
        if event.kind in ("pre_edit", "post_edit") and event.file_path and binding.exploration != "off":
            await self._note_explore_edit(event, binding)
        if event.kind == "subagent_stop":
            # Never opens a lane: one that never did anything has nothing to close.
            key = (event.agent, event.session_id, event.subagent_id or "")
            stopped = self._lanes.get((id(binding.connection), key))
            if stopped is not None:
                stopped.ended_at = time.monotonic()
            return EventAck()
        lane = await self._lane_for(binding, event)
        conn = lane.conn if lane is not None else binding.connection
        held = self._take_held_intent(event)
        if held is not None:
            await conn.handle_event(held, binding)
        if event.kind == "subagent_start":
            return EventAck()
        if binding.plan_tasks and event.kind in ("plan", "post_edit"):
            await self._mirror_plan(binding, conn, event)
        own_names = self._own_names(binding.connection) if event.kind == "pre_edit" else []
        if lane is not None and event.kind == "pre_edit":
            same_chat, siblings = self._family_names(lane)
            ack = await conn.handle_event(
                event, binding, same_chat=same_chat, siblings=siblings, own_names=own_names
            )
            # Still applied: a relay older than same_chat ignores the lists,
            # and then only this ack (not the room's feed) reflects them.
            ack = self._family_ack(lane, ack)
            if will_ask_again(event, ack):
                return ack
            ack = await self._with_pull_note(event, binding, ack)
            return await self._with_negotiation(event, binding, conn, ack)
        ack = await conn.handle_event(event, binding, own_names=own_names)
        if event.kind == "intent":
            ack = self._with_status(event, binding.connection, ack)
            ack = await self._with_negotiation(event, binding, conn, ack)
            return await self.briefs.with_context(event, binding, ack)
        if event.kind == "post_edit":
            self._pending_soon()
            self.ghost.local_edit()
        elif event.kind == "pre_edit":
            if will_ask_again(event, ack):
                return ack
            ack = await self._with_pull_note(event, binding, ack)
        return await self._with_negotiation(event, binding, conn, ack)

    def _with_status(self, event: NormalizedEvent, conn: RoomConnection, ack: EventAck) -> EventAck:
        """ack plus one line saying that this repo is coordinated, on the
        first prompt of each session."""
        key = f"{event.agent}:{event.session_id}"
        if not event.session_id or key in self._status_told:
            return ack
        _bounded_put(self._status_told, key, True, SESSION_ROOT_MEMORY)
        status = f"{adapter_base.STATUS_ON} for this repo"
        if not conn.live:
            status += ", but its room is not connected yet; it keeps trying by itself, edits go through unchecked until then"
        return ack.model_copy(update={"status": status})

    async def _with_negotiation(
        self, event: NormalizedEvent, binding: RepoBinding, conn: RoomConnection, ack: EventAck
    ) -> EventAck:
        """ack plus any negotiation context waiting for this session
        (hivelane/negotiate.py): only for agents whose hook output can carry
        context on this event kind, and only when the repo allows it."""
        if not binding.negotiation_context or event.kind not in negotiation_context_events(event.agent):
            return ack
        if _IN_SHELL_WATCH.get():
            # Taking the context here would lose it: it waits for the agent's
            # next hook that can show it.
            return ack
        conns = [conn] if conn is binding.connection else [conn, binding.connection]
        if not any(c.negotiation.has_context() for c in conns):
            return ack
        repo_id = await binding.connection.repo_id_for_cwd(event.cwd, binding)
        context = " | ".join(
            text for text in (c.negotiation.take_context(event.session_id, repo_id) for c in conns) if text
        )
        if not context:
            return ack
        joined = f"{ack.context} | {context}" if ack.context else context
        return ack.model_copy(update={"context": joined})

    async def _handle_shell(self, event: NormalizedEvent) -> EventAck:
        """A shell command about to run or just finished (hivelane/shell_watch.py)."""
        binding = await self._route(event)
        if binding is None or binding.shell_edits == "off":
            return EventAck()
        root = binding.root if binding.root is not None else repo_root(event.cwd)
        if root is None:
            return EventAck()
        token = _IN_SHELL_WATCH.set(True)
        try:
            if event.kind == "pre_shell":
                return await self.shell.pre_shell(event, binding, root, self.handle_event, binding.shell_edits)
            return self.shell.post_shell(event, self.handle_event)  # its task copies the flag
        finally:
            _IN_SHELL_WATCH.reset(token)
    # --- shared exploration memory (hivelane/exploration.py) ------------------------

    @staticmethod
    def _explore_session(event: NormalizedEvent) -> tuple[str, str, str]:
        return (event.agent, event.session_id, event.subagent_id or "")

    async def _handle_explore(self, event: NormalizedEvent, binding: RepoBinding) -> EventAck:
        mode = binding.exploration
        if mode == "off":
            return EventAck()
        conn = binding.connection
        root = conn._root_for(event.cwd, binding)
        if root is None:
            return EventAck()
        paths = ([event.file_path] if event.file_path else []) + list(event.files or [])
        rels = [
            rel for rel in explore_mod.repo_relative(paths, event.cwd, root)
            if not binding.ignore.matches(rel)
        ]
        if not rels:
            return EventAck()
        repo_id = await conn.repo_id_for_cwd(event.cwd, binding)
        note = self.exploration.handle(
            session=self._explore_session(event),
            agent=event.agent,
            repo_id=repo_id,
            root=root,
            rels=rels,
            search=event.search is not None,
            conn=conn,
            mode=mode,
            own_names=self._own_names(conn),
            note_chars=self.text_budget.note_chars((event.agent, event.session_id)),
        )
        return EventAck(context=note) if note else EventAck()

    async def _note_explore_edit(self, event: NormalizedEvent, binding: RepoBinding) -> None:
        conn = binding.connection
        root = conn._root_for(event.cwd, binding)
        if root is None or not event.file_path:
            return
        rels = explore_mod.repo_relative([event.file_path], event.cwd, root)
        if rels:
            repo_id = await conn.repo_id_for_cwd(event.cwd, binding)
            self.exploration.note_edit(self._explore_session(event), repo_id, rels[0])

    async def exploration_op(self, body: "ExplorationOp") -> dict[str, Any]:
        """POST /exploration: share a summary, or show what teammates explored."""
        binding = await self.binding_for(body.cwd)
        if binding is None:
            return {"ok": False, "reason": "uncoordinated"}
        conn = binding.connection
        repo_id = await conn.repo_id_for_cwd(body.cwd, binding)
        root = conn._root_for(body.cwd, binding)
        if body.op == "show":
            return {
                "ok": True,
                "mode": binding.exploration,
                "teammates": self.exploration.known(conn, repo_id, self._own_names(conn)),
                "stats": self.exploration.stats_for(conn),
            }
        area = body.area
        if root is not None and area:
            rel = explore_mod.repo_relative([area], body.cwd, root)
            area = rel[0] if rel else area
        files = explore_mod.repo_relative(body.files, body.cwd, root) if root is not None else list(body.files)
        text = binding.redactor.text(body.text) or ""
        return self.exploration.share_summary(
            session=(body.agent, body.session_id, ""),
            repo_id=repo_id,
            area=area,
            text=text,
            files=files,
            conn=conn,
            mode=binding.exploration,
        )

    # --- pending (unpushed) work -------------------------------------------------

    async def _with_pull_note(self, event: NormalizedEvent, binding: RepoBinding, ack: EventAck) -> EventAck:
        """ack plus the repo connection's pull hint for the file, if any (the
        primary connection scans; a lane's own connection never does)."""
        if not ack.file_path:
            return ack
        repo_id = await binding.connection.repo_id_for_cwd(event.cwd, binding)
        for note in (
            binding.connection.pull_note(repo_id, ack.file_path),
            self.ghost.note_for(repo_id, ack.file_path),
        ):
            if note:
                ack = with_note(ack, note)
        return ack

    def _pending_soon(self) -> None:
        """An edit landed: scan for pending work shortly (debounced)."""
        if self.pending_enabled and self._pending_task is not None:
            self._pending_due = time.monotonic() + PENDING_EDIT_DELAY

    def _pending_root(self, binding: RepoBinding) -> Optional[Path]:
        root = binding.root if binding.root is not None else (binding.connection.repo_root or self._anchor)
        if root is None:
            return None
        top = repo_root(str(root))
        # Paths are keyed from the git top level; a --root inside a repo keys
        # them differently, so it is not scanned.
        if top is None or top.resolve() != Path(root).resolve():
            return None
        return top

    async def scan_pending(self, now: Optional[float] = None) -> int:
        """Scan every coordinated repo once and report what changed. Returns
        how many reports were queued."""
        sent = 0
        scanned: set[Path] = set()
        for binding in self._all_bindings():
            conn = binding.connection
            if not conn.live:
                continue
            root = await asyncio.to_thread(self._pending_root, binding)
            if root is None or root in scanned:
                continue
            scanned.add(root)
            scanner = self._pending_scanners.get(root)
            if scanner is None:
                scanner = self._pending_scanners[root] = pending_work.PendingScanner()
            head = gitinfo.head_for(root)
            branch = (head.branch or "") if head else ""
            try:
                snapshot = await asyncio.to_thread(scanner.scan, root, branch, binding.ignore.matches)
            except Exception as exc:  # noqa: BLE001 - one repo must not stop the others
                print(f"hivelane: could not read pending changes in {root} ({exc!r})", file=sys.stderr)
                continue
            if snapshot is None:
                continue
            repo_id = await conn.repo_id_for_cwd(str(root), binding)
            if conn.report_pending(repo_id, snapshot, now=now):
                sent += 1
        return sent

    async def _scan_pending_periodically(self) -> None:
        next_scan = time.monotonic() + 2.0
        while True:
            await asyncio.sleep(1.0)
            now = time.monotonic()
            due = self._pending_due
            if now < next_scan and (due is None or now < due):
                continue
            self._pending_due = None
            next_scan = now + PENDING_SCAN_SECONDS
            try:
                await self.scan_pending()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - keep scanning
                print(f"hivelane: pending-changes scan failed ({exc!r})", file=sys.stderr)

    async def ghost_merge_round(self, *, force: bool = False) -> int:
        """One ghost-merge pass over every coordinated repo (each runs only
        when enabled, due and changed). Returns how many new findings."""
        found = 0
        seen: set[Path] = set()
        for binding in self._all_bindings():
            conn = binding.connection
            root = await asyncio.to_thread(self._pending_root, binding)
            if root is None or root in seen:
                continue
            seen.add(root)
            repo_id = await conn.repo_id_for_cwd(str(root), binding)
            exclude = [*self._own_names(conn), *conn._self_ids]
            fresh = await asyncio.to_thread(
                self.ghost.run_if_due, root, repo_id, exclude=exclude, e2e=conn.e2e_key is not None, force=force
            )
            if fresh:
                found += len(fresh)
                first = fresh[0]
                # The desktop bee turns amber, like a live overlap.
                conn.last_alert = {
                    "kind": "warn",
                    "file_path": first.files[0] if first.files else "",
                    "others": sorted({f.peer for f in fresh})[:8],
                    "at": time.time(),
                }
        return found

    async def _ghost_merge_periodically(self) -> None:
        await asyncio.to_thread(ghost_merge.sweep_stale_scratch)
        while True:
            await asyncio.sleep(GHOST_MERGE_TICK)
            try:
                await self.ghost_merge_round()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - keep rehearsing
                print(f"hivelane: ghost merge failed ({exc!r})", file=sys.stderr)

    async def _mirror_plan(self, binding: RepoBinding, conn: RoomConnection, event: NormalizedEvent) -> None:
        """Hand a plan's steps, or an edit made while one is in progress, to
        PlanTasks. Never waits on the relay: the hook only pays for the
        bookkeeping (the repo id is cached after the first event)."""
        key = (event.agent, event.session_id, event.subagent_id or "")
        primary = binding.connection
        if event.kind == "plan":
            if not event.steps or not event.session_id:
                return
            repo_id = await primary.repo_id_for_cwd(event.cwd, binding)
            # Step titles become task titles on the relay: redact them first.
            steps = [
                {**step, "content": binding.redactor.text(step["content"]) or ""}
                if isinstance(step, dict) and isinstance(step.get("content"), str)
                else step
                for step in event.steps
            ]
            self.plan_tasks.submit(primary, key, repo_id, conn.name, steps, bool(event.plan_partial))
            return
        if not event.file_path or not event.session_id:
            return
        rel = repo_relative_path(event.file_path, event.cwd, binding.root)
        if not binding.ignore.matches(rel):
            self.plan_tasks.note_edit(primary, key, rel)

    # --- routing beyond the cwd ------------------------------------------------

    async def _route(self, event: NormalizedEvent) -> Optional[RepoBinding]:
        """The repo an event belongs to. The edited file decides first: an
        agent started in a folder above its repo still edits inside it, so
        its cwd alone would miss the repo. Then the cwd itself, then (for a
        cwd outside every repo) the repo this session last worked in, then a
        single project below the cwd."""
        if self._default is not None:
            return await self.binding_for(event.cwd)
        if event.file_path:
            directory = _existing_dir(Path(event.file_path).parent)
            if directory is not None:
                binding = await self.binding_for(str(directory))
                if binding is not None:
                    return binding
            # A file outside every repo is judged by the cwd, as it always
            # was; never by where the session happened to work before.
            return await self.binding_for(event.cwd)
        binding = await self.binding_for(event.cwd)
        if binding is not None:
            return binding
        # Only a cwd outside every repo falls back to the session's memory:
        # an agent that moves into another repo goes with its cwd.
        remembered = self._session_roots.get(event.session_id) if event.session_id else None
        if remembered is not None:
            binding = self._bindings.get(remembered)
            if binding is not None and binding.connection.fatal is None:
                return binding
        if not event.cwd:
            return None
        nested = await self._nested_project(event.cwd)
        return await self.binding_for(str(nested)) if nested is not None else None

    async def _nested_project(self, cwd: str) -> Optional[Path]:
        cached = self._nested.get(cwd)
        now = time.monotonic()
        if cached is not None and cached[0] > now:
            return cached[1]
        found = await asyncio.to_thread(find_nested_project, cwd)
        if len(self._nested) > ROUTE_CACHE_SIZE:
            self._nested.clear()
        self._nested[cwd] = (now + NEGATIVE_CACHE_SECONDS, found)
        return found

    def _hold_intent(self, event: NormalizedEvent) -> None:
        if not event.session_id or not event.prompt:
            return
        _bounded_put(self._pending_intents, event.session_id, (event, time.monotonic()), MAX_PENDING_INTENTS)

    def _take_held_intent(self, event: NormalizedEvent) -> Optional[NormalizedEvent]:
        """A held intent of this session, replayed before its first routed
        event (a newer intent simply replaces it)."""
        if not event.session_id:
            return None
        if event.kind == "intent":
            self._pending_intents.pop(event.session_id, None)
            return None
        if event.subagent_id:
            return None
        held = self._pending_intents.pop(event.session_id, None)
        if held is None or time.monotonic() - held[1] > PENDING_INTENT_TTL:
            return None
        return held[0]

    # --- agent lanes -------------------------------------------------------------

    def _note_delegation(self, event: NormalizedEvent) -> None:
        """Keep a subagent's task until that subagent shows up."""
        if not event.session_id or not event.prompt:
            return
        text = f"{event.summary}: {event.prompt}" if event.summary else event.prompt
        now = time.monotonic()
        queue = [d for d in self._delegations.pop(event.session_id, []) if now - d[2] < DELEGATION_TTL]
        queue.append(((event.subagent_type or "").lower(), text, now))
        _bounded_put(self._delegations, event.session_id, queue[-MAX_DELEGATIONS:], SESSION_ROOT_MEMORY)

    def _take_delegation(self, session_id: str, subagent_type: Optional[str]) -> Optional[str]:
        """The oldest pending task of this session for this subagent type
        (any type when none matches)."""
        queue = self._delegations.get(session_id)
        if not queue:
            return None
        now = time.monotonic()
        queue[:] = [d for d in queue if now - d[2] < DELEGATION_TTL]
        wanted = (subagent_type or "").lower()
        for index, item in enumerate(queue):
            if item[0] == wanted:
                return queue.pop(index)[1]
        return queue.pop(0)[1] if queue else None

    def _lanes_of(self, primary: RoomConnection) -> list[Lane]:
        return [lane for (pid, _), lane in self._lanes.items() if pid == id(primary)]

    async def _lane_for(self, binding: RepoBinding, event: NormalizedEvent) -> Optional[Lane]:
        """The lane an event goes out on, opening one if need be; None means
        the repo's own connection, as without lanes."""
        primary = binding.connection
        if not self.lanes_enabled or primary.fatal is not None or not event.session_id:
            return None
        key = (event.agent, event.session_id, event.subagent_id or "")
        index = (id(primary), key)
        lock = self._lane_locks.setdefault(index, asyncio.Lock())
        opened = False
        async with lock:
            now = time.monotonic()
            found = self._lanes.get(index)
            if found is not None and found.retry_at is not None and now >= found.retry_at:
                self._drop_lane(index, found)
                found = None
            if found is not None and found.owned and (found.conn._closed or found.conn.fatal is not None):
                self._drop_lane(index, found)
                found = None
            if found is not None:
                lane = found
            else:
                lane = await self._open_lane(binding, event)
                self._lanes[index] = lane
                self._lane_locks[index] = lock
                opened = True
            lane.last_used = now
        if opened and event.subagent_id:
            task = self._take_delegation(event.session_id, event.subagent_type)
            if task:
                intent = NormalizedEvent(
                    kind="intent", agent=event.agent, session_id=event.session_id,
                    cwd=event.cwd, prompt=task, subagent_id=event.subagent_id,
                    subagent_type=event.subagent_type,
                )
                await lane.conn.handle_event(intent, binding)
        return lane

    async def _open_lane(self, binding: RepoBinding, event: NormalizedEvent) -> Lane:
        primary = binding.connection
        now = time.monotonic()
        agent = event.agent if event.agent in AGENT_KINDS else "unknown"
        lane = Lane(
            agent=agent, session_id=event.session_id, subagent_id=event.subagent_id or "",
            subagent_type=event.subagent_type or "", conn=primary, primary=primary,
        )
        worktree = linked_worktree(binding.root)
        holder = self._primary_holder.get(id(primary))
        if (
            not event.subagent_id
            and not worktree
            and (holder is None or now - holder.last_used > LANE_IDLE_SECONDS)
        ):
            # The person's first main session in the main checkout is who the
            # repo's own connection stands for, whichever tool it runs in: the
            # connection takes that session's agent as its label. A session in
            # a linked worktree always gets a lane of its own, named after the
            # worktree, so parallel worktree agents stay apart on the board.
            self._primary_holder[id(primary)] = lane
            primary.describe_as(agent)
            return lane
        owned = [other for other in self._lanes_of(primary) if other.owned]
        if not self._running or len(owned) >= MAX_LANES_PER_CONNECTION:
            lane.retry_at = now + LANE_RETRY_SECONDS
            return lane
        taken = {relay_user_id(primary.name)} | {relay_user_id(other.conn.name) for other in owned}
        suffix = lane_suffix(agent, event.subagent_id, event.subagent_type, worktree)
        name = lane_name(primary.name, suffix)
        number = 2
        while name in taken:
            name = lane_name(primary.name, f"{suffix}{number}")
            number += 1
        conn = RoomConnection(
            primary.room,
            name,
            agent=agent if agent != "unknown" else primary.agent,  # type: ignore[arg-type]
            server=primary.server,
            batch_seconds=primary.batch_seconds,
            edit_check_timeout=primary.edit_check_timeout,
            settings=primary.settings,
            e2e_key=primary.e2e_key,
            owner_token=primary.owner_token,
        )
        conn.repo_id = primary.repo_id
        conn.repo_root = primary.repo_root
        conn.provenance = primary.provenance
        conn.person = primary.person or primary.name
        conn.key_fingerprint = primary.key_fingerprint
        conn.worktree = worktree
        if event.subagent_id:
            conn.parent = self._parent_name(primary, agent, event.session_id)
            conn.subagent_type = event.subagent_type or ""
        conn.outcomes = self.outcomes
        conn.start()
        deadline = time.monotonic() + LANE_JOIN_WAIT
        while (
            not conn.live
            and conn.fatal is None
            and conn.awaiting_approval is None
            and time.monotonic() < deadline
        ):
            await asyncio.sleep(0.02)
        if not conn.live:
            # Not admitted in time (an approval room, a taken name, a full
            # room, a slow relay): this agent rides the primary connection
            # for now, exactly as it would without lanes.
            self._close_later(conn)
            lane.retry_at = time.monotonic() + LANE_RETRY_SECONDS
            return lane
        print(f"hivelane: lane {name} for {agent} session {event.session_id[:8]}")
        lane.conn = conn
        lane.owned = True
        return lane

    def _parent_name(self, primary: RoomConnection, agent: str, session_id: str) -> str:
        """The relay name of the chat a subagent belongs to: its main
        session's lane, else the repo's own connection."""
        main = self._lanes.get((id(primary), (agent, session_id, "")))
        return main.conn.name if main is not None else primary.name

    def _close_later(self, conn: RoomConnection) -> None:
        task = asyncio.get_running_loop().create_task(conn.close())
        self._closing.add(task)
        task.add_done_callback(self._closing.discard)

    def _drop_lane(self, index: tuple[int, tuple[str, str, str]], lane: Lane) -> None:
        if self._lanes.get(index) is lane:
            del self._lanes[index]
        if self._primary_holder.get(index[0]) is lane:
            del self._primary_holder[index[0]]
        if lane.owned and not lane.conn._closed:
            self._close_later(lane.conn)

    def _sweep_lanes(self, now: Optional[float] = None) -> None:
        """Close lanes whose agent went quiet or whose subagent finished."""
        if not self._lanes:
            return
        now = time.monotonic() if now is None else now
        for index, lane in list(self._lanes.items()):
            ended = lane.ended_at is not None and now - lane.ended_at > LANE_END_GRACE
            if ended or now - lane.last_used > LANE_IDLE_SECONDS:
                self._drop_lane(index, lane)
                lock = self._lane_locks.get(index)
                if lock is not None and not lock.locked():
                    del self._lane_locks[index]

    async def _sweep_periodically(self) -> None:
        while True:
            await asyncio.sleep(LANE_SWEEP_SECONDS)
            self._sweep_lanes()

    def _own_names(self, primary: RoomConnection) -> list[str]:
        """Every relay name this machine speaks under on primary's repo
        connection: the connection's own name and each lane's. Room tasks
        are claimed under the primary name, and a task this machine claimed
        never reserves its files against these."""
        names = [relay_user_id(primary.name)]
        for lane in self._lanes_of(primary):
            if lane.owned:
                names.append(relay_user_id(lane.conn.name))
        return list(dict.fromkeys(name for name in names if name))

    def _chat_lanes(self, lane: Lane) -> dict[str, Lane]:
        """Relay name -> lane, for every lane on lane's repo connection that
        speaks under a name of its own (the primary holder included)."""
        own: dict[str, Lane] = {}
        for other in self._lanes_of(lane.primary):
            if other.owned:
                own[relay_user_id(other.conn.name)] = other
        holder = self._primary_holder.get(id(lane.primary))
        if holder is not None:
            own[relay_user_id(lane.primary.name)] = holder
        return own

    def _family_names(self, lane: Lane) -> tuple[list[str], list[str]]:
        """The relay names of lane's own chat, for its edit_check: the
        parent and its subagents (same_chat: a hand-off, left out of the
        verdict), and sibling subagents (siblings: warn at most). The same
        rules as _family_ack, decided by the relay so the room's feed shows
        what the agent was actually told."""
        same_chat: list[str] = []
        siblings: list[str] = []
        if not lane.session_id:
            return same_chat, siblings
        for name, mate in self._chat_lanes(lane).items():
            if mate is lane or mate.session_id != lane.session_id:
                continue
            (siblings if mate.subagent_id and lane.subagent_id else same_chat).append(name)
        return same_chat, siblings

    def _family_ack(self, lane: Lane, ack: EventAck) -> EventAck:
        """Agents of one chat never block each other.

        A subagent editing a file its own parent just touched is a hand-off,
        not a collision (the parent launched it); two subagents of the same
        chat in one file get a warning, never a block. Anyone else in the
        file (another chat, another tool, a teammate) keeps the relay's
        decision."""
        if ack.decision == "allow" or not ack.others or not lane.session_id:
            return ack
        own = self._chat_lanes(lane)
        siblings: list[PeerTouch] = []
        for peer in ack.others:
            mate = own.get(relay_user_id(peer.user_id))
            if mate is None or mate is lane or mate.session_id != lane.session_id:
                return ack
            if mate.subagent_id and lane.subagent_id:
                siblings.append(peer)
        if not siblings:
            return EventAck(file_path=ack.file_path)
        path = ack.file_path or "this file"
        names = ", ".join(peer.user_id for peer in siblings[:3])
        return EventAck(
            decision="warn",
            reason=f"another subagent of this same chat ({names}) is also editing {path}",
            file_path=ack.file_path,
            others=siblings,
        )

    # --- lifecycle -----------------------------------------------------------

    def warn_if_unanchored(self) -> bool:
        """Warn when path keys have nothing shared to be relative to.

        Inside a git repo every agent's paths are keyed on the repo root, so
        teammates in different subdirectories still agree on what a file is
        called. Outside one, with no --root, each agent's own cwd is the
        anchor, and the same file gets a different key per directory: overlaps
        between those agents silently go undetected. Returns True if it warned.
        """
        if self.root is not None:
            return False
        cwd = Path.cwd()
        if repo_root(str(cwd)) is not None:
            return False
        print(
            f"hivelane: warning: {cwd} is not inside a git repository, so file "
            "paths fall back to each agent's working directory. Teammates whose "
            "agents run from different directories will not see each other's "
            "overlaps. Pass --root <project dir> (the same project directory "
            "for everyone) to key paths on it instead.",
            file=sys.stderr,
        )
        return True

    async def start(self) -> None:
        """Start every registered connection on the running loop. run() calls
        this; tests driving handle_event directly may call it themselves."""
        self._loop = asyncio.get_running_loop()
        self._running = True
        for conn in self._connections():
            self._start_connection(conn)
        if self._lane_sweeper is None:
            self._lane_sweeper = asyncio.create_task(self._sweep_periodically(), name="lanes")
        if self.pending_enabled and self._pending_task is None:
            self._pending_task = asyncio.create_task(self._scan_pending_periodically(), name="pending")
        if ghost_merge.enabled_by_env() and self._ghost_task is None:
            self._ghost_task = asyncio.create_task(self._ghost_merge_periodically(), name="ghost-merge")
        self.landing.start()
        self.github.start()
        self.outcomes.start()

    async def aclose(self) -> None:
        """Graceful stop of the relay side: flush batches, close sockets."""
        self._running = False
        for task in list(self._discovering.values()):
            task.cancel()
        if self._lane_sweeper is not None:
            self._lane_sweeper.cancel()
            self._lane_sweeper = None
        if self._pending_task is not None:
            self._pending_task.cancel()
            self._pending_task = None
        if self._ghost_task is not None:
            self._ghost_task.cancel()
            self._ghost_task = None
        await self.landing.aclose()
        self.briefs.close()
        self.github.stop()
        with contextlib.suppress(Exception):
            await self.outcomes.aclose()
        lanes = [lane.conn for lane in self._lanes.values() if lane.owned]
        self._lanes.clear()
        self._primary_holder.clear()
        await asyncio.gather(
            *(conn.close() for conn in [*self._connections(), *lanes]),
            *list(self._closing),
            return_exceptions=True,
        )

    def stop(self) -> None:
        """Ask run() to shut down gracefully. Safe from any thread."""
        loop = self._loop
        if loop is None or loop.is_closed():
            self._stopping.set()
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            self._stopping.set()
        else:
            loop.call_soon_threadsafe(self._stopping.set)

    @contextlib.contextmanager
    def _capture_signals(self) -> Any:
        """While serving: the first SIGINT/SIGTERM (Ctrl+C, `systemctl stop`,
        launchd, `hivelane down`'s kill) stops gracefully, flushing batched
        edits; a second one interrupts at once."""
        if threading.current_thread() is not threading.main_thread():
            yield
            return
        wanted: list[int] = [signal.SIGINT, signal.SIGTERM]
        if hasattr(signal, "SIGBREAK"):
            wanted.append(signal.SIGBREAK)  # Ctrl+Break on Windows
        original: dict[int, Any] = {}
        sig: int

        def handler(signum: int, _frame: Any) -> None:
            if self._stopping.is_set():
                raise KeyboardInterrupt
            print(f"hivelane: {signal.Signals(signum).name} received; shutting down")
            self.stop()

        for sig in wanted:
            try:
                original[sig] = signal.signal(sig, handler)
            except (OSError, ValueError):
                continue
        try:
            yield
        finally:
            for sig, previous in original.items():
                try:
                    signal.signal(sig, previous)
                except (OSError, ValueError):
                    pass

    async def run(self) -> int:
        default = self._default
        if default is not None:
            self.warn_if_unanchored()
            cwd = str(Path.cwd())
            self._anchor = self.root or repo_root(cwd) or Path(cwd)
            # Resolve the daemon's own repo before joining (sent with the join)
            # and so the first hook from it finds the identity already cached.
            default.connection.repo_id = await default.connection.repo_id_for_cwd(cwd, default)

        # Before the socket opens: the first hook must find the token on disk.
        await asyncio.to_thread(self.ensure_token)
        config = uvicorn.Config(
            self.app,
            host=LOOPBACK,
            port=self.port,
            log_level="warning",
            access_log=False,
        )
        server = uvicorn.Server(config)
        # Our own SIGINT/SIGTERM handling, not uvicorn's: its handler only
        # stops the HTTP side and re-raises the signal afterwards, which skips
        # aclose() (batched edits lost) and, for SIGTERM, the pid file cleanup.
        server.capture_signals = self._capture_signals  # type: ignore[method-assign]
        print(f"hivelane: listening on http://{LOOPBACK}:{self.port}")
        if default is not None:
            conn = default.connection
            print(f"hivelane: joining {conn.ws_url} as {conn.name} ({conn.agent})")
        else:
            print("hivelane: coordinating every repo with a .hivelane.toml (and any registered)")

        await self.start()
        http = asyncio.create_task(server.serve(), name="http")
        stopper = asyncio.create_task(self._stopping.wait(), name="stop")
        waiters: set[asyncio.Task[Any]] = {http, stopper}
        relay = default.connection._task if default is not None else None
        if relay is not None:
            # Single-room mode ends with its room (fatal rejection).
            waiters.add(relay)
        await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)

        # Best effort: get debounced edits out and sockets closed before the
        # HTTP side goes, so nothing in flight is dropped on the floor.
        await self.aclose()
        # uvicorn unwinds its lifespan on should_exit; cancelling it instead
        # spills a CancelledError traceback over our own error message.
        server.should_exit = True
        if not http.done():
            finished, _ = await asyncio.wait({http}, timeout=SHUTDOWN_GRACE)
            if not finished:
                http.cancel()
        stopper.cancel()
        await asyncio.gather(http, stopper, return_exceptions=True)

        if default is not None and default.connection.fatal:
            print(f"hivelane: {default.connection.fatal}", file=sys.stderr)
            return 1
        if not http.cancelled():
            exc = http.exception()
            if isinstance(exc, SystemExit):
                return int(exc.code or 1)
            if exc is not None:
                raise exc
        return 0


def _room_settings(
    settings: Optional[dict[str, Any] | RoomSettings],
) -> Optional[RoomSettings]:
    if settings is None or isinstance(settings, RoomSettings):
        return settings
    return RoomSettings.model_validate(settings)


def _room_key(
    settings: Optional[RoomSettings], passphrase: Optional[str], room: str
) -> Optional[crypto.RoomKey]:
    """The derived key for an e2e room, or None (not e2e, or no passphrase:
    the connection then refuses to join rather than send cleartext)."""
    if settings is None or not settings.e2e or not passphrase:
        return None
    return crypto.derive(passphrase, room)


def _redactor(enabled: bool, patterns: Iterable[str]) -> redact.Redactor:
    try:
        return redact.Redactor(enabled, patterns)
    except re.error as exc:
        raise ValueError(f"invalid redact_patterns: {exc}") from None


def _delegate(attr: str) -> property:
    def get(self: Daemon) -> Any:
        return getattr(self.connection, attr)

    def set_(self: Daemon, value: Any) -> None:
        setattr(self.connection, attr, value)

    return property(get, set_, doc=f"Single-room mode: the connection's {attr}.")


for _attr in _DELEGATED:
    setattr(Daemon, _attr, _delegate(_attr))
del _attr
