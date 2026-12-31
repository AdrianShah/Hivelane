"""The display name teammates see: picked from --name, the config, git or the
operating system, and put in the form the relay keeps.
"""

from __future__ import annotations

from hivelane.cli_common import ConfigError

# Type checkers treat any name TYPE_CHECKING as True.
TYPE_CHECKING = False
if TYPE_CHECKING:
    from pathlib import Path
    from typing import Optional


# Mirrors server/sanitize.py, which is authoritative: a display name the relay
# keeps is lowercase [a-z0-9_-], 1..MAX_LENGTH long, with no blocked substring.
NAME_MAX_LENGTH = 20
NAME_BLOCKLIST = (
    "admin",
    "root",
    "system",
    "moderator",
    "fuck",
    "shit",
    "bitch",
    "cunt",
    "nigg",
    "rape",
)


def normalize_name(raw: str) -> str:
    """`raw` rewritten into the form the relay keeps: ASCII-folded, lowercase,
    whitespace runs as `-`, anything outside [a-z0-9_-] dropped."""
    import re
    import unicodedata

    text = unicodedata.normalize("NFKD", raw).encode("ascii", "ignore").decode("ascii")
    text = re.sub(r"\s+", "-", text.strip().lower())
    text = re.sub(r"[^a-z0-9_-]", "", text)
    return re.sub(r"-{2,}", "-", text).strip("-_")


def name_problem(name: str) -> Optional[str]:
    if not name:
        return "it has no letters or digits"
    if len(name) > NAME_MAX_LENGTH:
        return f"it is longer than {NAME_MAX_LENGTH} characters"
    if any(blocked in name for blocked in NAME_BLOCKLIST):
        return "the relay does not allow it"
    return None


def git_user_name(root: Path) -> Optional[str]:
    import subprocess

    try:
        result = subprocess.run(
            ["git", "config", "user.name"],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=3,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def os_user_name() -> Optional[str]:
    import getpass

    try:
        return getpass.getuser() or None
    except Exception:  # getpass raises OSError, KeyError or ImportError by platform
        return None


def resolve_name(explicit: Optional[str], configured: Optional[str], root: Path) -> tuple[str, str]:
    """(display name, where it came from): --name > configured name (personal
    file, HIVELANE_NAME, project file) > git user.name > OS user name."""
    for raw, source in ((explicit, "--name"), (configured, "configured name")):
        if raw is None or not raw.strip():
            continue
        name = normalize_name(raw)
        problem = name_problem(name)
        if problem:
            raise ConfigError(
                f"{source} {raw!r} can't be used as a display name: {problem}. "
                f"Use 1-{NAME_MAX_LENGTH} letters, digits, '-' or '_'."
            )
        return name, source
    for raw, source in ((git_user_name(root), "git user.name"), (os_user_name(), "OS user name")):
        if not raw:
            continue
        name = normalize_name(raw)[:NAME_MAX_LENGTH].strip("-_")
        if name_problem(name) is None:
            return name, source
    raise ConfigError(
        f"could not work out a display name; pass --name NAME (1-{NAME_MAX_LENGTH} "
        "letters, digits, '-' or '_')"
    )
