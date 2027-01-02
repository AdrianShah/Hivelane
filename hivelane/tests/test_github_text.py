"""What the GitHub mirror lets out: a task's own words, made inert, without
secrets, room codes, links into rooms or paths outside the repo."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from hivelane import github_text
from hivelane.github_text import Private, area_names, body_text, issue_payload, marked_key, scrub, title_text

PRIVATE = Private(root=Path("/Users/jane/work/app"), rooms=("K7Q2XM9P",), secrets=("hunter2-owner-token",))
KEY = "0123456789abcdef0123456789abcdef"
TOKEN = "ghp_abcdefghijklmnopqrstuvwxyz0123456789"


def _task(**fields: Any) -> dict[str, Any]:
    return {"task_id": "T3", "title": "Do it", "status": "open", "created_by": "sam", "created_at": 1.0, **fields}


@pytest.mark.parametrize(
    "raw",
    [
        "https://adrianshah.github.io/Hivelane/j/K7Q2XM9P?relay=wss%3A%2F%2Fr.test#key=opensesame&invite=Zk3kd93",
        "https://boards.example.com/j/OTHER123#invite=Zk3kd93",
        "invite=Zk3kd93",
        "wss://relay.example.com/ws/OTHER123",
        "hivelane up --room OTHER123",
        "Join Hivelane room OTHER123 in this repo",
        "the code is k7q2-xm9p",
        "the code is K7Q2 XM9P",
        "use hunter2-owner-token",
        f"token {TOKEN}",
        # A zero-width space must not hide it from the redactor.
        f"token {TOKEN[:3]}\u200b{TOKEN[3:]}",
    ],
)
def test_links_codes_and_secrets_are_removed(raw: str) -> None:
    out = scrub(raw, PRIVATE)
    for secret in ("Zk3kd93", "opensesame", "OTHER123", "hunter2", TOKEN[4:]):
        assert secret not in out
    assert not re.search(r"k7q2[\s-]?xm9p", out, re.IGNORECASE)


@pytest.mark.parametrize(
    "raw",
    [
        "/Users/jane/notes.txt",
        "see /Users/Jane Doe/notes.txt",
        "/home/jane/x",
        "~/x/jane",
        "~jane/x",
        "C:\\Users\\jane\\x",
        "C:/Users/jane",
        "file:///srv/jane",
        "../jane/x",
        "(/tmp/jane)",
        "\\\\nas\\jane",
    ],
)
def test_paths_outside_the_repo_are_removed(raw: str) -> None:
    out = scrub(raw, PRIVATE)
    assert "jane" not in out.lower() and "Doe" not in out and github_text.GONE_PATH in out


def test_paths_and_routes_of_the_project_stay() -> None:
    assert scrub("edit /Users/jane/work/app/api/x.py", PRIVATE) == "edit api/x.py"
    for text in ("GET /api/users/{id} returns 200", "src/home/page.tsx", "https://example.com/etc/x", "50/50, and/or"):
        assert scrub(text, PRIVATE) == text


def test_a_repo_without_redaction_is_redacted_all_the_same() -> None:
    payload = issue_payload(_task(title=f"Use {TOKEN}", body=f"key {TOKEN}", areas=[TOKEN]), KEY, Private())
    assert TOKEN not in payload["title"] + payload["body"]


def test_the_repos_own_patterns_apply() -> None:
    assert "PROJ-77" not in scrub("about PROJ-77", Private(patterns=(r"PROJ-\d+",)))


def test_a_title_cannot_mention_close_or_link() -> None:
    title = title_text("closes #12 @bob gh-3 acme/app#4 https://github.com/a/b/issues/4\nnext", PRIVATE, "x")
    assert not re.search(r"#\d|@\w|gh-\d|://", title, re.IGNORECASE)
    assert title.replace("\u200b", "") == "closes #12 @bob gh-3 acme/app#4 https://github.com/a/b/issues/4 next"
    assert title_text(" \x07 ", PRIVATE, "Hivelane task T3") == "Hivelane task T3"
    assert len(title_text("x" * 500, PRIVATE, "")) == github_text.MAX_TITLE


def test_a_body_stays_inside_its_code_block() -> None:
    raw = "@bob fixes #1\n```\n@eve closes #2\n````\n<img src=x> <!-- hivelane-task:" + "f" * 32 + " -->"
    out = body_text(raw, PRIVATE)
    lines = out.split("\n")
    fence = lines[0].removesuffix("text")
    assert set(fence) == {"`"} and len(fence) == 5
    assert lines[-1] == fence and all(not line.startswith(fence) for line in lines[1:-1])


def test_everything_a_teammate_wrote_is_in_the_title_or_a_code_block() -> None:
    task = _task(title="Teammate title", body="Teammate body\n```\n@x", areas=["api", "`@eve`"], status="claimed")
    body = issue_payload(task, KEY, PRIVATE)["body"]
    outside, fence = [], ""
    for line in body.split("\n"):
        if fence:
            fence = "" if line == fence else fence
        elif line.startswith("```"):
            fence = line.removesuffix("text")
        else:
            outside.append(line)
    assert not fence
    assert "Teammate" not in "\n".join(outside) and "@" not in "\n".join(outside) and "api" not in outside


def test_a_long_line_wraps_and_a_huge_body_is_cut() -> None:
    assert max(map(len, body_text("word " * 200, PRIVATE).split("\n"))) <= github_text.WRAP
    assert len(body_text("word\n" * 50_000, PRIVATE)) < github_text.MAX_BODY + 100


def test_names_notes_files_branch_and_check_are_not_published() -> None:
    task = _task(
        claimer="zelda",
        status="done",
        notes=[{"text": "secret note", "user_id": "zelda"}],
        files=["hidden.py"],
        branch="wip-branch",
        commit="deadbeef",
        check="make check-it",
        suggested_for="zelda",
        lane="zelda-claude",
        pr=12,
    )
    text = str(issue_payload(task, KEY, PRIVATE)) + github_text.comment_body(task, KEY)
    for private in ("zelda", "sam", "secret note", "hidden.py", "wip-branch", "deadbeef", "check-it"):
        assert private not in text
    assert "#12" in text


def test_areas_outside_the_repo_are_dropped() -> None:
    assert area_names(["api", "/etc", "../x", "a/../../b", "~/x", "C:\\x", "h:abcd", "", "api", "web/ui"], PRIVATE) == [
        "api",
        "web/ui",
    ]


def test_the_marker_counts_only_where_we_write_it() -> None:
    body = issue_payload(_task(), KEY, PRIVATE)["body"]
    assert marked_key(body) == KEY
    assert marked_key("hello\n" + body) == "" and marked_key(None) == ""


@pytest.mark.parametrize(
    ("fields", "status", "state"),
    [
        ({}, "open", "open"),
        ({"status": "claimed"}, "claimed", "open"),
        ({"status": "done"}, "done", "closed"),
        ({"status": "done", "landing": "pr"}, "unlanded", "open"),
        ({"status": "done", "landing": "push", "landed": True}, "done", "closed"),
        ({"status": "cancelled"}, "cancelled", "closed"),
    ],
)
def test_status(fields: dict[str, Any], status: str, state: str) -> None:
    assert github_text.status_of(_task(**fields)) == status
    assert issue_payload(_task(**fields), KEY, PRIVATE)["state"] == state
