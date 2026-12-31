"""What a directory on this machine is to the daemon: which repo it belongs
to, what that repo's files are called, who the repo is, and whether it says
which room to join.

Everything is keyed on the repo root, because teammates' agents run in
different directories. What the hook path asks for on every event is cached
here, per process. Nothing here knows of a connection or of the daemon.
"""

from __future__ import annotations

import os
import sys
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Optional

from hivelane.config import (
    PROJECT_FILE,
    ConfigFileError,
    HivelaneConfig,
    load_config,
    room_of_checkout,
    unconfirmed_project_optouts,
)
from hivelane.gitinfo import compute_repo_id, run_git
from hivelane.names import default_name

REPO_ROOT_CACHE_SIZE = 64

# `git ls-files` (plan candidate resolution) is re-run at most this often.
LS_FILES_SECONDS = 60.0
MAX_PLAN_FILES = 50

# Looking for a .hivelane.toml *below* a cwd outside every repo: how deep, and
# how many directories at most, so a chat started in a home folder stays cheap.
NESTED_SEARCH_DEPTH = 3
NESTED_SEARCH_DIRS = 4000
_NESTED_SKIP = frozenset({"node_modules", "__pycache__", "venv", "env", "dist", "build", "target", "site-packages"})


def relative_path(file_path: str, cwd: str) -> str:
    path = Path(file_path)
    try:
        return path.relative_to(Path(cwd)).as_posix()
    except ValueError:
        return path.as_posix()


_repo_roots: dict[str, Optional[Path]] = {}


def repo_root(start: str) -> Optional[Path]:
    """Nearest ancestor containing .git, or None outside a repo.

    Walked on the filesystem rather than shelled out to git: pre_edit is on the
    agent's blocking hook path. .git is a file in worktrees, so existence is the
    test, not is_dir.
    """
    if start in _repo_roots:
        return _repo_roots[start]
    root: Optional[Path] = None
    try:
        current = Path(start).resolve() if start else Path.cwd()
        for candidate in (current, *current.parents):
            if (candidate / ".git").exists():
                root = candidate
                break
    except OSError:
        root = None
    if len(_repo_roots) > REPO_ROOT_CACHE_SIZE:
        _repo_roots.clear()
    _repo_roots[start] = root
    return root


def repo_relative_path(
    file_path: str, cwd: str, root: Optional[Path] = None
) -> str:
    """Path key shared by every agent in the room.

    Keyed on the repo root, not the agent's cwd: teammates run their agents from
    different directories, and a cwd-relative key makes the same file look like
    two files, so no overlap is ever detected. An explicit root (the daemon's
    --root, or a registered repo's root) replaces discovery, which is the only
    shared anchor outside git.
    """
    if root is None:
        root = repo_root(cwd)
    if root is not None:
        try:
            return Path(file_path).resolve().relative_to(root).as_posix()
        except (ValueError, OSError):
            pass
    return relative_path(file_path, cwd)


def resolves_inside(file_path: str, cwd: str, root: Path) -> bool:
    """Whether the file really lives in the repo once symlinks are followed.
    A link committed or made in the work tree can point anywhere (../.env,
    ~/.netrc); its text must never be shared under the link's in-repo name,
    where withholding and redaction only ever see that name."""
    try:
        real = (Path(cwd) / file_path).resolve()
        return real.is_relative_to(root) or real.is_relative_to(root.resolve())
    except (OSError, ValueError):
        return False


def linked_worktree(root: Optional[Path]) -> str:
    """The directory name of root when it is a linked git worktree (its .git
    is a file pointing into the main repository), else "". A main checkout
    and a path outside git are both "".

    Display only: a worktree's edits are already judged per branch by the
    relay (different branches warn of a merge conflict instead of blocking)."""
    if root is None:
        return ""
    try:
        return root.name if (root / ".git").is_file() else ""
    except OSError:
        return ""


_ls_files: dict[str, tuple[float, list[str]]] = {}


def tracked_files(root: Optional[Path], now: Optional[float] = None) -> list[str]:
    """`git ls-files` of root (repo-relative, "/"-separated), cached for
    LS_FILES_SECONDS. [] outside a repo or when git fails."""
    if root is None:
        return []
    now = time.monotonic() if now is None else now
    key = str(root)
    cached = _ls_files.get(key)
    if cached is not None and now - cached[0] < LS_FILES_SECONDS:
        return cached[1]
    files = [line for line in run_git(root, "ls-files").splitlines() if line]
    if len(_ls_files) > REPO_ROOT_CACHE_SIZE:
        _ls_files.clear()
    _ls_files[key] = (now, files)
    return files


def resolve_plan_files(candidates: Iterable[str], tracked: list[str]) -> list[str]:
    """Tracked paths a plan's path-like tokens name: an exact repo-relative
    path, or a path suffix ("room.py" -> "server/room.py", at most 3 matches).
    With no tracked list (not a git repo) candidates pass through as given."""
    out: list[str] = []
    tracked_set = set(tracked)
    for raw in candidates:
        cand = raw.replace("\\", "/")
        while cand.startswith("./"):
            cand = cand[2:]
        if not cand or cand.startswith("/") or ".." in cand.split("/"):
            continue
        if not tracked or cand in tracked_set:
            matches = [cand]
        else:
            matches = [t for t in tracked if t.endswith("/" + cand)][:3]
        for match in matches:
            if match not in out:
                out.append(match)
        if len(out) >= MAX_PLAN_FILES:
            break
    return out[:MAX_PLAN_FILES]


# --- repo identity -------------------------------------------------------------

# str(root) -> (repo_id, the git metadata signature it was computed under).
_repo_ids: dict[str, tuple[str, tuple[int, ...]]] = {}


