"""`hivelane up` in a brand-new repo keeps one room while the repo grows an
identity: no commits, then a first commit, then an origin. Each step changes
compute_repo_id, and each used to make the next `up` create another room."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from hivelane import cli, cli_common, gitinfo, repos, up
from hivelane import config as cfg
from hivelane.tests.cli_fakes import Machine, machine  # noqa: F401  (fixture)

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")

ORIGIN = "https://github.com/acme/widget.git"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.com",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "core.hooksPath=/dev/null",
            *args,
        ],
        check=True,
        capture_output=True,
        text=True,
    )


@pytest.fixture
def new_repo(machine: Machine) -> Path:  # noqa: F811
    shutil.rmtree(machine.repo / ".git")
    _git(machine.repo, "init", "-q")
    return machine.repo


def test_the_room_survives_the_first_commit_and_a_new_origin(
    machine: Machine,
    new_repo: Path,
    capsys: pytest.CaptureFixture[str],  # noqa: F811
) -> None:
    machine.relay.owner_token = "owner-secret"
    assert cli.main(["up"]) == 0
    assert cli.main(["up"]) == 0
    _git(new_repo, "commit", "--allow-empty", "-q", "-m", "init")
    assert cli.main(["up"]) == 0
    _git(new_repo, "remote", "add", "origin", ORIGIN)
    assert cli.main(["up"]) == 0

    rooms = {call[3].room for call in machine.service.called("connect_repo")}
    assert rooms == {"K7Q2XM"}
    assert len(machine.relay.created_bodies) == 1
    assert cfg.remembered_room(gitinfo.compute_repo_id(new_repo)) is not None


def test_the_daemon_finds_the_room_of_a_repo_without_an_identity(machine: Machine, new_repo: Path) -> None:  # noqa: F811
    assert cli.main(["up"]) == 0
    found = repos.discover_repo(str(new_repo))
    assert found is not None and found[0].room == "K7Q2XM"


def test_the_owner_ties_the_room_to_the_new_identity(
    machine: Machine,
    new_repo: Path,
    monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    bound: list[tuple[str, str]] = []
    monkeypatch.setattr(up, "bind_room_repo", lambda relay, room, owner, key: bound.append((room, key)) or True)
    machine.relay.owner_token = "owner-secret"
    assert cli.main(["up"]) == 0
    assert bound == []
    _git(new_repo, "remote", "add", "origin", ORIGIN)
    assert cli.main(["up"]) == 0
    assert cli.main(["up"]) == 0
    assert bound == [("K7Q2XM", gitinfo.repo_lookup_key(gitinfo.compute_repo_id(new_repo)))]


def test_a_different_repo_at_the_same_path_does_not_inherit_the_room(machine: Machine, new_repo: Path) -> None:  # noqa: F811
    assert cli.main(["up"]) == 0
    shutil.rmtree(new_repo / ".git")
    _git(new_repo, "init", "-q")
    assert cfg.room_of_checkout(new_repo, "") is None


def test_leave_forget_forgets_it(machine: Machine, new_repo: Path) -> None:  # noqa: F811
    assert cli.main(["up"]) == 0
    assert cli.main(["leave", "--forget"]) == 0
    assert cfg.room_of_checkout(new_repo, "") is None


def test_a_repo_with_an_origin_gets_no_checkout_id(machine: Machine, new_repo: Path) -> None:  # noqa: F811
    _git(new_repo, "remote", "add", "origin", ORIGIN)
    assert cli.main(["up"]) == 0
    assert not (new_repo / ".git" / gitinfo.CHECKOUT_ID_FILE).exists()


def test_outside_git_it_says_to_init(
    machine: Machine, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:  # noqa: F811
    monkeypatch.setattr(cli_common, "find_git_root", lambda start=None: None)
    assert cli.main(["up"]) == 2
    assert "git init" in capsys.readouterr().err
