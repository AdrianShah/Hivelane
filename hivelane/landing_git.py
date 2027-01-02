"""What git can say about finished work: where it is, and whether it landed.

Read-only, local questions for hivelane/landing.py. Nothing here fetches,
pushes or merges: "on the shared branch" means the remote-tracking branch as
this clone last saw it, which a push from here updates by itself. Every call
has a timeout, and a failure is an unknown, never an exception.

Branch and commit values can come from a teammate, so they are checked before
they reach a command line: a branch is only ever passed as `refs/...`, a commit
only as plain hex, and neither can pass for an option.
"""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Optional

from hivelane import gitinfo

GIT_TIMEOUT = 4.0
MAX_OUTPUT = 4 * 1024 * 1024
MAX_BRANCH = 200
# Looking for the work beyond the directory the task was finished from: this
# many of the most recent branches, and this many worktrees.
MAX_BRANCHES = 20
MAX_WORKTREES = 12
MAX_COMMITS = 50
MAX_SCOPE = 60
# The relay stamps the claim, this machine the commits.
CLOCK_SLACK = 5.0

_COMMIT = re.compile(r"[0-9a-f]{7,64}")
# git's own rules forbid these in a ref; other invisible characters are covered
# by isprintable().
_BAD_IN_REF = re.compile(r"[\s~^:?*\[\\]|\.\.|@\{|//|/\.|\.lock(?:/|$)")
# What may be printed inside a command for an agent to run: git allows `;`,
# `$(…)` and quotes in a branch name, and a shell would act on them.
_SHELL_SAFE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._/+@=-]*")
# Files `hivelane up` writes, untracked until someone commits them. They say
# nothing about a task.
_OWN_FILES = (".hivelane.toml", ".claude/", ".cursor/", ".codex/", ".gemini/", ".agents/", ".mcp.json")


def clean_commit(value: Any) -> str:
    """value when it is a plain hex commit id, else ""."""
    text = value.strip().lower() if isinstance(value, str) else ""
    return text if _COMMIT.fullmatch(text) else ""


def clean_branch(value: Any) -> str:
    """value when git would accept it as a branch name, else "" (also for an
    encrypted room's hash nobody could open, which holds a colon)."""
    text = value if isinstance(value, str) else ""
    if (
        not text
        or len(text) > MAX_BRANCH
        or not text.isprintable()
        or text.startswith(("-", "/", "."))
        or text.endswith(("/", "."))
        or text in ("@", "HEAD")
        or _BAD_IN_REF.search(text)
    ):
        return ""
    return text


def shell_safe(value: Any) -> str:
    """A branch name that can stand in a shell command as it is, else ""."""
    text = clean_branch(value)
    return text if _SHELL_SAFE.fullmatch(text) else ""


