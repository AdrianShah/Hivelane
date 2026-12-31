"""The daemon's loopback HTTP API, for the hooks, the CLI, the MCP server and
the desktop bee: what callers may send, who may call, and the routes.

Only the HTTP side is here. A route hands the body to the Daemon it was built
for and returns its answer. The token itself is hivelane/auth.py's.
"""

from __future__ import annotations

import asyncio
import json
import os
from typing import TYPE_CHECKING, Any, Literal, Optional

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, Field

from hivelane import auth
from hivelane.config import DEFAULT_SHELL_EDITS
from hivelane.constants import DEFAULT_SERVER
from hivelane.events import EventAck, NormalizedEvent
from hivelane.file_waits import WAIT_SLICE_MAX
from hivelane.hook_wait import while_connected
from hivelane.protocol import AgentKind, RoomSettings
from hivelane.room_connection import will_ask_again

if TYPE_CHECKING:
    from hivelane.daemon import Daemon


class RepoRegistration(BaseModel):
    """POST /repos body: everything a repo's config says about coordinating it."""

    root: str
    room: str
    relay: str = DEFAULT_SERVER
    name: Optional[str] = None
    # Ignored by repos the daemon coordinates on its own; the hooks say which
    # agent is at work (AgentLanes._open).
    agent: AgentKind = "unknown"
    settings: Optional[RoomSettings] = None
    ignore: list[str] = []
    share_diffs: bool = True
    plan_tasks: bool = True
    shell_edits: str = DEFAULT_SHELL_EDITS
    exploration: Literal["summaries", "paths", "local", "off"] = "summaries"
    negotiation_context: bool = True
    redact: bool = True
    redact_patterns: list[str] = []
    # The e2e room passphrase (settings.e2e rooms), resolved by the CLI from
    # HIVELANE_ROOM_KEY or the personal config. Loopback and token-guarded;
    # never echoed back by /status.
    room_key: Optional[str] = None
    # The room's owner token, if this machine created the room.
    owner_token: Optional[str] = None
    # True when this room was found automatically via relay repo lookup.
    via_repo_lookup: bool = False
    # The share link's invite secret and the member token the relay issued
    # earlier, from the personal config. Never echoed back by /status.
    invite_secret: Optional[str] = None
    member_token: Optional[str] = None


class RepoRef(BaseModel):
    root: str


class OutcomeFeedback(BaseModel):
    """`hivelane feedback`: a vote on one recorded warn/block (its short id
    from `hivelane stats --recent`, or the relay's decision_id)."""

    ref: str = Field(..., min_length=6, max_length=64)
    useful: bool
    root: str = ""


class JoinAnswer(BaseModel):
    """POST /rooms/decide body: an owner's answer to a join request."""

    request_id: str
    approve: bool


class PolicyChange(BaseModel):
    """POST /rooms/policy body: an owner's join policy for root's room."""

    root: str
    require_approval: bool


class TaskOp(BaseModel):
    """POST /tasks body (`hivelane task ...`, the MCP task tools): one
    operation on the task list of the repo `cwd` belongs to."""

    cwd: str
    op: str
    task_id: str = ""
    next: bool = False
    title: str = ""
    body: str = ""
    files: list[str] = []
    depends_on: list[str] = []
    lease_seconds: float = Field(default=1800.0, ge=60, le=28800)
    text: str = ""
    include_closed: bool = False
    suggested_for: str = Field(default="", max_length=64)
    # create: directories to reserve, a command to run before done, and how
    # the work lands. done / land: where it is. claim: which chat takes it.
    areas: list[str] = []
    check: str = ""
    landing: Literal["", "push", "pr"] = ""
    branch: str = ""
    commit: str = ""
    pr: Optional[int] = Field(default=None, ge=0)
    landed: Optional[bool] = None
    issue: Optional[int] = Field(default=None, ge=0)
    claim_tag: str = Field(default="", max_length=64)


class OrderQuery(BaseModel):
    """POST /order body (`hivelane order`): the landing order for the repo
    `cwd` belongs to, or every repo of its room with all_repos."""

    cwd: str
    all_repos: bool = False


class ExplorationOp(BaseModel):
    """POST /exploration body: share a summary of an explored area, or show
    what teammates' agents explored (hivelane/exploration.py)."""

    cwd: str
    op: Literal["share", "show"] = "share"
    area: str = Field("", max_length=1024)
    text: str = Field("", max_length=4000)
    files: list[str] = Field(default_factory=list, max_length=200)
    session_id: str = Field("", max_length=128)
    agent: str = Field("unknown", max_length=64)


