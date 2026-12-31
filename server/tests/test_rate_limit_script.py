"""The rate limiter's Lua script on a real Redis.

Every other test replays the script in Python (fake_redis.py), which cannot
notice a mistake in the Lua itself. This one runs wherever `redis-server` and
`redis-cli` are installed and is skipped elsewhere; the redis package is not
needed. The server listens on a socket in a temporary directory only."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

try:
    from server.limits import KEY_SUFFIX, REDIS_KEY_PREFIX, RedisCounterStore, build_limiter
except ImportError:  # Render rootDir=server
    from limits import KEY_SUFFIX, REDIS_KEY_PREFIX, RedisCounterStore, build_limiter

pytestmark = pytest.mark.skipif(
    not (shutil.which("redis-server") and shutil.which("redis-cli")),
    reason="needs redis-server and redis-cli",
)

# An hour, so the few ms a check takes never move an answer.
WINDOW = 3600
KEY = f"{REDIS_KEY_PREFIX}:t:ip:{KEY_SUFFIX}"


class Cli:
    """The one redis-py call the limiter makes, through redis-cli."""

    def __init__(self, socket: str) -> None:
        self.socket = socket

    def run(self, *args: object) -> list[str]:
        command = ["redis-cli", "-e", "-s", self.socket, *map(str, args)]
        done = subprocess.run(command, capture_output=True, text=True, timeout=10, check=True)
        return done.stdout.split()

    def eval(self, script: str, numkeys: int, *args: object) -> list[int]:
        return [int(line) for line in self.run("eval", script, numkeys, *args)]

    def let_pass(self, seconds: float) -> None:
        """Make the counter as old as if `seconds` had gone by."""
        (left,) = self.run("pttl", KEY)
        self.run("pexpire", KEY, int(left) - int(seconds * 1000))


@pytest.fixture
def redis() -> Iterator[Cli]:
    # Not tmp_path: a Unix socket path may only be about 100 characters long.
    directory = tempfile.mkdtemp(prefix="hl-redis-")
    socket = str(Path(directory) / "s")
    options = ["--port", "0", "--unixsocket", socket, "--save", "", "--appendonly", "no"]
    server = subprocess.Popen(
        ["redis-server", *options, "--dir", directory], stdout=subprocess.DEVNULL
    )
    try:
        deadline = time.monotonic() + 10
        while not Path(socket).exists():
            assert server.poll() is None and time.monotonic() < deadline, "redis did not start"
            time.sleep(0.02)
        yield Cli(socket)
    finally:
        server.terminate()
        server.wait(timeout=10)
        shutil.rmtree(directory, ignore_errors=True)


def test_the_script_slides_the_window_on_a_real_redis(redis: Cli) -> None:
    store = RedisCounterStore(redis)
    limiter = build_limiter("t", limit=10, window_seconds=WINDOW, max_keys=8, store=store)

    def allowed(attempts: int) -> int:
        return sum(limiter.check("ip").allowed for _ in range(attempts))

    assert allowed(12) == 10
    denied = limiter.check("ip")
    assert WINDOW - 60 <= denied.retry_after_seconds <= WINDOW
    assert redis.run("get", KEY) == ["0", "10"]
    assert 2 * WINDOW - 60 <= int(redis.run("pttl", KEY)[0]) / 1000 <= 2 * WINDOW

    # Just past the edge the earlier attempts still count: one, not ten more.
    redis.let_pass(WINDOW)
    assert allowed(12) == 1
    assert redis.run("get", KEY) == ["10", "1"]
    denied = limiter.check("ip")
    assert WINDOW / 10 - 60 <= denied.retry_after_seconds <= WINDOW / 10

    # Half a window later half of them have slid out: room for five more.
    redis.let_pass(WINDOW / 2)
    assert allowed(12) == 5

    # Idle for two windows: gone, and the whole budget is back.
    redis.let_pass(2 * WINDOW - WINDOW / 2 - 1)
    assert redis.run("exists", KEY) == ["1"]
    redis.let_pass(2)
    assert redis.run("exists", KEY) == ["0"]
    assert allowed(12) == 10

    assert store.available, "the store fell back to in-process counting"


def test_a_real_redis_counter_without_an_expiry_is_repaired(redis: Cli) -> None:
    redis.run("set", KEY, "0 99")
    store = RedisCounterStore(redis)
    limiter = build_limiter("t", limit=1, window_seconds=WINDOW, max_keys=8, store=store)

    assert not limiter.check("ip").allowed
    assert int(redis.run("pttl", KEY)[0]) > 0
    redis.let_pass(WINDOW)
    assert limiter.check("ip").allowed
    assert store.available
