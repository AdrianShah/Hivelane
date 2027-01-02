"""Finding finished work and telling whether it landed, in real repositories."""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from hivelane import landing_git as lg

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")


def git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True).stdout.strip()


def commit(root: Path, path: str, text: str = "x\n", *, email: str = "ada@x", when: float | None = None) -> str:
    (root / path).parent.mkdir(parents=True, exist_ok=True)
    (root / path).write_text(text)
    git(root, "add", "-A")
    stamp = f"{int(when if when is not None else time.time())} +0000"
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": email,
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": email,
        "GIT_AUTHOR_DATE": stamp,
        "GIT_COMMITTER_DATE": stamp,
    }
    subprocess.run(["git", "-C", str(root), "commit", "-q", "-m", f"edit {path}"], check=True, env=env)
    return git(root, "rev-parse", "HEAD")


def make_clone(tmp_path: Path, name: str = "clone") -> Path:
    remote = tmp_path / "origin.git"
    if not remote.exists():
        seed = tmp_path / "seed"
        seed.mkdir()
        git(seed, "init", "-q", "-b", "main")
        commit(seed, "README.md", when=time.time() - 86400)
        git(tmp_path, "clone", "-q", "--bare", str(seed), str(remote))
    clone = tmp_path / name
    git(tmp_path, "clone", "-q", str(remote), str(clone))
    git(clone, "config", "user.email", "ada@x")
    git(clone, "config", "user.name", "ada")
    return clone


@pytest.fixture
def clone(tmp_path: Path) -> Path:
    return make_clone(tmp_path)


def task(**fields: Any) -> dict[str, Any]:
    return {"claimed_at": time.time() - 60, "files": [], "areas": ["api"], **fields}


@pytest.mark.parametrize(
    "value",
    [
        "-rf",
        "--upload-pack=x",
        "a..b",
        "a b",
        "a:b",
        "h:0123",
        "x\u202ey",
        "x\x1b[1m",
        "a@{1}",
        "a//b",
        "a/.b",
        "x.lock",
        "HEAD",
        "@",
        "a\\b",
        "/a",
        "a/",
        "",
        None,
        7,
        "a" * 201,
    ],
)
def test_odd_branch_names_are_refused(value: Any) -> None:
    assert lg.clean_branch(value) == ""


def test_a_branch_a_shell_would_act_on_is_a_ref_but_never_printed() -> None:
    for name in ("x;id", "$(id)", "a`id`", "a'b", "a|b", "a&b"):
        assert lg.clean_branch(name) == name
        assert lg.shell_safe(name) == ""
    assert lg.shell_safe("feature/api-2") == "feature/api-2"


@pytest.mark.parametrize("value", ["--all", "HEAD", "main", "abc", "h:" + "a" * 40, "a" * 65, "g" * 40, None])
def test_only_hex_is_a_commit(value: Any) -> None:
    assert lg.clean_commit(value) == ""


def test_a_commit_is_contained_once_pushed(clone: Path) -> None:
    ref = lg.shared_ref(clone)
    assert (ref, lg.short(ref)) == ("refs/remotes/origin/main", "main")
    made = commit(clone, "api/a.py")
    stamp = lg.refs_stamp(clone, ref)
    assert lg.contains(clone, ref, made) is False
    git(clone, "push", "-q", "origin", "main")
    assert lg.contains(clone, ref, made) is True
    assert lg.refs_stamp(clone, ref) != stamp
    assert lg.contains(clone, ref, "0" * 40) is None  # not in this clone


def test_a_rebased_push_still_counts(tmp_path: Path, clone: Path) -> None:
    made = commit(clone, "api/a.py")
    other = make_clone(tmp_path, "other")
    commit(other, "web/b.ts", email="sam@x")
    git(other, "push", "-q", "origin", "main")
    git(clone, "pull", "-q", "--rebase", "origin", "main")
    git(clone, "push", "-q", "origin", "main")
    assert git(clone, "rev-parse", "HEAD") != made
    assert lg.contains(clone, "refs/remotes/origin/main", made) is True


