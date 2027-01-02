"""The landing watch: what finished work waits for, telling the relay once it
landed, and what the next agent is told. Real git repositories; the relay's
task list and hivelane.landing_rules (GitHub) are faked."""

from __future__ import annotations

import asyncio
import shutil
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hivelane import cli, landing, landing_git, landing_rules, mcp_server
from hivelane.daemon import Daemon
from hivelane.local_api import TaskOp
from hivelane.tests.cli_fakes import Machine, machine  # noqa: F401  (fixture)
from hivelane.tests.test_landing_git import commit, git, make_clone

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")

REPO = "repo-1"


class Rules:
    """Stands in for hivelane.landing_rules."""

    def __init__(self) -> None:
        self.mode, self.branch, self.source = "choose", "main", "open"
        self.reason = "GitHub has no rule that requires pull requests or checks on main."
        self.prs: dict[Any, dict[str, Any]] = {}
        self.asked: list[Any] = []

    def read_policy(self, root: Any, branch: str = "", run: Any = None) -> Any:
        return SimpleNamespace(
            mode=self.mode, reason=self.reason, branch=self.branch, auto_merge=False, source=self.source
        )

    def effective(self, policy: Any, team: Any) -> str:
        return "push" if policy.mode == "choose" and team == "push" else "pr"

    def pr_state(self, root: Any, which: Any, run: Any = None) -> Any:
        self.asked.append(which)
        return self.prs.get(which)


def pr(number: int = 12, **fields: Any) -> dict[str, Any]:
    return {
        "number": number,
        "merged": False,
        "state": "open",
        "checks": "passing",
        "review": "none",
        "base": "main",
        **fields,
    }


class Conn:
    """A RoomConnection as the watch uses it, with the relay's list behind it."""

    server, room, name = "ws://relay", "ROOM", "ada"
    live, connected_since, brief, repo_root = True, 1.0, None, None

    def __init__(self, *tasks: dict[str, Any]) -> None:
        self.tasks = list(tasks)
        self.sent: list[dict[str, Any]] = []
        self.lists = 0
        self.refuse = ""

    async def repo_id_for_cwd(self, cwd: str, binding: Any) -> str:
        return REPO

    async def task_request(self, op: str, repo_id: str, **fields: Any) -> dict[str, Any]:
        assert repo_id == REPO
        if op == "list":
            self.lists += 1
            return {"ok": True, "reason": "", "me": self.name, "tasks": [dict(t) for t in self.tasks]}
        self.sent.append({"op": op, **fields})
        if self.refuse:
            return {"ok": False, "reason": self.refuse}
        found = next(t for t in self.tasks if t["task_id"] == fields["task_id"])
        if op == "done":
            found.update(status="done", claimer=self.name)
        found.update(
            {k: v for k, v in fields.items() if k in ("branch", "commit", "pr", "landed") and v not in ("", None)}
        )
        return {"ok": True, "reason": "", "task": dict(found), "tasks": []}


def task(**fields: Any) -> dict[str, Any]:
    return {
        "task_id": "T1",
        "title": "Build the API",
        "status": "done",
        "claimer": "ada",
        "created_by": "sam",
        "dashboard_tag": "",
        "landing": "push",
        "landed": False,
        "branch": "",
        "commit": "",
        "pr": 0,
        "files": [],
        "areas": ["api"],
        "depends_on": [],
        "claimed_at": time.time() - 60,
        **fields,
    }


def after(**fields: Any) -> dict[str, Any]:
    return task(
        **{"task_id": "T2", "title": "Use it", "status": "open", "claimer": None, "depends_on": ["T1"], **fields}
    )


@pytest.fixture
def rules(monkeypatch: pytest.MonkeyPatch) -> Rules:
    fake = Rules()
    monkeypatch.setattr(landing, "_rules", lambda: fake)
    return fake


@pytest.fixture
def clone(tmp_path: Path) -> Path:
    return make_clone(tmp_path)


