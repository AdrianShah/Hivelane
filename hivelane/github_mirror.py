"""Mirrors a room's tasks to GitHub issues through the person's own `gh` login.

One machine writes, for one repo, in one direction. The person turns it on
with `hivelane github mirror on` (hivelane/github_cli.py); the choice is kept
in their personal config (table ``github_mirror``) and names the relay, the
room, the repo and how public that repo was when they agreed. If any of those
no longer holds, nothing is written. The relay knows nothing about it and holds
no GitHub credentials. What is published is decided in hivelane/github_text.py.

**No duplicates.** An issue can be created and its number then lost: the
daemon dies, or the answer never arrives. So every issue starts with a hidden
marker (a hash of the task's id and creation time, which are the same on every
machine of the room), and "about to create" is written to disk before the
request is sent. After an attempt whose outcome is unknown, or when this
daemon starts mirroring, the repo's labelled issues are read first and one
that carries the marker is adopted. If that list cannot be read in full,
nothing is created. Only issues with our label count: a stranger can copy a
marker into an issue, but cannot label it.

**One writer.** GitHub refuses a second label of the same name, which makes
creating one an atomic claim. The label LOCK_LABEL carries the id of the
machine that mirrors; it is read again right before each issue is created. A
machine that takes over waits until any request the previous one had in flight
must have ended, and only then looks at what exists.

**Pace.** One write at a time for the whole daemon, a pause between writes,
an hourly cap, and growing pauses when GitHub or the network says no. Every
`gh` call runs in a worker thread, never on the loop hooks wait on.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Mapping, Optional

from hivelane import config, github_text
from hivelane.auth import write_private

if TYPE_CHECKING:
    from hivelane.daemon import Daemon
    from hivelane.room_connection import RepoBinding

TABLE = "github_mirror"
VISIBILITIES = ("private", "internal", "public")  # most to least closed

# On every mirrored issue. Labelling needs triage rights, so it also tells our
# issues from look-alikes.
LABEL = "hivelane"
LOCK_LABEL = "hivelane-mirror"

# How often the room's list is compared with what was published.
TICK_SECONDS = 15.0
GH_TIMEOUT = 25.0
# Longer than any request can still be running after its machine lost the
# lock, and than GitHub needs to list an issue it just made.
SETTLE_SECONDS = 60.0
# The repo's visibility, our rights on it, and the lock are read again this often.
RECHECK_SECONDS = 300.0
# GitHub asks for at least a second between writes and allows about 500 new
# issues and comments an hour; this stays well below.
WRITE_GAP_SECONDS = 1.5
MAX_WRITES_PER_HOUR = 300
# Tasks handled before the room's list is read again.
ROUND_ITEMS = 10
FIRST_PAUSE = 60.0
MAX_PAUSE = 3600.0
LINK_RETRY_SECONDS = 600.0
PAGE_SIZE = 100
MAX_PAGES = 30
MAX_COMMENT_PAGES = 10
# How far the relay's clock may differ from GitHub's when asking for issues
# changed since a task was created.
CLOCK_SLACK = 86_400.0
MAX_ENTRIES = 2000

_REPO = re.compile(r"^(?P<host>[A-Za-z0-9][A-Za-z0-9.-]*)/(?P<slug>[A-Za-z0-9_][A-Za-z0-9_-]*/[A-Za-z0-9._-]+)$")
_LOGIN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}(?:\[bot\])?$")
_LOCK_OWNER = re.compile(r"^Hivelane mirror ([0-9a-f]{16})(?: run by (\S+))?$")
_IMPORTED_TITLE = re.compile(r"^#(\d{1,9}) ")


# --- the person's choice ----------------------------------------------------------


@dataclass(frozen=True)
class Setting:
    """One repo the person agreed to mirror to."""

    repo: str  # host/owner/name
    repo_number: int  # GitHub's own id: a name can be given to another repo
    visibility: str

    @property
    def host(self) -> str:
        return self.repo.split("/", 1)[0]

    @property
    def slug(self) -> str:
        return self.repo.split("/", 1)[1]


def setting_key(relay: str, room: str, repo_id: str) -> str:
    return f"{(relay or '').strip().rstrip('/')}|{config.canonical_room(room)}|{repo_id}"


def parse_table(value: Any) -> dict[str, Setting]:
    """The valid entries of the table; an unreadable one means off."""
    table: dict[str, Setting] = {}
    for key, raw in value.items() if isinstance(value, dict) else ():
        if not isinstance(key, str) or key.count("|") != 2 or not isinstance(raw, dict):
            continue
        repo, number, visibility = raw.get("repo"), raw.get("id"), raw.get("visibility")
        if (
            isinstance(repo, str)
            and _REPO.match(repo)
            and visibility in VISIBILITIES
            and isinstance(number, int)
            and not isinstance(number, bool)
            and key.rsplit("|", 1)[1]
        ):
            relay, room, repo_id = key.split("|")
            table[setting_key(relay, room, repo_id)] = Setting(repo, number, str(visibility))
    return table


def load_settings() -> dict[str, Setting]:
    try:
        return parse_table(config.personal_values().get(TABLE))
    except (config.ConfigFileError, OSError, ValueError):
        return {}


def _write_settings(table: Mapping[str, Setting]) -> None:
    config.write_personal_config(
        **{TABLE: {k: {"repo": s.repo, "id": s.repo_number, "visibility": s.visibility} for k, s in table.items()}}
    )


def turn_on(key: str, setting: Setting) -> None:
    """Record the choice. A repo has one mirror: another room's is replaced."""
    repo_id = key.rsplit("|", 1)[1]
    table = {k: s for k, s in load_settings().items() if k.rsplit("|", 1)[1] != repo_id}
    table[key] = setting
    _write_settings(table)


