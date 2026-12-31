"""How a repo's own GitHub settings decide the way work lands
(hivelane/landing_rules.py). gh and git are always fake: the answers below
have the shapes the real API gave for public repos."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any, Optional

import pytest

from hivelane import landing_rules as lr

ORIGIN = "git@github.com:acme/app.git"
REPO = "repos/acme/app"
RULES = f"{REPO}/rules/branches/main?per_page=100"
BRANCH = f"{REPO}/branches/main"
PROTECTION = f"{REPO}/branches/main/protection"

SETTINGS = {"default_branch": "main", "allow_auto_merge": True}
NO_CHECKS = {"enforcement_level": "off", "contexts": [], "checks": []}
UNPROTECTED = {
    "name": "main",
    "protected": False,
    "protection": {"enabled": False, "required_status_checks": NO_CHECKS},
}
CLASSIC = {"name": "main", "protected": True, "protection": {"enabled": True, "required_status_checks": NO_CHECKS}}
BY_RULESET = {"name": "main", "protected": True, "protection": {"enabled": False, "required_status_checks": NO_CHECKS}}
WITH_CHECKS = {
    "name": "main",
    "protected": True,
    "protection": {
        "enabled": True,
        "required_status_checks": {
            "enforcement_level": "non_admins",
            "contexts": ["ci passed"],
            "checks": [{"context": "ci passed", "app_id": 15368}],
        },
    },
}
PLAIN_PROTECTION = {
    "enforce_admins": {"enabled": False},
    "required_linear_history": {"enabled": True},
    "allow_force_pushes": {"enabled": False},
    "lock_branch": {"enabled": False},
}


class Fail:
    def __init__(self, status: int = 0, message: str = "", code: int = 1) -> None:
        self.code = code
        self.stderr = f"gh: {message} (HTTP {status})" if status else message


class FakeRun:
    """subprocess.run for git and gh, answering from a table and keeping
    every command it was given."""

    def __init__(
        self, answers: Optional[dict[str, Any]] = None, origin: Any = ORIGIN, pr: Any = None, bare: Any = "false"
    ) -> None:
        self.answers = {REPO: SETTINGS, RULES: [], BRANCH: UNPROTECTED, **(answers or {})}
        self.origin = origin
        self.bare = bare
        self.pr = pr if isinstance(pr, list) else [pr]
        self.commands: list[list[str]] = []
        self.kwargs: list[dict[str, Any]] = []

    @property
    def gh(self) -> list[list[str]]:
        return [command for command in self.commands if command[0] == "gh"]

    def __call__(self, command: list[str], **kwargs: Any) -> Any:
        self.commands.append(command)
        self.kwargs.append(kwargs)
        if command[0] == "git" and command[-1] == "--is-bare-repository":
            answer = self.bare
        elif command[0] == "git":
            answer = self.origin if self.origin is not None else Fail(message="error: No such remote")
        elif command[1] == "api":
            answer = self.answers.get(command[-1], Fail(404, "Not Found"))
        else:
            answer = self.pr.pop(0) if len(self.pr) > 1 else self.pr[0]
        if isinstance(answer, BaseException):
            raise answer
        if isinstance(answer, Fail):
            return subprocess.CompletedProcess(command, answer.code, b"", answer.stderr.encode())
        out = answer if isinstance(answer, str) else json.dumps(answer)
        return subprocess.CompletedProcess(command, 0, out.encode(), b"")


@pytest.fixture(autouse=True)
def fresh_cache() -> Any:
    lr.clear_cache()
    yield
    lr.clear_cache()


def policy(answers: Optional[dict[str, Any]] = None, tmp_path: Path = Path("/repo"), **kwargs: Any) -> lr.LandingPolicy:
    return lr.read_policy(tmp_path, run=FakeRun(answers, **kwargs))


# --- what GitHub says ------------------------------------------------------------


def test_a_repo_without_rules_leaves_the_choice_to_the_team() -> None:
    got = policy()
    assert (got.mode, got.source, got.branch, got.auto_merge) == ("choose", "open", "main", True)
    assert "main" in got.reason


@pytest.mark.parametrize(
    ("kind", "words"),
    [
        ("pull_request", "require a pull request"),
        ("required_status_checks", "require passing checks"),
        ("merge_queue", "the merge queue"),
        ("workflows", "passing workflows"),
        ("update", "special permission"),
        ("some_rule_from_the_future", "does not know"),
    ],
)
def test_a_rule_that_gates_the_branch_means_pull_requests(kind: str, words: str) -> None:
    got = policy({RULES: [{"type": "deletion"}, {"type": kind, "parameters": {}}]})
    assert (got.mode, got.source) == ("pr", "rules")
    assert words in got.reason
    assert "future" not in got.reason  # text from GitHub is not passed on


def test_several_rules_are_named_once_each() -> None:
    got = policy({RULES: [{"type": "pull_request"}, {"type": "pull_request"}, {"type": "required_status_checks"}]})
    assert got.reason == "GitHub's rules for main require a pull request and passing checks."


def test_rules_that_do_not_gate_pushes_leave_the_choice() -> None:
    harmless = [{"type": "deletion"}, {"type": "non_fast_forward"}, {"type": "copilot_code_review"}]
    # A ruleset makes the branch "protected" with classic protection off, and
    # a non-admin could not read any details: there are none to miss.
    assert policy({RULES: harmless, BRANCH: BY_RULESET}).mode == "choose"


def test_protected_with_nothing_to_show_for_it_is_unclear() -> None:
    assert policy({BRANCH: BY_RULESET}).mode == "pr"


def test_required_checks_of_a_classic_protection_need_no_admin() -> None:
    run = FakeRun({BRANCH: WITH_CHECKS})
    got = lr.read_policy("/repo", run=run)
    assert (got.mode, got.source) == ("pr", "protection")
    assert not any(command[-1] == PROTECTION for command in run.commands)


@pytest.mark.parametrize("status", [403, 404])
def test_a_protection_only_admins_can_read_means_pull_requests(status: int) -> None:
    got = policy({BRANCH: CLASSIC, PROTECTION: Fail(status, "Not Found")})
    assert (got.mode, got.source) == ("pr", "unknown")
    assert "admins" in got.reason


@pytest.mark.parametrize(
    ("extra", "mode"),
    [
        ({}, "choose"),
        ({"required_pull_request_reviews": {"required_approving_review_count": 0}}, "pr"),
        ({"required_status_checks": {"strict": True, "contexts": []}}, "pr"),
        ({"restrictions": {"users": [], "teams": [], "apps": []}}, "pr"),
        ({"lock_branch": {"enabled": True}}, "pr"),
    ],
)
def test_an_admin_sees_what_a_classic_protection_asks(extra: dict[str, Any], mode: str) -> None:
    assert policy({BRANCH: CLASSIC, PROTECTION: {**PLAIN_PROTECTION, **extra}}).mode == mode


# --- anything unclear is pull requests ----------------------------------------------


@pytest.mark.parametrize(
    ("answers", "words"),
    [
        ({REPO: Fail(404, "Not Found")}, "no such repo"),
        ({REPO: Fail(401, "Bad credentials")}, "gh auth login"),
        ({REPO: Fail(message="To get started with GitHub CLI, please run: gh auth login", code=4)}, "gh auth login"),
        ({REPO: Fail(403, "API rate limit exceeded")}, "rate limit"),
        ({REPO: Fail(message="error connecting to api.github.com")}, "could not be reached"),
        ({RULES: Fail(403, "Upgrade to GitHub Pro or make this repository public")}, "current plan"),
        ({RULES: Fail(500, "Server Error")}, "HTTP 500"),
        ({BRANCH: Fail(404, "Branch not found")}, "does not exist on GitHub yet"),
        ({REPO: subprocess.TimeoutExpired("gh", 6)}, "in time"),
        ({REPO: FileNotFoundError("gh")}, "not installed"),
        ({REPO: PermissionError("gh")}, "could not be run"),
        ({REPO: "not json"}, "not JSON"),
        ({REPO: []}, "not understood"),
        ({REPO: {}}, "default branch"),
        ({RULES: {"message": "?"}}, "not understood"),
        ({RULES: [None]}, "does not know"),
        ({RULES: [{"type": "deletion"}] * 100}, "more GitHub rules"),
        ({BRANCH: {"name": "main"}}, "not understood"),
        ({BRANCH: CLASSIC, PROTECTION: {}}, "not understood"),
        ({REPO: RuntimeError("a bug")}, "could not be read"),
    ],
)
def test_trouble_means_pull_requests_and_says_why(answers: dict[str, Any], words: str) -> None:
    got = policy(answers)
    assert got.mode == "pr"
    assert words in got.reason
    assert lr.effective(got, "push") == "pr"


@pytest.mark.parametrize(
    ("origin", "words"),
    [
        (None, "no origin"),
        ("https://github.com.evil.example/acme/app", "not on github.com"),
        ("https://github.acme.example/acme/app", "not on github.com"),
        ("git@github-work:acme/app.git", "not on github.com"),
        ("git@work:acme/app.git", "not on github.com"),
        ("/srv/git/app.git", "not a bare repository"),
        ("https://github.com/acme", "not a GitHub repository"),
        ("https://github.com/acme/app/extra", "not a GitHub repository"),
        ("https://github.com/--hostname/app", "not a GitHub repository"),
        ("https://github.com/acme/..", "not a GitHub repository"),
        ("https://github.com/acme/app?x=$(id)", None),
        ("https://github.com/acme/a;id", "not a GitHub repository"),
        (FileNotFoundError("git"), "git could not say"),
        (subprocess.TimeoutExpired("git", 6), "git could not say"),
    ],
)
def test_only_a_plain_github_origin_reaches_gh(origin: Any, words: Optional[str]) -> None:
    run = FakeRun(origin=origin)
    got = lr.read_policy("/repo", run=run)
    if words is None:  # the query is dropped with the rest of the URL
        assert all("id" not in part for command in run.gh for part in command)
        return
    assert (got.mode, got.source) == ("pr", "unknown")
    assert words in got.reason
    assert run.gh == []


@pytest.mark.parametrize(
    "origin",
    [
        "/srv/git/app.git",
        "../app.git",
        "file:///srv/git/app.git",
        "C:\\git\\app.git",
        "file:///C:/git/app.git",
        "./odd:name.git",
    ],
)
def test_a_bare_folder_has_no_pull_requests(origin: str) -> None:
    run = FakeRun(origin=origin, bare="true")
    got = lr.read_policy("/repo", run=run)
    assert (got.mode, got.source) == ("push", "folder")
    assert {lr.effective(got, team) for team in ("push", "pr", "", None)} == {"push"}
    assert run.gh == []


@pytest.mark.parametrize(
    "bare",
    [
        "false",
        "",
        Fail(message="fatal: detected dubious ownership"),
        FileNotFoundError("git"),
        subprocess.TimeoutExpired("git", 6),
    ],
)
def test_a_folder_that_may_not_take_pushes_means_pull_requests(bare: Any) -> None:
    got = lr.read_policy("/repo", run=FakeRun(origin="/srv/git/app.git", bare=bare))
    assert (got.mode, got.source) == ("pr", "unknown")


def test_a_relative_folder_is_looked_up_from_the_repo() -> None:
    run = FakeRun(origin="../app.git", bare="true")
    lr.read_policy("/work/repo", run=run)
    assert run.commands[-1][1] == f"--git-dir={Path('/work/repo') / '../app.git'}"


@pytest.mark.parametrize(
    "origin",
    [
        "https://gitlab.com/acme/app.git",
        "git@bitbucket.org:acme/app.git",
        "ssh://git@git.acme.example:2222/acme/app.git",
        "file://server.example/acme/app.git",
    ],
)
def test_another_host_leaves_the_choice_to_the_team(origin: str) -> None:
    run = FakeRun(origin=origin)
    got = lr.read_policy("/repo", run=run)
    assert (got.mode, got.source) == ("choose", "elsewhere")
    assert "not on GitHub" in got.reason
    assert (lr.effective(got, "push"), lr.effective(got, "")) == ("push", "pr")
    assert run.gh == []


@pytest.mark.parametrize(
    "origin",
    [
        "https://github.com/acme/app",
        "https://me:pw@GitHub.com/acme/app.git",
        "ssh://git@ssh.github.com:443/acme/app.git",
        ORIGIN,
    ],
)
def test_every_way_to_write_a_github_origin_works(origin: str) -> None:
    assert policy(origin=origin).mode == "choose"


BAD_BRANCHES = [
    "-X",
    "--method=DELETE",
    "a b",
    "a\nb",
    "main\n",
    "a..b",
    "a//b",
    "a/",
    "x.lock",
    "@{u}",
    "https://github.com/x/y/pull/1",
    "$(id)",
    "x" * 300,
]


@pytest.mark.parametrize("branch", BAD_BRANCHES)
def test_an_odd_branch_never_reaches_a_command(branch: str) -> None:
    run = FakeRun(pr={"number": 1, "state": "OPEN"})
    got = lr.read_policy("/repo", branch, run=run)
    assert (got.mode, got.branch) == ("pr", "")
    if branch.strip() != "main":
        assert lr.pr_state("/repo", branch, run=run) is None
        assert run.commands == []


def test_an_odd_default_branch_is_not_used_either() -> None:
    run = FakeRun({REPO: {"default_branch": "--method=DELETE"}})
    assert lr.read_policy("/repo", run=run).mode == "pr"
    assert len(run.gh) == 1


# --- how it asks -----------------------------------------------------------------


def test_every_call_is_a_bounded_get_without_a_shell() -> None:
    run = FakeRun({BRANCH: CLASSIC, PROTECTION: PLAIN_PROTECTION})
    lr.read_policy("/repo", run=run)
    assert [command[-1] for command in run.gh] == [REPO, RULES, BRANCH, PROTECTION]
    for command in run.gh:
        assert command[:6] == ["gh", "api", "--method", "GET", "--hostname", "github.com"]
    for kwargs in run.kwargs:
        assert 0 < kwargs["timeout"] <= lr.CALL_TIMEOUT
        assert not kwargs.get("shell")
        assert kwargs["env"]["GH_PROMPT_DISABLED"] == "1"


def test_a_branch_with_a_slash_stays_one_path_segment() -> None:
    run = FakeRun(
        {f"{REPO}/rules/branches/release%2F1.0?per_page=100": [], f"{REPO}/branches/release%2F1.0": UNPROTECTED}
    )
    got = lr.read_policy("/repo", "release/1.0", run=run)
    assert (got.mode, got.branch) == ("choose", "release/1.0")


def test_slow_answers_share_one_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [1000.0]
    monkeypatch.setattr(lr.time, "monotonic", lambda: now[0])
    fake = FakeRun()

    def slow(command: list[str], **kwargs: Any) -> Any:
        now[0] += 5.9
        return fake(command, **kwargs)

    got = lr.read_policy("/repo", run=slow)
    assert got.mode == "pr" and "in time" in got.reason
    assert now[0] - 1000.0 <= lr.TOTAL_TIMEOUT + lr.CALL_TIMEOUT


def test_answers_are_reused_and_failures_retried_sooner(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [1000.0]
    monkeypatch.setattr(lr.time, "monotonic", lambda: now[0])
    run = FakeRun()
    lr.read_policy("/repo", run=run)
    asked = len(run.commands)
    now[0] += lr.POLICY_TTL - 1
    lr.read_policy("/repo", run=run)
    assert len(run.commands) == asked
    now[0] += 2
    run.answers[REPO] = Fail(message="error connecting to api.github.com")
    assert lr.read_policy("/repo", run=run).mode == "pr"  # not the old answer
    run.answers[REPO] = SETTINGS
    now[0] += lr.FAILURE_TTL + 1
    assert lr.read_policy("/repo", run=run).mode == "choose"


def test_without_gh_nothing_is_run(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lr, "_find_gh", lambda: None)
    monkeypatch.setattr(lr._Commands, "repo", lambda self, root: ("acme", "app"))
    monkeypatch.setattr(lr.subprocess, "run", lambda *a, **k: pytest.fail("ran something"))
    assert "not installed" in lr.read_policy("/repo").reason
    assert lr.pr_state("/repo", 1) is None


def test_gh_is_found_outside_a_login_daemons_path(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[Optional[str]] = []

    def which(name: str, path: Optional[str] = None) -> Optional[str]:
        asked.append(path)
        return "/opt/homebrew/bin/gh" if path and "/opt/homebrew/bin" in path else None

    monkeypatch.setattr(lr.shutil, "which", which)
    assert lr._find_gh() == "/opt/homebrew/bin/gh"
    assert asked[0] is None  # the person's own PATH first


# --- the team's setting ------------------------------------------------------------


@pytest.mark.parametrize(
    ("mode", "team", "expected"),
    [
        ("choose", "push", "push"),
        ("choose", "pr", "pr"),
        ("choose", "", "pr"),
        ("choose", None, "pr"),
        ("choose", "PUSH!", "pr"),
        ("pr", "push", "pr"),
        ("push", "pr", "push"),
        ("", "push", "pr"),
    ],
)
def test_the_team_only_chooses_where_github_does_not(mode: str, team: Optional[str], expected: str) -> None:
    assert lr.effective(lr.LandingPolicy(mode, ""), team) == expected


# --- one pull request ----------------------------------------------------------------


def run_of(
    conclusion: str, name: str = "tests", status: str = "COMPLETED", at: str = "2026-01-01T00:00:00Z"
) -> dict[str, Any]:
    return {
        "__typename": "CheckRun",
        "name": name,
        "workflowName": "CI",
        "status": status,
        "conclusion": conclusion,
        "startedAt": at,
    }


def pr_row(**changes: Any) -> dict[str, Any]:
    return {
        "number": 7,
        "state": "OPEN",
        "mergedAt": None,
        "baseRefName": "main",
        "reviewDecision": "",
        "statusCheckRollup": [],
        **changes,
    }


def test_an_open_pull_request() -> None:
    run = FakeRun(pr=pr_row())
    assert lr.pr_state("/repo", 7, run=run) == {
        "number": 7,
        "merged": False,
        "state": "open",
        "checks": "none",
        "review": "none",
        "base": "main",
    }
    assert run.gh[0][:6] == ["gh", "pr", "view", "7", "--repo", "github.com/acme/app"]


def test_merged_and_closed_are_told_apart() -> None:
    merged = lr.pr_state("/repo", "feat/x", run=FakeRun(pr=pr_row(state="MERGED", mergedAt="2026-01-01T00:00:00Z")))
    closed = lr.pr_state("/repo", "feat/x", run=FakeRun(pr=pr_row(state="CLOSED")))
    assert merged is not None and (merged["merged"], merged["state"]) == (True, "merged")
    assert closed is not None and (closed["merged"], closed["state"]) == (False, "closed")


@pytest.mark.parametrize(
    ("rollup", "expected"),
    [
        (None, "none"),
        ([run_of("SUCCESS"), run_of("SKIPPED", "docs"), run_of("NEUTRAL", "lint")], "passing"),
        ([run_of("SUCCESS"), run_of("", "lint", status="IN_PROGRESS")], "pending"),
        ([run_of("FAILURE"), run_of("", "lint", status="QUEUED")], "failing"),
        ([run_of("TIMED_OUT")], "failing"),
        ([run_of("STALE")], "pending"),
        # A re-run replaces the failure it repeats, whichever is listed first.
        ([run_of("SUCCESS", at="2026-01-02T00:00:00Z"), run_of("FAILURE")], "passing"),
        ([run_of("FAILURE"), run_of("", status="IN_PROGRESS", at="2026-01-02T00:00:00Z")], "pending"),
        ([{"__typename": "StatusContext", "context": "ci/x", "state": "SUCCESS"}], "passing"),
        ([{"__typename": "StatusContext", "context": "ci/x", "state": "ERROR"}], "failing"),
        ([{"__typename": "StatusContext", "context": "ci/x", "state": "EXPECTED"}], "pending"),
        (["junk"], "none"),
    ],
)
def test_checks_become_one_word(rollup: Any, expected: str) -> None:
    got = lr.pr_state("/repo", 7, run=FakeRun(pr=pr_row(statusCheckRollup=rollup)))
    assert got is not None and got["checks"] == expected


@pytest.mark.parametrize(
    ("decision", "expected"),
    [
        ("APPROVED", "approved"),
        ("CHANGES_REQUESTED", "changes_requested"),
        ("REVIEW_REQUIRED", "required"),
        (None, "none"),
    ],
)
def test_review_state(decision: Optional[str], expected: str) -> None:
    got = lr.pr_state("/repo", 7, run=FakeRun(pr=pr_row(reviewDecision=decision)))
    assert got is not None and got["review"] == expected


def test_a_token_that_cannot_read_checks_still_learns_of_the_merge() -> None:
    refused = Fail(message="GraphQL: Resource not accessible by personal access token (repository.pullRequest)")
    run = FakeRun(
        pr=[refused, {"number": 7, "state": "MERGED", "mergedAt": "2026-01-01T00:00:00Z", "baseRefName": "main"}]
    )
    got = lr.pr_state("/repo", 7, run=run)
    assert got is not None
    assert (got["merged"], got["checks"], got["review"]) == (True, "unknown", "unknown")


@pytest.mark.parametrize(
    "answer",
    [
        Fail(message="no pull requests found for branch"),
        subprocess.TimeoutExpired("gh", 6),
        FileNotFoundError("gh"),
        "not json",
        [],
        {},
        {"number": "7"},
    ],
)
def test_no_readable_pull_request_is_none(answer: Any) -> None:
    # A one-element list, so an answer that is itself a list is not a queue.
    assert lr.pr_state("/repo", 7, run=FakeRun(pr=[answer])) is None


@pytest.mark.parametrize("bad", [0, -1, True, "", "  ", 10**12, "0", "#7"])
def test_a_senseless_number_asks_nothing(bad: Any) -> None:
    run = FakeRun(pr=pr_row())
    assert lr.pr_state("/repo", bad, run=run) is None
    assert run.commands == []


def test_pull_requests_are_cached_briefly_and_callers_get_their_own_copy(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [1000.0]
    monkeypatch.setattr(lr.time, "monotonic", lambda: now[0])
    run = FakeRun(pr=pr_row())
    first = lr.pr_state("/repo", 7, run=run)
    assert first is not None
    first["merged"] = True
    again = lr.pr_state("/repo", 7, run=run)
    assert again is not None and again["merged"] is False
    assert len(run.gh) == 1
    now[0] += lr.PR_TTL + 1
    lr.pr_state("/repo", 7, run=run)
    assert len(run.gh) == 2