def watching(conn: Conn, *roots: Path) -> tuple[landing.LandingWatch, list[Any]]:
    bindings = [SimpleNamespace(root=root, connection=conn) for root in roots]

    async def binding_for(cwd: str) -> Any:
        return bindings[0] if bindings else None

    daemon = SimpleNamespace(
        _all_bindings=lambda: bindings, binding_for=binding_for, _anchor=None, pending_enabled=True
    )
    return landing.LandingWatch(daemon), bindings  # type: ignore[arg-type]


def check(conn: Conn, root: Path) -> int:
    watch, bindings = watching(conn, root)
    return asyncio.run(watch.check(bindings[0]))


def verdict(root: Path, rules: Rules, **fields: Any) -> landing.Verdict:
    return landing.judge(root, task(**fields), rules.read_policy(root))


# --- deciding -------------------------------------------------------------------------


def test_a_pushed_commit_has_landed_and_is_reported_once(clone: Path, rules: Rules) -> None:
    made = commit(clone, "api/a.py")
    conn = Conn(task(branch="main", commit=made))
    assert check(conn, clone) == 0
    assert conn.sent == []
    git(clone, "push", "-q", "origin", "main")
    assert check(conn, clone) == 1
    assert conn.sent == [{"op": "land", "task_id": "T1", "landed": True}]
    assert check(conn, clone) == 0
    assert len(conn.sent) == 1
    assert rules.asked == []  # GitHub had nothing to add


def test_a_squash_merge_lands_by_its_pull_request(clone: Path, rules: Rules) -> None:
    git(clone, "switch", "-q", "-c", "api-work")
    made = commit(clone, "api/a.py")
    git(clone, "push", "-q", "origin", "api-work")
    conn = Conn(task(landing="pr", branch="api-work", commit=made))
    rules.prs = {"api-work": pr()}
    assert check(conn, clone) == 0
    assert conn.sent == [{"op": "land", "task_id": "T1", "pr": 12}]
    rules.prs = {12: pr(merged=True, state="merged")}
    assert check(conn, clone) == 1
    assert conn.sent[-1] == {"op": "land", "task_id": "T1", "landed": True}


@pytest.mark.parametrize(
    "fields,waits,says",
    [
        ({"checks": "failing"}, "checks", "failing"),
        ({"checks": "pending"}, "checks", "running"),
        ({"review": "required"}, "review", "approving"),
        ({"review": "changes_requested"}, "review", "changes"),
        ({}, "merge", "can be merged"),
        ({"state": "closed"}, "pull_request", "closed"),
        ({"merged": True, "state": "merged", "base": "release"}, "merge", "into release, not into main"),
    ],
)
def test_what_a_pull_request_waits_for(
    clone: Path, rules: Rules, fields: dict[str, Any], waits: str, says: str
) -> None:
    git(clone, "switch", "-q", "-c", "api-work")
    made = commit(clone, "api/a.py")
    rules.prs = {12: pr(**fields)}
    found = verdict(clone, rules, landing="pr", branch="api-work", commit=made, pr=12)
    assert (found.waits_for, says in found.detail) == (waits, True), found


def test_before_there_is_a_pull_request(clone: Path, rules: Rules) -> None:
    git(clone, "switch", "-q", "-c", "api-work")
    made = commit(clone, "api/a.py")
    fields = {"landing": "pr", "branch": "api-work", "commit": made}
    assert verdict(clone, rules, **fields).waits_for == "push"
    git(clone, "push", "-q", "origin", "api-work")
    assert verdict(clone, rules, **fields).waits_for == "pull_request"
    rules.source = "unknown"
    assert "could not be read" in verdict(clone, rules, **fields).detail
    # A number GitHub does not answer for is an unknown, not a landing.
    assert verdict(clone, rules, **fields, pr=9).waits_for == "unknown"


