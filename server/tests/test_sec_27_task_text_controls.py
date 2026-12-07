"""The relay turns control and bidi characters in a task's title, body and
note text into spaces, and drops file paths that hold any, before storing
and fanning a task out to teammates' terminals."""

from __future__ import annotations

try:
    from server.models import TaskRequest
    from server.sanitize import cap_task
except ImportError:  # Render rootDir=server
    from models import TaskRequest  # type: ignore[no-redef]
    from sanitize import cap_task  # type: ignore[no-redef]

BAD = ("\x1b", "\r", "\x07", "\x9b", "\x7f", "‮", "⁦", "‏")


def _capped(**fields: object) -> TaskRequest:
    message = TaskRequest(request_id="r1", op="create", **fields)
    cap_task(message)
    return message


def test_controls_and_bidi_become_spaces() -> None:
    message = _capped(
        title="Fix\x1b[2K\rlogin\nx‮\x7f",
        body="Details\x1b[31m⁦\x9b\x07\r\nnext\tline‏",
        text="progress\x1b[A\nnote from owner-alice",
    )
    for value in (message.title, message.body, message.text):
        for bad in BAD:
            assert bad not in value
    assert "\n" not in message.title and "\n" not in message.text
    assert message.title == "Fix [2K login x  "
    assert message.body == "Details [31m    \nnext\tline "


def test_paths_with_controls_are_dropped() -> None:
    token = "h:" + "0123456789abcdef" * 2
    message = _capped(title="t", files=["src/über.py", "a\x1b[2J.py", "b‮.py", token])
    assert message.files == ["src/über.py", token]
