from __future__ import annotations

import pytest

from hivelane import plan_digest

TASK = {
    "title": "Add login",
    "body": "Use sessions",
    "files": ["api/auth.py"],
    "areas": ["api"],
    "check": "pytest",
    "landing": "pr",
}


@pytest.mark.parametrize("field", plan_digest.TASK_FIELDS)
def test_changing_any_instruction_changes_the_digest(field: str) -> None:
    changed = {**TASK, field: ["other"] if isinstance(TASK[field], list) else "other"}
    assert plan_digest.task_digest(changed) != plan_digest.task_digest(TASK)


def test_relay_owned_fields_do_not_count() -> None:
    claimed = {**TASK, "task_id": "T9", "status": "claimed", "plan_rev": 4}
    assert plan_digest.task_digest(claimed) == plan_digest.task_digest(TASK)


def test_text_cannot_move_between_fields_unnoticed() -> None:
    a = {"title": "ab", "body": "c"}
    b = {"title": "a", "body": "bc"}
    assert plan_digest.task_digest(a) != plan_digest.task_digest(b)


def test_missing_and_empty_are_the_same() -> None:
    assert plan_digest.brief_digest({"goal": "x"}) == plan_digest.brief_digest({"goal": "x", "stack": ""})
