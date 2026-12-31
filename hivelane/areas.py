"""Areas: whole directories a room task reserves while it is claimed.

"api" covers everything under api/. The relay matches them (server/tasks.py);
the client normalises them before they are hashed, says which directories a
file is in when the relay cannot see that (encrypted rooms), and recognises
an answer that came from an area.
"""

from __future__ import annotations

# Directories sent with one edit check, nearest first (the wire's limit).
MAX_PARENTS = 32
MAX_AREA_CHARS = 1024


def clean_area(raw: str) -> str:
    """raw as a directory prefix ("api", "web/src"), or "" when it cannot be
    one: the whole repo, anything with "..", or a pattern. "api/", "./api" and
    "api/**" all mean "api". The same rules as server/sanitize.py, which the
    relay applies again but cannot apply to a hash."""
    if len(raw) > MAX_AREA_CHARS or not raw.isprintable():
        return ""
    parts = [p for p in raw.strip().replace("\\", "/").split("/") if p not in ("", ".")]
    while parts and parts[-1] in ("*", "**"):
        parts.pop()
    if any(part == ".." or "*" in part for part in parts):
        return ""
    return "/".join(parts)


def parent_dirs(rel: str) -> list[str]:
    """The directories rel is in, nearest first, at most MAX_PARENTS."""
    out: list[str] = []
    end = rel.rfind("/")
    while end > 0 and len(out) < MAX_PARENTS:
        out.append(rel[:end])
        end = rel.rfind("/", 0, end)
    return out


def deciding_area(reason: str, rel: str) -> str:
    """The directory whose reservation the relay's reason (hashes already
    turned back into names) reports, or "" when it is about the file itself.
    The answer has no field for the area; the reason has to start exactly this
    way (server/decision.py, _reservation_reason), so a task's title cannot
    imitate it."""
    for area in parent_dirs(rel):
        if reason.startswith(f"{rel} is in {area}/, reserved by "):
            return area
    return ""