def _identity_signature(root: Path) -> tuple[int, ...]:
    """mtimes of the git files a repo identity derives from: .git/config
    (`git remote add origin` after `hivelane up` changes the id) and HEAD's
    reflog (the first commit gives an origin-less repo its id). A stat or
    two, cheap enough for the hook path."""
    git = root / ".git"
    out: list[int] = []
    for path in (git / "config", git / "logs" / "HEAD", git):
        try:
            out.append(path.stat().st_mtime_ns)
        except OSError:
            out.append(0)
    return tuple(out)


def cached_repo_id(root: Optional[Path]) -> Optional[str]:
    """The cached id for root, "" for no root, or None if not computed yet
    (or the repo's remote / first commit changed since)."""
    if root is None:
        return ""
    cached = _repo_ids.get(str(root))
    if cached is None:
        return None
    if cached[1] != _identity_signature(root):
        return None
    return cached[0]


def repo_id_for(root: Optional[Path]) -> str:
    """compute_repo_id, once per root until its git identity files change.

    The pre_edit hook path cannot afford a git subprocess per call, but a repo
    that gains an origin under a running daemon (`git init`, `hivelane up`,
    then `git remote add origin`) must switch to the id its teammates' clones
    compute, or the relay sees two repos and reports no overlaps.
    """
    if root is None:
        return ""
    cached = cached_repo_id(root)
    if cached is not None:
        return cached
    signature = _identity_signature(root)
    # Only a directory that is itself a repo root gets an identity. An explicit
    # --root that is not one must not inherit an enclosing repo's (a dotfiles
    # repo in $HOME, say): teammates would then get different ids for the same
    # project and stop seeing each other's overlaps.
    repo_id = compute_repo_id(root) if (root / ".git").exists() else ""
    if len(_repo_ids) > REPO_ROOT_CACHE_SIZE:
        _repo_ids.clear()
    _repo_ids[str(root)] = (repo_id, signature)
    return repo_id


# --- finding a project ---------------------------------------------------------


def _find_git_root(cwd: str) -> Optional[Path]:
    try:
        current = Path(cwd).resolve()
    except (OSError, ValueError):
        return None
    for candidate in (current, *current.parents):
        if (candidate / ".git").exists():
            return candidate
    return None


def discover_repo(cwd: str) -> Optional[tuple[HivelaneConfig, str]]:
    """The project or remembered config and display name for an unregistered cwd,
    or None when nothing there says which room to join.

    Blocking (filesystem walk, TOML parse, maybe `git config`): the daemon
    runs it in a worker thread.
    """
    try:
        config = load_config(cwd)
    except ConfigFileError as exc:
        print(f"hivelane: not coordinating {cwd}: {exc}", file=sys.stderr)
        return None
    if not config.room or config.root is None:
        git_root = _find_git_root(cwd)
        if git_root is None:
            return None
        repo_id = repo_id_for(git_root)
        remembered = room_of_checkout(git_root, repo_id)
        if remembered is None:
            return None
        rem_room, rem_relay = remembered
        has_key = config.room_key(rem_room, generic_env=False) is not None
        try:
            config = load_config(
                git_root,
                root=git_root,
                room=rem_room,
                relay=rem_relay,
                e2e=True if has_key else None,
            )
        except ConfigFileError as exc:
            print(f"hivelane: not coordinating {cwd}: {exc}", file=sys.stderr)
            return None
    # A repo the daemon finds on its own may be a fresh clone: its committed
    # file must not be able to turn off transport security or redaction for
    # data leaving this machine. `hivelane up` in the repo is the opt-in.
    optouts = unconfirmed_project_optouts(config)
    if optouts:
        print(
            f"hivelane: not coordinating {config.root}: its .hivelane.toml sets "
            f"{' and '.join(optouts)}; run `hivelane up` there to accept that",
            file=sys.stderr,
        )
        return None
    name = config.name or default_name(config.root)
    if not name:
        print(
            f"hivelane: not coordinating {config.root}: no display name "
            "(set `name` in ~/.hivelane/config.toml or HIVELANE_NAME)",
            file=sys.stderr,
        )
        return None
    return config, name


def find_nested_project(cwd: str) -> Optional[Path]:
    """The one directory below cwd holding a .hivelane.toml, or None (none
    found, or several: then which one a cwd-only event means is a guess).

    For agents started a folder above the repo they work in: their cwd is
    outside it, so walking *up* from the cwd never finds the project.
    A cwd inside a git repository belongs to that repository, coordinated or
    not: a project below it (a vendored library, a submodule) is not where
    its prompts and plans go, so there is no search.
    Breadth-first, hidden and dependency folders skipped, bounded by
    NESTED_SEARCH_DEPTH and NESTED_SEARCH_DIRS. Blocking: run in a thread.
    """
    try:
        start = Path(cwd).resolve()
    except (OSError, ValueError):
        return None
    if not cwd or not start.is_dir() or _find_git_root(cwd) is not None:
        return None
    found: list[Path] = []
    frontier = [start]
    visited = 0
    for _depth in range(NESTED_SEARCH_DEPTH):
        nxt: list[Path] = []
        for directory in frontier:
            try:
                entries = list(os.scandir(directory))
            except OSError:
                continue
            for entry in entries:
                name = entry.name
                if name.startswith(".") or name.lower() in _NESTED_SKIP:
                    continue
                try:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                visited += 1
                if visited > NESTED_SEARCH_DIRS:
                    return found[0] if len(found) == 1 else None
                child = Path(entry.path)
                if (child / PROJECT_FILE).is_file():
                    found.append(child)
                    if len(found) > 1:
                        return None
                    continue  # a project's own subfolders are its business
                nxt.append(child)
        frontier = nxt
    return found[0] if len(found) == 1 else None
