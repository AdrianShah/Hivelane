"""Fakes and fixtures for the `hivelane up/down/leave/doctor/...` tests: a fake
background service (hivelane.service's API), a fake relay behind
httpx.MockTransport, and an isolated machine (home, PATH, git identity)."""

from __future__ import annotations

import io
import json
import threading
import time
from dataclasses import dataclass, field
from email.utils import formatdate
from pathlib import Path
from typing import Any, Callable, Optional

import httpx
import pytest

from hivelane import cli_common, detect, display_name, links, relay_rooms, repo_connect
from hivelane.protocol import PROTOCOL_VERSION


class FakeService:
    """In-memory stand-in for hivelane.service."""

    class ServiceError(Exception):
        pass

    def __init__(self) -> None:
        self.running = False
        self.pid = 4242
        self.repos: dict[str, dict[str, Any]] = {}
        self.calls: list[tuple[Any, ...]] = []
        # Merged into each repo entry on connect: what the daemon will report.
        self.outcome: dict[str, Any] = {"connected": True, "peers": ["sam"]}
        self.start_error: Optional[str] = None
        self.stop_result = True
        self.connected = threading.Event()

    # status
    def status(self, port: int, timeout: float = 1.0) -> Optional[dict[str, Any]]:
        if not self.running:
            return None
        return {"version": "0.1.0", "pid": self.pid, "port": port, "repos": list(self.repos.values())}

    def is_running(self, port: int) -> bool:
        return self.running

    # lifecycle
    def start_background(self, port: int, *, wait: float = 8.0) -> int:
        self.calls.append(("start_background", port))
        if self.start_error:
            raise self.ServiceError(self.start_error)
        self.running = True
        return self.pid

    def stop(self, port: int, timeout: float = 5.0) -> bool:
        self.calls.append(("stop", port))
        if self.stop_result:
            self.running = False
        return self.stop_result

    def serve(self, port: int) -> int:
        self.calls.append(("serve", port))
        self.running = True
        self.connected.wait(5)
        # run_foreground's attach thread prints its report after connect_repo
        # returns; wait for that thread to finish rather than for a guess.
        for thread in threading.enumerate():
            if thread.name == "hivelane-attach" and thread is not threading.current_thread():
                thread.join(5)
        self.running = False
        return 0

    # repos
    def connect_repo(
        self, port: int, root: Path, config: Any, *, via_repo_lookup: bool = False
    ) -> dict[str, Any]:
        self.calls.append(("connect_repo", port, Path(root), config))
        entry: dict[str, Any] = {
            "root": str(root),
            "room": config.room,
            "relay": config.relay,
            "name": config.name,
            "agent": "unknown",  # the daemon learns it from the first hook
            "connected": False,
            "last_relay_contact": None,
            "connected_since": None,
            "peers": [],
            "queued_events": 0,
            "repo_id": "abc123",
            "fatal": None,
            "via_repo_lookup": via_repo_lookup,
        }
        entry.update(self.outcome)
        self.repos[str(root)] = entry
        self.connected.set()
        return dict(entry)

    def disconnect_repo(self, port: int, root: Path) -> bool:
        self.calls.append(("disconnect_repo", port, Path(root)))
        return self.repos.pop(str(root), None) is not None

    def log_path(self) -> Path:
        return Path("hivelane-home") / "daemon.log"

    # The owner endpoints (POST /rooms/decide, /rooms/policy) go through the
    # raw request helper.
    REGISTER_TIMEOUT = 15.0
    replies: dict[str, Any] = {}

    def _request(self, port: int, method: str, path: str, body: Any = None, timeout: float = 1.0) -> Any:
        self.calls.append(("_request", method, path, body))
        return self.replies.get(path, {})

    @staticmethod
    def _error_detail(exc: Any) -> str:
        return str(exc)

    def install_autostart(self, port: int) -> str:
        self.calls.append(("install_autostart", port))
        return f"autostart installed for port {port}"

    def uninstall_autostart(self) -> str:
        self.calls.append(("uninstall_autostart",))
        return "autostart removed"

    def called(self, name: str) -> list[tuple[Any, ...]]:
        return [call for call in self.calls if call[0] == name]


