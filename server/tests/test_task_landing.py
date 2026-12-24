"""Landed, not just done: which finished tasks unlock the ones that depend on
them, who may say a task landed, and what the relay itself vouches for."""

from __future__ import annotations

from typing import Any

import pytest

try:
    from server.tasks import TaskBoard, TaskError
except ImportError:  # Render rootDir=server
    from tasks import TaskBoard, TaskError  # type: ignore[no-redef]

T0 = 1_000_000.0


def _refused(reason: str, call: Any, *args: Any, **kwargs: Any) -> None:
    with pytest.raises(TaskError) as info:
        call(*args, **kwargs)
    assert info.value.reason == reason


def _finished(board: TaskBoard, landing: str = "", at: float = T0, **where: Any) -> str:
    """A task sam created and ada finished."""
    task = board.create("sam", at, title="Schema", landing=landing)  # type: ignore[arg-type]
    board.claim("ada", at, task_id=task.task_id)
    board.done("ada", at, task_id=task.task_id, **where)
    return task.task_id


# --- readiness -------------------------------------------------------------------


@pytest.mark.parametrize("landing", ["push", "pr"])
def test_a_tracked_dependency_must_land_first(landing: str) -> None:
    board = TaskBoard()
    dep = _finished(board, landing)
    task = board.create("sam", T0, title="API", depends_on=[dep])
    assert not board.is_ready(task)
    _refused("not_ready", board.claim, "ben", T0, task_id=task.task_id)
    _refused("none_ready", board.claim, "ben", T0, next_ready=True)

    board.land("ada", T0 + 1, task_id=dep, landed=True)
    assert board.claim("ben", T0 + 2, next_ready=True) is task


def test_without_landing_done_is_enough() -> None:
    board = TaskBoard()
    dep = _finished(board, branch="feat", commit="abc")
    assert board.is_ready(board.create("sam", T0, title="API", depends_on=[dep]))


def test_a_cancelled_dependency_holds_nothing_up() -> None:
    board = TaskBoard()
    dep = board.create("sam", T0, title="Schema", landing="pr")
    task = board.create("sam", T0, title="API", depends_on=[dep.task_id])
    board.cancel("sam", T0, task_id=dep.task_id)
    assert board.is_ready(task)


def test_a_draft_cannot_be_claimed() -> None:
    board = TaskBoard()
    task = board.create("sam", T0, title="API")
    task.draft = True
    _refused("not_ready", board.claim, "ada", T0, task_id=task.task_id)
    _refused("none_ready", board.claim, "ada", T0, next_ready=True)
    task.draft = False
    assert board.claim("ada", T0, next_ready=True) is task


# --- pruning -----------------------------------------------------------------------


def test_an_awaited_task_outlives_the_cap_until_it_lands() -> None:
    board = TaskBoard(max_closed=2)
    dep = _finished(board, "pr")
    task = board.create("sam", T0, title="API", depends_on=[dep])
    for i in range(1, 6):
        _finished(board, at=T0 + i)
    assert board.get(dep).status == "done"
    assert not board.is_ready(task)
    # The cap still holds for everything nobody waits for.
    assert len([t for t in board.all() if t.status == "done"]) == 3

    board.land("ada", T0 + 10, task_id=dep, landed=True)
    assert board.is_ready(task)
    assert len([t for t in board.all() if t.status == "done"]) == 2
    # Landed and then pruned: still satisfied.
    for i in range(11, 14):
        _finished(board, at=T0 + i)
    _refused("not_found", board.get, dep)
    assert board.is_ready(task)


def test_an_unlanded_task_nobody_waits_for_is_pruned() -> None:
    board = TaskBoard(max_closed=1)
    dep = _finished(board, "push")
    task = board.create("sam", T0, title="API", depends_on=[dep])
    _finished(board, at=T0 + 1)
    assert board.get(dep)
    board.cancel("sam", T0 + 2, task_id=task.task_id)
    _refused("not_found", board.get, dep)


def test_awaited_tasks_count_towards_the_open_limit() -> None:
    board = TaskBoard(max_open=3)
    deps = [_finished(board, "pr"), _finished(board, "pr")]
    board.create("sam", T0, title="API", depends_on=deps)
    _refused("limit", board.create, "sam", T0, title="more")
    board.land("ada", T0, task_id=deps[0], landed=True)
    assert board.create("sam", T0, title="more")


# --- land ---------------------------------------------------------------------------


def test_done_and_land_record_where_the_work_is() -> None:
    board = TaskBoard()
    task = board.get(_finished(board, "pr", branch="feat/schema", commit="abc123", pr=7))
    assert (task.branch, task.commit, task.pr, task.landed) == ("feat/schema", "abc123", 7, False)
    # What a report leaves out stays.
    board.land("ada", T0 + 1, task_id=task.task_id, commit="def456")
    assert (task.branch, task.commit, task.pr, task.landed) == ("feat/schema", "def456", 7, False)
    board.land("sam", T0 + 2, task_id=task.task_id, landed=True)
    assert task.landed and task.status == "done"
    board.land("ada", T0 + 3, task_id=task.task_id, landed=False)
    assert not task.landed


