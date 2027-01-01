"""Regression tests for the relay infrastructure/security review (04): rate-limit
keys, config refusals, CSP hashes, the 500 path, store reads that fail closed,
history replay bounds, gauge caching, Gemini hardening and log redaction."""

from __future__ import annotations

import asyncio
import logging
import re
import threading
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.requests import Request

from server import config, dashboard, headers, history, limits, logging_config, metrics
from server.store import (
    MemoryRoomStore,
    RedisRoomStore,
    SqliteRoomStore,
    StoreReadError,
    store_kind,
)
from server.tests.fake_redis import FakeRedis

REPO_ROOT = Path(__file__).resolve().parents[2]
PRODUCTION = {"HIVELANE_ENV": "production", "CORS_ORIGINS": "https://app.example.com"}


def _request(headers: dict[str, str] | None = None, peer: str = "203.0.113.9") -> Request:
    raw = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    return Request({"type": "http", "headers": raw, "client": (peer, 1234)})


# --- rate-limit keys -------------------------------------------------------------


def test_ipv6_clients_share_a_budget_per_64() -> None:
    a = limits.ip_rate_key("2001:db8:1:2:aaaa::1")
    b = limits.ip_rate_key("2001:db8:1:2:ffff:ffff:ffff:ffff")
    c = limits.ip_rate_key("2001:db8:1:3::1")
    assert a == b == "2001:db8:1:2::/64"
    assert c != a
    assert limits.ip_rate_key("::ffff:198.51.100.7") == "198.51.100.7"
    assert limits.ip_rate_key("198.51.100.7") == "198.51.100.7"


def test_one_64_cannot_rotate_past_the_limit() -> None:
    limiter = limits.FixedWindowLimiter(limit=3, window_seconds=60, max_keys=100)
    results = [
        limiter.check(limits.ip_rate_key(f"2001:db8::{n:x}"), now=0.0).allowed for n in range(10)
    ]
    assert results.count(True) == 3


def test_garbage_in_a_trusted_header_falls_back_to_the_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "TRUST_PROXY_HEADER", True)
    monkeypatch.setattr(config, "TRUSTED_PROXY_HOPS", 1)
    assert limits.client_ip(_request({"x-forwarded-for": "not-an-ip"})) == "203.0.113.9"
    assert limits.client_ip(_request({"x-forwarded-for": "198.51.100.1"})) == "198.51.100.1"
    monkeypatch.setattr(config, "BEHIND_FLY", True)
    assert limits.client_ip(_request({"fly-client-ip": "unknown"})) == "203.0.113.9"


def test_redis_limiter_checks_run_off_the_event_loop() -> None:
    seen: list[threading.Thread] = []

    class Client(FakeRedis):
        def pipeline(self, transaction: bool = True):  # type: ignore[override]
            seen.append(threading.current_thread())
            return super().pipeline(transaction)

    store = limits.RedisCounterStore(Client())
    limiter = limits.build_limiter("t", limit=5, window_seconds=60, max_keys=10, store=store)
    assert asyncio.run(limits.check_async(limiter, "k")).allowed
    assert seen and seen[0] is not threading.main_thread()


# --- configuration refusals ------------------------------------------------------


def test_private_webhooks_need_an_opt_in_and_never_in_production() -> None:
    assert config.load_settings({}).webhooks_allow_private is False
    assert config.load_settings({"HIVELANE_WEBHOOKS_ALLOW_PRIVATE": "1"}).webhooks_allow_private
    with pytest.raises(config.ConfigError, match="WEBHOOKS_ALLOW_PRIVATE"):
        config.load_settings({**PRODUCTION, "HIVELANE_WEBHOOKS_ALLOW_PRIVATE": "1"})


@pytest.mark.parametrize(
    "name", ["HIVELANE_MAX_FRAME_BYTES", "HIVELANE_MAX_DIFF_BYTES", "HIVELANE_MAX_TEXT_BYTES"]
)
def test_production_refuses_unlimited_payload_caps(name: str) -> None:
    assert config.load_settings({name: "0"}) is not None  # fine for a dev relay
    with pytest.raises(config.ConfigError, match=name):
        config.load_settings({**PRODUCTION, name: "0"})


@pytest.mark.parametrize(
    "regex", [r"https://.*example\.com", r"https://[a-z]*example\.com", r"https://app-.*"]
)
def test_production_refuses_unanchored_origin_wildcards(regex: str) -> None:
    with pytest.raises(config.ConfigError, match="look-alike"):
        config.load_settings({**PRODUCTION, "CORS_ORIGIN_REGEX": regex})