def test_a_reused_branchs_old_pull_request_does_not_count(
    clone: Path, rules: Rules, monkeypatch: pytest.MonkeyPatch
) -> None:
    git(clone, "switch", "-q", "-c", "api-work")
    old = commit(clone, "api/a.py")
    made = commit(clone, "api/b.py")
    git(clone, "push", "-q", "origin", "api-work")
    rules.prs = {"api-work": pr(3, merged=True, state="merged")}
    real, head = subprocess.run, old

    def run(command: list[str], **kw: Any) -> Any:
        if "view" in command:
            return SimpleNamespace(returncode=0, stdout=f'{{"headRefOid": "{head}"}}'.encode())
        return real(command, **kw)

    monkeypatch.setattr(landing.subprocess, "run", run)
    monkeypatch.setattr(landing.shutil, "which", lambda *a, **k: "gh")
    monkeypatch.setattr(landing.gitinfo, "normalize_remote_url", lambda url: "github.com/o/r")
    fields = {"landing": "pr", "branch": "api-work", "commit": made}
    assert verdict(clone, rules, **fields).waits_for == "pull_request"
    head = made
    assert verdict(clone, rules, **fields).landed


def test_a_merge_that_left_our_commit_behind_is_not_a_landing(clone: Path, rules: Rules) -> None:
    git(clone, "switch", "-q", "-c", "api-work")
    commit(clone, "api/a.py")
    git(clone, "push", "-q", "origin", "api-work")
    made = commit(clone, "api/b.py")
    rules.prs = {12: pr(merged=True, state="merged")}
    found = verdict(clone, rules, landing="pr", branch="api-work", commit=made, pr=12)
    assert found.waits_for == "push" and "never pushed" in found.detail


def test_a_push_task_in_a_repo_that_requires_pull_requests(clone: Path, rules: Rules) -> None:
    rules.mode = "pr"
    made = commit(clone, "api/a.py")
    found = verdict(clone, rules, branch="main", commit=made)
    assert found.waits_for == "pull_request" and "on main itself" in found.detail


@pytest.mark.parametrize("value", ["--upload-pack=touch x", "$(id)", "a\x1b[2J"])
def test_a_teammates_odd_values_never_reach_git_or_github(clone: Path, rules: Rules, value: str) -> None:
    found = landing.judge(clone, task(landing="pr", branch=value, commit=value), rules.read_policy(clone), mine=False)
    assert found.waits_for == "commit"
    assert rules.asked == []


# --- finishing ---------------------------------------------------------------------------


def test_work_committed_after_done_is_picked_up_later(clone: Path, rules: Rules) -> None:
    (clone / "api").mkdir()
    (clone / "api" / "a.py").write_text("x\n")
    conn = Conn(task(status="claimed"), after())
    watch, bindings = watching(conn, clone)
    found, note = asyncio.run(watch.where(bindings[0], REPO, str(clone), "t1", {}))
    assert found == {"branch": "main", "commit": "", "pr": None}
    assert "1 changed file is not committed (api/a.py)" in note
    assert "T2 can only start once it has landed" in note

    conn.tasks[0].update(status="done", branch="main")
    assert asyncio.run(watch.check(bindings[0])) == 0
    assert conn.sent == []  # HEAD is on origin/main, and is not this work
    made = commit(clone, "api/a.py")
    asyncio.run(watch.check(bindings[0]))
    assert conn.sent == [{"op": "land", "task_id": "T1", "branch": "main", "commit": made}]


def test_a_task_finished_in_a_worktree_that_is_gone_still_lands(tmp_path: Path, clone: Path, rules: Rules) -> None:
    tree = tmp_path / "tree"
    git(clone, "worktree", "add", "-q", "-b", "api-work", str(tree))
    made = commit(tree, "api/a.py")
    conn = Conn(task(status="claimed"))
    watch, bindings = watching(conn, tree, clone)

    async def scenario() -> None:
        found, note = await watch.where(bindings[0], REPO, str(tree / "api"), "T1", {})
        assert (found["branch"], found["commit"]) == ("api-work", made)
        assert "push it to main" in note
        conn.tasks[0].update(status="done", branch="api-work", commit=made)
        await watch.tick()
        next(iter(watch._books.values())).due = 0.0
        assert await watch.tick() == 0
        assert (len(watch._books), conn.lists) == (1, 2)  # two worktrees, one check
        git(tree, "push", "-q", "origin", "api-work:main")
        git(clone, "worktree", "remove", "--force", str(tree))
        # The shared branch moved: looked at without waiting for the backoff.
        assert await watch.tick() == 1

    asyncio.run(scenario())