@dataclass
class FakeRelay:
    """Answers POST /rooms, GET /rooms/by-repo/<key>, POST /rooms/<code>/repo,
    GET /health and GET /readyz like server/main.py."""

    rooms: list[str] = field(default_factory=lambda: ["K7Q2XM", "P3RT8Z"])
    # Returned with a created room when set, as a relay with ownership does.
    owner_token: Optional[str] = None
    # Returned with a created room when set, as a relay with invite links does;
    # GET /rooms/<code>/invite answers it to the owner token, and
    # POST .../invite/rotate replaces it with each of `rotations` in turn.
    invite_secret: Optional[str] = None
    rotations: list[str] = field(default_factory=list)
    # Rooms the relay lost in a restart: GET /rooms/<code> says so.
    gone: set[str] = field(default_factory=set)
    create_status: int = 200
    create_headers: dict[str, str] = field(default_factory=dict)
    health_status: int = 200
    lookup_status: Optional[int] = None
    repo_bindings: dict[str, str] = field(default_factory=dict)
    readyz: dict[str, Any] = field(
        default_factory=lambda: {
            "status": "ready",
            "protocol_version": PROTOCOL_VERSION,
            "min_supported_protocol": 1,
        }
    )
    clock_offset: float = 0.0
    error: Optional[Callable[[httpx.Request], Exception]] = None
    requests: list[httpx.Request] = field(default_factory=list)
    created_bodies: list[dict[str, Any]] = field(default_factory=list)

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.error is not None:
            raise self.error(request)
        headers = {"date": formatdate(time.time() + self.clock_offset, usegmt=True)}
        path = request.url.path
        if request.method == "POST" and path == "/rooms":
            if self.create_status != 200:
                return httpx.Response(
                    self.create_status,
                    json={"detail": "nope"},
                    headers={**headers, **self.create_headers},
                )
            payload: dict[str, Any] = {}
            if request.content:
                try:
                    loaded = json.loads(request.content.decode("utf-8"))
                    if isinstance(loaded, dict):
                        payload = loaded
                except ValueError:
                    # Not JSON: record it as an empty body, like a create with none.
                    pass
            self.created_bodies.append(payload)
            repo_key = payload.get("repo_key")
            if isinstance(repo_key, str) and repo_key in self.repo_bindings:
                return httpx.Response(
                    409,
                    json={"detail": "This repository already has a room on this relay."},
                    headers=headers,
                )
            room_id = self.rooms.pop(0)
            body: dict[str, Any] = {"room_id": room_id}
            if self.owner_token:
                body["owner_token"] = self.owner_token
            if self.invite_secret:
                body["invite_secret"] = self.invite_secret
            if isinstance(repo_key, str) and repo_key:
                self.repo_bindings[repo_key] = room_id
                body["repo_key"] = repo_key
            return httpx.Response(200, json=body, headers=headers)
        if request.method == "GET" and path.startswith("/rooms/by-repo/"):
            if self.lookup_status is not None and self.lookup_status != 200:
                return httpx.Response(
                    self.lookup_status,
                    json={"detail": "nope"},
                    headers={**headers, **self.create_headers},
                )
            key = path[len("/rooms/by-repo/") :]
            bound = self.repo_bindings.get(key)
            if bound is None:
                return httpx.Response(404, json={"detail": "No room found for this repository"}, headers=headers)
            return httpx.Response(200, json={"room_id": bound}, headers=headers)
        if path.startswith("/rooms/") and (path.endswith("/invite") or path.endswith("/invite/rotate")):
            owner = request.headers.get("x-hivelane-owner-token")
            if not self.owner_token or owner != self.owner_token:
                return httpx.Response(404, json={"detail": "Room not found"}, headers=headers)
            if request.method == "POST" and path.endswith("/rotate"):
                self.invite_secret = self.rotations.pop(0)
            return httpx.Response(
                200,
                json={"room_id": path.split("/")[2], "invite_required": True, "invite_secret": self.invite_secret},
                headers=headers,
            )
        if request.method == "GET" and path.startswith("/rooms/") and path.removeprefix("/rooms/") in self.gone:
            return httpx.Response(404, json={"detail": "Room not found", "alive": False}, headers=headers)
        if request.method == "GET" and path == "/health":
            return httpx.Response(self.health_status, json={"status": "ok", "rooms": 1}, headers=headers)
        if request.method == "GET" and path == "/readyz":
            return httpx.Response(200, json=self.readyz, headers=headers)
        return httpx.Response(404, headers=headers)

    def urls(self, method: Optional[str] = None) -> list[str]:
        return [str(r.url) for r in self.requests if method is None or r.method == method]


@dataclass
class Machine:
    home: Path
    repo: Path
    executables: dict[str, str]
    service: FakeService
    relay: FakeRelay
    git_name: Optional[str] = "Ada Lovelace"
    os_name: Optional[str] = "osuser"

    def settings(self) -> Path:
        return self.repo / ".claude" / "settings.json"

    def project_file(self) -> Path:
        return self.repo / ".hivelane.toml"


@pytest.fixture
def machine(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Machine:
    home = tmp_path / "home"
    home.mkdir()
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    service = FakeService()
    relay = FakeRelay()
    m = Machine(home=home, repo=repo, executables={}, service=service, relay=relay)

    for var in ("HIVELANE_RELAY", "HIVELANE_NAME", "HIVELANE_PORT", links.DASHBOARD_ENV):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HIVELANE_HOME", str(home / ".hivelane"))
    monkeypatch.setattr(detect, "home", lambda: home)
    monkeypatch.setattr(detect, "which", lambda name: m.executables.get(name))
    monkeypatch.setattr(display_name, "git_user_name", lambda root: m.git_name)
    monkeypatch.setattr(display_name, "os_user_name", lambda: m.os_name)
    monkeypatch.setattr(cli_common, "load_service", lambda: service)
    monkeypatch.setattr(
        relay_rooms,
        "http_client",
        lambda timeout=relay_rooms.HTTP_TIMEOUT: httpx.Client(
            transport=httpx.MockTransport(relay.handler), timeout=timeout
        ),
    )
    monkeypatch.setattr(repo_connect, "CONNECT_WAIT", 0.3)
    monkeypatch.setattr(repo_connect, "POLL_INTERVAL", 0.01)
    monkeypatch.setattr("sys.stdin", io.StringIO(""))  # not a TTY: never prompt
    monkeypatch.chdir(repo)
    return m