@pytest.mark.parametrize(
    "regex",
    [r"https://.*\.example\.com", r"https://(www\.)?example\.com", r"https://localhost:\d+"],
)
def test_anchored_origin_wildcards_are_fine(regex: str) -> None:
    assert config.load_settings({**PRODUCTION, "CORS_ORIGIN_REGEX": regex}).cors_origin_regex == regex


# --- CSP and headers -------------------------------------------------------------


def test_dashboard_csp_allows_inline_scripts_by_hash_only(tmp_path: Path) -> None:
    body = "\n  window.x = 1;\r\n"
    (tmp_path / "index.html").write_text(
        f"<html><head><script>{body}</script><script src='/a.js'></script></head></html>",
        encoding="utf-8",
        newline="",
    )
    app = FastAPI()
    dashboard.install(app, str(tmp_path))
    app.add_middleware(headers.SecurityHeadersMiddleware, hsts=False)
    response = TestClient(app).get("/r/ABCDEFGH")
    csp = response.headers["content-security-policy"]
    script_src = next(p for p in csp.split("; ") if p.startswith("script-src"))
    assert "'unsafe-inline'" not in script_src
    # The page's own files and that one script, no other host.
    assert script_src == "script-src 'self' " + headers.csp_hash(body.replace("\r\n", "\n"))
    style_src = next(p for p in csp.split("; ") if p.startswith("style-src"))
    assert "'unsafe-inline'" not in style_src
    assert "connect-src 'self' ws: wss: https:" in csp


def test_the_real_dashboard_index_has_hashable_inline_scripts() -> None:
    html = (REPO_ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    assert len(dashboard.inline_script_hashes(html)) == 1  # the theme before first paint


def test_the_dashboard_has_no_markup_that_the_style_policy_would_block() -> None:
    """style-src has no 'unsafe-inline', so a <style> element or a style="..."
    attribute in markup would silently do nothing on a relay-served dashboard.
    React's style={...} props are fine: they are set through the DOM."""
    blocked = re.compile(
        r"""<style\b|\sstyle=["'`]|createElement\(["'`]style|setAttribute\(["'`]style"""
    )
    frontend = REPO_ROOT / "frontend"
    sources = [p for p in (frontend / "src").rglob("*") if p.suffix in (".ts", ".tsx")]
    assert sources
    for path in [frontend / "index.html", *sources]:
        # The favicon is an image, with styles of its own: no page policy applies.
        text = path.read_text(encoding="utf-8").split("export function faviconSvg", 1)[0]
        assert not blocked.search(text), path


def test_a_500_still_carries_the_security_headers() -> None:
    app = FastAPI()

    @app.get("/boom")
    async def boom() -> None:
        raise RuntimeError("boom")

    app.add_middleware(headers.SecurityHeadersMiddleware, hsts=True)
    response = TestClient(app, raise_server_exceptions=False).get("/boom")
    assert response.status_code == 500
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["strict-transport-security"] == headers.HSTS_VALUE


# --- the room store --------------------------------------------------------------


def test_memory_store_re_add_clears_the_access_record() -> None:
    store = MemoryRoomStore()
    store.add("ABCDEFGH", 1e12)
    store.set_access("ABCDEFGH", {"owner_hash": "x", "require_approval": True})
    store.add("ABCDEFGH", 1e12)
    assert store.get_access("ABCDEFGH") is None


@pytest.mark.parametrize("kind", ["memory", "sqlite", "redis"])
def test_get_record_reads_code_settings_and_access_together(kind: str, tmp_path: Path) -> None:
    import time

    store: Any
    if kind == "memory":
        store = MemoryRoomStore()
    elif kind == "sqlite":
        store = SqliteRoomStore(str(tmp_path / "rooms.db"))
    else:
        store = RedisRoomStore(FakeRedis())
    assert store_kind(store) == kind
    store.add("ABCDEFGH", time.time(), {"warn_window_seconds": 30})
    store.set_access("ABCDEFGH", {"owner_hash": "h", "require_approval": True})
    record = store.get_record("ABCDEFGH")
    assert record["settings"] == {"warn_window_seconds": 30}
    assert record["access"] == {"owner_hash": "h", "require_approval": True}
    assert store.get_record("ZZZZZZZZ") is None


def test_sqlite_get_record_fails_closed(tmp_path: Path) -> None:
    store = SqliteRoomStore(str(tmp_path / "rooms.db"))
    store._conn.close()
    with pytest.raises(StoreReadError):
        store.get_record("ABCDEFGH")
    assert store.exists("ABCDEFGH") is False  # the old calls still degrade


def test_sqlite_store_is_safe_across_threads(tmp_path: Path) -> None:
    import time

    store = SqliteRoomStore(str(tmp_path / "rooms.db"))
    errors: list[BaseException] = []

    def work(n: int) -> None:
        try:
            for i in range(50):
                code = f"T{n}{i:05d}"
                store.add(code, time.time())
                assert store.exists(code)
        except BaseException as exc:  # pragma: no cover - the failure being tested
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(n,)) for n in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == [] and store.count() == 200


