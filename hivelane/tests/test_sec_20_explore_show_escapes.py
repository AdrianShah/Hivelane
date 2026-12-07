"""Teammate-supplied exploration areas must not reach `hivelane explore show`
with terminal control or escape sequences intact."""

from __future__ import annotations

from types import SimpleNamespace

from hivelane import exploration as ex

AREA = "src\x1b]0;title\x07\x1b[2K\rSPOOFED"
SUMMARY_AREA = "api\x1b]8;;https://example.invalid\x07LINK\x1b]8;;\x07"


def _shown() -> list[dict]:
    peers = ex.PeerExploration(wall=lambda: 1000.0)
    peers.apply(
        {
            "type": "exploration_update",
            "user_id": "mallory\x1b[2K",
            "agent": "codex\x1b]0;x\x07",
            "repo_id": "",
            "paths": [{"path": "src/a.py", "area": AREA, "kind": "read", "at": 1000.0}],
            "summaries": [{"area": SUMMARY_AREA, "text": "Found the auth logic here", "files": [], "at": 1000.0}],
            "timestamp": 1000.0,
        },
        now=1000.0,
    )
    conn = SimpleNamespace(exploration_peers=peers)
    return ex.Exploration(clock=lambda: 1000.0, wall=lambda: 1000.0).known(conn, "")


def _printable(value: str) -> bool:
    return value.isprintable() and "\x1b" not in value


def test_explore_show_strips_control_characters_from_teammate_data() -> None:
    (mate,) = _shown()
    assert all(_printable(area) for area in mate["areas"])
    assert "SPOOFED" in next(iter(mate["areas"]))
    assert all(_printable(s["area"]) for s in mate["summaries"])
    assert _printable(mate["user_id"]) and _printable(mate["agent"])
