"""Per-IP rate limiting for the unauthenticated relay surface.

By default the counters live in this process. With more than one relay instance
a caller then gets one budget per instance, so the limits are a speed bump
against casual abuse, not a guarantee. Setting HIVELANE_REDIS_URL moves the
counters into Redis so every instance draws on one budget. `redis` is imported
only in that case, so a single-instance deploy needs neither the package
(`pip install redis`) nor the service.

Every limiter here is a sliding-window counter. It keeps two numbers per key,
the attempts allowed in the current window and in the one before it, and counts
the earlier ones in proportion to how much of their window the last
`window_seconds` still cover. A plain counter that starts again at zero lets a
caller spend one budget just before the edge and another just after it; here
the budget comes back gradually over the next window instead. Two numbers
cannot say when in its window an attempt was made, so the count is an estimate:
in any stretch of time a caller gets at most limit * (1 + time / window)
attempts, rounded up, where the plain counter allowed twice the limit at once.
Refused attempts are not counted, so hammering does not lengthen the wait.

Limits are keyed by rate_key, not the raw address: an IPv6 client is counted
by its /64 (IPV6_RATE_PREFIX), because one host or one customer of a cloud
provider gets at least a /64 and could otherwise rotate through 2^64
addresses, each with a fresh budget.

The Redis-backed limiters make a network round trip per check; check_async
runs it in a worker thread so it never stalls the event loop.

When Redis cannot be reached the limiters fall back to their in-process
counters and log it. Failing closed would let a Redis outage refuse every room
creation and connection; failing fully open would drop the limits exactly when
nobody is watching them.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import math
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from starlette.requests import HTTPConnection

try:
    from . import config
except ImportError:  # Render runs with rootDir=server as a flat module tree
    import config

log = logging.getLogger(__name__)

UNKNOWN_IP = "unknown"
# IPv6 clients share one budget per prefix of this length (a /64 is the
# smallest allocation a host or a cloud VM is given).
IPV6_RATE_PREFIX = 64

# Every limiter key in Redis lives under this prefix, so a shared Redis can be
# inspected or cleared for the relay alone.
REDIS_KEY_PREFIX = "hivelane:ratelimit"
# The limiters run on the event loop through a blocking client, so a slow or
# vanished Redis has to cost one short stall rather than hang every request.
REDIS_TIMEOUT_SECONDS = 0.25
# After a failure, stay on the in-process counters this long before trying
# Redis again; otherwise every request pays REDIS_TIMEOUT_SECONDS in an outage.
REDIS_RETRY_SECONDS = 30.0


@dataclass(frozen=True, slots=True)
class RateLimitResult:
    allowed: bool
    retry_after_seconds: int


class RateLimiter(Protocol):
    """What the relay needs from a limiter, whichever store holds the counts."""

    limit: int
    window_seconds: float

    def check(self, key: str, now: float | None = None) -> RateLimitResult: ...

    def reset(self) -> None: ...


def _window_ms(window_seconds: float) -> int:
    return max(1, math.ceil(window_seconds * 1000))


def _has_room(previous: int, current: int, elapsed_ms: int, window_ms: int, limit: int) -> bool:
    """Whether one more attempt fits, `elapsed_ms` into the current window.

    `previous * (window - elapsed) / window` of the earlier attempts still
    count. Whole numbers only, so a caller who waits exactly _wait_ms is not
    refused over a rounding error. HIT_SCRIPT applies the same rule in Redis.
    """
    return current < limit and previous * (window_ms - elapsed_ms) <= (limit - current) * window_ms


def _wait_ms(previous: int, current: int, elapsed_ms: int, window_ms: int, limit: int) -> int:
    """How long until _has_room is true again if nobody else uses the key.

    With the current window's budget spent, that is when the next window
    starts; otherwise it is when enough of the previous window has slid out.
    """
    left = window_ms - elapsed_ms
    if current >= limit:
        return left
    return left - (limit - current) * window_ms // previous


def _denied(wait_ms: int) -> RateLimitResult:
    return RateLimitResult(False, max(1, math.ceil(wait_ms / 1000)))


@dataclass(slots=True)
class _Window:
    started_ms: int
    previous: int  # attempts allowed in the window before this one
    current: int  # attempts allowed in this one


class SlidingWindowLimiter:
    """In-process sliding-window counter per key, with a bounded key set.

    A key's first window starts at its first attempt; the next ones follow on
    from it until the key has been idle for a whole window.

    The key set is capped and evicts least-recently-seen keys first, so a
    flood of distinct source IPs cannot grow the limiter without bound.
    A limit of 0 allows everything (and tracks nothing); max_keys of 0 does
    not bound the key set.
    """

    def __init__(self, limit: int, window_seconds: float, max_keys: int) -> None:
        self.limit = limit
        self.window_seconds = window_seconds
        self.max_keys = max_keys
        self._windows: OrderedDict[str, _Window] = OrderedDict()

    @property
    def tracked_keys(self) -> int:
        return len(self._windows)

    def reset(self) -> None:
        self._windows.clear()

    def check(self, key: str, now: float | None = None) -> RateLimitResult:
        """Count one attempt against `key` and say whether it is allowed."""
        if self.limit <= 0:
            return RateLimitResult(True, 0)
        now_ms = round((time.monotonic() if now is None else now) * 1000)
        window_ms = _window_ms(self.window_seconds)

        window = self._windows.get(key)
        if window is None or now_ms - window.started_ms >= 2 * window_ms:
            window = _Window(started_ms=now_ms, previous=0, current=0)
            self._windows[key] = window
        elif now_ms - window.started_ms >= window_ms:
            window.started_ms += window_ms
            window.previous, window.current = window.current, 0
        self._windows.move_to_end(key)

        while self.max_keys > 0 and len(self._windows) > self.max_keys:
            self._windows.popitem(last=False)

        # Only a limit lowered since they were counted leaves more than `limit`.
        previous, current = min(window.previous, self.limit), min(window.current, self.limit)
        elapsed_ms = now_ms - window.started_ms
        if not _has_room(previous, current, elapsed_ms, window_ms, self.limit):
            return _denied(_wait_ms(previous, current, elapsed_ms, window_ms, self.limit))

        window.current += 1
        return RateLimitResult(True, 0)


class TokenBucket:
    """Steady-rate budget with bursts: `rate_per_minute` tokens refill evenly
    over each minute, up to `capacity` (default: one minute's worth).

    In-process on purpose: it guards one room's fan-out, and a room lives in
    one relay process.
    """

    def __init__(
        self,
        rate_per_minute: float,
        capacity: float | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.rate_per_second = rate_per_minute / 60.0
        self.capacity = float(rate_per_minute if capacity is None else capacity)
        self._clock = clock
        self._tokens = self.capacity
        self._updated = clock()

    def take(self) -> bool:
        """Spend one token if there is one. False means: drop the message."""
        now = self._clock()
        elapsed = max(0.0, now - self._updated)
        self._updated = now
        self._tokens = min(self.capacity, self._tokens + elapsed * self.rate_per_second)
        if self._tokens >= 1.0:
            self._tokens -= 1.0
            return True
        return False


# KEYS: the counter. ARGV: window in ms, limit.
# Returns {allowed, previous, current, elapsed ms}, as they were before this
# attempt was counted.
#
# The value is "<previous> <current>". It expires two windows after the current
# one started, so the time left says how far into the window we are: Redis's
# clock decides, not each instance's, and an idle key goes away by itself. An
# expiry that is missing or too long (written by something else, or for a
# longer window) would throttle the key for that long, so it starts over.
HIT_SCRIPT = """
local window, limit = tonumber(ARGV[1]), tonumber(ARGV[2])
local previous, current = string.match(redis.call('GET', KEYS[1]) or '', '^(%d+) (%d+)$')
previous = math.min(tonumber(previous or 0), limit)
current = math.min(tonumber(current or 0), limit)
local ttl = redis.call('PTTL', KEYS[1])
if ttl < 0 or ttl > 2 * window then ttl = 2 * window end
local elapsed = 2 * window - ttl
if elapsed >= window then
  previous, current, elapsed = current, 0, elapsed - window
end
local allowed = 0
if current < limit and previous * (window - elapsed) <= (limit - current) * window then
  allowed = 1
end
redis.call('SET', KEYS[1], previous .. ' ' .. (current + allowed), 'PX', 2 * window - elapsed)
return {allowed, previous, current, elapsed}
"""
# Ends every counter's key. Relays from before the sliding window kept plain
# numbers under the same names; during a rolling deploy or after a rollback
# both may share one Redis, and neither can read the other's value.
KEY_SUFFIX = "sliding"


class RedisCounterStore:
    """Window counters in Redis, shared by every relay instance.

    Holds the one client and the outage state every limiter consults, so an
    outage is logged once and probed once per REDIS_RETRY_SECONDS, not once per
    limiter per request.
    """

    def __init__(
        self,
        client: Any,
        *,
        prefix: str = REDIS_KEY_PREFIX,
        retry_seconds: float = REDIS_RETRY_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.client = client
        self.prefix = prefix
        self.retry_seconds = retry_seconds
        self._clock = clock
        # Set while Redis is considered down: when to probe it again.
        self._down_until: float | None = None

    @property
    def available(self) -> bool:
        return self._down_until is None

    def hit(self, key: str, window_ms: int, limit: int) -> tuple[bool, int] | None:
        """Count one attempt against `key` if it is within `limit`.

        Returns (allowed, ms to wait if it was not), or None while Redis is
        unavailable. One script does it all, so two instances cannot both take
        the last attempt, and it costs one round trip.
        """
        if self._down_until is not None and self._clock() < self._down_until:
            return None
        name = f"{self.prefix}:{key}:{KEY_SUFFIX}"
        try:
            allowed, previous, current, elapsed_ms = (
                int(value) for value in self.client.eval(HIT_SCRIPT, 1, name, window_ms, limit)
            )
        # The client is imported lazily, so its exception types cannot be named
        # here, and no limiter failure may turn into a 500 on the relay.
        except Exception as exc:
            self._mark_down(exc)
            return None
        if self._down_until is not None:
            self._down_until = None
            log.info("Redis rate-limit store reachable again; limits are shared")
        if allowed:
            return True, 0
        return False, _wait_ms(previous, current, elapsed_ms, window_ms, limit)

    def clear(self, namespace: str) -> None:
        """Drop every counter under `namespace`.

        For tests and operators: on a shared Redis this resets the budget for
        every relay instance, not just this one.
        """
        try:
            keys = list(self.client.scan_iter(match=f"{self.prefix}:{namespace}:*"))
            if keys:
                self.client.delete(*keys)
        except Exception as exc:
            log.warning("Could not clear Redis rate-limit counters: %s", exc)

    def _mark_down(self, exc: Exception) -> None:
        first_failure = self._down_until is None
        self._down_until = self._clock() + self.retry_seconds
        if first_failure:
            log.warning(
                "Redis rate-limit store unreachable (%s); falling back to "
                "per-process limits and retrying every %.0fs",
                exc,
                self.retry_seconds,
            )


class RedisSlidingWindowLimiter:
    """SlidingWindowLimiter semantics with the counters held in Redis.

    While Redis is unreachable the in-process `fallback` enforces the same
    budget, per instance, until Redis answers again.
    """

    def __init__(
        self, store: RedisCounterStore, *, name: str, fallback: SlidingWindowLimiter
    ) -> None:
        self.store = store
        self.name = name
        self.fallback = fallback
        self.limit = fallback.limit
        self.window_seconds = fallback.window_seconds

    def check(self, key: str, now: float | None = None) -> RateLimitResult:
        """Count one attempt against `key` and say whether it is allowed.

        `now` only drives the fallback: Redis keeps time for the shared
        windows, so instances whose clocks drift still agree on them.
        """
        if self.limit <= 0:  # unlimited: no round trip to Redis
            return RateLimitResult(True, 0)
        hit = self.store.hit(f"{self.name}:{key}", _window_ms(self.window_seconds), self.limit)
        if hit is None:
            # Re-synced on every use so a changed budget applies on both paths.
            self.fallback.limit = self.limit
            self.fallback.window_seconds = self.window_seconds
            return self.fallback.check(key, now)

        allowed, wait_ms = hit
        return RateLimitResult(True, 0) if allowed else _denied(wait_ms)

    def reset(self) -> None:
        self.store.clear(self.name)
        self.fallback.reset()


def redis_client(url: str) -> Any | None:
    """A Redis client for `url`, or None to keep the limiters in process.

    Opens no connection: this runs at import, before logging is configured and
    possibly before Redis is up. Reachability is handled per call by
    RedisCounterStore.
    """
    try:
        import redis
        from redis.backoff import NoBackoff
        from redis.retry import Retry
    except ImportError:
        log.warning(
            "HIVELANE_REDIS_URL is set but the redis package is not installed "
            "(pip install redis); rate limits stay per-process"
        )
        return None
    try:
        return redis.Redis.from_url(
            url,
            socket_connect_timeout=REDIS_TIMEOUT_SECONDS,
            socket_timeout=REDIS_TIMEOUT_SECONDS,
            # redis-py retries with backoff by default; on the event loop that
            # turns one timeout into several.
            retry=Retry(NoBackoff(), 0),
        )
    except ValueError as exc:
        log.warning(
            "HIVELANE_REDIS_URL could not be used (%s); rate limits stay per-process",
            exc,
        )
        return None


def build_limiter(
    name: str,
    *,
    limit: int,
    window_seconds: float,
    max_keys: int,
    store: RedisCounterStore | None,
) -> RateLimiter:
    memory = SlidingWindowLimiter(
        limit=limit, window_seconds=window_seconds, max_keys=max_keys
    )
    if store is None:
        return memory
    return RedisSlidingWindowLimiter(store, name=name, fallback=memory)


_client = redis_client(config.REDIS_URL) if config.REDIS_URL else None
redis_store: RedisCounterStore | None = (
    RedisCounterStore(_client) if _client is not None else None
)
# Which store the limiters were built on: "redis" or "memory".
BACKEND = "redis" if redis_store is not None else "memory"

room_creation_limiter: RateLimiter = build_limiter(
    "room_create",
    limit=config.ROOM_CREATE_LIMIT,
    window_seconds=config.ROOM_CREATE_WINDOW_SECONDS,
    max_keys=config.RATE_LIMIT_MAX_TRACKED_IPS,
    store=redis_store,
)

ws_attempt_limiter: RateLimiter = build_limiter(
    "ws_attempt",
    limit=config.WS_ATTEMPT_LIMIT,
    window_seconds=config.WS_ATTEMPT_WINDOW_SECONDS,
    max_keys=config.RATE_LIMIT_MAX_TRACKED_IPS,
    store=redis_store,
)

repo_lookup_limiter: RateLimiter = build_limiter(
    "repo_lookup",
    limit=config.REPO_LOOKUP_LIMIT,
    window_seconds=config.REPO_LOOKUP_WINDOW_SECONDS,
    max_keys=config.RATE_LIMIT_MAX_TRACKED_IPS,
    store=redis_store,
)


def _forwarded_client(header: str, trusted_hops: int) -> str:
    """The X-Forwarded-For entry written by the outermost proxy we trust.

    Each proxy appends the address it received the connection from, so the
    rightmost `trusted_hops` entries are written by our own proxies and
    everything to their left came from the client, who can put anything there.
    The leftmost entry is therefore the one a caller controls; the entry
    `trusted_hops` from the right is the first address a proxy of ours saw.
    A header shorter than that (fewer proxies than configured) yields its
    leftmost entry, which a trusted proxy still wrote.
    """
    entries = [entry.strip() for entry in header.split(",")]
    entries = [entry for entry in entries if entry]
    if not entries:
        return ""
    return entries[max(0, len(entries) - trusted_hops)]


def _valid_ip(value: str) -> str:
    """`value` as a canonical IP address, or "" if it is not one. A proxy
    header can carry anything ("unknown", a port, a garbage string); only a
    real address may become a rate-limit key."""
    text = value.strip()
    if text.startswith("[") and "]" in text:  # [v6]:port
        text = text[1 : text.index("]")]
    try:
        return str(ipaddress.ip_address(text.split("%", 1)[0]))
    except ValueError:
        return ""


def client_ip(connection: HTTPConnection) -> str:
    """Best-known client IP for a request or WebSocket.

    In order:
    - Fly-Client-IP when running on Fly.io (FLY_APP_NAME is set), which Fly's
      edge overwrites on every request;
    - CF-Connecting-IP when TRUST_CLOUDFLARE is on, for origins reachable only
      through Cloudflare;
    - with TRUST_PROXY_HEADER, the X-Forwarded-For entry TRUSTED_PROXY_HOPS
      from the right (see _forwarded_client);
    - otherwise the socket peer.

    Every header here is client-settable when no proxy strips it, so each is
    opt-in: trusting one without the matching proxy in front would let a
    caller rotate its apparent IP and skip every limit here.
    """
    headers = connection.headers
    if config.BEHIND_FLY:
        fly = _valid_ip(headers.get("fly-client-ip", ""))
        if fly:
            return fly
    if config.TRUST_CLOUDFLARE:
        cloudflare = _valid_ip(headers.get("cf-connecting-ip", ""))
        if cloudflare:
            return cloudflare
    if config.TRUST_PROXY_HEADER:
        forwarded = _valid_ip(
            _forwarded_client(headers.get("x-forwarded-for", ""), config.TRUSTED_PROXY_HOPS)
        )
        if forwarded:
            return forwarded
    client = connection.client
    if client is None or not client.host:
        return UNKNOWN_IP
    return client.host


def client_ip_source() -> str:
    """Where client_ip looks first, for /readyz and the startup log."""
    sources = []
    if config.BEHIND_FLY:
        sources.append("fly-client-ip")
    if config.TRUST_CLOUDFLARE:
        sources.append("cf-connecting-ip")
    if config.TRUST_PROXY_HEADER:
        sources.append(f"x-forwarded-for[-{config.TRUSTED_PROXY_HOPS}]")
    sources.append("socket")
    return ",".join(sources)


def ip_rate_key(ip: str) -> str:
    """The rate-limit key for an address: IPv4 as is, IPv6 by its /64 (an
    IPv4-mapped IPv6 address counts as the IPv4 it carries)."""
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return ip
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            return str(address.ipv4_mapped)
        network = ipaddress.IPv6Network(f"{address}/{IPV6_RATE_PREFIX}", strict=False)
        return str(network)
    return str(address)


def rate_key(connection: HTTPConnection) -> str:
    """client_ip, bucketed for rate limiting (see ip_rate_key)."""
    return ip_rate_key(client_ip(connection))


async def check_async(limiter: RateLimiter, key: str) -> RateLimitResult:
    """limiter.check(key) without blocking the event loop: a Redis-backed
    limiter's round trip runs in a worker thread (unless Redis is known to be
    down, when the in-process fallback answers at once)."""
    if isinstance(limiter, RedisSlidingWindowLimiter) and limiter.limit > 0 and limiter.store.available:
        return await asyncio.to_thread(limiter.check, key)
    return limiter.check(key)


def check_room_creation(connection: HTTPConnection) -> RateLimitResult:
    return room_creation_limiter.check(rate_key(connection))


def check_ws_attempt(connection: HTTPConnection) -> RateLimitResult:
    return ws_attempt_limiter.check(rate_key(connection))


def check_repo_lookup(connection: HTTPConnection) -> RateLimitResult:
    return repo_lookup_limiter.check(rate_key(connection))


async def check_room_creation_async(connection: HTTPConnection) -> RateLimitResult:
    """check_room_creation off the event loop (see check_async)."""
    return await check_async(room_creation_limiter, rate_key(connection))


async def check_ws_attempt_async(connection: HTTPConnection) -> RateLimitResult:
    """check_ws_attempt off the event loop (see check_async)."""
    return await check_async(ws_attempt_limiter, rate_key(connection))


async def check_repo_lookup_async(connection: HTTPConnection) -> RateLimitResult:
    """check_repo_lookup off the event loop (see check_async)."""
    return await check_async(repo_lookup_limiter, rate_key(connection))