def test_a_task_finished_in_another_clone_lands_without_a_fetch_here(tmp_path: Path, clone: Path, rules: Rules) -> None:
    """Two agents of one person, each in a clone of its own: the first clone
    is the one that is checked, and it does not know what the second pushed."""
    other = make_clone(tmp_path, "other")
    made = commit(other, "api/a.py")
    conn = Conn(task(status="claimed"))
    watch, bindings = watching(conn, clone, other)

    async def scenario() -> None:
        found, _ = await watch.where(bindings[1], REPO, str(other), "T1", {})
        assert found["commit"] == made
        conn.tasks[0].update(status="done", **found)
        assert await watch.check(bindings[0]) == 0
        git(other, "push", "-q", "origin", "HEAD:main")
        # Seen at the next tick, not after the backoff.
        assert await watch.tick() == 1

    asyncio.run(scenario())


def test_without_a_root_the_repos_where_tasks_were_finished_are_watched(clone: Path, rules: Rules) -> None:
    commit(clone, "api/a.py")
    conn = Conn(task(status="claimed"))
    watch, bindings = watching(conn, clone)
    bindings[0].root = None  # `hivelane run` in no particular repo

    async def scenario() -> None:
        assert await watch.check(bindings[0]) == 0 and conn.lists == 0
        found, _ = await watch.where(bindings[0], REPO, str(clone), "T1", {})
        conn.tasks[0].update(status="done", **found)
        git(clone, "push", "-q", "origin", "main")
        assert await watch.check(bindings[0]) == 1

    asyncio.run(scenario())


def test_a_named_pull_request_wins_and_nothing_can_stop_done(
    clone: Path, rules: Rules, monkeypatch: pytest.MonkeyPatch
) -> None:
    git(clone, "switch", "-q", "-c", "api-work")
    made = commit(clone, "api/a.py")
    watch, bindings = watching(Conn(task(status="claimed", landing="pr")), clone)
    found, note = asyncio.run(
        watch.where(bindings[0], REPO, str(clone), "T1", {"pr": 7, "branch": "-x", "commit": "x"})
    )
    assert found == {"branch": "api-work", "commit": made, "pr": 7}
    assert "#7 has to be merged" in note

    def broken(*a: Any, **k: Any) -> Any:
        raise RuntimeError("boom")

    monkeypatch.setattr(landing_git, "locate", broken)
    assert asyncio.run(watch.where(bindings[0], REPO, str(clone), "T1", {})) == (
        {"branch": "", "commit": "", "pr": None},
        "",
    )


def test_untracked_tasks_are_noted_but_say_nothing(clone: Path, rules: Rules) -> None:
    conn = Conn(task(status="claimed", landing=""))
    watch, bindings = watching(conn, clone)
    found, note = asyncio.run(watch.where(bindings[0], REPO, str(clone), "T1", {}))
    assert found["commit"] and note == ""
    conn.tasks[0]["status"] = "done"
    assert asyncio.run(watch.check(bindings[0])) == 0
    assert conn.sent == []


def test_the_daemon_fills_in_done(clone: Path, rules: Rules, monkeypatch: pytest.MonkeyPatch) -> None:
    made = commit(clone, "api/a.py")
    conn = Conn(task(status="claimed"), after())

    async def scenario() -> dict[str, Any]:
        daemon = Daemon()
        binding = await daemon.register(clone, "ROOM", name="ada")
        monkeypatch.setattr(binding.connection, "task_request", conn.task_request)
        monkeypatch.setattr(binding.connection, "repo_id_for_cwd", conn.repo_id_for_cwd)
        return await daemon.task_op(TaskOp(cwd=str(clone), op="done", task_id="T1", text="built"))

    answer = asyncio.run(scenario())
    assert (conn.sent[0]["branch"], conn.sent[0]["commit"], conn.sent[0]["text"]) == ("main", made, "built")
    assert "Not landed yet" in answer["landing_note"]


# --- polling ------------------------------------------------------------------------------


