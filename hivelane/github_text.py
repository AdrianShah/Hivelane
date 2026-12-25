"""What the GitHub mirror publishes about a task, and nothing else.

The mirror (hivelane/github_mirror.py) writes teammates' words to GitHub under
one person's login, often where anyone can read them. So a task's text goes
through here first, in this order:

1. invisible and control characters go, so nothing can hide inside a word and
   slip past the next steps;
2. invite links, room codes and this machine's Hivelane secrets go;
3. the redactor (hivelane/redact.py) takes out anything that looks like a
   credential, whether or not the repo turned `redact` off: that switch is
   about teammates, not about the public;
4. paths outside the repo go (home directories name people);
5. what is left is made inert. A body is shown in a code block, where GitHub
   neither notifies `@name`, links `#12`, commits and URLs (an issue URL would
   leave a backlink on that issue), loads images nor runs HTML. A title cannot
   hold a code block, so there a zero-width space breaks those apart.

Who created or claimed a task, its notes, files, branch and check command are
never published. Standard library only.
"""

from __future__ import annotations

import re
import textwrap
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

from hivelane import redact

MAX_TITLE = 200
MAX_BODY = 20_000
MAX_AREAS = 50
MAX_AREA = 200
# Code blocks do not wrap on GitHub, and a task's body is mostly prose.
WRAP = 100

GONE_LINK = "[Hivelane link removed]"
GONE_ROOM = "[room code removed]"
GONE_SECRET = "[secret removed]"
GONE_PATH = "[path removed]"

_ZWSP = "\u200b"

# Links into a room: the invite secret and key ride in the fragment, the relay
# in the query, and the path of our own dashboard holds the room code.
_LINK = re.compile(
    r"\b(?:https?|wss?)://[^\s<>\"'`]*?"
    r"(?:[?#&](?:invite|relay|key|k)=|/hivelane/[jr]/|/ws/)[^\s<>\"'`]*",
    re.IGNORECASE,
)
_LOOSE_INVITE = re.compile(r"\binvite=[^\s&\"'`<>]+", re.IGNORECASE)
_ROOM_FLAG = re.compile(r"(--room[ =]+|\bhivelane room )[\"']?[A-Za-z0-9_-]+[\"']?", re.IGNORECASE)

# Places that are on somebody's machine, not in the repo. Not every absolute
# path: `/api/users` is a route, and plans are full of those. The second half
# of a home directory with a space in it ("/Users/Jane Doe/x") goes too.
_OUTSIDE = re.compile(
    r"(?<![\w.:/\\-])(?:file:/{1,3})?"
    r"(?:"
    r"(?:/Users|/home|/root|/tmp|/private|/var|/opt|/etc|/mnt|/media|/Volumes|/usr|/srv)(?=/)"
    r"|~[A-Za-z0-9_.-]*(?=[/\\])"
    r"|[A-Za-z]:(?=[\\/])(?![\\/]{2}[A-Za-z0-9.-]+\.[a-z])"
    r"|\\\\(?=[A-Za-z0-9])"
    r"|\.\.(?=[/\\])"
    r")[^\s\"'`<>|]*(?: [A-Z][\w.-]*[/\\][^\s\"'`<>|]*)?"
)
_FILE_URL = re.compile(r"\bfile:/[^\s\"'`<>]*", re.IGNORECASE)

_TITLE_BREAKS = (
    (re.compile(r"@(?=[A-Za-z0-9])"), "@" + _ZWSP),
    (re.compile(r"#(?=\d)"), "#" + _ZWSP),
    (re.compile(r"\b(GH)-(?=\d)", re.IGNORECASE), r"\1" + _ZWSP + "-"),
    (re.compile(r"://"), ":" + _ZWSP + "//"),
)


@dataclass(frozen=True)
class Private:
    """What this machine knows must never be published."""

    root: Optional[Path] = None
    rooms: tuple[str, ...] = ()
    secrets: tuple[str, ...] = ()
    patterns: tuple[str, ...] = ()
    _rules: list[tuple["re.Pattern[str]", str]] = field(default_factory=list, compare=False, repr=False)

    def rules(self) -> list[tuple["re.Pattern[str]", str]]:
        if not self._rules:
            for secret in sorted(set(self.secrets), key=len, reverse=True):
                if len(secret) >= 4:
                    self._rules.append((re.compile(re.escape(secret)), GONE_SECRET))
            for room in sorted(set(self.rooms), key=len, reverse=True):
                if room.strip(" -"):
                    self._rules.append((_room_pattern(room), GONE_ROOM))
            self._rules.append((_LOOSE_INVITE, GONE_LINK))
        return self._rules


def _room_pattern(room: str) -> "re.Pattern[str]":
    """The room code however people write it: K7Q2XM9P, k7q2-xm9p, K7Q2 XM9P."""
    chars = [re.escape(ch) for ch in re.sub(r"[\s-]+", "", room)]
    between = r"[\s-]?" if len(chars) >= 6 else ""
    return re.compile(rf"(?<![A-Za-z0-9_]){between.join(chars)}(?![A-Za-z0-9_])", re.IGNORECASE)


def _visible(text: str) -> str:
    """text without control, bidi, zero-width and unpaired characters."""
    out = []
    for ch in text.replace("\r\n", "\n").replace("\r", "\n"):
        if ch in "\n\t":
            out.append(ch)
            continue
        category = unicodedata.category(ch)
        if category == "Cc" or category in ("Zl", "Zp"):
            out.append(" ")
        elif category[0] != "C":
            out.append(ch)
    return "".join(out)


