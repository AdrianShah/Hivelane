"""A GitHub that lives in memory, behind a fake `gh`. Nothing in the mirror's
tests ever starts the real one."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Optional
from urllib.parse import parse_qs, urlsplit

from hivelane import redact
from hivelane.github_mirror import Gh, GithubMirror, Setting, setting_key, turn_on

REPO = "github.com/acme/app"
RELAY = "wss://relay.test/ws"
ROOM = "K7Q2XM9P"
REPO_ID = "abcd1234abcd1234"
KEY = setting_key(RELAY, ROOM, REPO_ID)
SETTING = Setting(REPO, 77, "private")


class Clock:
    def __init__(self) -> None:
        self.now = 1_800_000_000.0

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += seconds


class FakeGitHub:
    """One repo. Use as the `run` of a Gh; `calls` is every request made."""

    def __init__(self) -> None:
        self.repo: dict[str, Any] = {
            "id": 77,
            "full_name": "acme/app",
            "visibility": "private",
            "private": True,
            "has_issues": True,
            "archived": False,
            "permissions": {"push": True},
        }
        self.login = "octo"
        self.labels: dict[str, dict[str, Any]] = {}
        self.issues: dict[int, dict[str, Any]] = {}
        self.comments: dict[int, dict[str, Any]] = {}
        self.calls: list[tuple[str, str, Any]] = []
        self.argv: list[list[str]] = []
        self.next = 1
        # Issues GitHub has made but does not list yet.
        self.unlisted: set[int] = set()
        # Called with (method, path) before / after a request is carried out;
        # may raise, or return (status, headers) to answer instead.
        self.before: Optional[Callable[[str, str], Any]] = None
        self.after: Optional[Callable[[str, str], Any]] = None

    @property
    def writes(self) -> list[tuple[str, str, Any]]:
        return [call for call in self.calls if call[0] != "GET"]

    def creates(self) -> int:
        return sum(1 for method, path, _ in self.calls if method == "POST" and path.endswith("/issues"))

    def __call__(self, argv: list[str], **options: Any) -> Any:
        assert options["timeout"] and options["check"] is False
        self.argv.append(argv)
        if argv[1:3] == ["repo", "view"]:
            out = {"nameWithOwner": "acme/app", "url": "https://github.com/acme/app"}
            return SimpleNamespace(returncode=0, stdout=json.dumps(out).encode(), stderr=b"")
        assert argv[1:6] == ["api", "--include", "--hostname", "github.com", "--method"], argv
        method, path = argv[6], argv[7]
        assert argv[8:] == (["--input", "-"] if options.get("input") is not None else [])
        body = json.loads(options["input"]) if options.get("input") is not None else None
        self.calls.append((method, path, body))
        answer = self.before(method, path) if self.before else None
        if answer is None:
            answer = self.carry_out(method, path, body)
            instead = self.after(method, path) if self.after else None
            answer = instead or answer
        status, data = answer
        headers = data.pop("_headers", {}) if isinstance(data, dict) else {}
        head = "".join(f"{k}: {v}\r\n" for k, v in {"Content-Type": "application/json", **headers}.items())
        raw = f"HTTP/2.0 {status} X\r\n{head}\r\n".encode() + (b"" if data is None else json.dumps(data).encode())
        ok = 200 <= status < 300
        return SimpleNamespace(
            returncode=0 if ok else 1, stdout=raw, stderr=b"" if ok else f"gh: no (HTTP {status})".encode()
        )

    def carry_out(self, method: str, path: str, body: Any) -> tuple[int, Any]:
        url = urlsplit(path)
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        if path == "user":
            return 200, {"login": self.login}
        assert url.path.startswith("repos/acme/app"), path
        parts = url.path.split("/")[3:]
        if not parts:
            return 200, dict(self.repo)
        if parts[0] == "labels":
            return self._label(method, parts, body)
        if parts == ["issues"] and method == "GET":
            assert query["labels"] == "hivelane" and query["state"] == "all"
            rows = [
                i
                for i in self.issues.values()
                if any(la["name"] == "hivelane" for la in i["labels"]) and i["number"] not in self.unlisted
            ]
            return 200, self._page(sorted(rows, key=lambda i: -i["number"]), query)
        if parts == ["issues"]:
            number, self.next = self.next, self.next + 1
            self.issues[number] = {
                "number": number,
                "title": body["title"],
                "body": body["body"],
                "state": "open",
                "labels": [{"name": name} for name in body["labels"]],
            }
            return 201, dict(self.issues[number])
        if parts[1] == "comments":
            self.comments[int(parts[2])]["body"] = body["body"]
            return 200, dict(self.comments[int(parts[2])])
        issue = self.issues.get(int(parts[1]))
        if issue is None:
            return 404, {}
        if len(parts) == 3 and method == "GET":
            return 200, self._page([c for c in self.comments.values() if c["issue"] == issue["number"]], query)
        if len(parts) == 3:
            cid = 900 + len(self.comments)
            self.comments[cid] = {
                "id": cid,
                "issue": issue["number"],
                "body": body["body"],
                "user": {"login": self.login},
            }
            return 201, dict(self.comments[cid])
        if method == "PATCH":
            issue.update(body)
        return 200, dict(issue)

    @staticmethod
    def _page(rows: list[Any], query: dict[str, str]) -> list[Any]:
        size, page = int(query["per_page"]), int(query["page"])
        return rows[(page - 1) * size : page * size]

    def _label(self, method: str, parts: list[str], body: Any) -> tuple[int, Any]:
        if method == "POST":
            if body["name"] in self.labels:
                return 422, {"errors": [{"code": "already_exists"}]}
            self.labels[body["name"]] = body
            return 201, dict(body)
        if parts[1] not in self.labels:
            return 404, {}
        if method == "DELETE":
            del self.labels[parts[1]]
            return 204, None
        return 200, dict(self.labels[parts[1]])


class FakeRoom:
    """The relay's task list, as every machine in the room sees it."""

    def __init__(self) -> None:
        self.tasks: list[dict[str, Any]] = []
        self.links: list[tuple[str, int]] = []
        self.link_ok = True

    def add(self, **fields: Any) -> dict[str, Any]:
        number = len(self.tasks) + 1
        task = {
            "task_id": f"T{number}",
            "repo_id": REPO_ID,
            "title": f"Task {number}",
            "body": "",
            "areas": [],
            "status": "open",
            "created_by": "sam",
            "created_at": 1_799_999_000.25 + number,
            "source": "manual",
            "draft": False,
            "landing": "",
            "landed": False,
            "pr": 0,
            "issue": 0,
            "notes": [],
            "files": [],
            **fields,
        }
        self.tasks.append(task)
        return task