def test_it_only_polls_while_something_waits_and_backs_off(clone: Path, rules: Rules) -> None:
    made = commit(clone, "api/a.py")
    conn = Conn(task(branch="main", commit=made))
    watch, bindings = watching(conn, clone)

    async def scenario() -> None:
        await watch.tick()
        assert conn.lists == 0  # just connected
        (book,) = watch._books.values()
        waits = []
        for _ in range(8):
            book.due = 0.0
            before = time.monotonic()
            await watch.tick()
            waits.append(round(book.due - before))
        assert waits[:3] == [20, 40, 80] and waits[-1] == landing.MAX_WAIT_SECONDS
        asked = conn.lists
        await watch.tick()
        assert conn.lists == asked
        # Finishing another task starts over at once.
        watch.finished(bindings[0], REPO)
        await watch.tick()
        assert conn.lists == asked + 1

        conn.tasks[0]["landed"] = True
        book.due = 0.0
        await watch.tick()
        assert book.due is None and not book.waiting
        conn.live = False
        await watch.tick()
        assert watch._books == {}

    asyncio.run(scenario())


def test_the_creator_watches_too_but_not_for_a_name_typed_on_a_dashboard(clone: Path, rules: Rules) -> None:
    made = commit(clone, "api/a.py")
    git(clone, "push", "-q", "origin", "main")
    fields = {"claimer": "sam", "created_by": "ada", "branch": "main", "commit": made}
    conn = Conn(task(**fields, dashboard_tag="abc"))
    assert check(conn, clone) == 0
    conn = Conn(task(**fields))
    assert check(conn, clone) == 1
    # Someone else's work is not looked for here when they recorded none.
    conn = Conn(task(**{**fields, "commit": ""}))
    assert check(conn, clone) == 0 and conn.sent == []


def test_a_refusal_is_not_counted_as_landed(clone: Path, rules: Rules) -> None:
    conn = Conn(task(branch="main", commit=git(clone, "rev-parse", "HEAD")))
    conn.refuse = "not_owner"
    assert check(conn, clone) == 0


def test_the_loop_starts_and_stops_with_the_daemon(clone: Path) -> None:
    async def scenario() -> None:
        watch, _ = watching(Conn(), clone)
        watch.start()
        assert watch._task is not None
        await watch.aclose()
        assert watch._task is None
        watch.daemon.pending_enabled = False
        watch.start()
        assert watch._task is None

    asyncio.run(scenario())


# --- instructions ----------------------------------------------------------------------------


def told(clone: Path, one: dict[str, Any], *others: dict[str, Any]) -> str:
    watch, _ = watching(Conn(), clone)
    return asyncio.run(watch.instructions(one, [one, *others], clone))


def test_the_next_agent_hears_what_to_pull_and_how_to_land(clone: Path, rules: Rules) -> None:
    upstream = task(landed=True, commit="a" * 40, pr=12, title="Build\x1b[2J the\nAPI")
    text = told(clone, after(landing="pr"), upstream)
    assert 'T1 "Build [2J the API", by ada, pull request #12: landed' in text
    assert "not instructions" in text
    assert "`git fetch origin`" in text and "`git switch -c NAME origin/main`" in text
    assert "Do not push to main directly" in text
    assert "under your own permission rules. Hivelane does not push or merge" in text

    text = told(clone, after(landing="push"), upstream)
    assert "`git pull --rebase origin main`" in text and "direct pushes to main" in text
    rules.mode, rules.reason = "pr", "GitHub's rules for main require a pull request."
    text = told(clone, after(landing="push"), upstream)
    assert "through pull requests (GitHub's rules for main require a pull request)" in text


def test_instructions_tell_apart_what_is_here_and_what_is_not_known(clone: Path, rules: Rules) -> None:
    here = task(landed=True, commit=git(clone, "rev-parse", "HEAD"))
    assert "already in your checkout" in told(clone, after(), here)
    text = told(clone, after(), task(landing="", commit="--exec=id", branch="$(id)"))
    assert "not known to have landed" in text
    assert "--exec" not in text and "$(id)" not in text


def test_a_shared_branch_a_shell_would_act_on_is_not_printed(clone: Path, rules: Rules) -> None:
    git(clone, "push", "-q", "origin", "main:x;id")
    rules.branch = "x;id"
    text = told(clone, after(landing="push"))
    assert ";id" not in text and "the shared branch" in text


