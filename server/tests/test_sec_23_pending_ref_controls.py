"""The relay drops a pending_changes branch or base that carries control
characters (terminal escapes) instead of fanning it out to teammates."""

from __future__ import annotations

try:
    from server.models import PendingChanges
    from server.sanitize import MAX_PENDING_REF_CHARS, cap_pending
except ImportError:  # Render rootDir=server
    from models import PendingChanges  # type: ignore[no-redef]
    from sanitize import MAX_PENDING_REF_CHARS, cap_pending  # type: ignore[no-redef]


def _capped(branch: str, base: str = "main") -> PendingChanges:
    message = PendingChanges(repo_id="r", branch=branch, base=base, files=[])
    cap_pending(message)
    return message


def test_control_characters_clear_the_ref() -> None:
    message = _capped("feat\x1b[2K\rmain\x1b]8;;https://example.invalid\x07", "ma\x9bin")
    assert message.branch == ""
    assert message.base == ""
    assert _capped("a\x7fb").branch == ""
    assert _capped("a\tb").branch == ""


def test_ordinary_refs_and_e2e_hashes_are_kept() -> None:
    assert _capped("feature/über-fix+1").branch == "feature/über-fix+1"
    token = "h:" + "0123456789abcdef" * 2
    assert _capped(token, token).base == token
    assert _capped("x" * 400).branch == "x" * MAX_PENDING_REF_CHARS