class FakeConnection:
    def __init__(self, room: FakeRoom) -> None:
        self.board = room
        self.server, self.room, self.name = RELAY, ROOM, "ada"
        self.e2e_key: Any = None
        self.settings: Any = None
        self.owner_token = self.invite_secret = self.member_token = None
        self.offline = False

    async def repo_id_for_cwd(self, cwd: str, binding: Any) -> str:
        return REPO_ID

    async def task_request(self, op: str, repo_id: str, **fields: Any) -> dict[str, Any]:
        if self.offline:
            return {"ok": False, "reason": "offline"}
        if op == "list":
            assert fields == {"include_closed": True}
            return {"ok": True, "tasks": [dict(t) for t in self.board.tasks]}
        assert op == "link"
        self.board.links.append((fields["task_id"], fields["issue"]))
        if not self.board.link_ok:
            return {"ok": False, "reason": "invalid"}
        for task in self.board.tasks:
            if task["task_id"] == fields["task_id"]:
                task["issue"] = fields["issue"]
        return {"ok": True}


class Machine:
    """One person's daemon with its own Hivelane home."""

    def __init__(
        self, github: FakeGitHub, room: FakeRoom, clock: Clock, home: Path, monkeypatch: Any, *, on: bool = True
    ) -> None:
        self.home = home
        self._monkeypatch = monkeypatch
        self.github = github
        self.clock = clock
        self.conn = FakeConnection(room)
        self.binding = SimpleNamespace(root=Path("/work/app"), connection=self.conn, redactor=redact.Redactor())
        self.use()
        if on:
            turn_on(KEY, SETTING)
        self.start()

    def use(self) -> None:
        """Make this machine's home the current one."""
        self._monkeypatch.setenv("HIVELANE_HOME", str(self.home))

    def start(self) -> None:
        """A fresh daemon process: nothing in memory, only what is on disk."""

        async def binding_for(cwd: str) -> Any:
            return self.binding

        daemon: Any = SimpleNamespace(
            _all_bindings=lambda: [self.binding],
            _pending_root=lambda binding: binding.root,
            _connections=lambda: [self.conn],
            binding_for=binding_for,
        )
        if hasattr(self, "mirror"):
            self.mirror.stop()
        gh = Gh(run=self.github, which=lambda name: "gh")
        self.mirror = GithubMirror(daemon, gh=gh, clock=self.clock, sleep=self.clock.sleep)

    async def tick(self) -> dict[str, Any]:
        self.use()
        await self.mirror.tick()
        return await self.op("status")

    async def op(self, name: str, **fields: Any) -> dict[str, Any]:
        self.use()
        return await self.mirror.op({"cwd": "/work/app", "op": name, **fields})


def timeout(*_: Any) -> None:
    raise subprocess.TimeoutExpired("gh", 25)