def scrub(text: str, private: Private) -> str:
    """text without links into rooms, codes, secrets and outside paths."""
    text = _visible(str(text or ""))
    text = _LINK.sub(GONE_LINK, text)
    text = _ROOM_FLAG.sub(lambda m: m.group(1) + GONE_ROOM, text)
    for pattern, gone in private.rules():
        text = pattern.sub(gone, text)
    text = redact.Redactor(True, private.patterns).text(text) or ""
    if private.root is not None:
        for root in {str(private.root), str(private.root).replace("\\", "/")}:
            if len(root) > 1:
                text = re.sub(re.escape(root) + r"[/\\]", "", text)
                text = re.sub(re.escape(root) + r"(?![\w.-])", ".", text)
    text = _FILE_URL.sub(GONE_PATH, text)
    return _OUTSIDE.sub(GONE_PATH, text)


def title_text(raw: str, private: Private, fallback: str) -> str:
    """One line for an issue title, unable to mention or refer to anything."""
    text = " ".join(scrub(raw, private).split())
    if len(text) > MAX_TITLE:
        text = text[: MAX_TITLE - 1].rstrip() + "…"
    for pattern, broken in _TITLE_BREAKS:
        text = pattern.sub(broken, text)
    return text or fallback


def _wrapped(text: str) -> str:
    lines: list[str] = []
    for line in text.split("\n"):
        line = line.rstrip()
        if len(line) <= WRAP:
            lines.append(line)
            continue
        indent = line[: len(line) - len(line.lstrip())][: WRAP // 2]
        lines.extend(
            textwrap.wrap(line, WRAP, subsequent_indent=indent, break_long_words=False, break_on_hyphens=False)
        )
    return "\n".join(lines).strip("\n")


def block(text: str) -> str:
    """text as a code block that no line of it can close."""
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}text\n{text}\n{fence}"


def body_text(raw: str, private: Private) -> str:
    """A task's body as a code block, or "" when it has none."""
    text = _wrapped(scrub(raw, private))
    text = text if text.strip() else ""
    if len(text) > MAX_BODY:
        text = text[:MAX_BODY].rstrip() + "\n[cut]"
    return block(text) if text else ""


def area_names(areas: Iterable[Any], private: Private) -> list[str]:
    """The areas that are directories of this repo."""
    out: list[str] = []
    for raw in areas:
        area = " ".join(_visible(str(raw or "")).split())
        if (
            not area
            or area.startswith(("/", "\\", "~", "h:"))
            or re.match(r"[A-Za-z]:", area)
            or ".." in re.split(r"[/\\]", area)
        ):
            continue
        area = scrub(area, private)[:MAX_AREA]
        if area not in out:
            out.append(area)
    return out[:MAX_AREAS]


# --- status ---------------------------------------------------------------------


def status_of(task: Mapping[str, Any]) -> str:
    """One of open, claimed, unlanded, done, cancelled."""
    status = str(task.get("status") or "open")
    if status == "done":
        return "unlanded" if task.get("landing") and not task.get("landed") else "done"
    return status if status in ("claimed", "cancelled") else "open"


_STATUS = {
    "open": "Open",
    "claimed": "In progress",
    "unlanded": "Finished, not on the shared branch yet",
    "done": "Finished",
    "cancelled": "Cancelled",
}


def status_line(task: Mapping[str, Any]) -> str:
    status = status_of(task)
    text = "Landed" if status == "done" and task.get("landed") else _STATUS[status]
    return f"**Status:** {text}"


def pull_request_line(task: Mapping[str, Any]) -> str:
    """The one reference meant to be a link."""
    number = task.get("pr")
    return f"**Pull request:** #{number}" if isinstance(number, int) and number > 0 else ""


def issue_marker(key: str) -> str:
    """Hidden first line of a mirrored issue: how it is found again."""
    return f"<!-- hivelane-task:{key} -->"


def comment_marker(key: str) -> str:
    return f"<!-- hivelane-status:{key} -->"


# Only at the very start, which we write: a teammate's text comes later.
_ISSUE_MARKER = re.compile(r"\A<!-- hivelane-task:([0-9a-f]{32}) -->")


def marked_key(body: Any) -> str:
    """The task key an issue's body carries; empty when it has none."""
    match = _ISSUE_MARKER.match(body) if isinstance(body, str) else None
    return match.group(1) if match else ""


def _task_id(task: Mapping[str, Any]) -> str:
    raw = str(task.get("task_id") or "")
    return raw if re.fullmatch(r"T\d{1,9}", raw) else "task"


def issue_payload(task: Mapping[str, Any], key: str, private: Private) -> dict[str, Any]:
    """The issue that mirrors task: title, body and whether it is closed."""
    parts = [issue_marker(key), status_line(task)]
    parts.append(pull_request_line(task))
    areas = area_names(task.get("areas") or (), private)
    if areas:
        parts += ["**Areas**", block("\n".join(areas))]
    parts.append(body_text(str(task.get("body") or ""), private))
    parts.append(
        f"<sub>Hivelane task {_task_id(task)}, mirrored one way: "
        "changes made here are overwritten and do not reach the team's agents.</sub>"
    )
    payload: dict[str, Any] = {
        "title": title_text(str(task.get("title") or ""), private, f"Hivelane task {_task_id(task)}"),
        "body": "\n\n".join(part for part in parts if part),
        "state": "open",
    }
    status = status_of(task)
    if status in ("done", "cancelled"):
        payload.update(state="closed", state_reason="completed" if status == "done" else "not_planned")
    return payload


def comment_body(task: Mapping[str, Any], key: str) -> str:
    """The status comment on an issue somebody else wrote (an imported one).
    It repeats none of the task's text: the issue already says it."""
    lines = [comment_marker(key), status_line(task), pull_request_line(task)]
    lines.append(f"<sub>Hivelane task {_task_id(task)}</sub>")
    return "\n\n".join(line for line in lines if line)
