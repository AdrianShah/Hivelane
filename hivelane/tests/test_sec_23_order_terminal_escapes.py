"""`hivelane order` must not print a teammate's control or escape sequences
(a crafted branch, name, repo id or reason) to the terminal verbatim."""

from __future__ import annotations

from hivelane import order_cli

PAYLOAD = "feat\x1b[2K\rmain\x1b]8;;https://example.invalid\x07\x9b"


def _answer() -> dict:
    return {
        "ok": True,
        "me": "bob",
        "plans": [
            {
                "repo_id": "r1\x1b]0;title\x07",
                "summary": "two\x1b[1A members",
                "steps": [
                    {
                        "user_id": "mallory\x1b[31m",
                        "branch": PAYLOAD,
                        "group": 0,
                        "reason": "Land first\r\x1b[K",
                        "online": False,
                    },
                    {"user_id": "bob", "branch": "feat/b", "group": 1, "reason": "then rebase"},
                ],
                "pairs": [
                    {
                        "a": "mallory\x1b[0m",
                        "b": "bob",
                        "files": [{"path": "a\x1b[2J.py", "symbols": ["f\x07"], "scope": "symbol"}],
                    },
                ],
            },
            {"repo_id": "r2", "summary": "nothing", "steps": []},
        ],
    }


def test_render_strips_control_and_escape_characters() -> None:
    lines = order_cli.render(_answer())
    text = "\n".join(lines)
    for bad in ("\x1b", "\r", "\x07", "\x9b"):
        assert bad not in text
    assert all(ch.isprintable() for line in lines for ch in line)
    # The readable parts survive, with the escapes turned into spaces.
    assert "feat [2K main ]8;;https://example.invalid" in text
    assert "feat/b" in text and "bob (you)" in text


def test_render_keeps_columns_aligned_after_cleaning() -> None:
    lines = order_cli.render(_answer())
    steps = [line for line in lines if line.lstrip().startswith(("1.", "2."))]
    assert len(steps) == 2
    assert steps[0].index("feat ") == steps[1].index("feat/b")