class NegotiateOp(BaseModel):
    """POST /negotiate body (`hivelane ask` / `reply` / `yield` / `requests`,
    the MCP negotiation tools): one negotiation operation in the repo `cwd`
    belongs to. file_path as typed (absolute, cwd- or repo-relative)."""

    cwd: str
    op: str
    file_path: str = ""
    symbols: list[str] = Field(default=[], max_length=32)
    text: str = Field(default="", max_length=2000)
    to: str = Field(default="", max_length=64)
    thread_id: str = Field(default="", max_length=32)
    session_id: str = Field(default="", max_length=256)


class ApprovalOp(BaseModel):
    """POST /approvals body (`hivelane requests approve|deny`, `hivelane
    trust --list`): the user's decisions about held negotiation messages.
    Deliberately not in the MCP server (hivelane/mcp_server.py) and never
    taken from hook payloads or the relay; see docs/negotiation.md."""

    cwd: str
    op: str
    thread_id: str = Field(default="", max_length=32)


class WaitRequest(BaseModel):
    """POST /wait body (`hivelane wait`): wait up to timeout seconds for
    file_path (absolute, cwd-relative, or repo-relative) to be free."""

    cwd: str
    file_path: str
    timeout: float = Field(default=5.0, ge=0, le=WAIT_SLICE_MAX)


def reject_cross_origin(request: Request) -> None:
    """Browsers send Origin on every cross-site POST (and on DNS-rebound
    ones); hooks and the CLI never do. Without this any web page could shut
    the daemon down or point it at a room of its choosing."""
    if request.headers.get("origin"):
        raise HTTPException(status_code=403, detail="cross-origin requests are not accepted")


_TOKEN_HEADER_KEY = auth.TOKEN_HEADER.lower().encode("ascii")


class LocalGuard:
    """ASGI middleware in front of every daemon route.

    1. Host must be 127.0.0.1:<port> or localhost:<port>. A DNS-rebinding page
       reaches the loopback socket under its own hostname, and this is the one
       header it cannot forge (421 otherwise).
    2. Every route except `GET /health` needs X-Hivelane-Token equal to the
       install's token (constant-time compare; 401 otherwise). On a mismatch
       the token file is re-read once, so a token regenerated on disk while the
       daemon runs (a deleted HIVELANE_HOME, say) heals instead of locking
       every client out until a restart.

    Plain ASGI rather than @app.middleware: BaseHTTPMiddleware costs a task
    and a memory stream per request, and every edit's hook waits on this one.
    """

    def __init__(self, app: Any, daemon: "Daemon") -> None:
        self.app = app
        self.daemon = daemon

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        host = b""
        presented = b""
        for name, value in scope.get("headers") or ():
            if name == b"host":
                host = value
            elif name == _TOKEN_HEADER_KEY:
                presented = value
        if host.lower() not in self.daemon.allowed_hosts():
            await _plain_reply(send, 421, "this daemon only answers requests for 127.0.0.1 or localhost")
            return
        if scope.get("path") == "/health" and scope.get("method") in ("GET", "HEAD"):
            await self.app(scope, receive, send)
            return
        if not self.daemon.token_matches(presented):
            await _plain_reply(
                send,
                401,
                f"missing or wrong {auth.TOKEN_HEADER} header (the token is in {auth.token_path()})",
            )
            return
        await self.app(scope, receive, send)


async def _plain_reply(send: Any, status: int, detail: str) -> None:
    body = json.dumps({"detail": detail}).encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("ascii")),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


