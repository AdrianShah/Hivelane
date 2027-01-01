"""A cwd inside an uncoordinated git repository belongs to that repository:
cwd-only events (prompts, plans) from it must not be routed to a project
nested below it, such as a vendored library or a submodule carrying its own
.hivelane.toml."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from hivelane import daemon as daemon_module
from hivelane import repos
from hivelane import hook_fast
from hivelane.daemon import Daemon
from hivelane.repos import find_nested_project
from hivelane.events import NormalizedEvent

NESTED_PROJECT = 'room = "ABCD2345"\nrelay = "ws://127.0.0.1:9/ws"\n'


@pytest.fixture(autouse=True)
def isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    monkeypatch.setenv("HIVELANE_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("HIVELANE_NAME", raising=False)
    monkeypatch.delenv("HIVELANE_RELAY", raising=False)
    monkeypatch.setattr(repos, "_repo_ids", {})
    monkeypatch.setattr(repos, "_repo_roots", {})
    monkeypatch.setattr(repos, "compute_repo_id", lambda root: f"id-{root.name}")
    monkeypatch.setattr(daemon_module, "default_name", lambda root=None: "dummydev")
    monkeypatch.setattr(repos, "default_name", lambda root=None: "dummydev")
    yield


def enclosing_repo(tmp_path: Path, nested_has_git: bool) -> tuple[Path, Path]:
    outer = tmp_path / "private-app"
    (outer / ".git").mkdir(parents=True)
    (outer / "src").mkdir()
    nested = outer / "vendor" / "somelib"
    nested.mkdir(parents=True)
    if nested_has_git:
        (nested / ".git").mkdir()
    (nested / ".hivelane.toml").write_text(NESTED_PROJECT, encoding="utf-8")
    return outer.resolve(), nested.resolve()


@pytest.mark.parametrize("nested_has_git", [True, False])
def test_no_nested_project_for_a_cwd_inside_a_git_repo(tmp_path: Path, nested_has_git: bool) -> None:
    outer, _nested = enclosing_repo(tmp_path, nested_has_git)
    assert find_nested_project(str(outer)) is None
    assert find_nested_project(str(outer / "src")) is None
    assert hook_fast.find_nested_project_file(str(outer)) is None


def test_plain_folder_above_a_project_still_finds_it(tmp_path: Path) -> None:
    outer = tmp_path / "work"
    inner = outer / "app"
    (inner / ".git").mkdir(parents=True)
    (inner / ".hivelane.toml").write_text(NESTED_PROJECT, encoding="utf-8")
    assert find_nested_project(str(outer)) == inner.resolve()
    assert hook_fast.find_nested_project_file(str(outer)) == str(inner / ".hivelane.toml")


def event(kind: str, cwd: Path, **fields: Any) -> NormalizedEvent:
    return NormalizedEvent(kind=kind, agent="claude-code", session_id="s1", cwd=str(cwd), **fields)  # type: ignore[arg-type]


def test_cwd_only_events_from_an_uncoordinated_repo_are_not_adopted(tmp_path: Path) -> None:
    outer, _nested = enclosing_repo(tmp_path, nested_has_git=True)
    registered: list[Any] = []

    async def scenario() -> None:
        daemon = Daemon(batch_seconds=0.05)
        original = daemon.register

        async def spy(*args: Any, **kwargs: Any) -> Any:
            registered.append((args, kwargs))
            return await original(*args, **kwargs)

        daemon.register = spy  # type: ignore[method-assign]
        await daemon.start()
        try:
            intent = event("intent", outer, prompt="DUMMY-PROMPT about private-app")
            plan = event(
                "plan",
                outer,
                summary="DUMMY-PLAN summary",
                files=["src/app.py"],
                symbols=["dummy_handler"],
                steps=[{"id": "1", "content": "Dummy step", "status": "in_progress"}],
            )
            assert await daemon._route(intent) is None
            await daemon.handle_event(intent)
            await daemon.handle_event(plan)
            assert await daemon._route(plan) is None
            assert "s1" not in daemon._session_roots
            assert not daemon._bindings
        finally:
            await daemon.aclose()

    asyncio.run(scenario())
    assert registered == []