def git(root: Path | str, *args: str, timeout: float = GIT_TIMEOUT) -> tuple[int, str]:
    """(exit code, stdout) of a git command in root; code -1 when it could
    not run or took too long."""
    try:
        done = subprocess.run(
            ["git", "-C", str(root), "-c", "core.quotePath=false", *args],
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
            env={
                **os.environ,
                # Never the network: not a prompt, and not the silent fetch a
                # partial clone does for an object it lacks.
                "GIT_TERMINAL_PROMPT": "0",
                "GIT_NO_LAZY_FETCH": "1",
                # `status` must not take the index lock from under an agent.
                "GIT_OPTIONAL_LOCKS": "0",
            },
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return -1, ""
    if len(done.stdout) > MAX_OUTPUT:
        return -1, ""
    return done.returncode, done.stdout.decode("utf-8", "replace")


def _line(result: tuple[int, str]) -> str:
    return result[1].strip() if result[0] == 0 else ""


# --- the shared branch -----------------------------------------------------------


def tip(root: Path | str, ref: str) -> str:
    """The commit a full ref (refs/...) or commit id points at, or ""."""
    return clean_commit(_line(git(root, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{ref}^{{commit}}")))


def resolve(root: Path | str, value: str) -> str:
    """The full id of a commit this clone has, or ""."""
    commit = clean_commit(value)
    return tip(root, commit) if commit else ""


def shared_ref(root: Path | str, branch: str = "") -> str:
    """The remote-tracking ref of the shared branch, or "" when this clone
    has none. branch: its name as GitHub gives it, preferred over the local
    origin/HEAD, which a renamed default branch leaves stale."""
    names = [clean_branch(branch)]
    code, head = git(root, "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD")
    if code == 0:
        names.append(clean_branch(head.strip().removeprefix("refs/remotes/origin/")))
    for name in [*names, "main", "master"]:
        if name and tip(root, f"refs/remotes/origin/{name}"):
            return f"refs/remotes/origin/{name}"
    return ""


def short(ref: str) -> str:
    """refs/remotes/origin/main -> main."""
    return ref.removeprefix("refs/remotes/").partition("/")[2]


def contains(root: Path | str, ref: str, commit: str) -> Optional[bool]:
    """Whether ref (a full ref, or a commit id) has commit, or the same change
    under another id: a push that was refused, rebased and pushed again leaves
    the recorded commit behind. None: this clone cannot tell."""
    commit = clean_commit(commit)
    if not commit or not ref:
        return None
    code, _ = git(root, "merge-base", "--is-ancestor", commit, ref)
    if code == 0:
        return True
    if code != 1:
        return None
    code, listed = git(root, "cherry", ref, commit)
    marks = [line[:1] for line in listed.splitlines() if line] if code == 0 else []
    return bool(marks) and all(mark == "-" for mark in marks)


def refs_stamp(root: Path | str, ref: str) -> tuple[int, ...]:
    """Changes when ref moves: file times only, so it can be read often."""
    gdir = gitinfo.git_dir(Path(root))
    if gdir is None:
        return ()
    common = gitinfo.common_dir(gdir)
    out = []
    for name in (ref, "packed-refs", "reftable/tables.list"):
        try:
            out.append(os.stat(common / name).st_mtime_ns if name else 0)
        except (OSError, ValueError):
            out.append(0)
    return tuple(out)


# --- where a finished task's work is -------------------------------------------------


@dataclass
class Work:
    """Where a task's code is. commit is "" when there is no telling yet, and
    problem then says why ("uncommitted", "ambiguous" or "missing")."""

    branch: str = ""
    commit: str = ""
    problem: str = ""
    # Changed but not committed, for "uncommitted".
    dirty: list[str] = field(default_factory=list)


def _in_scope(path: str, scope: list[str]) -> bool:
    return any(path == entry or path.startswith(f"{entry}/") for entry in scope)


def _status(root: Path | str) -> Optional[list[tuple[str, bool]]]:
    """(path, tracked) of every change not committed, or None when git cannot
    say. Untracked directories are listed file by file: a new project's work
    is all untracked."""
    code, out = git(root, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--no-renames")
    if code != 0:
        return None
    found = []
    for entry in out.split("\0"):
        if len(entry) > 3:
            path, tracked = entry[3:], entry[:2] != "??"
            if tracked or not path.startswith(_OWN_FILES):
                found.append((path, tracked))
    return found


def _committed(root: Path | str, rev: str, since: float, scope: list[str], email: str) -> bool:
    """Whether rev has a commit this person made after `since` that touches
    scope (any file, without one). Commits a pull brought in do not count."""
    code, out = git(
        root,
        "log",
        f"--max-count={MAX_COMMITS}",
        f"--since={int(since - CLOCK_SLACK)}",
        "--format=%ce%x00%ae",
        rev,
        "--",
        # Literal: a file really can be called `app/[id]/page.tsx`.
        *(f":(top,literal){entry}" for entry in scope[:MAX_SCOPE]),
    )
    rows = [line.lower().split("\0") for line in out.splitlines() if line] if code == 0 else []
    return any(not email or email in row for row in rows)


def worktrees(root: Path | str) -> list[tuple[Path, str]]:
    """(directory, branch) of the repo's worktrees that still exist."""
    code, out = git(root, "worktree", "list", "--porcelain")
    prefix = "branch refs/heads/"
    found: list[tuple[Path, str]] = []
    for block in out.split("\n\n") if code == 0 else []:
        lines = block.splitlines()
        if not lines or not lines[0].startswith("worktree ") or "bare" in lines:
            continue
        branch = next((line[len(prefix) :] for line in lines if line.startswith(prefix)), "")
        path = Path(lines[0][len("worktree ") :])
        if path.is_dir():
            found.append((path, clean_branch(branch)))
    return found[:MAX_WORKTREES]


def head(root: Path | str) -> tuple[str, str]:
    """(branch, commit) checked out in root; "" for what there is none of."""
    code, name = git(root, "symbolic-ref", "--quiet", "--short", "HEAD")
    return clean_branch(name.strip()) if code == 0 else "", tip(root, "HEAD")


def _same_dir(one: Path, other: Path | str) -> bool:
    try:
        return os.path.samefile(one, other)
    except OSError:
        return False


def locate(root: Path | str, task: Mapping[str, Any], *, settled: bool = True) -> Work:
    """Where the work of a task finished in root is.

    The commit decides when other people's tasks unlock, so it is recorded
    only when it plausibly holds the work. Taking HEAD blindly would call a
    task landed whose changes were never committed: HEAD is then a commit
    that is on the shared branch already.

    An agent may also finish a task from another directory or branch than it
    worked in (its own worktree, or back on main after opening the pull
    request). So with nothing to show here, the other recent branches and
    worktrees are asked, and count when exactly one of them has the work.

    settled=False: looking again for work that was not there when the task
    was finished, so a clean tree with no commit of its own proves nothing.
    """
    branch, commit = head(root)
    changes = _status(root)
    if changes is None:
        return Work(branch, "", "missing")
    scope = [
        entry
        for raw in [*(task.get("files") or []), *(task.get("areas") or [])]
        if (entry := str(raw).strip("/")) and not entry.startswith("h:")
    ]
    since = float(task.get("claimed_at") or task.get("created_at") or 0)
    email = _line(git(root, "config", "user.email")).lower()

    mine = [path for path, tracked in changes if (_in_scope(path, scope) if scope else tracked)]
    if mine:
        return Work(branch, "", "uncommitted", mine)
    if commit and _committed(root, commit, since, scope, email):
        return Work(branch, commit)

    elsewhere: dict[str, Work] = {}
    code, out = git(
        root,
        "for-each-ref",
        f"--count={MAX_BRANCHES}",
        "--sort=-committerdate",
        "--format=%(refname:strip=2)%00%(objectname)%00%(committerdate:unix)",
        "refs/heads",
    )
    for row in out.splitlines() if code == 0 else []:
        name, _, rest = row.partition("\0")
        oid, _, when = rest.partition("\0")
        name = clean_branch(name)
        if not name or name == branch or not when.isdigit() or int(when) < since - CLOCK_SLACK:
            continue
        if _committed(root, oid, since, scope, email):
            elsewhere[name] = Work(name, clean_commit(oid))
    for path, name in worktrees(root) if scope else []:
        if _same_dir(path, root):
            continue
        dirty = [changed for changed, _ in _status(path) or [] if _in_scope(changed, scope)]
        if dirty:
            elsewhere[name or str(path)] = Work(name, "", "uncommitted", dirty)
    if len(elsewhere) == 1:
        return next(iter(elsewhere.values()))
    if elsewhere:
        return Work("", "", "ambiguous")

    if changes:
        # Outside what the task named, but nothing else shows for it.
        return Work(branch, "", "uncommitted", [path for path, _ in changes])
    if not commit or not settled:
        return Work(branch, "", "missing")
    return Work(branch, commit)  # nothing was changed, so nothing is missing
