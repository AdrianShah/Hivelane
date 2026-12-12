"""The desktop bee sends the install token only to a listener that proves it
holds it (GET /health?nonce, hivelane.auth.daemon_proof). Another local
user's process that took the daemon port gets nothing, on every platform's
bee: the Windows tray (bee_win), the Linux edge tab (bee.fetch_view) and the
macOS menu bar (the JXA in bee.MAC_SCRIPT)."""

from __future__ import annotations

import json
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import parse_qs, urlsplit

import pytest

from hivelane import auth, bee, bee_win

TOKEN = "Z" * 43
VIEW = {"state": "live", "label": "", "tip": "forged", "root": None, "join_requests": []}


class Listener:
    """Whatever owns 127.0.0.1:<port>. With `token` it answers the proof as the
    daemon does; without, it is a squatter that answers 200 to everything."""

    def __init__(self, token: str | None) -> None:
        self.token = token
        self.requests: list[bytes] = []
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            with conn:
                conn.settimeout(2)
                data = b""
                try:
                    while b"\r\n\r\n" not in data:
                        chunk = conn.recv(65536)
                        if not chunk:
                            break
                        data += chunk
                    head, _, rest = data.partition(b"\r\n\r\n")
                    length = 0
                    for line in head.split(b"\r\n")[1:]:
                        name, _, value = line.partition(b":")
                        if name.strip().lower() == b"content-length":
                            length = int(value.strip())
                    while len(rest) < length:
                        rest += conn.recv(65536)
                except OSError:
                    # The client hung up mid-request: keep what arrived.
                    pass
                self.requests.append(data)
                target = data.split(b" ", 2)[1].decode() if data.count(b" ") >= 2 else "/"
                url = urlsplit(target)
                body: dict[str, Any] = dict(VIEW)
                if url.path == "/health":
                    body = {"ok": True}
                    nonce = parse_qs(url.query).get("nonce", [""])[0]
                    if self.token and auth.NONCE_RE.fullmatch(nonce):
                        body["proof"] = auth.daemon_proof(self.token, nonce)
                raw = json.dumps(body).encode()
                conn.sendall(
                    b"HTTP/1.0 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
                    + str(len(raw)).encode()
                    + b"\r\n\r\n"
                    + raw
                )

    def saw_token(self) -> bool:
        return any(TOKEN.encode() in req for req in self.requests)

    def close(self) -> None:
        self.sock.close()


@pytest.fixture
def token_file(tmp_path: Path) -> str:
    path = tmp_path / "token"
    path.write_text(TOKEN + "\n")
    return str(path)


@pytest.fixture
def squatter() -> Iterator[Listener]:
    listener = Listener(None)
    yield listener
    listener.close()


@pytest.fixture
def daemon() -> Iterator[Listener]:
    listener = Listener(TOKEN)
    yield listener
    listener.close()


class _FakeBee:
    def __init__(self, port: int, token_file: str) -> None:
        self.port, self.token_file = port, token_file
        self.view: dict[str, Any] = {"join_requests": []}
        self.announced: dict[str, float] = {}
        self.polled = 0

    def _poll(self) -> None:
        self.polled += 1


def test_windows_bee_proof_matches_the_daemons() -> None:
    nonce = "ab" * 16
    assert bee_win.daemon_proof(TOKEN, nonce) == auth.daemon_proof(TOKEN, nonce)


def test_windows_bee_sends_no_token_to_a_squatter(squatter: Listener, token_file: str) -> None:
    fake = _FakeBee(squatter.port, token_file)
    with pytest.raises(OSError):
        bee_win.Bee._fetch(fake)  # type: ignore[arg-type]
    bee_win.Bee._decide_join(fake, "req-1", True)  # type: ignore[arg-type]
    assert squatter.requests, "the bee asked for a proof first"
    assert all(req.startswith(b"GET /health?nonce=") for req in squatter.requests)
    assert not squatter.saw_token()


def test_windows_bee_talks_to_a_daemon_that_proves_itself(daemon: Listener, token_file: str) -> None:
    fake = _FakeBee(daemon.port, token_file)
    assert bee_win.Bee._fetch(fake)["state"] == "live"  # type: ignore[arg-type]
    bee_win.Bee._decide_join(fake, "req-1", True)  # type: ignore[arg-type]
    assert fake.polled == 1
    # The bee does not wait for the reply; give the listener a moment to log it.
    deadline = time.monotonic() + 5
    while not any(req.startswith(b"POST /rooms/decide") for req in daemon.requests) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert any(req.startswith(b"POST /rooms/decide") and TOKEN.encode() in req for req in daemon.requests)


def test_linux_bee_sends_no_token_to_a_squatter(squatter: Listener, token_file: str) -> None:
    with pytest.raises(OSError):
        bee.fetch_view(squatter.port, token_file)
    assert squatter.requests and not squatter.saw_token()


def test_linux_bee_talks_to_a_daemon_that_proves_itself(daemon: Listener, token_file: str) -> None:
    assert bee.fetch_view(daemon.port, token_file)["state"] == "live"
    assert daemon.saw_token()


def _run_mac_fetch(port: int, token_file: str) -> str:
    """The menu bar's fetchView (from MAC_SCRIPT) under osascript."""
    script = bee.MAC_SCRIPT
    body = script[script.index("function readText") : script.index("function dark() {")]
    js = (
        "ObjC.import('Cocoa');\nlet args = [];\n"
        + body
        + "\nfunction run(argv) { args = argv; return JSON.stringify(fetchView()); }\n"
    )
    out = subprocess.run(
        ["osascript", "-l", "JavaScript", "-e", js, str(port), token_file],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    return out.stdout.strip()


mac_only = pytest.mark.skipif(
    sys.platform != "darwin" or shutil.which("osascript") is None, reason="needs macOS osascript"
)


@mac_only
def test_mac_bee_sends_no_token_to_a_squatter(squatter: Listener, token_file: str) -> None:
    assert _run_mac_fetch(squatter.port, token_file) == "null"
    assert squatter.requests and not squatter.saw_token()


@mac_only
def test_mac_bee_talks_to_a_daemon_that_proves_itself(daemon: Listener, token_file: str) -> None:
    assert json.loads(_run_mac_fetch(daemon.port, token_file))["state"] == "live"
    assert daemon.saw_token()
