"""Room secrets (owner token, invite secret, member token) are bound to the
relay that issued them. A room code is public, so a share link or a cloned
repo's .hivelane.toml that pairs a known code with another relay must not
receive them: no owner-token request to that relay, no secrets in the join."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hivelane import cli, mcp_server, service
from hivelane import config as cfg
from hivelane.room_connection import RoomConnection
from hivelane.tests.cli_fakes import Machine, machine  # noqa: F401  (fixture)
from hivelane.tests.test_mcp_join import FakeRunner, _server, _text, stub  # noqa: F401  (fixture)
from hivelane.tests.test_fallbacks import call

LEGIT = "wss://legit.invalid/ws"
OTHER = "wss://other.invalid/ws"
ROOM = "K7Q2XM9P"


def _own(table: str, value: str, relay: str | None) -> None:
    cfg.set_personal_secret(table, ROOM, value, relay)


def _all_three(relay: str | None) -> None:
    _own("owner_tokens", "DUMMY-OWNER", relay)
    _own("invite_secrets", "DUMMY-INVITE", relay)
    _own("member_tokens", "DUMMY-MEMBER", relay)


def _join_frame(repo: Path) -> tuple[str, dict]:
    config = cfg.load_config(repo)
    body = service.registration(repo, config)
    conn = RoomConnection(
        body["room"],
        "ada",
        server=body["relay"],
        owner_token=body["owner_token"],
        invite_secret=body["invite_secret"],
        member_token=body["member_token"],
    )
    return conn.server, json.loads(conn._join_payload())


def test_a_project_file_naming_another_relay_gets_no_secrets(machine: Machine) -> None:
    _all_three(LEGIT)
    machine.project_file().write_text(f'room = "k7q2-xm9p"\nrelay = "{OTHER}"\n', encoding="utf-8")

    server, frame = _join_frame(machine.repo)

    assert server == OTHER
    assert not {"owner_token", "invite_secret", "member_token"} & set(frame)


def test_the_issuing_relay_still_gets_them(machine: Machine) -> None:
    _all_three(LEGIT)
    machine.project_file().write_text(f'room = "{ROOM}"\nrelay = "wss://LEGIT.invalid:443/ws/"\n', encoding="utf-8")

    _, frame = _join_frame(machine.repo)

    assert (frame["owner_token"], frame["invite_secret"], frame["member_token"]) == (
        "DUMMY-OWNER",
        "DUMMY-INVITE",
        "DUMMY-MEMBER",
    )


def test_unbound_secrets_only_go_to_a_relay_the_person_chose(machine: Machine) -> None:
    # Saved before bindings existed: the project file's relay is not trusted.
    _all_three(None)
    machine.project_file().write_text(f'room = "{ROOM}"\nrelay = "{OTHER}"\n', encoding="utf-8")
    assert cfg.load_config(machine.repo).owner_token() is None
    assert cfg.load_config(machine.repo).member_token() is None

    # The personal relay is theirs (and overrides the project's).
    cfg.write_personal_config(relay=LEGIT)
    config = cfg.load_config(machine.repo)
    assert config.relay == LEGIT and config.owner_token() == "DUMMY-OWNER"
    assert config.owner_token(relay=OTHER) is None


def test_up_with_a_link_to_another_relay_never_sends_the_owner_token(
    machine: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    _own("owner_tokens", "DUMMY-OWNER", LEGIT)
    link = f"https://dash.invalid/j/{ROOM}?relay=wss%3A%2F%2Fother.invalid%2Fws"

    assert cli.main(["up", "-y", "--room", link]) == 0

    assert not [r for r in machine.relay.requests if "x-hivelane-owner-token" in r.headers]
    (_, _, _, config) = machine.service.called("connect_repo")[0]
    assert config.relay == OTHER
    assert service.registration(machine.repo, config)["owner_token"] is None


def test_mcp_join_room_will_not_move_relays_without_being_told(stub, repo: Path) -> None:  # noqa: F811
    stub.status = {"repos": [{"room": ROOM, "relay": LEGIT, "connected": True, "root": str(repo)}]}
    runner = FakeRunner()
    server = _server(mcp_server.DaemonClient(stub.port), repo, runner)
    link = f"https://dash.invalid/j/{ROOM}?relay=wss%3A%2F%2Fother.invalid%2Fws"

    text = _text(call(server, "join_room", {"room": link}))

    assert "Not joined" in text and OTHER in text and "switch=true" in text
    assert runner.calls == []
    _text(call(server, "join_room", {"room": link, "switch": True}))
    assert runner.calls[0][0][-2:] == ["--room", link]


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    return root.resolve()
