"""How work reaches the shared branch, as the repo's own GitHub settings say.

Hivelane has no opinion here. A repo that requires pull requests or checks
gets pull requests, whatever the team put in `.hivelane.toml`; a repo without
such rules leaves the choice to the team (`landing = "pr" | "push"`); and
whenever the settings cannot be read or are unclear the answer is pull
requests, because a needless pull request costs a click and a push past a rule
nobody saw cannot be taken back.

A repo that is certainly not on GitHub has no GitHub rule to miss. If its
origin is a bare repository in a folder there is nothing to open a pull request
on, so work lands by push. On another host the team's setting decides, since
Hivelane cannot read that host's rules.

Read with GETs through the user's own `gh` login, so there is no token to
store and nobody sees more than GitHub already shows them:

* `repos/{o}/{r}`: the default branch, and whether auto-merge is allowed;
* `repos/{o}/{r}/rules/branches/{b}`: the active rulesets' rules for the branch;
* `repos/{o}/{r}/branches/{b}`: whether it is protected, and the checks a
  classic branch protection requires;
* `repos/{o}/{r}/branches/{b}/protection`: the rest of a classic protection,
  which only admins may read.

Nothing here raises. Every call blocks for up to TOTAL_TIMEOUT seconds when it
is not cached, so callers on an event loop use a worker thread.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import quote, unquote, urlsplit

from hivelane.gitinfo import normalize_remote_url

CALL_TIMEOUT = 6.0
TOTAL_TIMEOUT = 15.0
# How long an answer is reused. A failure is retried sooner: signing in to gh
# or coming back online should not take minutes to notice.
POLICY_TTL = 300.0
FAILURE_TTL = 30.0
PR_TTL = 20.0
CACHE_LIMIT = 256
# The rules endpoint's largest page. A full page may hide a rule on the next.
RULES_PAGE = 100

HOST = "github.com"
_HOSTS = ("github.com", "www.github.com", "ssh.github.com")
# Where gh usually is. A daemon started at login (launchd) gets a bare PATH
# without Homebrew's directory.
_GH_DIRS = ("/opt/homebrew/bin", "/usr/local/bin", "/home/linuxbrew/.linuxbrew/bin", "/snap/bin")
# gh exits with this when it has no login for the host.
_GH_EXIT_AUTH = 4

# Everything that goes into a command or a URL path must match one of these in
# full. The first character is never "-", so nothing can pass for an option,
# and ":" is left out of branches, so none can pass for a URL or another
# owner's branch in `gh pr view`.
_OWNER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}")
_REPO_RE = re.compile(r"[A-Za-z0-9._-]{1,100}")
_BRANCH_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._/+@#=,-]{0,254}")
_DRIVE_RE = re.compile(r"[A-Za-z]:[\\/]")
_MAX_PR_NUMBER = 2**31 - 1

# Ruleset rules that leave a direct push possible: they limit what a commit
# may hold or how the branch may move, not the way in. Any type not named
# here, including ones GitHub adds later, counts as requiring a pull request.
_PUSHABLE_RULES = frozenset(
    {
        "creation",
        "deletion",
        "non_fast_forward",
        "required_linear_history",
        "required_signatures",
        "commit_message_pattern",
        "commit_author_email_pattern",
        "committer_email_pattern",
        "branch_name_pattern",
        "tag_name_pattern",
        "file_path_restriction",
        "file_extension_restriction",
        "max_file_path_length",
        "max_file_size",
        "copilot_code_review",
    }
)
_RULE_WORDS = {
    "pull_request": "a pull request",
    "required_status_checks": "passing checks",
    "merge_queue": "the merge queue",
    "workflows": "passing workflows",
    "required_deployments": "a successful deployment",
    "code_scanning": "code scanning results",
    "code_quality": "code quality results",
    "code_coverage": "code coverage results",
    "license_compliance_scanning": "a license check",
    "update": "special permission to update it",
}

_CHECK_PASSED = frozenset({"SUCCESS", "SKIPPED", "NEUTRAL"})
_CHECK_FAILED = frozenset(
    {
        "FAILURE",
        "ERROR",
        "CANCELLED",
        "TIMED_OUT",
        "ACTION_REQUIRED",
        "STARTUP_FAILURE",
    }
)
_REVIEWS = {
    "APPROVED": "approved",
    "CHANGES_REQUESTED": "changes_requested",
    "REVIEW_REQUIRED": "required",
}

Run = Callable[..., Any]


@dataclass(frozen=True)
class LandingPolicy:
    # "pr": pull requests are required, or it is unclear. "choose": GitHub has
    # no rule against direct pushes, so the team's setting decides. "push":
    # there is nowhere to open a pull request.
    mode: str
    # One plain sentence for a person or an agent.
    reason: str
    # The shared branch: the one asked about, else the repo's default ("" when
    # that could not be read).
    branch: str = ""
    # The repo allows auto-merge (False when GitHub does not tell this login).
    auto_merge: bool = False
    # What decided it: "rules" (a ruleset), "protection" (a classic branch
    # protection), "open" (read, and neither applies), "folder" (origin is a
    # bare repository on disk), "elsewhere" (another host) or "unknown".
    source: str = "unknown"


class _Unclear(Exception):
    """GitHub's settings could not be read; str() says why."""

    def __init__(self, reason: str, status: int = 0, detail: str = "") -> None:
        super().__init__(reason)
        self.status = status
        self.detail = detail