def build_app(daemon: "Daemon") -> FastAPI:
    """The daemon's routes, behind LocalGuard. What a call means is decided in
    the daemon, not here."""
    app = FastAPI(title="hivelane-daemon", docs_url=None, redoc_url=None)
    app.add_middleware(LocalGuard, daemon=daemon)

    @app.get("/health")
    async def health(nonce: Optional[str] = None) -> dict[str, Any]:
        # Unauthenticated, so it says nothing beyond "a hivelane daemon is
        # here": enough for `is_running` and for a client to tell a token
        # problem from a dead port. With a nonce it also proves this is the
        # install's daemon (auth.daemon_proof), so clients never hand their
        # token or content to another process on this port.
        body: dict[str, Any] = {"ok": True, "service": "hivelane-daemon"}
        if nonce is not None and auth.NONCE_RE.fullmatch(nonce):
            body["proof"] = auth.daemon_proof(daemon.current_token(), nonce)
        return body

    @app.get("/status")
    async def status() -> dict[str, Any]:
        return daemon.status()

    @app.get("/bee")
    async def bee() -> dict[str, Any]:
        # The desktop bee's whole view (hivelane/bee.py): small, so the
        # badge can poll it every couple of seconds.
        from hivelane.bee import bee_state

        # The snapshot is taken here, on the loop; building the view may
        # probe a local relay for its dashboard (hivelane/links.py), so
        # that runs off the loop and never stalls a hook.
        return await asyncio.to_thread(bee_state, daemon.status())

    @app.post("/events")
    async def events(event: NormalizedEvent, request: Request) -> EventAck:
        if event.kind == "turn_end":
            ack = await while_connected(request.is_disconnected, daemon.handle_event(event)) or EventAck()
        else:
            ack = await daemon.handle_event(event)
        if not will_ask_again(event, ack):
            daemon.text_budget.charge(event, ack)
        return ack

    @app.post("/repos")
    async def add_repo(body: RepoRegistration, request: Request) -> dict[str, Any]:
        reject_cross_origin(request)
        try:
            binding = await daemon.register(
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
        return daemon.binding_status(binding)

    @app.post("/repos/remove")
    async def remove_repo(body: RepoRef, request: Request) -> dict[str, Any]:
        reject_cross_origin(request)
        return {"removed": await daemon.unregister(body.root)}

    @app.post("/rooms/decide")
    async def decide(body: JoinAnswer, request: Request) -> dict[str, Any]:
        reject_cross_origin(request)
        for conn in daemon._connections():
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
        binding = await daemon.binding_for(body.root)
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
        return await daemon.task_op(body)

    @app.post("/brief")
    async def brief(body: dict[str, Any], request: Request) -> dict[str, Any]:
        reject_cross_origin(request)
        return await daemon.briefs.op(body)

    @app.post("/landing")
    async def landing(body: dict[str, Any], request: Request) -> dict[str, Any]:
        reject_cross_origin(request)
        return await daemon.landing.op(body)

    @app.post("/autopilot")
    async def autopilot(body: dict[str, Any], request: Request) -> dict[str, Any]:
        reject_cross_origin(request)
        return await daemon.autopilot.op(body)

    @app.post("/github")
    async def github(body: dict[str, Any], request: Request) -> dict[str, Any]:
        reject_cross_origin(request)
        return await daemon.github.op(body)

    @app.post("/order")
    async def order(body: OrderQuery, request: Request) -> dict[str, Any]:
        reject_cross_origin(request)
        return await daemon.merge_order(body)

    @app.post("/exploration")
    async def exploration(body: ExplorationOp, request: Request) -> dict[str, Any]:
        reject_cross_origin(request)
        return await daemon.exploration_op(body)

    @app.post("/negotiate")
    async def negotiate(body: NegotiateOp, request: Request) -> dict[str, Any]:
        reject_cross_origin(request)
        return await daemon.negotiate_op(body)

    @app.post("/approvals")
    async def approvals(body: ApprovalOp, request: Request) -> dict[str, Any]:
        reject_cross_origin(request)
        return await daemon.approval_op(body)

    @app.post("/wait")
    async def wait(body: WaitRequest, request: Request) -> dict[str, Any]:
        reject_cross_origin(request)
        return await daemon.wait_for_file(body.cwd, body.file_path, body.timeout)

    @app.post("/outcomes/feedback")
    async def outcome_feedback(body: OutcomeFeedback, request: Request) -> dict[str, Any]:
        reject_cross_origin(request)
        return daemon.outcomes.feedback(body.ref, body.useful, body.root or None)

    @app.post("/outcomes/probe")
    async def outcome_probe(body: RepoRef, request: Request) -> dict[str, Any]:
        reject_cross_origin(request)
        return await daemon.outcomes.probe_now(body.root)

    @app.post("/shutdown")
    async def shutdown(request: Request) -> dict[str, Any]:
        reject_cross_origin(request)
        # After this response is on its way, not before.
        asyncio.get_running_loop().call_soon(daemon.stop)
        return {"stopping": True, "pid": os.getpid()}

    return app
