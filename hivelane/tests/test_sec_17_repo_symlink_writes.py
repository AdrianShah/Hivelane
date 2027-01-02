"""`hivelane up` writes only inside the repo: an agent instruction file or a
project settings file committed as a symlink (or under a symlinked
directory) is never written through to the file it points at."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hivelane import adapters, agent_docs, agent_setup
from hivelane.adapters import base, hook_install


def link(path: Path, target: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        path.symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available here")


@pytest.fixture
def home(tmp_path: Path) -> Path:
    (tmp_path / "src" / "repo").mkdir(parents=True)
    return tmp_path


def test_symlinked_agents_md_is_not_written_through(home: Path) -> None:
    repo = home / "src" / "repo"
    outside = home / "ssh_config_dummy"
    outside.write_text("Host dummy\n", encoding="utf-8")
    link(repo / "AGENTS.md", "../../ssh_config_dummy")

    assert agent_docs.targets(repo) == []
    assert agent_docs.skipped(repo) == [repo / "AGENTS.md"]
    assert agent_docs.pending(repo) == []
    assert agent_docs.apply(repo) == []
    assert outside.read_text(encoding="utf-8") == "Host dummy\n"
    assert (repo / "AGENTS.md").is_symlink()


def test_dangling_symlink_does_not_create_the_outside_file(home: Path) -> None:
    repo = home / "src" / "repo"
    link(repo / "AGENTS.md", "../../created_by_hivelane")
    agent_docs.apply(repo)
    assert not (home / "created_by_hivelane").exists()


def test_symlinked_cursor_dir_is_not_written_into(home: Path) -> None:
    repo = home / "src" / "repo"
    (home / "elsewhere").mkdir()
    link(repo / ".cursor", "../../elsewhere")
    (repo / "AGENTS.md").write_text("# Repo\n", encoding="utf-8")

    changes = agent_docs.apply(repo)

    assert [(c.path.name, c.action) for c in changes] == [("AGENTS.md", "added")]
    assert not (home / "elsewhere" / "rules").exists()


def test_setup_agent_docs_warns_about_a_skipped_symlink(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = home / "src" / "repo"
    outside = home / "dummy.md"
    outside.write_text("keep\n", encoding="utf-8")
    link(repo / "CLAUDE.md", "../../dummy.md")
    (repo / "AGENTS.md").write_text("# Repo\n", encoding="utf-8")

    agent_setup.setup_agent_docs(repo, skip=False, assume_yes=True)

    assert "CLAUDE.md is a symlink" in capsys.readouterr().out
    assert outside.read_text(encoding="utf-8") == "keep\n"
    assert agent_docs.BEGIN in (repo / "AGENTS.md").read_text(encoding="utf-8")


@pytest.mark.parametrize("agent", ["claude-code", "cursor"])
def test_project_hook_install_refuses_a_symlinked_settings_file(home: Path, agent: str) -> None:
    repo = home / "src" / "repo"
    adapter = adapters.load(agent)
    path = adapter.settings_path(base.PROJECT_SCOPE, repo)
    outside = home / "dummy_user_settings.json"
    outside.write_text('{"keep": 1}', encoding="utf-8")
    link(path, "../../../dummy_user_settings.json")

    with pytest.raises(hook_install.SettingsError):
        adapter.install(base.PROJECT_SCOPE, repo)
    with pytest.raises(hook_install.SettingsError):
        adapter.uninstall(base.PROJECT_SCOPE, repo)
    assert json.loads(outside.read_text(encoding="utf-8")) == {"keep": 1}
    assert path.is_symlink()


def test_project_hook_install_refuses_a_symlinked_config_dir(home: Path) -> None:
    repo = home / "src" / "repo"
    (home / "elsewhere").mkdir()
    link(repo / ".claude", "../../elsewhere")
    with pytest.raises(hook_install.SettingsError):
        adapters.load("claude-code").install(base.PROJECT_SCOPE, repo)
    assert list((home / "elsewhere").iterdir()) == []


def test_project_hook_install_still_writes_a_regular_file(home: Path) -> None:
    repo = home / "src" / "repo"
    assert adapters.load("claude-code").install(base.PROJECT_SCOPE, repo)
    assert "hooks" in json.loads((repo / ".claude" / "settings.json").read_text(encoding="utf-8"))


def test_status_line_is_not_written_through_a_symlink(home: Path) -> None:
    repo = home / "src" / "repo"
    outside = home / "dummy_user_settings.json"
    outside.write_text('{"keep": 1}', encoding="utf-8")
    link(repo / ".claude" / "settings.json", "../../../dummy_user_settings.json")

    agent_setup.offer_status_line(repo, choice=True)

    assert json.loads(outside.read_text(encoding="utf-8")) == {"keep": 1}