class _NotGitHub(Exception):
    """origin is certainly not on GitHub, so there is no GitHub rule to read."""

    def __init__(self, mode: str, source: str, reason: str) -> None:
        super().__init__(reason)
        self.answer = (mode, source, reason)


# --- cache -------------------------------------------------------------------

_cache: "OrderedDict[Any, tuple[float, Any]]" = OrderedDict()
_cache_lock = threading.Lock()


def clear_cache() -> None:
    with _cache_lock:
        _cache.clear()


def _cached(key: Any) -> tuple[bool, Any]:
    with _cache_lock:
        entry = _cache.get(key)
        if entry is not None and entry[0] > time.monotonic():
            return True, entry[1]
    return False, None


def _remember(key: Any, value: Any, ttl: float) -> None:
    with _cache_lock:
        _cache[key] = (time.monotonic() + ttl, value)
        _cache.move_to_end(key)
        while len(_cache) > CACHE_LIMIT:
            _cache.popitem(last=False)


# --- running git and gh --------------------------------------------------------


def _text(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return value if isinstance(value, str) else ""


def _find_gh() -> Optional[str]:
    return shutil.which("gh") or shutil.which("gh", path=os.pathsep.join(_GH_DIRS))


class _Commands:
    """One question's git and gh calls, sharing one deadline. `run` stands in
    for subprocess.run in tests; given one, gh is taken to be installed."""

    def __init__(self, run: Optional[Run]) -> None:
        self._run: Run = run or subprocess.run
        self._gh = "gh" if run is not None else _find_gh()
        self._deadline = time.monotonic() + TOTAL_TIMEOUT

    def _call(self, command: list[str]) -> Any:
        left = self._deadline - time.monotonic()
        if left <= 0:
            raise subprocess.TimeoutExpired(command[0], TOTAL_TIMEOUT)
        return self._run(
            command,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=min(CALL_TIMEOUT, left),
            check=False,
            env={**os.environ, "GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1", "NO_COLOR": "1"},
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

    def repo(self, root: Path | str) -> tuple[str, str]:
        """(owner, repo) of root's `origin`, the remote a room is keyed by."""
        try:
            done = self._call(["git", "-C", str(root), "remote", "get-url", "origin"])
        except (OSError, subprocess.SubprocessError, ValueError):
            raise _Unclear("git could not say where this repo's origin is") from None
        url = _text(done.stdout).strip() if done.returncode == 0 else ""
        if not url:
            raise _Unclear("this repo has no origin remote")
        folder = _folder(url)
        if folder is not None:
            if self._is_bare(Path(root) / folder):
                raise _NotGitHub("push", "folder", "This repo's origin is a folder, so there are no pull requests.")
            raise _Unclear("this repo's origin is a folder that is not a bare repository")
        host, _, path = normalize_remote_url(url).partition("/")
        if host.lower() not in _HOSTS:
            if _may_be_github(host.lower()):
                raise _Unclear("this repo's origin is not on github.com")
            raise _NotGitHub(
                "choose",
                "elsewhere",
                "This repo's origin is not on GitHub, so Hivelane cannot read its rules and the team's setting decides.",
            )
        owner, _, repo = path.partition("/")
        if not _OWNER_RE.fullmatch(owner) or not _REPO_RE.fullmatch(repo) or repo in (".", ".."):
            raise _Unclear("this repo's origin is not a GitHub repository address")
        return owner, repo

    def _is_bare(self, folder: Path) -> bool:
        """Work can be pushed there: git refuses a push to the branch that a
        repository with a checkout has open."""
        try:
            done = self._call(["git", f"--git-dir={folder}", "rev-parse", "--is-bare-repository"])
        except (OSError, subprocess.SubprocessError, ValueError):
            return False
        return done.returncode == 0 and _text(done.stdout).strip() == "true"

    def gh(self, *args: str) -> Any:
        """The JSON a read-only gh command printed."""
        if self._gh is None:
            raise _Unclear("the GitHub CLI (gh) is not installed")
        try:
            done = self._call([self._gh, *args])
        except FileNotFoundError:
            raise _Unclear("the GitHub CLI (gh) is not installed") from None
        except subprocess.TimeoutExpired:
            raise _Unclear("GitHub did not answer in time") from None
        except (OSError, subprocess.SubprocessError, ValueError):
            raise _Unclear("the GitHub CLI (gh) could not be run") from None
        if done.returncode != 0:
            raise _gh_failure(done)
        try:
            return json.loads(done.stdout or "null")
        except (ValueError, TypeError, RecursionError):
            raise _Unclear("gh printed something that is not JSON") from None

    def get(self, path: str) -> Any:
        return self.gh("api", "--method", "GET", "--hostname", HOST, path)


def _folder(url: str) -> Optional[str]:
    """The path a remote URL names on this machine, None when it names a host.
    As in git, "host:path" is a host unless a slash comes before the colon."""
    if _DRIVE_RE.match(url):
        return url
    if "://" in url:
        parts = urlsplit(url)
        if parts.scheme.lower() != "file" or parts.netloc not in ("", "localhost"):
            return None
        path = unquote(parts.path)
        return path[1:] if _DRIVE_RE.match(path[1:]) else path
    return None if ":" in url.partition("/")[0] else url


def _may_be_github(host: str) -> bool:
    """GitHub under another name: GitHub Enterprise, or a Host nickname from
    ~/.ssh/config, which can stand for anything."""
    return "." not in host or "github" in host


def _gh_failure(done: Any) -> _Unclear:
    """Why gh failed, in our words: its own output is not passed on, since a
    reason ends up in agents' context."""
    detail = f"{_text(done.stderr)}\n{_text(done.stdout)}"[:4000]
    match = re.search(r"\bHTTP (\d{3})\b", detail)
    status = int(match[1]) if match else 0
    low = detail.lower()
    if done.returncode == _GH_EXIT_AUTH or status == 401:
        reason = "gh is not signed in to GitHub (run `gh auth login`)"
    elif "rate limit" in low or status == 429:
        reason = "GitHub's rate limit for this login is used up"
    elif status == 403 and "upgrade to github" in low:
        reason = "GitHub does not show branch rules for this repo on its current plan"
    elif status == 404:
        reason = "GitHub shows this login no such repo or branch"
    elif status:
        reason = f"GitHub answered with an error (HTTP {status})"
    else:
        reason = "GitHub could not be reached through gh"
    return _Unclear(reason, status, low)


# --- the policy ----------------------------------------------------------------


def _valid_branch(name: Any) -> bool:
    return (
        isinstance(name, str)
        and _BRANCH_RE.fullmatch(name) is not None
        and ".." not in name
        and "//" not in name
        and "@{" not in name
        and not name.endswith(("/", ".", ".lock"))
    )


def read_policy(root: Path | str, branch: str = "", run: Optional[Run] = None) -> LandingPolicy:
    """How work must reach `branch` (default: the repo's default branch) of
    the GitHub repo that root's origin names. Never raises."""
    branch = branch if isinstance(branch, str) else ""
    try:
        key = ("policy", str(root), branch, run)
        hit, policy = _cached(key)
    except TypeError:  # an unhashable stand-in for run
        key, hit, policy = None, False, None
    if hit:
        return policy
    ttl = POLICY_TTL
    # Filled in on the way, so an answer cut short still says what was read.
    known: dict[str, Any] = {"branch": branch if _valid_branch(branch) else "", "auto_merge": False}
    try:
        mode, source, reason = _decide(_Commands(run), root, branch, known)
    except _NotGitHub as exc:
        mode, source, reason = exc.answer
    except _Unclear as exc:
        mode, source, reason, ttl = "pr", "unknown", f"Use pull requests: {exc}.", FAILURE_TTL
    except Exception:  # the promise not to raise covers our own bugs too
        mode, source, ttl = "pr", "unknown", FAILURE_TTL
        reason = "Use pull requests: this repo's GitHub settings could not be read."
    policy = LandingPolicy(mode, reason, known["branch"], known["auto_merge"], source)
    if key is not None:
        _remember(key, policy, ttl)
    return policy


def _decide(commands: _Commands, root: Path | str, branch: str, known: dict[str, Any]) -> tuple[str, str, str]:
    """(mode, source, reason), or _Unclear."""
    if branch and not _valid_branch(branch):
        raise _Unclear("the shared branch's name is not one Hivelane can look up")
    owner, repo = commands.repo(root)
    base = f"repos/{owner}/{repo}"
    settings = commands.get(base)
    if not isinstance(settings, dict):
        raise _Unclear("GitHub's answer about this repo was not understood")
    known["auto_merge"] = settings.get("allow_auto_merge") is True
    if not branch:
        branch = settings.get("default_branch") or ""
        if not _valid_branch(branch):
            raise _Unclear("the default branch's name is not one Hivelane can look up")
        known["branch"] = branch
    name = quote(branch, safe="")

    rules = commands.get(f"{base}/rules/branches/{name}?per_page={RULES_PAGE}")
    if not isinstance(rules, list):
        raise _Unclear("GitHub's answer about branch rules was not understood")
    types = [str(rule.get("type") or "") if isinstance(rule, dict) else "" for rule in rules]
    gates = [kind for kind in dict.fromkeys(types) if kind not in _PUSHABLE_RULES]
    if gates:
        needs = [_RULE_WORDS[kind] for kind in gates if kind in _RULE_WORDS]
        if not needs:
            return "pr", "rules", f"{branch} has a GitHub rule Hivelane does not know, so use pull requests."
        return "pr", "rules", f"GitHub's rules for {branch} require {_join(needs)}."
    if len(rules) >= RULES_PAGE:
        raise _Unclear(f"{branch} has more GitHub rules than Hivelane reads")

    try:
        info = commands.get(f"{base}/branches/{name}")
    except _Unclear as exc:
        if exc.status == 404:
            raise _Unclear(f"{branch} does not exist on GitHub yet, so its protection is unknown") from None
        raise
    if not isinstance(info, dict) or not isinstance(info.get("protected"), bool):
        raise _Unclear(f"GitHub's answer about {branch} was not understood")
    protection = info.get("protection")
    protection = protection if isinstance(protection, dict) else {}
    if _has_checks(protection.get("required_status_checks")):
        return "pr", "protection", f"GitHub requires passing checks on {branch}."
    # A ruleset alone also makes a branch "protected", with the classic
    # protection reported as off; its rules were all read above.
    if info["protected"] and not (rules and protection.get("enabled") is False):
        needs = _classic_needs(commands, f"{base}/branches/{name}/protection", branch)
        if needs:
            return "pr", "protection", f"GitHub's protection of {branch} requires {_join(needs)}."
    return "choose", "open", f"GitHub has no rule that requires pull requests or checks on {branch}."


def _classic_needs(commands: _Commands, path: str, branch: str) -> list[str]:
    """What a classic branch protection asks for, [] when a push is enough."""
    try:
        details = commands.get(path)
    except _Unclear as exc:
        if exc.status in (403, 404):
            raise _Unclear(f"{branch} is protected, and only the repo's admins can read how") from None
        raise
    # enforce_admins is in every real answer; without it this is not one.
    if not isinstance(details, dict) or not isinstance(details.get("enforce_admins"), dict):
        raise _Unclear(f"{branch} is protected, and GitHub's answer about how was not understood")
    needs = []
    if details.get("required_pull_request_reviews") is not None:
        needs.append("a pull request")
    if details.get("required_status_checks") is not None:
        needs.append("passing checks")
    lock = details.get("lock_branch")
    if details.get("restrictions") is not None or (isinstance(lock, dict) and lock.get("enabled")):
        needs.append("special permission to update it")
    return needs


def _has_checks(required: Any) -> bool:
    return isinstance(required, dict) and bool(required.get("contexts") or required.get("checks"))


def _join(words: list[str]) -> str:
    return words[0] if len(words) == 1 else f"{', '.join(words[:-1])} and {words[-1]}"


def effective(policy: LandingPolicy, team: Optional[str]) -> str:
    """ "push" or "pr". The team's setting (`landing` in .hivelane.toml) counts
    only where the choice is open."""
    return "push" if policy.mode == "push" or (policy.mode == "choose" and team == "push") else "pr"


# --- one pull request ------------------------------------------------------------

_PR_FIELDS = "number,state,mergedAt,baseRefName"
_PR_DETAILS = "reviewDecision,statusCheckRollup"


def pr_state(root: Path | str, number_or_branch: int | str, run: Optional[Run] = None) -> Optional[dict[str, Any]]:
    """One pull request of root's GitHub repo, by number or head branch, or
    None when there is none or it cannot be read. Never raises.

    `state` is open, closed or merged; `checks` none, pending, passing or
    failing; `review` none, required, approved or changes_requested; both are
    "unknown" when this login may not see them. `base` is the branch it was
    opened against: merged into another base than the shared branch is not
    landed yet.
    """
    if isinstance(number_or_branch, bool):
        return None
    which = str(number_or_branch).strip()
    if which.isascii() and which.isdigit():
        if len(which) > 10 or not 0 < int(which) <= _MAX_PR_NUMBER:
            return None
    elif not _valid_branch(which):
        return None
    try:
        key = ("pr", str(root), which, run)
        hit, found = _cached(key)
    except TypeError:
        key, hit, found = None, False, None
    if not hit:
        try:
            found = _read_pr(_Commands(run), root, which)
        except Exception:  # _Unclear, or a shape nobody expected
            found = None
        if key is not None:
            # A merge is final, but a branch name can get a new pull request.
            final = found is not None and found["merged"] and which.isdigit()
            _remember(key, found, POLICY_TTL if final else PR_TTL)
    return dict(found) if found is not None else None


def _read_pr(commands: _Commands, root: Path | str, which: str) -> Optional[dict[str, Any]]:
    owner, repo = commands.repo(root)
    view = ("pr", "view", which, "--repo", f"{HOST}/{owner}/{repo}", "--json")
    detailed = True
    try:
        row = commands.gh(*view, f"{_PR_FIELDS},{_PR_DETAILS}")
    except _Unclear as exc:
        # A fine-grained token may read pull requests but not checks, and gh
        # then refuses the whole question. Whether it merged matters more.
        if "not accessible" not in exc.detail:
            raise
        detailed = False
        row = commands.gh(*view, _PR_FIELDS)
    if not isinstance(row, dict) or not isinstance(row.get("number"), int):
        return None
    state = str(row.get("state") or "").upper()
    merged = state == "MERGED" or bool(row.get("mergedAt"))
    base = row.get("baseRefName")
    return {
        "number": row["number"],
        "merged": merged,
        "state": "merged" if merged else "closed" if state == "CLOSED" else "open",
        "checks": _checks(row.get("statusCheckRollup")) if detailed else "unknown",
        "review": _REVIEWS.get(str(row.get("reviewDecision") or ""), "none") if detailed else "unknown",
        "base": base if _valid_branch(base) else "",
    }


def _checks(rollup: Any) -> str:
    """One word for all checks, sorted into passed and failed as `gh pr
    checks` does. A re-run is listed beside the run it replaces, so only the
    latest of each name counts."""
    latest: dict[tuple[str, str], tuple[str, str]] = {}
    for check in rollup if isinstance(rollup, list) else []:
        if not isinstance(check, dict):
            continue
        # A CheckRun has status and conclusion; a StatusContext only a state.
        if check.get("status") and check["status"] != "COMPLETED":
            result = "PENDING"
        else:
            result = str(check.get("conclusion") or check.get("state") or "PENDING")
        name = (str(check.get("workflowName") or ""), str(check.get("name") or check.get("context") or ""))
        started = str(check.get("startedAt") or "")
        if name not in latest or started >= latest[name][0]:
            latest[name] = (started, result)
    results = {result for _, result in latest.values()}
    if not results:
        return "none"
    if results & _CHECK_FAILED:
        return "failing"
    return "passing" if results <= _CHECK_PASSED else "pending"