def turn_off(repo_id: str) -> bool:
    """Forget the choice for this repo, whatever the room. True if there was one."""
    table = load_settings()
    kept = {k: s for k, s in table.items() if not repo_id or k.rsplit("|", 1)[1] != repo_id}
    if len(kept) == len(table):
        return False
    _write_settings(kept)
    return True


class Settings:
    """load_settings(), read again only when the personal config changes, so
    turning the mirror off stops it before its next write."""

    def __init__(self) -> None:
        self._stamp: Optional[tuple[str, int, int]] = None
        self._table: dict[str, Setting] = {}

    def table(self) -> dict[str, Setting]:
        path = config.personal_config_path()
        try:
            stat = os.stat(path)
            stamp: Optional[tuple[str, int, int]] = (str(path), stat.st_mtime_ns, stat.st_size)
        except OSError:
            stamp = None
        if stamp != self._stamp or stamp is None:
            self._stamp = stamp
            self._table = load_settings() if stamp is not None else {}
        return self._table


# --- gh ---------------------------------------------------------------------------


class GhError(Exception):
    """GitHub, gh or the network said no. status 0: no answer from GitHub."""

    def __init__(self, status: int, detail: str, *, retry_after: float = 0.0, limited: bool = False) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail
        self.retry_after = retry_after
        self.limited = limited
        # Set when the request was a change to one issue or comment.
        self.on_item = False

    @property
    def refused(self) -> bool:
        """GitHub answered and did nothing (else the outcome is unknown)."""
        return 400 <= self.status < 500

    @property
    def about_item(self) -> bool:
        """This one issue is the problem, not the login, the pace or GitHub."""
        return self.on_item and self.refused and not self.limited and self.status not in (401, 429)


def find_gh(which: Callable[[str], Optional[str]] = shutil.which) -> Optional[str]:
    """gh from PATH, or where Homebrew and Linux packages put it: a daemon
    started at login often has a shorter PATH than the person's shell."""
    found = which("gh")
    if found:
        return found
    for path in ("/opt/homebrew/bin/gh", "/usr/local/bin/gh", "/usr/bin/gh"):
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


class Gh:
    """Calls GitHub through `gh`. Text travels as JSON on stdin: an argument
    could be read as a flag, and shows in the process list. Blocking."""

    def __init__(
        self,
        run: Callable[..., Any] = subprocess.run,
        which: Callable[[str], Optional[str]] = shutil.which,
    ) -> None:
        self._run = run
        self._which = which

    def _command(self, args: list[str], *, cwd: Optional[str] = None, body: Optional[bytes] = None) -> Any:
        gh = find_gh(self._which)
        if gh is None:
            raise GhError(0, "the GitHub CLI (gh) is not installed, or the daemon cannot find it")
        env = {k: v for k, v in os.environ.items() if k not in ("GH_DEBUG", "GH_REPO", "GH_HOST", "GH_FORCE_TTY")}
        env.update(GH_PROMPT_DISABLED="1", GH_NO_UPDATE_NOTIFIER="1", NO_COLOR="1", GH_PAGER="", PAGER="")
        options: dict[str, Any] = {"input": body} if body is not None else {"stdin": subprocess.DEVNULL}
        try:
            return self._run(
                [gh, *args],
                cwd=cwd or str(Path.home()),
                capture_output=True,
                timeout=GH_TIMEOUT,
                check=False,
                env=env,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                **options,
            )
        except subprocess.TimeoutExpired:
            raise GhError(0, "GitHub did not answer in time") from None
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            raise GhError(0, f"could not run gh ({type(exc).__name__})") from None

    def repo_of(self, root: str) -> str:
        """host/owner/name of the repo gh works with in root."""
        done = self._command(["repo", "view", "--json", "nameWithOwner,url"], cwd=root)
        if done.returncode != 0:
            raise _failure(done)
        try:
            data = json.loads(done.stdout or b"{}")
            host = re.match(r"https?://([^/]+)/", str(data["url"])).group(1)  # type: ignore[union-attr]
            repo = f"{host}/{data['nameWithOwner']}"
        except (ValueError, KeyError, TypeError, AttributeError):
            raise GhError(0, "gh did not say which GitHub repo this is") from None
        if not _REPO.match(repo):
            raise GhError(0, "gh did not say which GitHub repo this is")
        return repo

    def api(self, host: str, method: str, path: str, body: Optional[Mapping[str, Any]] = None) -> Any:
        """One REST request. path is built from numbers, constants and a
        checked repo name only, never from anyone's text."""
        args = ["api", "--include", "--hostname", host, "--method", method, path]
        raw = None
        if body is not None:
            args += ["--input", "-"]
            raw = json.dumps(body, ensure_ascii=True).encode("ascii")
        done = self._command(args, body=raw)
        status, headers, content = _split(done.stdout or b"")
        if done.returncode != 0 or not 200 <= status < 300:
            raise _failure(done, status, headers, content)
        if status == 204 or not content.strip():
            return None
        try:
            return json.loads(content)
        except ValueError:
            raise GhError(0, "gh printed something that is not JSON") from None


def _split(stdout: bytes) -> tuple[int, dict[str, str], bytes]:
    """`gh api --include` output: status, headers, body."""
    match = re.match(rb"HTTP/[\d.]+ (\d{3})[^\n]*\n", stdout[:200])
    if match is None:
        return 0, {}, stdout
    parts = re.split(rb"\r?\n\r?\n", stdout, maxsplit=1)
    headers: dict[str, str] = {}
    for line in parts[0].decode("latin-1").splitlines()[1:]:
        name, sep, value = line.partition(":")
        if sep:
            headers[name.strip().lower()] = value.strip()
    return int(match.group(1)), headers, parts[1] if len(parts) > 1 else b""


