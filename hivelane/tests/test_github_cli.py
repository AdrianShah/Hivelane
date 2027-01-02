"""`hivelane github mirror`: the person decides at a terminal, after being
told who will read the plan; the daemon does the rest."""

from __future__ import annotations

from typing import Any

import pytest

from hivelane import cli, github_cli, github_mirror, negotiate_cli
from hivelane.tests.cli_fakes import Machine, machine  # noqa: F401  (fixture)
from hivelane.tests.github_fakes import KEY, REPO, REPO_ID, SETTING

pytestmark = pytest.mark.usefixtures("machine")

CHECK = {
    "ok": True,
    "repo": REPO,
    "id": 77,
    "visibility": "private",
    "login": "octo",
    "held": False,
    "holder": "",
    "key": KEY,
}
REPORT = {
    "ok": True,
    "on": True,
    "repo": REPO,
    "visibility": "private",
    "mirrored": 2,
    "waiting": 0,
    "problem": "",
    "held": False,
}


def answers(m: Machine, **replies: dict[str, Any]) -> list[dict[str, Any]]:
    sent: list[dict[str, Any]] = []
    m.service.running = True

    def request(port: int, method: str, path: str, body: Any = None, timeout: float = 0.0) -> Any:
        assert (method, path) == ("POST", "/github")
        sent.append(body)
        return replies[body["op"]]

    m.service._request = request
    return sent


@pytest.fixture
def person(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Someone at a terminal who types back the code; the prompts they saw."""
    prompts: list[str] = []

    def type_code(prompt: str) -> str:
        prompts.append(prompt)
        return prompt.rsplit("type ", 1)[1].rstrip(": ")

    monkeypatch.setattr(github_cli, "is_terminal", lambda: True)
    monkeypatch.setattr(negotiate_cli, "is_terminal", lambda: True)
    monkeypatch.setattr(negotiate_cli, "read_line", type_code)
    return prompts


def test_on_needs_a_person_and_asks_nothing_of_github_without_one(
    machine: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    sent = answers(machine, check=CHECK, sync=REPORT)
    assert cli.main(["github", "mirror", "on"]) == 1
    assert "at a terminal" in capsys.readouterr().err
    assert sent == [] and github_mirror.load_settings() == {}


def test_on_a_public_repo_says_the_plan_becomes_public(
    machine: Machine, person: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    sent = answers(machine, check={**CHECK, "visibility": "public"}, sync=REPORT)
    assert cli.main(["github", "mirror", "on"]) == 0
    out = capsys.readouterr().out
    assert f"{REPO} is PUBLIC" in out and "makes this room's plan public" in out and "opened by octo" in out
    assert "to confirm making this plan public" in out
    assert len(person[0]) < 40  # the code fits a narrow terminal
    assert [body["op"] for body in sent] == ["check", "sync"]
    assert github_mirror.load_settings() == {KEY: github_mirror.Setting(REPO, 77, "public")}


def test_a_wrong_code_changes_nothing(machine: Machine, person: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    sent = answers(machine, check=CHECK, sync=REPORT)
    monkeypatch.setattr(negotiate_cli, "read_line", lambda prompt: "yes")
    assert cli.main(["github", "mirror", "on"]) == 1
    assert [body["op"] for body in sent] == ["check"] and github_mirror.load_settings() == {}


def test_on_is_refused_in_an_encrypted_room(
    machine: Machine, person: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    answers(machine, check={"ok": False, "reason": "encrypted"})
    assert cli.main(["github", "mirror", "on"]) == 1
    assert "end-to-end encrypted" in capsys.readouterr().err and not person
    assert github_mirror.load_settings() == {}


def test_on_is_refused_while_another_machine_mirrors(
    machine: Machine, person: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    sent = answers(machine, check={**CHECK, "held": True, "holder": "bob"}, sync=REPORT)
    assert cli.main(["github", "mirror", "on"]) == 1
    assert "bob's machine already mirrors" in capsys.readouterr().err and not person
    assert cli.main(["github", "mirror", "on", "--take-over"]) == 0
    assert sent[-1]["take_over"] is True and github_mirror.load_settings() == {KEY: SETTING}


def test_losing_the_race_leaves_it_off(machine: Machine, person: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    answers(machine, check=CHECK, sync={**REPORT, "held": True, "problem": "bob's machine already mirrors this repo"})
    assert cli.main(["github", "mirror", "on"]) == 1
    assert "not turned on: bob's" in capsys.readouterr().err and github_mirror.load_settings() == {}


def test_off_works_without_a_terminal_or_a_daemon(
    machine: Machine, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from hivelane import repos

    monkeypatch.setattr(repos, "repo_id_for", lambda root: REPO_ID)
    github_mirror.turn_on(KEY, SETTING)
    assert cli.main(["github", "mirror", "off"]) == 0
    captured = capsys.readouterr()
    assert "mirror is off" in captured.out and "label may still be" in captured.err
    assert github_mirror.load_settings() == {}
    answers(machine, off={"ok": True, "released": False})
    assert cli.main(["github", "mirror", "off"]) == 0
    assert "was not on" in capsys.readouterr().out


def test_status_and_sync_report_trouble(machine: Machine, capsys: pytest.CaptureFixture[str]) -> None:
    trouble = {**REPORT, "problem": "GitHub asked\x1b[2J to slow down", "retry_in": 90, "waiting": 3}
    answers(machine, status=trouble, sync={"ok": False, "reason": "off"})
    assert cli.main(["github", "mirror", "status"]) == 1
    captured = capsys.readouterr()
    assert "3 still to publish" in captured.out and "tries again in 90 s" in captured.err and "\x1b" not in captured.err
    assert cli.main(["github", "mirror", "sync"]) == 1
    assert "mirror is off" in capsys.readouterr().err
    answers(machine, status={"ok": True, "on": False, "encrypted": True})
    assert cli.main(["github", "mirror", "status"]) == 0
    assert "off for this repo" in capsys.readouterr().out
