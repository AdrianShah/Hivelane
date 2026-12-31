"""The daemon's loopback HTTP API: what callers may send, and who may call.

The request bodies of the CLI, the hooks and the MCP server, and the guard in
front of every route (hivelane/auth.py has the token's own rules).
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, Literal, Optional

from fastapi import HTTPException, Request
from pydantic import BaseModel, Field

from hivelane import auth
from hivelane.config import DEFAULT_SHELL_EDITS
from hivelane.constants import DEFAULT_SERVER
from hivelane.protocol import AgentKind, RoomSettings
from hivelane.room_connection import WAIT_SLICE_MAX

if TYPE_CHECKING:
    from hivelane.daemon import Daemon


class RepoRegistration(BaseModel):
    """POST /repos body: everything a repo's config says about coordinating it."""

    root: str
    room: str
    relay: str = DEFAULT_SERVER
    name: Optional[str] = None
    # Ignored by repos the daemon coordinates on its own; the hooks say which
    # agent is at work (Daemon._open_lane).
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