def _failure(done: Any, status: int = 0, headers: Optional[dict[str, str]] = None, content: bytes = b"") -> GhError:
    headers = headers or {}
    stderr = (done.stderr or b"").decode("utf-8", "replace")
    if not status:
        found = re.search(r"\(HTTP (\d{3})\)", stderr)
        status = int(found.group(1)) if found else 0
    if done.returncode == 4 or "gh auth login" in stderr:
        return GhError(401, "gh is not signed in: run `gh auth login`")
    said = (stderr + content.decode("utf-8", "replace")).lower()
    retry = 0.0
    try:
        if headers.get("retry-after"):
            retry = float(headers["retry-after"])
        elif headers.get("x-ratelimit-remaining") == "0" and headers.get("x-ratelimit-reset"):
            retry = float(headers["x-ratelimit-reset"]) - time.time()
    except ValueError:
        pass  # not a number (it may also be a date): the usual wait applies
    limited = status == 429 or (status == 403 and (retry > 0 or "rate limit" in said or "abuse" in said))
    if limited:
        return GhError(status, "GitHub asked to slow down", retry_after=max(0.0, retry), limited=True)
    detail = {
        0: "could not reach GitHub",
        401: "gh is not signed in: run `gh auth login`",
        403: "GitHub does not allow this login to do that",
        404: "GitHub has no such repo or issue, or hides it from this login",
        410: "that is gone from GitHub, or issues are turned off",
        422: "GitHub refused the content",
    }.get(status, f"GitHub answered with an error ({status})")
    return GhError(status, detail)


# --- what was published -------------------------------------------------------------


@dataclass
class State:
    """What this machine published for one repo, kept under the Hivelane home.
    Losing it costs a few reads, never a duplicate. `owner` identifies this
    machine in the lock; it is here, not in the config, because people copy
    their config between machines."""

    path: Path
    owner: str
    repo: str = ""
    # task key -> {task_id, number, own, sent, pending, comment, comment_pending, skip, gone}
    issues: dict[str, dict[str, Any]] = field(default_factory=dict)

    @classmethod
    def load(cls, repo_id: str) -> "State":
        name = hashlib.sha256(repo_id.encode("utf-8")).hexdigest()[:24]
        path = config.hivelane_home() / "github-mirror" / f"{name}.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        data = data if isinstance(data, dict) else {}
        owner = data.get("owner")
        issues = data.get("issues")
        return cls(
            path,
            owner if isinstance(owner, str) and re.fullmatch(r"[0-9a-f]{16}", owner) else secrets.token_hex(8),
            str(data.get("repo") or ""),
            {str(k): v for k, v in issues.items() if isinstance(v, dict)} if isinstance(issues, dict) else {},
        )

    def save(self) -> None:
        text = json.dumps({"owner": self.owner, "repo": self.repo, "issues": self.issues}, separators=(",", ":"))
        write_private(self.path, text)

    def trim(self, live: "set[str]") -> None:
        for key in [k for k in self.issues if k not in live][: max(0, len(self.issues) - MAX_ENTRIES)]:
            del self.issues[key]