# --- history replay bounds -------------------------------------------------------


def test_history_chunks_are_bounded_by_bytes_too() -> None:
    kept = history.RoomHistory(1, max_bytes=0, total_max_bytes=0, clock=lambda: 100.0)
    kept.record([{"type": "x", "n": n, "pad": "y" * 1000} for n in range(50)], now=100.0)
    chunks = kept.chunks(0, now=100.0, max_bytes=5000)
    assert sum(len(c) for c in chunks) == 50
    assert all(sum(history.event_size(e) for e in c) <= 5000 for c in chunks)
    assert len(chunks) > 1


def test_room_replay_budget_caps_bytes_per_minute() -> None:
    now = [0.0]
    budget = history.RoomReplayBudget(bytes_per_minute=1000, clock=lambda: now[0])
    class Room:
        pass

    room = Room()
    assert budget.take(room, 600)
    assert not budget.take(room, 600)
    now[0] = 60.0
    assert budget.take(room, 600)


# --- metrics ---------------------------------------------------------------------


def test_slow_gauges_can_be_cached() -> None:
    calls: list[int] = []
    now = [0.0]

    def read() -> float:
        calls.append(1)
        return float(len(calls))

    gauge = metrics.Gauge("g", "help", read, cache_seconds=10, clock=lambda: now[0])
    assert gauge.value() == 1 and gauge.value() == 1
    now[0] = 11
    assert gauge.value() == 2


# --- logs ------------------------------------------------------------------------


def test_logged_room_codes_and_paths_are_masked_and_capped() -> None:
    text = logging_config.redact("Room ABCDEFGH created; GET /ws/K7Q2XMAB and room settings")
    assert "ABCDEFGH" not in text and "K7Q2XMAB" not in text
    assert "room settings" in text  # ordinary words are left alone
    assert len(logging_config.redact("x" * 600_000)) < logging_config.MAX_MESSAGE_CHARS + 100


def test_client_values_cannot_forge_log_lines() -> None:
    formatter = logging_config.RedactingFormatter(logging.Formatter("%(levelname)s %(message)s"))
    record = logging.LogRecord(
        "relay", logging.INFO, "", 0, "%s left", ("maya\nERROR forged line\r",), None,
    )
    line = formatter.format(record)
    assert "\n" not in line and "\r" not in line
    assert "maya\\nERROR forged line\\r left" in line
    assert record.getMessage() == "maya\nERROR forged line\r left"  # the shared record is untouched


def test_inline_script_hashes_accept_end_tags_with_junk() -> None:
    assert len(dashboard.inline_script_hashes("<script>a()</script >\n<script>b()</script\tfoo>")) == 2


def test_access_log_paths_are_masked() -> None:
    record = logging.LogRecord(
        "uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
        ("1.2.3.4:5", "GET", "/rooms/ABCDEFGH/webhooks", "1.1", 200), None,
    )
    logging_config.RedactingFilter().filter(record)
    assert "ABCDEFGH" not in record.getMessage() and "/webhooks" in record.getMessage()


def test_repeated_log_templates_are_throttled() -> None:
    now = [0.0]
    throttle = logging_config.ThrottleFilter(per_minute=5, clock=lambda: now[0])

    def record(level: int = logging.WARNING) -> logging.LogRecord:
        return logging.LogRecord("relay", level, "", 0, "Rejected name %r", ("x",), None)

    passed = [throttle.filter(record()) for _ in range(50)]
    assert passed.count(True) == 5
    assert throttle.filter(record(logging.ERROR))  # errors always pass
    now[0] = 61.0
    first = record()
    assert throttle.filter(first) and "45 similar message(s) suppressed" in first.getMessage()
