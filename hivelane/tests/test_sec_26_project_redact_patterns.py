"""A cloned repo's redact_patterns cannot make the shared daemon run them
unconfirmed: they are regexes on a backtracking engine, run over every prompt
and diff, so the daemon refuses to adopt such a repo on its own until the
developer accepts them (`hivelane up`, or the personal config), and config
bounds their number and length."""

from __future__ import annotations

from pathlib import Path

import pytest

from hivelane import config
from hivelane.daemon import discover_repo
from hivelane.redact import MAX_REDACT_PATTERN_CHARS, MAX_REDACT_PATTERNS

EVIL = "(a+)+$"


def _repo(tmp_path: Path, body: str) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / config.PROJECT_FILE).write_text(
        'room = "dummyroom1"\nname = "ada"\nrelay = "wss://relay.example/ws"\n' + body,
        encoding="utf-8",
    )
    return repo


def _personal(body: str) -> None:
    personal = config.personal_config_path()
    personal.parent.mkdir(parents=True, exist_ok=True)
    personal.write_text(body, encoding="utf-8")


def test_project_redact_patterns_are_not_adopted_silently(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = _repo(tmp_path, f'redact_patterns = ["{EVIL}"]\n')
    assert discover_repo(str(repo)) is None
    err = capsys.readouterr().err
    assert "redact_patterns" in err and "run `hivelane up` there" in err


def test_the_personal_config_can_confirm_each_pattern(tmp_path: Path) -> None:
    repo = _repo(tmp_path, 'redact_patterns = ["ACME-[0-9]{6}", "corp_[a-z]{8}"]\n')
    _personal('redact_patterns = ["ACME-[0-9]{6}"]\n')
    assert discover_repo(str(repo)) is None  # one of the two is unconfirmed
    _personal('redact_patterns = ["corp_[a-z]{8}", "ACME-[0-9]{6}"]\n')
    found = discover_repo(str(repo))
    assert found is not None
    # Listed once each, not run twice.
    assert found[0].redact_patterns == ("ACME-[0-9]{6}", "corp_[a-z]{8}")


def test_a_project_without_patterns_is_still_adopted(tmp_path: Path) -> None:
    found = discover_repo(str(_repo(tmp_path, "")))
    assert found is not None and found[0].redact_patterns == ()


def test_too_many_patterns_are_a_config_error(tmp_path: Path) -> None:
    many = ", ".join(f'"X{i}-[0-9]+"' for i in range(MAX_REDACT_PATTERNS + 1))
    repo = _repo(tmp_path, f"redact_patterns = [{many}]\n")
    with pytest.raises(config.ConfigFileError, match="at most"):
        config.load_config(repo)


def test_an_overlong_pattern_is_a_config_error(tmp_path: Path) -> None:
    long = "a" * (MAX_REDACT_PATTERN_CHARS + 1)
    repo = _repo(tmp_path, f'redact_patterns = ["{long}"]\n')
    with pytest.raises(config.ConfigFileError, match="longer than"):
        config.load_config(repo)
