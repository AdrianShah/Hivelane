"""A relay URL from .hivelane.toml, a share link or --relay ends up in the
copy-paste join line `hivelane up` prints, so it must not carry shell syntax
into a teammate's terminal: unsafe relays are refused, and every value in
the printed line is shell-quoted."""

from __future__ import annotations

import shlex
from pathlib import Path

import pytest

from hivelane import cli, relay_cli, repo_connect, room_args
from hivelane import config as cfg

UNSAFE = [
    "wss://relay.example.com/ws;touch${IFS}/tmp/pwned",
    "wss://relay.example.com;id/ws",
    "wss://relay.example.com/ws$(id)",
    "wss://relay.example.com/`id`",
    "wss://relay.example.com/ws'x",
    'wss://relay.example.com/ws"x',
    "wss://relay.example.com/w s",
    "wss://user:pw@relay.example.com/ws",
    "wss://relay.example.com/ws?x=1",
    "wss://relay.example.com/ws#frag",
    "wss://{a,b}.example.com/ws",
]


@pytest.mark.parametrize("relay", UNSAFE)
def test_project_file_rejects_unsafe_relay(tmp_path: Path, relay: str) -> None:
    (tmp_path / cfg.PROJECT_FILE).write_text(f'relay = """{relay}"""\n')
    with pytest.raises(cfg.ConfigFileError, match="relay"):
        cfg.load_config(tmp_path)


@pytest.mark.parametrize("relay", UNSAFE)
def test_relay_env_rejects_unsafe_relay(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, relay: str) -> None:
    monkeypatch.setenv(cfg.RELAY_ENV, relay)
    with pytest.raises(cfg.ConfigFileError, match=cfg.RELAY_ENV):
        cfg.load_config(tmp_path)


@pytest.mark.parametrize(
    "raw",
    [
        "wss://relay.example.com/ws;touch${IFS}/tmp/pwned",
        "https://relay.example.com;id/ws",
        "wss://relay.example.com/ws$(id)",
        "wss://user@relay.example.com/ws",
        "wss://relay.example.com/a b",
    ],
)
def test_normalize_relay_rejects_shell_characters(raw: str) -> None:
    with pytest.raises(cli.ConfigError):
        room_args.normalize_relay(raw)


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("wss://relay.example.com/ws", "wss://relay.example.com/ws"),
        ("https://relay.example.com:8443/custom/ws/", "wss://relay.example.com:8443/custom/ws"),
        ("ws://[::1]:8000", "ws://[::1]:8000/ws"),
        ("wss://relay.example.com/ws?ignored=1", "wss://relay.example.com/ws"),
    ],
)
def test_normalize_relay_keeps_plain_relays(raw: str, expected: str) -> None:
    assert room_args.normalize_relay(raw) == expected


def test_share_command_quotes_every_value() -> None:
    relay = "wss://relay.example.com/ws;touch /tmp/pwned"
    line = repo_connect.share_command("K7M2PQ2X", relay)
    tail = line.split(" && ", 1)[1]
    assert shlex.split(tail) == ["hivelane", "up", "--room", "K7M2PQ2X", "--relay", relay]


def test_relay_join_command_quotes_relay() -> None:
    relay = "ws://10.0.0.5:8000/ws$(id)"
    assert shlex.split(relay_cli.relay_join_command(relay)) == [
        "hivelane",
        "up",
        "--relay",
        relay,
        "--insecure",
    ]