class _SingleDaemon:
    """Held by the daemon that mirrors a repo, so two daemons sharing one
    Hivelane home (and so one lock owner) cannot both write."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._file: Any = None

    def acquire(self) -> bool:
        if self._file is not None:
            return True
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        handle = open(self.path, "a+b")  # noqa: SIM115 - held until release
        try:
            if sys.platform == "win32":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            return False
        self._file = handle
        return True

    def release(self) -> None:
        if self._file is not None:
            self._file.close()
            self._file = None


def task_key(task: Mapping[str, Any]) -> str:
    """The same on every machine of the room, and never reused: task ids start
    again at T1 when a relay restarts, creation times do not."""
    raw = f"{task.get('task_id')}|{float(task.get('created_at') or 0)!r}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def _digest(payload: Any) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()[:32]


def imported_number(task: Mapping[str, Any], repo: str) -> int:
    """The issue a task was imported from by `hivelane task import-github`
    (title "#12 ...", body starting with the issue's URL), or 0."""
    match = _IMPORTED_TITLE.match(str(task.get("title") or ""))
    if match is None:
        return 0
    first = str(task.get("body") or "").split(None, 1)[:1]
    url = f"https://{repo}/issues/{match.group(1)}".lower()
    return int(match.group(1)) if first and first[0].rstrip("/").lower() == url else 0


# --- one repo's mirror ----------------------------------------------------------------


class Stopped(Exception):
    """Nothing may be written now; the message says why. held: because
    another machine mirrors this repo. pause: how long that is likely to
    stay so (0: look again on the next tick)."""

    def __init__(self, detail: str, *, held: bool = False, pause: float = 0.0) -> None:
        super().__init__(detail)
        self.detail = detail
        self.held = held
        self.pause = pause


@dataclass(eq=False)
class Job:
    key: str
    repo_id: str
    setting: Setting
    binding: "RepoBinding"
    state: State
    single: _SingleDaemon
    guard: asyncio.Lock = field(default_factory=asyncio.Lock)
    checked_at: float = 0.0
    login: str = ""
    holds_lock: bool = False
    # Marker keys of the labelled issues, and since when they were listed.
    index: Optional[dict[str, int]] = None
    index_since: float = 0.0
    settle_until: float = 0.0
    paused_until: float = 0.0
    limited: bool = False
    failures: int = 0
    # Why nothing is being written; "" when all is well.
    problem: str = ""
    held: bool = False
    synced_at: float = 0.0
    waiting: int = 0
    link_after: dict[str, float] = field(default_factory=dict)


class GithubMirror:
    """Owned by the daemon (one per process); reached through POST /github."""

    def __init__(
        self,
        daemon: "Daemon",
        *,
        gh: Optional[Gh] = None,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Any] = asyncio.sleep,
    ) -> None:
        self.daemon = daemon
        self.gh = gh or Gh()
        self._clock = clock
        self._sleep = sleep
        self.settings = Settings()
        self._jobs: dict[str, Job] = {}
        self._task: Optional[asyncio.Task[None]] = None
        self._last_write = 0.0
        self._writes: deque[float] = deque()
        self._writing = asyncio.Lock()

    # --- lifecycle -------------------------------------------------------------------

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="github-mirror")

    def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None
        for job in self._jobs.values():
            job.single.release()
        self._jobs.clear()

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(TICK_SECONDS)
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - the mirror never takes the daemon down
                print(f"hivelane: GitHub mirror failed ({exc!r})", file=sys.stderr)

    async def tick(self) -> None:
        """One pass over every repo with the mirror on. Off costs one stat."""
        if not self.settings.table() and not self._jobs:
            return
        for job in await self._current_jobs():
            while await self.round(job):
                pass

    async def _current_jobs(self) -> list[Job]:
        table = self.settings.table()
        for key in [k for k, job in self._jobs.items() if table.get(k) != job.setting]:
            if not self._jobs[key].guard.locked():
                self._jobs.pop(key).single.release()
        jobs: dict[str, Job] = {}
        for binding in self.daemon._all_bindings() if table else ():
            root = await asyncio.to_thread(self.daemon._pending_root, binding)
            if root is None:
                continue
            repo_id = await binding.connection.repo_id_for_cwd(str(root), binding)
            job = await self._job_for(binding, repo_id)
            if job is not None:
                jobs.setdefault(job.key, job)
        return list(jobs.values())

    async def _job_for(self, binding: "RepoBinding", repo_id: str) -> Optional[Job]:
        conn = binding.connection
        key = setting_key(conn.server, conn.room, repo_id)
        setting = self.settings.table().get(key) if repo_id else None
        if setting is None:
            return None
        job = self._jobs.get(key)
        if job is not None and job.setting != setting:
            async with job.guard:  # it stops before its next write
                if self._jobs.get(key) is job:
                    del self._jobs[key]
                    job.single.release()
            job = self._jobs.get(key)
        if job is None:
            state = await asyncio.to_thread(State.load, repo_id)
            if state.repo != setting.repo:
                # Issue numbers belong to one GitHub repo.
                state.repo, state.issues = setting.repo, {}
            job = Job(key, repo_id, setting, binding, state, _SingleDaemon(state.path.with_suffix(".lock")))
            job = self._jobs.setdefault(key, job)
        job.binding = binding
        return job

    # --- one round ---------------------------------------------------------------------

    async def round(self, job: Job) -> bool:
        """Publish what changed. True when there is more to do right away."""
        async with job.guard:
            if self._clock() < job.paused_until:
                return False
            try:
                more = await self._round(job)
                job.problem, job.held, job.failures, job.limited = "", False, 0, False
                return more
            except Stopped as exc:
                job.problem, job.held = exc.detail, exc.held
                if exc.held:
                    job.holds_lock = False
                job.paused_until = self._clock() + exc.pause
            except GhError as exc:
                job.failures += 1
                job.problem, job.limited = exc.detail, exc.limited
                pause = min(MAX_PAUSE, FIRST_PAUSE * 2 ** min(job.failures - 1, 10))
                job.paused_until = self._clock() + max(pause, min(exc.retry_after, MAX_PAUSE))
            except (OSError, config.ConfigFileError) as exc:
                job.problem = f"could not save the mirror's state ({type(exc).__name__})"
                job.paused_until = self._clock() + FIRST_PAUSE
            return False

    def _encrypted(self, binding: "RepoBinding") -> bool:
        conn = binding.connection
        return conn.e2e_key is not None or bool(conn.settings is not None and conn.settings.e2e)

    def _still_on(self, job: Job) -> None:
        """Checked before every write, not once a round."""
        if self.settings.table().get(job.key) != job.setting:
            raise Stopped("the mirror is off")
        if self._encrypted(job.binding):
            raise Stopped("this room is end-to-end encrypted, so its tasks are not published")

    async def _round(self, job: Job) -> bool:
        self._still_on(job)
        if not await asyncio.to_thread(job.single.acquire):
            raise Stopped("another Hivelane daemon on this machine is mirroring this repo")
        reply = await job.binding.connection.task_request("list", job.repo_id, include_closed=True)
        if not reply.get("ok"):
            raise Stopped(f"the room's task list is not available right now ({reply.get('reason') or 'no answer'})")
        tasks = {
            task_key(task): task
            for task in reply.get("tasks") or []
            if task.get("source") != "agent_plan"
            and not task.get("draft")
            and task.get("repo_id") in ("", None, job.repo_id)
        }
        if not job.holds_lock:
            await self._check_repo(job)
            await self._take_lock(job)
        private = await asyncio.to_thread(self._private, job)
        work = self._work(job, tasks, private)
        job.waiting = len(work)
        job.synced_at = self._clock()
        if not work:
            return False
        if self._clock() - job.checked_at >= RECHECK_SECONDS:
            await self._check_repo(job)
            await self._check_lock(job)
        job.state.trim(set(tasks))
        moved = False
        for key in work[:ROUND_ITEMS]:
            entry = job.state.issues.setdefault(key, {"task_id": str(tasks[key].get("task_id") or "")})
            try:
                if await self._publish(job, key, tasks[key], entry, tasks, private):
                    moved = True
                    job.waiting -= 1
            except GhError as exc:
                if not exc.about_item:
                    raise
                if exc.status in (403, 404, 410):
                    # Is it this issue, or did we lose the whole repo?
                    await self._check_repo(job)
                if entry.get("number") and exc.status in (404, 410):
                    entry["gone"] = True  # deleted by someone; not made again
                else:
                    # Left alone until the task changes; the others go on.
                    entry["skip"] = self._wanted(tasks[key], key, entry, private)[1]
                await self._save(job)
        return moved and len(work) > ROUND_ITEMS

    def _private(self, job: Job) -> github_text.Private:
        """Everything this machine knows that must not be published."""
        rooms = {job.binding.connection.room}
        values: set[str] = set()
        rooms.update(conn.room for conn in self.daemon._connections())
        for conn in self.daemon._connections():
            for secret in (conn.owner_token, conn.invite_secret, conn.member_token):
                if secret:
                    values.add(secret)
        try:
            personal = config.personal_values()
        except (config.ConfigFileError, OSError, ValueError):
            personal = {}
        for name in ("room_keys", "owner_tokens", "invite_secrets", "member_tokens"):
            table = personal.get(name)
            for room, value in table.items() if isinstance(table, dict) else ():
                rooms.add(str(room))
                values.add(str(value))
        known = personal.get("rooms")
        for entry in known.values() if isinstance(known, dict) else ():
            if isinstance(entry, dict) and entry.get("room"):
                rooms.add(str(entry["room"]))
        return github_text.Private(
            root=job.binding.root or self.daemon._pending_root(job.binding),
            rooms=tuple(sorted(rooms)),
            secrets=tuple(sorted(values)),
            patterns=job.binding.redactor.patterns,
        )

    # --- what needs doing -----------------------------------------------------------------

    def _work(self, job: Job, tasks: Mapping[str, dict[str, Any]], private: github_text.Private) -> list[str]:
        """The keys of the tasks with something to publish or link, oldest first."""
        issues = job.state.issues
        out = []
        for key, task in tasks.items():
            entry = issues.get(key)
            if entry is None:
                entry = self._first_seen(job, key, task, tasks)
                if entry is None:
                    continue
                issues[key] = entry
            if entry.get("gone"):
                continue
            number = entry.get("number")
            if not number:
                if github_text.status_of(task) == "cancelled" and not entry.get("pending"):
                    del issues[key]  # never published, and now there is nothing to say
                elif entry.get("skip") != self._wanted(task, key, entry, private)[1]:
                    out.append(key)
                continue
            payload, digest = self._wanted(task, key, entry, private)
            changed = payload is not None and digest not in (entry.get("sent"), entry.get("skip"))
            unlinked = not task.get("issue") and self._clock() >= job.link_after.get(key, 0.0)
            if "own" not in entry or changed or unlinked:
                out.append(key)
        return out

    def _first_seen(
        self, job: Job, key: str, task: Mapping[str, Any], tasks: Mapping[str, Any]
    ) -> Optional[dict[str, Any]]:
        """The entry a task starts with, or None when it is not published:
        work that ended before the mirror saw it is history, not a plan."""
        entry: dict[str, Any] = {"task_id": str(task.get("task_id") or "")}
        number = imported_number(task, job.setting.repo)
        if number:
            return {**entry, "number": number, "own": False}
        linked = task.get("issue")
        if isinstance(linked, int) and linked > 0:
            for old, known in list(job.state.issues.items()):
                # The room lost its tasks and a member gave them back: same
                # issue, new creation time.
                if known.get("number") == linked and known.get("own") and old not in tasks:
                    return {**job.state.issues.pop(old), **entry, "sent": ""}
            return {**entry, "number": linked}
        return entry if github_text.status_of(task) in ("open", "claimed", "unlanded") else None

    def _wanted(
        self, task: Mapping[str, Any], key: str, entry: Mapping[str, Any], private: github_text.Private
    ) -> tuple[Optional[dict[str, Any]], str]:
        """What GitHub should say about task, and its digest. On an issue
        somebody else wrote that is a comment, once there is news."""
        if entry.get("own", True):
            payload = github_text.issue_payload(task, key, private)
        elif github_text.status_of(task) == "open" and not entry.get("comment"):
            return None, ""
        else:
            payload = {"body": github_text.comment_body(task, key)}
        return payload, _digest(payload)

    # --- publishing one task ----------------------------------------------------------------

    async def _publish(
        self,
        job: Job,
        key: str,
        task: Mapping[str, Any],
        entry: dict[str, Any],
        tasks: Mapping[str, Any],
        private: github_text.Private,
    ) -> bool:
        """Bring one task's issue up to date. False when it has to wait."""
        if not entry.get("number") and not await self._create(job, key, task, entry, tasks, private):
            return False
        if entry.get("number") and "own" not in entry:
            await self._identify(job, key, task, entry, tasks)
        if entry.get("gone") or not entry.get("number"):
            return True
        payload, digest = self._wanted(task, key, entry, private)
        if payload is not None and digest not in (entry.get("sent"), entry.get("skip")):
            if entry.get("own"):
                await self._write(job, "PATCH", f"issues/{entry['number']}", payload)
            elif not await self._comment(job, key, entry, payload):
                return False
            entry["sent"] = digest
            entry.pop("skip", None)
            await self._save(job)
        await self._link(job, key, task, entry)
        return True

    async def _create(
        self,
        job: Job,
        key: str,
        task: Mapping[str, Any],
        entry: dict[str, Any],
        tasks: Mapping[str, Any],
        private: github_text.Private,
    ) -> bool:
        """Find the task's issue or make it. False: too early to tell."""
        now = self._clock()
        pending = float(entry.get("pending") or 0)
        if now < job.settle_until or (pending and 0 <= now - pending < SETTLE_SECONDS):
            return False
        if pending or job.index is None or self._created(task) < job.index_since:
            await self._list_issues(
                job, min(self._created(t) for k, t in tasks.items() if not job.state.issues.get(k, {}).get("number"))
            )
        found = (job.index or {}).get(key)
        if found:
            entry.update(number=found, own=True, sent="")
            entry.pop("pending", None)
            await self._save(job)
            return True
        if github_text.status_of(task) == "cancelled":
            job.state.issues.pop(key, None)
            await self._save(job)
            return True
        await self._check_lock(job)
        payload = github_text.issue_payload(task, key, private)
        # On disk before the request leaves: from here on, only GitHub's list
        # can say whether the issue exists.
        entry["pending"] = self._clock()
        await self._save(job)
        try:
            made = await self._write(
                job, "POST", "issues", {"title": payload["title"], "body": payload["body"], "labels": [LABEL]}
            )
        except (GhError, Stopped) as exc:
            if isinstance(exc, Stopped) or exc.refused:
                entry.pop("pending", None)
                await self._save(job)
            raise
        number = made.get("number") if isinstance(made, dict) else None
        if not isinstance(number, int):
            raise GhError(0, "GitHub did not say which issue it made")
        entry.update(number=number, own=True, sent=_digest(payload) if payload["state"] == "open" else "")
        entry.pop("pending", None)
        await self._save(job)
        return True

    @staticmethod
    def _created(task: Mapping[str, Any]) -> float:
        return float(task.get("created_at") or 0)

    async def _list_issues(self, job: Job, oldest: float) -> None:
        """Index our labelled issues by marker. All of them or none: a list cut
        short could hide the very issue that is about to be made again."""
        job.index = None
        since = max(0.0, oldest - CLOCK_SLACK)
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(since))
        index: dict[str, int] = {}
        for page in range(1, MAX_PAGES + 1):
            rows = await self._read(
                job, f"issues?labels={LABEL}&state=all&since={stamp}&per_page={PAGE_SIZE}&page={page}"
            )
            if not isinstance(rows, list):
                raise GhError(0, "GitHub's list of issues could not be read")
            for row in rows:
                if not isinstance(row, dict) or "pull_request" in row:
                    continue
                number = row.get("number")
                if not isinstance(number, int):
                    continue
                key = github_text.marked_key(row.get("body"))
                if key:
                    # The oldest wins, so everyone picks the same one.
                    index[key] = min(index.get(key, number), number)
            if len(rows) < PAGE_SIZE:
                job.index, job.index_since = index, oldest
                return
        raise Stopped(
            f"there are too many `{LABEL}` issues to check which tasks already have one, so none are created",
            pause=RECHECK_SECONDS,
        )

    async def _identify(
        self, job: Job, key: str, task: Mapping[str, Any], entry: dict[str, Any], tasks: Mapping[str, Any]
    ) -> None:
        """Whether an issue a task was linked to is one we made. Any member can
        link any number, so an issue without our label and marker is somebody
        else's: it gets a comment, never an edit."""
        try:
            issue = await self._read(job, f"issues/{int(entry['number'])}")
        except GhError as exc:
            if exc.status not in (404, 410):
                raise
            issue = None
        if not isinstance(issue, dict) or "pull_request" in issue:
            entry["gone"] = True
        else:
            labels = [label.get("name") for label in issue.get("labels") or [] if isinstance(label, dict)]
            marked = github_text.marked_key(issue.get("body"))
            entry["own"] = LABEL in labels and bool(marked) and (marked == key or marked not in tasks)
            if not entry["own"] and not task.get("repo_id"):
                # A task of the whole room: the number may be another repo's.
                entry["gone"] = True
        await self._save(job)

    async def _comment(self, job: Job, key: str, entry: dict[str, Any], payload: Mapping[str, Any]) -> bool:
        """The one status comment on somebody else's issue, edited in place
        and made with the same care as an issue. False: too early to tell."""
        if not entry.get("comment"):
            pending = float(entry.get("comment_pending") or 0)
            if pending and 0 <= self._clock() - pending < SETTLE_SECONDS:
                return False
            entry["comment"] = await self._find_comment(job, int(entry["number"]), key)
        if entry.get("comment"):
            entry.pop("comment_pending", None)
            await self._write(job, "PATCH", f"issues/comments/{int(entry['comment'])}", payload)
            return True
        await self._check_lock(job)
        entry["comment_pending"] = self._clock()
        await self._save(job)
        try:
            made = await self._write(job, "POST", f"issues/{int(entry['number'])}/comments", payload)
        except (GhError, Stopped) as exc:
            if isinstance(exc, Stopped) or exc.refused:
                entry.pop("comment_pending", None)
                await self._save(job)
            raise
        if not isinstance(made, dict) or not isinstance(made.get("id"), int):
            raise GhError(0, "GitHub did not say which comment it made")
        entry["comment"] = made["id"]
        entry.pop("comment_pending", None)
        return True

    async def _find_comment(self, job: Job, number: int, key: str) -> int:
        """Our own comment for key on issue number, or 0. By author too: anyone
        may comment, and may copy the marker."""
        marker = github_text.comment_marker(key)
        for page in range(1, MAX_COMMENT_PAGES + 1):
            rows = await self._read(job, f"issues/{number}/comments?per_page={PAGE_SIZE}&page={page}")
            if not isinstance(rows, list):
                raise GhError(0, "GitHub's list of comments could not be read")
            for row in rows:
                author = row.get("user") if isinstance(row, dict) else None
                if (
                    isinstance(author, dict)
                    and str(author.get("login") or "").lower() == job.login.lower()
                    and str(row.get("body") or "").startswith(marker)
                    and isinstance(row.get("id"), int)
                ):
                    return row["id"]
            if len(rows) < PAGE_SIZE:
                return 0
        full = GhError(422, "that issue has too many comments to look through")
        full.on_item = True
        raise full

    async def _link(self, job: Job, key: str, task: Mapping[str, Any], entry: Mapping[str, Any]) -> None:
        """Tell the room which issue is the task's. A refusal is not an error:
        the number is on disk, and the room hears it later."""
        if task.get("issue") or self._clock() < job.link_after.get(key, 0.0):
            return
        self._still_on(job)
        await job.binding.connection.task_request(
            "link", job.repo_id, task_id=str(task.get("task_id") or ""), issue=int(entry["number"])
        )
        # Also after a yes: a relay that does not keep the number must not be
        # asked again and again.
        job.link_after[key] = self._clock() + LINK_RETRY_SECONDS

    # --- the repo and the lock -----------------------------------------------------------------

    async def _check_repo(self, job: Job) -> None:
        """Still the repo the person agreed to, and no more public than then."""
        data = await self._read(job, "")
        data = data if isinstance(data, dict) else {}
        if data.get("id") != job.setting.repo_number:
            raise Stopped(
                f"{job.setting.repo} is not the repo the mirror was turned on for; turn it on again",
                pause=RECHECK_SECONDS,
            )
        visibility = visibility_of(data)
        if VISIBILITIES.index(visibility) > VISIBILITIES.index(job.setting.visibility):
            raise Stopped(
                f"{job.setting.repo} is {visibility} now and was {job.setting.visibility} when the mirror "
                "was turned on; turn it on again if its tasks may be read there",
                pause=RECHECK_SECONDS,
            )
        problem = cannot_mirror(data)
        if problem:
            raise Stopped(problem, pause=RECHECK_SECONDS)
        if not job.login:
            job.login = await asyncio.to_thread(self._login, job.setting.host)
        job.checked_at = self._clock()

    def _login(self, host: str) -> str:
        user = self.gh.api(host, "GET", "user")
        login = str(user.get("login") or "") if isinstance(user, dict) else ""
        if not _LOGIN.match(login):
            raise GhError(0, "GitHub did not say who gh is signed in as")
        return login

    async def _lock_label(self, job: Job) -> Optional[tuple[str, str]]:
        """(owner id, login) of whoever mirrors this repo, or None: nobody."""
        try:
            label = await self._read(job, f"labels/{LOCK_LABEL}")
        except GhError as exc:
            if exc.status == 404:
                return None
            raise
        return lock_holder(label)

    def _held_by(self, login: str) -> Stopped:
        who = f"{login}'s" if login else "another"
        return Stopped(
            f"{who} machine already mirrors this repo (label `{LOCK_LABEL}`). If it no longer does, run "
            "`hivelane github mirror on --take-over`",
            held=True,
            pause=RECHECK_SECONDS,
        )

    async def _take_lock(self, job: Job) -> None:
        holder = await self._lock_label(job)
        if holder is None:
            # The id must outlive a crash, or this machine would lock itself out.
            await self._save(job)
            try:
                await self._write(
                    job,
                    "POST",
                    "labels",
                    {
                        "name": LOCK_LABEL,
                        "color": "ededed",
                        "description": f"Hivelane mirror {job.state.owner} run by {job.login}"[:100],
                    },
                )
            except GhError as exc:
                if exc.status != 422:
                    raise
            # Read it back either way: two machines may have asked at once,
            # and only GitHub knows who was first.
            holder = await self._lock_label(job)
        if holder is None or holder[0] != job.state.owner:
            raise self._held_by(holder[1] if holder else "")
        job.holds_lock, job.index = True, None

    async def _check_lock(self, job: Job) -> None:
        """Still ours? Asked right before an issue is made."""
        holder = await self._lock_label(job)
        if holder is None:
            job.holds_lock = False
            raise Stopped(f"the `{LOCK_LABEL}` label is gone from the repo; claiming it again")
        if holder[0] != job.state.owner:
            raise self._held_by(holder[1])

    # --- calls ----------------------------------------------------------------------------------

    async def _read(self, job: Job, path: str) -> Any:
        url = f"repos/{job.setting.slug}" + (f"/{path}" if path else "")
        return await asyncio.to_thread(self.gh.api, job.setting.host, "GET", url)

    async def _write(self, job: Job, method: str, path: str, body: Optional[Mapping[str, Any]] = None) -> Any:
        async with self._writing:
            now = self._clock()
            while self._writes and now - self._writes[0] > 3600:
                self._writes.popleft()
            if len(self._writes) >= MAX_WRITES_PER_HOUR:
                raise GhError(
                    429,
                    "many changes at once; the rest follows within the hour",
                    retry_after=self._writes[0] + 3600 - now,
                    limited=True,
                )
            wait = self._last_write + WRITE_GAP_SECONDS - now
            if 0 < wait <= WRITE_GAP_SECONDS:
                await self._sleep(wait)
            self._still_on(job)
            self._last_write = self._clock()
            self._writes.append(self._last_write)
            try:
                return await asyncio.to_thread(
                    self.gh.api, job.setting.host, method, f"repos/{job.setting.slug}/{path}", body
                )
            except GhError as exc:
                exc.on_item = path.startswith("issues")
                raise

    async def _save(self, job: Job) -> None:
        await asyncio.to_thread(job.state.save)

    # --- POST /github -----------------------------------------------------------------------------

    async def op(self, body: dict[str, Any]) -> dict[str, Any]:
        """One operation: body is the request's JSON, with `cwd` and `op`.

        check: what turning it on here would mean (reads GitHub only);
        status; sync: publish now, with take_over also from another machine;
        off: let go of the repo, once the CLI has removed the choice."""
        action = str(body.get("op") or "")
        binding = await self.daemon.binding_for(str(body.get("cwd") or ""))
        if binding is None:
            return {"ok": False, "reason": "uncoordinated"}
        repo_id = await binding.connection.repo_id_for_cwd(str(body.get("cwd") or ""), binding)
        if not repo_id:
            return {"ok": False, "reason": "no_remote"}
        if action == "check":
            return await self._op_check(binding, repo_id)
        if action == "status":
            return await self._op_status(binding, repo_id)
        if action == "sync":
            return await self._op_sync(binding, repo_id, bool(body.get("take_over")))
        if action == "off":
            return await self._op_off(repo_id)
        return {"ok": False, "reason": "invalid"}

    async def _op_check(self, binding: "RepoBinding", repo_id: str) -> dict[str, Any]:
        if self._encrypted(binding):
            return {"ok": False, "reason": "encrypted"}
        root = await asyncio.to_thread(self.daemon._pending_root, binding)
        if root is None:
            return {"ok": False, "reason": "no_remote"}

        def ask() -> dict[str, Any]:
            repo = self.gh.repo_of(str(root))
            host, slug = repo.split("/", 1)
            data = self.gh.api(host, "GET", f"repos/{slug}")
            data = data if isinstance(data, dict) else {}
            problem = cannot_mirror(data)
            if problem or not isinstance(data.get("id"), int):
                return {"ok": False, "reason": "github", "detail": problem or "GitHub did not describe the repo"}
            try:
                holder = lock_holder(self.gh.api(host, "GET", f"repos/{slug}/labels/{LOCK_LABEL}"))
            except GhError as exc:
                if exc.status != 404:
                    raise
                holder = None
            other = holder is not None and holder[0] != State.load(repo_id).owner
            return {
                "ok": True,
                "repo": repo,
                "id": data["id"],
                "visibility": visibility_of(data),
                "login": self._login(host),
                "held": other,
                "holder": holder[1] if other and holder else "",
            }

        try:
            answer = await asyncio.to_thread(ask)
        except GhError as exc:
            return {"ok": False, "reason": "github", "detail": exc.detail}
        conn = binding.connection
        return {**answer, "key": setting_key(conn.server, conn.room, repo_id)}

    async def _op_status(self, binding: "RepoBinding", repo_id: str) -> dict[str, Any]:
        job = await self._job_for(binding, repo_id)
        if job is None:
            return {"ok": True, "on": False, "encrypted": self._encrypted(binding)}
        return self._report(job)

    def _report(self, job: Job) -> dict[str, Any]:
        entries = [e for e in job.state.issues.values() if e.get("number") and not e.get("gone")]
        return {
            "ok": True,
            "on": True,
            "repo": job.setting.repo,
            "visibility": job.setting.visibility,
            "mirrored": sum(1 for e in entries if e.get("own")),
            "imported": sum(1 for e in entries if e.get("own") is False),
            "waiting": job.waiting,
            "problem": job.problem,
            "held": job.held,
            "retry_in": max(0, round(job.paused_until - self._clock())),
            "synced_at": job.synced_at,
        }

    async def _op_sync(self, binding: "RepoBinding", repo_id: str, take_over: bool) -> dict[str, Any]:
        job = await self._job_for(binding, repo_id)
        if job is None:
            return {"ok": False, "reason": "off"}

        async def work() -> None:
            if take_over:
                async with job.guard:
                    await self._take_over(job)
            if not job.limited:
                job.paused_until = 0.0
            while await self.round(job):
                pass

        # The answer does not wait for a long list; the work goes on.
        running = asyncio.create_task(work(), name="github-mirror-sync")
        self._keep(running)
        await asyncio.wait({running}, timeout=SYNC_WAIT_SECONDS)
        return {**self._report(job), "running": not running.done()}

    def _keep(self, task: "asyncio.Task[None]") -> None:
        def ended(done: "asyncio.Task[None]") -> None:
            if not done.cancelled() and done.exception() is not None:
                print(f"hivelane: GitHub mirror failed ({done.exception()!r})", file=sys.stderr)

        task.add_done_callback(ended)

    async def _take_over(self, job: Job) -> None:
        """Take the lock from another machine. Whatever that machine had in
        flight ends within GH_TIMEOUT, and it reads the lock before the next."""
        try:
            self._still_on(job)
            await self._check_repo(job)
            holder = await self._lock_label(job)
            if holder is not None and holder[0] != job.state.owner:
                try:
                    await self._write(job, "DELETE", f"labels/{LOCK_LABEL}")
                except GhError as exc:
                    if exc.status != 404:
                        raise
                job.settle_until = self._clock() + SETTLE_SECONDS
            await self._take_lock(job)
        except (GhError, Stopped):
            job.holds_lock = False  # the round that follows reports why

    async def _op_off(self, repo_id: str) -> dict[str, Any]:
        """Give the lock back. The choice itself is the CLI's to remove, and
        while it is there this does nothing."""
        if any(key.rsplit("|", 1)[1] == repo_id for key in self.settings.table()):
            return {"ok": False, "reason": "still_on"}
        jobs = [job for job in self._jobs.values() if job.repo_id == repo_id]
        for job in jobs:
            async with job.guard:  # let a request in flight finish
                self._jobs.pop(job.key, None)
                job.single.release()
        state = await asyncio.to_thread(State.load, repo_id)
        if not _REPO.match(state.repo):
            return {"ok": True, "released": False}
        host, slug = state.repo.split("/", 1)

        def release() -> bool:
            path = f"repos/{slug}/labels/{LOCK_LABEL}"
            try:
                holder = lock_holder(self.gh.api(host, "GET", path))
                if holder is None or holder[0] != state.owner:
                    return False
                self.gh.api(host, "DELETE", path)
            except GhError as exc:
                if exc.status == 404:
                    return False
                raise
            return True

        try:
            return {"ok": True, "released": await asyncio.to_thread(release)}
        except GhError as exc:
            return {"ok": True, "released": False, "detail": exc.detail}


