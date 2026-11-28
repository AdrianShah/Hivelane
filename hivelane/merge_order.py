"""Client side of merge order advice: make the relay's answer readable.

The relay orders the room's unpushed work (server/merge_order.py) and
replies to merge_order_request with a merge_order frame. In an e2e room
every path, symbol and branch in it is an h: hash: overlap needs only
equality, names need the key. The daemon, which holds the key, opens each
step's pending blob (its member's real paths, symbols and branch), learns
the hashes of those names, and passes the frame through `reveal` with its
name lookups before handing it to `hivelane order`. Hashes it cannot open
stay hashes; nothing here ever fails the answer.

Stdlib only: imported by the daemon, never by the hook.
"""

from __future__ import annotations

from typing import Any, Callable

Name = Callable[[str], str]


def pending_names(envelope: dict[str, Any]) -> list[str]:
    """Every name in an opened pending blob ({files: [{path, symbols}],
    branch, base})."""
    names: list[str] = []
    files = envelope.get("files")
    for entry in files if isinstance(files, list) else []:
        if isinstance(entry, dict):
            if isinstance(entry.get("path"), str):
                names.append(entry["path"])
            symbols = entry.get("symbols")
            names.extend(s for s in (symbols if isinstance(symbols, list) else []) if isinstance(s, str))
    for key in ("branch", "base"):
        if isinstance(envelope.get(key), str):
            names.append(envelope[key])
    return [name for name in names if name]


def reveal(order: dict[str, Any], name: Name, text: Name, repo: Name = lambda r: r) -> dict[str, Any]:
    """order (a merge_order frame as JSON) with every hash name(token)
    knows replaced, reason and summary text through text(), repo ids through
    repo(), and the blobs dropped (opened already; the CLI never prints them)."""

    def names(values: Any) -> list[str]:
        return [name(v) for v in values if isinstance(v, str)] if isinstance(values, list) else []

    plans = []
    for plan in order.get("plans") or []:
        if not isinstance(plan, dict):
            continue
        plan = dict(plan)
        plan["repo_id"] = repo(str(plan.get("repo_id") or ""))
        plan["summary"] = text(str(plan.get("summary") or ""))
        steps = []
        for step in plan.get("steps") or []:
            if isinstance(step, dict):
                step = dict(step)
                step["branch"] = name(str(step.get("branch") or ""))
                step["reason"] = text(str(step.get("reason") or ""))
                step.pop("e2e", None)
                steps.append(step)
        plan["steps"] = steps
        pairs = []
        for pair in plan.get("pairs") or []:
            if isinstance(pair, dict):
                pair = dict(pair)
                pair["summary"] = text(str(pair.get("summary") or ""))
                files = []
                for overlap in pair.get("files") or []:
                    if isinstance(overlap, dict):
                        overlap = dict(overlap)
                        overlap["path"] = name(str(overlap.get("path") or ""))
                        overlap["symbols"] = names(overlap.get("symbols"))
                        files.append(overlap)
                pair["files"] = files
                pairs.append(pair)
        plan["pairs"] = pairs
        plans.append(plan)
    return {**order, "plans": plans}
