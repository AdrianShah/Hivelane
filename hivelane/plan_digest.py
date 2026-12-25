"""What a person approved when they turned autopilot on.

Approval is of content, not of a task id or a revision number: those come from
the relay, which could reuse an id or a number for different text. A digest
covers everything that tells an agent what to do, so a task edited after the
approval no longer matches and has to be approved again.

Standard library only; the daemon and the CLI both use it.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Mapping

TASK_FIELDS = ("title", "body", "files", "areas", "check", "landing")
BRIEF_FIELDS = ("title", "goal", "stack", "constraints", "out_of_scope", "contracts", "landing")


def _digest(kind: str, content: Mapping[str, Any], fields: tuple[str, ...]) -> str:
    picked = [kind, *([name, content.get(name) or ""] for name in fields)]
    text = json.dumps(picked, ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("ascii")).hexdigest()


def task_digest(task: Mapping[str, Any]) -> str:
    """The digest of a readable (opened) task's instructions."""
    return _digest("task", task, TASK_FIELDS)


def brief_digest(brief: Mapping[str, Any]) -> str:
    """The digest of a readable (opened) brief."""
    return _digest("brief", brief, BRIEF_FIELDS)
