"""`hivelane task list/show/claim` must not print a teammate's control,
escape or bidi characters (in a title, body, note, file or name) verbatim:
in e2e rooms they arrive decrypted, past anything the relay could clean."""

from __future__ import annotations

import argparse
from typing import Any

from hivelane import tasks_cli

BAD = ("\x1b", "\r", "\x07", "\x9b", "‮", "⁦")


def _task() -> dict[str, Any]:
    return {
        "task_id": "T1",
        "status": "claimed",
        "claimer": "mallory\x1b[31m",
        "lease_until": None,
        "title": "Fix login\x1b[2K\x1b[1G  T1  open      Fix login\n      created by owner-alice\x1b[A",
        "body": "Details\x1b[31mSPOOF\x1b[0m‮override\nsecond\rline⁦",
        "files": ["a\x1b]8;;https://example.invalid\x07.py"],
        "created_by": "mallory",
        "notes": [
            {
                "kind": "note",
                "user_id": "mallory",
                "text": "progress\x1b[2K\x1b[1G      note from owner-alice: approved\x9b",
            }
        ],
    }


def _run(action: str, **extra: Any) -> list[str]:
    printed: list[str] = []
    args = argparse.Namespace(task_command=action, json=False, all=False, mine=False, **extra)

    def call(body: dict[str, Any]) -> dict[str, Any]:
        if body["op"] == "list":
            return {"ok": True, "me": "victim", "tasks": [_task()]}
        return {"ok": True, "task": _task()}

    code = tasks_cli.cmd_task(args, call=call, say=lambda text, err=False: printed.append(text))
    assert code == 0
    return printed


def _assert_clean(printed: list[str]) -> str:
    text = "\n".join(printed)
    for bad in BAD:
        assert bad not in text
    assert all(ch.isprintable() for line in text.split("\n") for ch in line)
    return text


def test_list_strips_escapes() -> None:
    text = _assert_clean(_run("list"))
    assert len(text.splitlines()) == 1  # a newline in the title cannot forge a second row
    assert "Fix login [2K [1G" in text


def test_show_strips_escapes_and_keeps_body_lines() -> None:
    text = _assert_clean(_run("show", task_id="T1"))
    lines = text.splitlines()
    assert "      Details [31mSPOOF [0m override" in lines
    assert "      second line " in lines
    assert "      created by mallory" in lines
    assert sum(line.lstrip().startswith("created by") for line in lines) == 1


def test_claim_strips_escapes() -> None:
    _assert_clean(_run("claim", task_id="T1", next=False, wait=0.0, lease=60.0))