# How long `sync` waits for the work before answering that it goes on.
SYNC_WAIT_SECONDS = 40.0


def visibility_of(repo: Mapping[str, Any]) -> str:
    """The repo's visibility; anything unclear counts as public."""
    visibility = str(repo.get("visibility") or "").lower()
    if visibility in VISIBILITIES:
        return visibility
    return "private" if repo.get("private") is True else "public"


def cannot_mirror(repo: Mapping[str, Any]) -> str:
    """Why issues cannot be mirrored to repo, or ""."""
    name = str(repo.get("full_name") or "this repo")
    rights = repo.get("permissions")
    if repo.get("archived"):
        return f"{name} is archived"
    if not repo.get("has_issues"):
        return f"issues are turned off in {name}"
    if not (isinstance(rights, dict) and rights.get("push")):
        return f"this GitHub login needs write access to {name} to label issues"
    return ""


def lock_holder(label: Any) -> tuple[str, str]:
    """(owner id, login) from the lock label; ("", "") when it does not say,
    which is still somebody."""
    description = str(label.get("description") or "") if isinstance(label, dict) else ""
    match = _LOCK_OWNER.match(description)
    if match is None:
        return "", ""
    login = match.group(2) or ""
    return match.group(1), login if _LOGIN.match(login) else ""
