"""`hivelane up` after the relay lost the repo's room (a restart without
--state, or a room nobody was in): the owner gets a new room instead of
rejoining a dead one, and nobody is handed an invite that cannot work."""

from __future__ import annotations

import tomllib

import httpx
import pytest

from hivelane import cli, relay_rooms, room_config
from hivelane import config as cfg
from hivelane.tests.cli_fakes import Machine, machine  # noqa: F401  (fixture)

REPO_ID = "repo-abc123"
OLD, NEW = "K7Q2XM", "P3RT8Z"


@pytest.fixture
def owned(machine: Machine, monkeypatch: pytest.MonkeyPatch) -> Machine:  # noqa: F811
    """A machine whose relay gives out owner tokens and invite links."""
    monkeypatch.setattr(room_config, "repo_id_for_root", lambda root: REPO_ID)
    machine.relay.owner_token = "owner-secret"
    machine.relay.invite_secret = "invite-secret"
    return machine


def last_room(m: Machine) -> cfg.HivelaneConfig:
    return m.service.called("connect_repo")[-1][3]


def test_the_owner_gets_a_new_room(owned: Machine, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["up"]) == 0
    owned.relay.gone.add(OLD)
    owned.relay.repo_bindings.clear()
    capsys.readouterr()

    assert cli.main(["up"]) == 0

    out = capsys.readouterr().out
    assert f"room {OLD} no longer exists" in out
    assert f"created room {NEW}" in out
    assert last_room(owned).room == NEW
    remembered = cfg.remembered_room(REPO_ID)
    assert remembered is not None and remembered[0] == NEW
    assert f"/j/{NEW}" in out and f"/j/{OLD}" not in out

    # And it settles there.
    assert cli.main(["up"]) == 0
    assert len(owned.relay.created_bodies) == 2


def test_a_committed_room_is_replaced_in_the_file(owned: Machine, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["up", "--save-project"]) == 0
    owned.relay.gone.add(OLD)
    owned.relay.repo_bindings.clear()
    capsys.readouterr()

    assert cli.main(["up"]) == 0

    assert tomllib.loads(owned.project_file().read_text(encoding="utf-8"))["room"] == NEW
    assert "commit it" in capsys.readouterr().out


def test_the_replacement_stays_on_the_remembered_relay(owned: Machine) -> None:
    assert cli.main(["up", "--relay", "wss://relay.example/ws"]) == 0
    owned.relay.gone.add(OLD)
    owned.relay.repo_bindings.clear()
    assert cli.main(["up"]) == 0
    assert cfg.remembered_room(REPO_ID) == (NEW, "wss://relay.example/ws")


def test_an_encrypted_room_is_replaced_by_an_encrypted_one(
    owned: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    pytest.importorskip("cryptography")
    assert cli.main(["up", "--e2e"]) == 0
    old_key = cfg.load_config(owned.repo).room_key(OLD)
    owned.relay.gone.add(OLD)
    owned.relay.repo_bindings.clear()
    capsys.readouterr()

    assert cli.main(["up"]) == 0

    config = last_room(owned)
    assert config.room == NEW and config.e2e
    assert config.room_key(NEW) and config.room_key(NEW) != old_key
    assert "ROOM KEY" in capsys.readouterr().out


def test_a_teammates_replacement_is_not_joined_without_asking(
    owned: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    """Another owner may have made the new room first. The relay's lookup is
    not proof of that, so the usual question still stands."""
    assert cli.main(["up"]) == 0
    owned.relay.gone.add(OLD)
    for key in owned.relay.repo_bindings:
        owned.relay.repo_bindings[key] = "OTHER2"

    assert cli.main(["up", "--yes"]) == 1

    assert "did not join room OTHER2" in capsys.readouterr().err
    assert len(owned.relay.created_bodies) == 1


def _unreachable(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("refused", request=request)


@pytest.mark.parametrize(
    "answer",
    [
        _unreachable,
        lambda request: httpx.Response(404, json={"detail": "Not Found"}),  # a relay without the endpoint
        lambda request: httpx.Response(404, text="<html>waking up</html>"),
        lambda request: httpx.Response(404, json=["alive"]),
        lambda request: httpx.Response(429, json={"alive": False}),
        lambda request: httpx.Response(503, json={"detail": "store unreadable"}),
        lambda request: httpx.Response(200, json={"alive": True, "expires_at": 1}),
    ],
)
def test_only_a_clear_answer_counts_as_gone(monkeypatch: pytest.MonkeyPatch, answer) -> None:
    monkeypatch.setattr(
        relay_rooms, "http_client", lambda timeout=1.0: httpx.Client(transport=httpx.MockTransport(answer), timeout=timeout)
    )
    assert relay_rooms.owned_room_gone("wss://relay.example/ws", OLD, "owner-secret") is False


def test_a_room_somebody_else_owns_is_never_replaced(owned: Machine) -> None:
    cfg.remember_room(REPO_ID, OLD, cfg.DEFAULT_RELAY)
    owned.relay.gone.add(OLD)
    assert cli.main(["up"]) == 0
    assert owned.relay.created_bodies == []
    assert last_room(owned).room == OLD


def test_an_explicit_room_is_never_replaced(owned: Machine) -> None:
    assert cli.main(["up"]) == 0
    owned.relay.gone.add(OLD)
    assert cli.main(["up", "--room", OLD]) == 0
    assert last_room(owned).room == OLD


def test_no_invite_until_the_relay_confirms_the_room(
    owned: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["up"]) == 0
    owned.service.outcome = {"connected": False}
    capsys.readouterr()

    assert cli.main(["up"]) == 0

    out = capsys.readouterr().out
    assert "still connecting" in out
    assert "No invite link yet" in out
    assert "invite-secret" not in out and "Share with teammates" not in out


def test_a_room_just_created_is_shared_before_it_connects(
    owned: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    owned.service.outcome = {"connected": False}
    assert cli.main(["up"]) == 0
    assert "invite-secret" in capsys.readouterr().out
