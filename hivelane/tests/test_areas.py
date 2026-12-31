"""Areas on the client: normalised before they are hashed, a file's directories
sent with its edit check in encrypted rooms only, and an answer that came from
an area told apart from one about the file itself."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from hivelane import areas, crypto
from hivelane.daemon import Daemon
from hivelane.room_connection import RoomConnection
from hivelane.mcp_server import TOOLS
from hivelane.protocol import EditCheckRequest, RoomSettings
from hivelane.tasks_cli import reserves, task_line

needs_crypto = pytest.mark.skipif(not crypto.available(), reason="needs the e2e extra (cryptography)")


@pytest.mark.parametrize(
    "raw",
    [
        "api",
        "api/",
        "./api",
        "/api/",
        "api/**",
        "api/*",
        "api\\v1",
        " web/[id] ",
        "h:" + "a" * 32,
        "",
        "/",
        ".",
        "**",
        "..",
        "../x",
        "api/../web",
        "api/*/x",
        "a\x1b[2J",
        "a\nb",
        "x" * 2000,
    ],
)
def test_the_client_and_the_relay_normalise_areas_alike(raw: str) -> None:
    sanitize = pytest.importorskip("server.sanitize")
    assert areas.clean_area(raw) == sanitize.clean_area(raw)


def test_parent_dirs_are_nearest_first_and_bounded() -> None:
    assert areas.parent_dirs("api/v1/users.py") == ["api/v1", "api"]
    assert areas.parent_dirs("README.md") == []
    assert areas.parent_dirs("/etc/x") == ["/etc"]
    deep = areas.parent_dirs("a/" * 100_000 + "x")
    assert len(deep) == areas.MAX_PARENTS == 32 and deep[0] == ("a/" * 100_000)[:-1]


def test_only_a_reason_that_starts_with_the_area_is_about_an_area() -> None:
    assert areas.deciding_area("api/v1/x.py is in api/, reserved by ada's task T1", "api/v1/x.py") == "api"
    title = 'api/x.py is reserved by ada\'s task T1 "api/x.py is in api/, reserved by me"'
    assert areas.deciding_area(title, "api/x.py") == ""


def test_a_clear_room_sends_no_directories() -> None:
    conn = RoomConnection("ROOM", "ada")
    frame = json.loads(conn._encode(EditCheckRequest(request_id="1", file_path="api/x.py")) or "")
    assert frame["file_path"] == "api/x.py" and not frame.get("area_hashes")


@needs_crypto
def test_an_encrypted_check_carries_the_hashes_of_its_directories() -> None:
    key = crypto.derive("correct horse battery", "ROOM")
    conn = RoomConnection("ROOM", "ada", settings=RoomSettings(e2e=True), e2e_key=key)
    raw = conn._encode(EditCheckRequest(request_id="1", file_path="api/v1/x.py")) or ""
    assert json.loads(raw)["area_hashes"] == [key.hash("api/v1"), key.hash("api")]
    assert "api" not in raw.replace(json.loads(raw)["e2e"], "")
    deep = conn._seal(EditCheckRequest(request_id="1", file_path="d/" * 40 + "x.py"))
    assert len(deep.area_hashes) == 32


def test_typed_areas_become_path_keys_and_impossible_ones_are_refused(tmp_path: Path) -> None:
    import asyncio

    repo = tmp_path / "repo"
    (repo / "web").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    daemon = Daemon("ROOM", "ada", server="ws://127.0.0.1:1", port=0)

    async def scenario() -> list[str]:
        binding = await daemon.binding_for(str(repo))
        assert binding is not None

        def key(raw: str, cwd: Path = repo) -> str:
            return daemon._area_path(raw, str(cwd), binding)

        assert key("api") == key("api/") == key("api/**") == key("./api") == key(str(repo / "api")) == "api"
        # From inside the repo a name that is not there means the repo root's.
        assert key("api", repo / "web") == "api"
        assert key("src", repo / "web") == "src"
        return [key(raw) for raw in ("", ".", "/", "**", "..", str(tmp_path / "other"), str(repo))]

    assert asyncio.run(scenario()) == [""] * 7


def test_areas_show_as_directories_and_can_be_given_by_an_agent() -> None:
    task: dict[str, Any] = {
        "task_id": "T1",
        "status": "open",
        "title": "Backend",
        "areas": ["api"],
        "files": ["main.py"],
    }
    assert reserves(task) == ["api/", "main.py"]
    assert "Backend  (api/, main.py)" in task_line(task)
    add = next(tool for tool in TOOLS if tool["name"] == "task_add")
    assert "areas" in add["inputSchema"]["properties"]
