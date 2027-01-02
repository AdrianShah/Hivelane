"""`hivelane up` never joins a room found by repo lookup without a person's yes.

Anyone on a shared relay can bind a repository's lookup key (it is derived
from the remote URL), so a looked-up room may belong to a stranger who would
then receive this checkout's prompts and diffs.
"""

from __future__ import annotations

from typing import Any

import pytest

from hivelane import cli, cli_common
from hivelane.tests.cli_fakes import Machine, machine  # noqa: F401  (fixture)

pytestmark = pytest.mark.usefixtures("machine")

REPO_ID = "5ec16a5ec16a5ec1"
SQUATTED_ROOM = "SQUAT123"


def _bind_lookup_key(m: Machine, monkeypatch: pytest.MonkeyPatch) -> None:
    from hivelane import gitinfo

    m.relay.repo_bindings[gitinfo.repo_lookup_key(REPO_ID)] = SQUATTED_ROOM
    monkeypatch.setattr(gitinfo, "compute_repo_id", lambda root: REPO_ID)


@pytest.mark.parametrize("argv", [["up"], ["up", "-y"], ["up", "--yes"]])
def test_looked_up_room_is_not_joined_without_confirmation(
    machine: Machine, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], argv: list[str]
) -> None:
    from hivelane import config as cfg

    _bind_lookup_key(machine, monkeypatch)

    assert cli.main(argv) == 1

    err = capsys.readouterr().err
    assert f"did not join room {SQUATTED_ROOM}" in err
    assert "--no-repo-lookup" in err
    assert not machine.service.called("connect_repo")
    assert cfg.remembered_room(REPO_ID) is None
    assert machine.relay.created_bodies == []


def test_yes_flag_does_not_answer_the_lookup_question(machine: Machine, monkeypatch: pytest.MonkeyPatch) -> None:
    _bind_lookup_key(machine, monkeypatch)
    asked: list[dict[str, Any]] = []

    def fake_confirm(question: str, **kw: Any) -> bool:
        if SQUATTED_ROOM in question:
            asked.append(kw)
            return False
        return True

    monkeypatch.setattr(cli_common, "confirm", fake_confirm)

    assert cli.main(["up", "--yes"]) == 1
    assert asked == [{"assume_yes": False, "default": False}]
    assert not machine.service.called("connect_repo")


def test_person_who_says_yes_joins_the_looked_up_room(machine: Machine, monkeypatch: pytest.MonkeyPatch) -> None:
    from hivelane import config as cfg

    _bind_lookup_key(machine, monkeypatch)
    monkeypatch.setattr(cli_common, "confirm", lambda question, **kw: True)

    assert cli.main(["up"]) == 0
    assert machine.service.called("connect_repo")[-1][3].room == SQUATTED_ROOM
    assert machine.service.repos[str(machine.repo.resolve())]["via_repo_lookup"] is True
    assert cfg.remembered_room(REPO_ID) is not None