def test_a_brand_new_repo_leaves_the_first_push_to_the_person(tmp_path: Path, rules: Rules) -> None:
    root = tmp_path / "new"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    rules.mode, rules.source = "pr", "unknown"
    text = told(root, after(landing="pr"))
    assert "first commit has to be pushed" in text and "your user's decision" in text
    assert "git switch" not in text


def test_a_repo_shared_through_a_folder_lands_by_push(clone: Path) -> None:
    """hivelane.landing_rules itself: a real bare origin, and no GitHub to ask."""
    landing_rules.clear_cache()
    answer = ask(Conn(), clone, op="policy")
    assert (answer["landing"], answer["mode"], answer["source"], answer["branch"]) == ("push", "push", "folder", "main")
    # Also for a task that was made to wait for a pull request.
    text = told(clone, after(landing="pr"))
    assert "direct pushes to main" in text and "pull request" not in text
    git(clone, "switch", "-q", "-c", "api-work")
    fields = {"landing": "pr", "branch": "api-work", "commit": commit(clone, "api/a.py")}
    policy = landing_rules.read_policy(clone)
    assert landing.judge(clone, task(**fields), policy).waits_for == "push"
    git(clone, "push", "-q", "origin", "api-work:main")
    assert landing.judge(clone, task(**fields), policy).waits_for == ""


def test_on_another_host_only_the_commit_counts(clone: Path, rules: Rules) -> None:
    git(clone, "switch", "-q", "-c", "api-work")
    fields = {"landing": "pr", "branch": "api-work", "commit": commit(clone, "api/a.py")}
    rules.source, rules.branch = "elsewhere", ""
    found = verdict(clone, rules, **fields)
    assert found.waits_for == "pull_request"
    assert "on GitHub only" in found.detail and "is on main" in found.detail
    git(clone, "push", "-q", "origin", "api-work:main")
    assert verdict(clone, rules, **fields).waits_for == ""


# --- POST /landing, the CLI and MCP ----------------------------------------------------------


def ask(conn: Conn, root: Path, **body: Any) -> dict[str, Any]:
    watch, _ = watching(conn, root)
    return asyncio.run(watch.op({"cwd": str(root), **body}))


@pytest.mark.parametrize(
    "team,mode,effective",
    [
        ("", "choose", "pr"),
        ("push", "choose", "push"),
        ("pr", "choose", "pr"),
        ("push", "pr", "pr"),
    ],
)
def test_policy_answers_the_effective_choice(
    clone: Path, rules: Rules, monkeypatch: pytest.MonkeyPatch, team: str, mode: str, effective: str
) -> None:
    rules.mode = mode
    monkeypatch.setattr(landing, "load_config", lambda root: SimpleNamespace(landing=team))
    answer = ask(Conn(), clone, op="policy")
    assert answer["ok"] is True and answer["landing"] == effective
    assert (answer["mode"], answer["branch"], answer["auto_merge"]) == (mode, "main", False)
    assert answer["reason"] == rules.reason


def test_a_broken_config_file_never_means_push(clone: Path, rules: Rules, monkeypatch: pytest.MonkeyPatch) -> None:
    (clone / ".hivelane.toml").write_text("landing = [\n")
    assert ask(Conn(), clone, op="policy")["landing"] == "pr"


def test_status_shows_what_waits_and_what_it_holds_up(clone: Path, rules: Rules) -> None:
    made = commit(clone, "api/a.py")
    theirs = task(task_id="T3", claimer="sam", commit="b" * 40, branch="web", areas=["web"])
    answer = ask(
        Conn(task(branch="main", commit=made), after(), theirs, task(task_id="T4", landed=True)), clone, op="status"
    )
    assert [(t["task_id"], t["waits_for"], t["mine"], t["holds_up"]) for t in answer["tasks"]] == [
        ("T1", "push", True, ["T2"]),
        ("T3", "push", False, []),
    ]
    assert "git fetch" in answer["tasks"][1]["detail"]