def test_nothing_is_fetched(tmp_path: Path, clone: Path) -> None:
    other = make_clone(tmp_path, "other")
    made = commit(other, "web/b.ts")
    git(other, "push", "-q", "origin", "main")
    before = git(clone, "rev-parse", "origin/main")
    assert lg.contains(clone, lg.shared_ref(clone), made) is None
    assert git(clone, "rev-parse", "origin/main") == before


def test_the_shared_branch_is_the_named_one_then_the_remotes_default(clone: Path) -> None:
    git(clone, "push", "-q", "origin", "main:trunk")
    assert lg.shared_ref(clone, "trunk") == "refs/remotes/origin/trunk"
    assert lg.shared_ref(clone, "--evil") == "refs/remotes/origin/main"
    assert lg.shared_ref(clone, "gone") == "refs/remotes/origin/main"


def test_no_remote_means_no_shared_branch(tmp_path: Path) -> None:
    root = tmp_path / "solo"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    assert lg.shared_ref(root) == ""
    assert lg.locate(root, task()).problem == "missing"


def test_committed_work_is_found_where_the_task_was_finished(clone: Path) -> None:
    git(clone, "switch", "-q", "-c", "api-work")
    made = commit(clone, "api/a.py")
    assert lg.locate(clone, task()) == lg.Work("api-work", made)


def test_uncommitted_work_never_records_the_commit_before_it(clone: Path) -> None:
    # HEAD is on the shared branch: recording it would call this landed.
    (clone / "api").mkdir()
    (clone / "api" / "a.py").write_text("x\n")
    work = lg.locate(clone, task())
    assert (work.commit, work.problem, work.dirty) == ("", "uncommitted", ["api/a.py"])
    # Written somewhere the task did not name: still not committed.
    assert lg.locate(clone, task(areas=["server"])).problem == "uncommitted"
    # Without files or areas a stray new file does not hide a commit.
    made = commit(clone, "lib.py")
    (clone / "scratch.txt").write_text("x\n")
    assert lg.locate(clone, task(areas=[])).commit == made


def test_what_hivelane_up_wrote_is_not_the_tasks_work(clone: Path) -> None:
    (clone / ".hivelane.toml").write_text('room = "R"\n')
    assert lg.locate(clone, task()).commit == git(clone, "rev-parse", "HEAD")


def test_a_teammates_pulled_commit_is_not_our_work(clone: Path) -> None:
    commit(clone, "api/theirs.py", email="sam@x")
    assert lg.locate(clone, task(), settled=False).problem == "missing"


def test_work_on_another_branch_or_worktree_is_found(tmp_path: Path, clone: Path) -> None:
    git(clone, "switch", "-q", "-c", "api-work")
    made = commit(clone, "api/a.py")
    git(clone, "switch", "-q", "main")
    assert lg.locate(clone, task()) == lg.Work("api-work", made)

    tree = tmp_path / "tree"
    git(clone, "worktree", "add", "-q", "-b", "web-work", str(tree), "main")
    (tree / "web").mkdir()
    (tree / "web" / "b.ts").write_text("x\n")
    work = lg.locate(clone, task(areas=["web"]))
    assert (work.branch, work.commit, work.problem) == ("web-work", "", "uncommitted")
    made = commit(tree, "web/b.ts")
    assert lg.locate(clone, task(areas=["web"])) == lg.Work("web-work", made)
    # Seen from the linked worktree too, where refs live in the main checkout.
    git(tree, "push", "-q", "origin", "web-work:main")
    assert lg.contains(tree, lg.shared_ref(tree), made) is True
    assert lg.refs_stamp(tree, "refs/remotes/origin/main") == lg.refs_stamp(clone, "refs/remotes/origin/main")


def test_two_candidates_are_not_guessed_between(clone: Path) -> None:
    for name in ("one", "two"):
        git(clone, "switch", "-q", "-c", name, "main")
        commit(clone, "api/a.py", f"{name}\n")
    git(clone, "switch", "-q", "main")
    assert lg.locate(clone, task()).problem == "ambiguous"