def test_only_the_finisher_or_creator_lands_a_done_task() -> None:
    board = TaskBoard()
    dep = _finished(board, "pr")
    _refused("not_owner", board.land, "ben", T0, task_id=dep, landed=True)

    task = board.create("sam", T0, title="API", landing="pr")
    _refused("not_done", board.land, "sam", T0, task_id=task.task_id, landed=True)
    board.cancel("sam", T0, task_id=task.task_id)
    _refused("closed", board.land, "sam", T0, task_id=task.task_id, landed=True)
    _refused("not_found", board.land, "sam", T0, task_id="T99", landed=True)

    # A dashboard's creator name is only what its viewer typed.
    typed = board.create("sam", T0, title="Docs", landing="pr", dashboard_key="k" * 32)
    board.claim("ada", T0, task_id=typed.task_id)
    board.done("ada", T0, task_id=typed.task_id)
    _refused("not_owner", board.land, "sam", T0, task_id=typed.task_id, landed=True)
    assert board.land("ada", T0, task_id=typed.task_id, landed=True).landed


def test_repeating_a_land_report_changes_nothing() -> None:
    board = TaskBoard()
    task = board.get(_finished(board, "push"))
    report: dict[str, Any] = {"task_id": task.task_id, "e2e": "blob", "branch": "h:b", "commit": "h:c"}
    board.land("ada", T0 + 1, **report)
    # The blob is what opens the hashes, so it is kept, once.
    assert [n.e2e for n in task.notes] == ["blob"]
    board.land("ada", T0 + 2, **report)
    assert len(task.notes) == 1 and task.updated_at == T0 + 1


# --- link ---------------------------------------------------------------------------


def test_any_member_links_an_issue_but_not_the_pull_request() -> None:
    board = TaskBoard()
    task = board.get(_finished(board, "pr", pr=7))
    board.link("ben", T0, task_id=task.task_id, issue=12)
    assert (task.issue, task.pr) == (12, 7)
    # The pull request decides whether the work landed.
    _refused("not_owner", board.link, "ben", T0, task_id=task.task_id, issue=13, pr=8)
    assert (task.issue, task.pr) == (12, 7)
    # Repeating the number it has is no change.
    board.link("ben", T0, task_id=task.task_id, issue=13, pr=7)
    board.link("sam", T0, task_id=task.task_id, pr=8)
    assert (task.issue, task.pr) == (13, 8)
    board.link("ben", T0, task_id=task.task_id, issue=0)
    assert task.issue == 0
    _refused("invalid", board.link, "ada", T0, task_id=task.task_id)


# --- check, landing, claim_tag, created_bound ----------------------------------------


def test_update_replaces_the_check_and_keeps_landing_unless_given() -> None:
    board = TaskBoard()
    task = board.create("sam", T0, title="API", check="pytest -q", landing="pr")
    board.update("sam", T0, task_id=task.task_id, title="API", check="npm test")
    assert (task.check, task.landing) == ("npm test", "pr")
    board.update("sam", T0, task_id=task.task_id, title="API", landing="push")
    assert (task.check, task.landing) == ("", "push")


def test_two_tagged_chats_of_one_person_do_not_share_a_claim() -> None:
    board = TaskBoard()
    task = board.create("sam", T0, title="API")
    board.claim("ada", T0, task_id=task.task_id, claim_tag="a" * 16)
    _refused("claimed", board.claim, "ada", T0, task_id=task.task_id, claim_tag="b" * 16)
    # The same chat, or a claim that names none, renews as before.
    board.claim("ada", T0 + 1, task_id=task.task_id, claim_tag="a" * 16)
    board.claim("ada", T0 + 2, task_id=task.task_id)
    assert task.claim_tag == "a" * 16
    board.release("ada", T0 + 3, task_id=task.task_id)
    assert task.claim_tag == ""

    # An untagged claim is adopted by the first chat that names itself.
    board.claim("ada", T0 + 4, task_id=task.task_id)
    board.claim("ada", T0 + 5, task_id=task.task_id, claim_tag="b" * 16)
    assert task.claim_tag == "b" * 16


def test_a_lapsed_claim_forgets_its_chat() -> None:
    board = TaskBoard()
    task = board.create("sam", T0, title="API", claim=True, claim_tag="a" * 16, lease_seconds=60)
    assert task.claim_tag == "a" * 16
    board.sweep(T0 + 61)
    assert task.claim_tag == ""


def test_created_bound_does_not_survive_someone_elses_edit() -> None:
    board = TaskBoard()
    task = board.create("sam", T0, title="API", created_bound=True)
    board.update("sam", T0, task_id=task.task_id, title="API v2", author_bound=True)
    assert task.created_bound
    # ada is bound too, but these are no longer sam's words.
    board.claim("ada", T0, task_id=task.task_id)
    board.update("ada", T0, task_id=task.task_id, title="Something else", author_bound=True)
    board.release("ada", T0, task_id=task.task_id)
    assert task.created_by == "sam" and not task.created_bound

    # Someone unverified under sam's name does not keep it either.
    other = board.create("sam", T0, title="API", created_bound=True)
    board.update("sam", T0, task_id=other.task_id, title="API", author_bound=False)
    assert not other.created_bound
    # A dashboard's task never has it.
    typed = board.create("sam", T0, title="x", dashboard_key="k" * 32, created_bound=True)
    assert not typed.created_bound