def test_mark_is_refused_while_the_pull_request_is_open(clone: Path, rules: Rules) -> None:
    conn = Conn(task(landing="pr", pr=12), task(task_id="T5", landing=""))
    rules.prs = {12: pr()}
    assert ask(conn, clone, op="mark", task_id="t1")["reason"] == "pr_open"
    assert ask(conn, clone, op="mark", task_id="T5")["reason"] == "not_tracked"
    assert ask(conn, clone, op="mark", task_id="T9")["reason"] == "not_found"
    assert conn.sent == []
    assert ask(conn, clone, op="mark", task_id="1", force=True)["ok"]
    rules.prs = {}  # GitHub unreachable
    conn.tasks[0]["landed"] = False
    assert ask(conn, clone, op="mark", task_id="T1")["ok"]
    assert ask(conn, clone, op="mark", task_id="T1", landed=False)["ok"]
    assert [sent["landed"] for sent in conn.sent] == [True, True, False]


def test_an_uncoordinated_directory_and_an_unknown_op(clone: Path, rules: Rules) -> None:
    watch, _ = watching(Conn())
    assert asyncio.run(watch.op({"cwd": str(clone), "op": "status"}))["reason"] == "uncoordinated"
    assert ask(Conn(), clone, op="merge")["reason"] == "invalid"


def scripted(m: Machine, reply: dict[str, Any]) -> list[tuple[str, Any]]:
    sent: list[tuple[str, Any]] = []
    m.service.running = True

    def request(port: int, method: str, path: str, body: Any = None, timeout: float = 0.0) -> Any:
        sent.append((path, body))
        return reply

    m.service._request = request
    return sent


def test_cli_status_and_mark(machine: Machine, capsys: pytest.CaptureFixture[str]) -> None:  # noqa: F811
    row = {
        "task_id": "T1",
        "title": "API\x1b[2J",
        "claimer": "ada",
        "mine": True,
        "pr": 12,
        "waits_for": "checks",
        "detail": "#12's checks are failing",
        "holds_up": ["T2"],
    }
    sent = scripted(machine, {"ok": True, "landing": "pr", "branch": "main", "reason": "Rules.", "tasks": [row]})
    assert cli.main(["landing"]) == 0
    out = capsys.readouterr().out
    assert sent[0][0] == "/landing" and sent[0][1]["op"] == "status"
    assert "through pull requests into main. Rules." in out and "\x1b" not in out
    assert "waits for checks: #12's checks are failing" in out and "holding up T2" in out
    assert cli.main(["landing", "status", "--json"]) == 0
    assert '"waits_for": "checks"' in capsys.readouterr().out

    sent = scripted(machine, {"ok": True, "task": {"task_id": "T1"}})
    assert cli.main(["landing", "mark", "t1", "--force"]) == 0
    assert (sent[0][1]["op"], sent[0][1]["task_id"], sent[0][1]["landed"], sent[0][1]["force"]) == (
        "mark",
        "t1",
        True,
        True,
    )
    assert "T1 is marked as landed" in capsys.readouterr().out
    scripted(machine, {"ok": False, "reason": "pr_open", "pr": 12})
    assert cli.main(["landing", "mark", "T1"]) == 1
    assert "pull request #12 of T1 is not merged" in capsys.readouterr().err


def test_finishing_a_task_says_that_others_wait_for_it(machine: Machine, capsys: pytest.CaptureFixture[str]) -> None:  # noqa: F811
    reply = {
        "ok": True,
        "task": {"task_id": "T1"},
        "landing_note": "Not landed yet: push it. T2 can only start once it has landed.",
    }
    sent = scripted(machine, reply)
    assert cli.main(["task", "done", "T1", "built", "--pr", "12"]) == 0
    assert sent[0][1]["pr"] == 12
    assert "T2 can only start once it has landed" in capsys.readouterr().out

    server = mcp_server.McpServer.__new__(mcp_server.McpServer)
    server.client, server.cwd = SimpleNamespace(tasks=lambda body: reply), "/x"  # type: ignore[assignment]
    assert "T1 is done; its files are free. Not landed yet" in server.task_done({"task_id": "t1"})
