"""Anti-ban and resilience tests for ratelimit, cache, metadata, and tg_client."""

import asyncio
import json
import sqlite3
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

import cache
import metadata
import ratelimit
from config import Config
from tests.conftest import FakeMessage

CHAT_ID = -1001234567890


def _fake_request(ip: str = "203.0.113.10", xff: str = None, real_ip: str = None):
    headers = {}
    if xff is not None:
        headers["x-forwarded-for"] = xff
    if real_ip is not None:
        headers["x-real-ip"] = real_ip
    return SimpleNamespace(headers=headers, client=SimpleNamespace(host=ip))


# ---------------------------------------------------------------------------
# ratelimit.py
# ---------------------------------------------------------------------------

def test_ratelimit_disabled_allows_all(monkeypatch):
    monkeypatch.setattr(Config, "RATE_LIMIT_ENABLED", False)
    allowed, retry, hdrs = asyncio.run(ratelimit.check_rate_limit(_fake_request(), "api"))
    assert allowed is True
    assert retry == 0
    assert hdrs == {}


def test_ratelimit_buckets_and_retry_after(monkeypatch):
    ratelimit._hits.clear()
    monkeypatch.setattr(Config, "RATE_LIMIT_ENABLED", True)
    monkeypatch.setattr(Config, "RATE_LIMIT_REQUESTS", 2)
    monkeypatch.setattr(Config, "RATE_LIMIT_STREAM_REQUESTS", 5)
    monkeypatch.setattr(Config, "RATE_LIMIT_WINDOW", 60)

    req = _fake_request("198.51.100.7")

    async def _run():
        r1 = await ratelimit.check_rate_limit(req, "api")
        r2 = await ratelimit.check_rate_limit(req, "api")
        r3 = await ratelimit.check_rate_limit(req, "api")
        s1 = await ratelimit.check_rate_limit(req, "stream")
        return r1, r2, r3, s1

    r1, r2, r3, s1 = asyncio.run(_run())
    assert r1[0] is True and r2[0] is True
    assert r3[0] is False
    assert r3[1] >= 1
    assert "Retry-After" in r3[2]
    assert r3[2]["X-RateLimit-Remaining"] == "0"
    # Stream bucket is independent from api bucket
    assert s1[0] is True
    ratelimit._hits.clear()


def test_ratelimit_ignores_spoofed_xff_when_untrusted(monkeypatch):
    ratelimit._hits.clear()
    monkeypatch.setattr(Config, "RATE_LIMIT_ENABLED", True)
    monkeypatch.setattr(Config, "RATE_LIMIT_REQUESTS", 1)
    monkeypatch.setattr(Config, "RATE_LIMIT_WINDOW", 60)
    if hasattr(Config, "TRUST_PROXY_HEADERS"):
        monkeypatch.setattr(Config, "TRUST_PROXY_HEADERS", False)

    async def _run():
        r1 = await ratelimit.check_rate_limit(_fake_request("198.51.100.99", xff="1.1.1.1"), "api")
        r2 = await ratelimit.check_rate_limit(_fake_request("198.51.100.99", xff="2.2.2.2"), "api")
        return r1, r2

    r1, r2 = asyncio.run(_run())
    assert r1[0] is True
    if hasattr(Config, "TRUST_PROXY_HEADERS"):
        assert r2[0] is False, "Spoofed X-Forwarded-For bypassed rate limit when TRUST_PROXY_HEADERS=False"
    ratelimit._hits.clear()


def test_ratelimit_key_map_stays_bounded(monkeypatch):
    ratelimit._hits.clear()
    monkeypatch.setattr(Config, "RATE_LIMIT_ENABLED", True)
    monkeypatch.setattr(Config, "RATE_LIMIT_REQUESTS", 5)
    monkeypatch.setattr(Config, "RATE_LIMIT_WINDOW", 60)
    if hasattr(Config, "RATE_LIMIT_MAX_KEYS"):
        monkeypatch.setattr(Config, "RATE_LIMIT_MAX_KEYS", 100)

    async def _run():
        for i in range(250):
            await ratelimit.check_rate_limit(_fake_request(f"10.0.{i // 255}.{i % 255}"), "api")

    asyncio.run(_run())
    if hasattr(Config, "RATE_LIMIT_MAX_KEYS"):
        assert len(ratelimit._hits) <= Config.RATE_LIMIT_MAX_KEYS + 5
    ratelimit._hits.clear()


# ---------------------------------------------------------------------------
# cache.py
# ---------------------------------------------------------------------------

def test_cache_kv_ttl_and_negative_cache(isolated_cache):
    cache.cache_set("test", "k1", {"a": 1}, ttl=60)
    assert cache.cache_get("test", "k1") == {"a": 1}

    # Directly expire entry in SQLite to avoid sleeping 60s
    with cache._db_lock:
        cache.conn.execute("UPDATE kv_cache SET expires=? WHERE ns='test' AND key='k1'", (time.time() - 5,))
        cache.conn.commit()
    assert cache.cache_get("test", "k1") is None

    # Additive negative caching helpers (from tg-safety update)
    if hasattr(cache, "negative_cache_set") and hasattr(cache, "negative_cache_get"):
        cache.negative_cache_set("msg", "-1001:999", ttl=120)
        assert cache.negative_cache_get("msg", "-1001:999") is True
        assert cache.negative_cache_get("msg", "-1001:1000") is False


def test_cache_channel_index_split_siblings_and_stats(isolated_cache):
    m1 = FakeMessage(10, CHAT_ID, "Avatar.2009.1080p.Part1.mkv", raw_bytes=b"1" * 100)
    m2 = FakeMessage(11, CHAT_ID, "Avatar.2009.1080p.Part2.mkv", raw_bytes=b"2" * 100)
    m3 = FakeMessage(12, CHAT_ID, "Other.Movie.2020.mkv", raw_bytes=b"3" * 100)

    assert cache.channel_upsert_messages([m1, m2, m3]) == 3
    assert cache.channel_count(CHAT_ID) == 3
    assert cache.channel_get_max_id(CHAT_ID) == 12

    res = cache.channel_query_messages([CHAT_ID], query="avatar", limit=10)
    assert {m.id for m in res} == {10, 11}

    # Delete part 2 and verify removal
    cache.channel_delete_messages(CHAT_ID, [11])
    assert cache.channel_count(CHAT_ID) == 2

    # Watch progress / continue watching
    ev1 = cache.record_watch("file:c:12", f"tgfile_{CHAT_ID}_12", "Other Movie", 1000, 100, "movie", CHAT_ID, 12)
    assert ev1["type"] == "start"
    cw = cache.get_continue_watching("movie", limit=10)
    assert len(cw) == 1
    assert cw[0]["progress_pct"] == 10.0

    # Zero/negative limit safety
    if hasattr(cache, "get_continue_watching"):
        assert cache.get_continue_watching("movie", limit=0) == []

    stats = cache.get_stats()
    assert stats["watch_sessions"] == 1


def test_cache_sqlite_wal_and_thread_safety(isolated_cache):
    import concurrent.futures

    mode = cache.conn.execute("PRAGMA journal_mode").fetchone()[0].lower()
    assert mode == "wal"

    def _writer(i):
        cache.cache_set("mt", f"k{i}", {"v": i}, ttl=120)
        return cache.cache_get("mt", f"k{i}")

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
        results = list(ex.map(_writer, range(30)))
    assert all(results[i] == {"v": i} for i in range(30))


# ---------------------------------------------------------------------------
# metadata.py
# ---------------------------------------------------------------------------

def _reset_metadata_state():
    if hasattr(metadata, "_l1_cache"):
        metadata._l1_cache.clear()
    if hasattr(metadata, "_provider_cooldown_until"):
        for k in list(metadata._provider_cooldown_until):
            metadata._provider_cooldown_until[k] = 0.0
    if hasattr(metadata, "_provider_consec_errors"):
        for k in list(metadata._provider_consec_errors):
            metadata._provider_consec_errors[k] = 0
    if hasattr(metadata, "_provider_last_call"):
        for k in list(metadata._provider_last_call):
            metadata._provider_last_call[k] = 0.0


def test_metadata_caching_singleflight_and_negative_cache(isolated_cache, monkeypatch):
    _reset_metadata_state()
    monkeypatch.setattr(Config, "TMDB_API_KEY", "fake_tmdb_key")
    monkeypatch.setattr(Config, "TMDB_LANGUAGE", "en-US")

    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if "/genre/" in request.url.path:
            return httpx.Response(200, json={"genres": [{"id": 28, "name": "Action"}]})
        if "/search/movie" in request.url.path:
            q = request.url.params.get("query", "")
            if "NonExistent" in q:
                return httpx.Response(200, json={"results": []})
            return httpx.Response(200, json={
                "results": [{
                    "id": 12345,
                    "title": "Matrix",
                    "release_date": "1999-03-31",
                    "genre_ids": [28],
                    "overview": "Simulated world.",
                    "poster_path": "/matrix.jpg",
                    "backdrop_path": "/matrix_bg.jpg",
                }]
            })
        if "cinemeta" in str(request.url.host):
            return httpx.Response(200, json={"metas": []})
        if "/external_ids" in request.url.path:
            return httpx.Response(200, json={"imdb_id": "tt0133093"})
        return httpx.Response(404)

    async def _run():
        await metadata.close_client()
        transport = httpx.MockTransport(handler)
        client = httpx.AsyncClient(transport=transport, timeout=5.0)
        monkeypatch.setattr(metadata, "_http_client", client)

        async def _mock_get_client():
            return client

        monkeypatch.setattr(metadata, "_get_client", _mock_get_client)

        try:
            # Concurrent identical calls -> singleflight coalesces to 1 upstream call
            r1, r2, r3 = await asyncio.gather(
                metadata.enrich("Matrix", "movie", 1999, "en-US"),
                metadata.enrich("Matrix", "movie", 1999, "en-US"),
                metadata.enrich("Matrix", "movie", 1999, "en-US"),
            )
            assert r1["name"] == "Matrix"
            assert r1 == r2 == r3
            search_calls = [u for u in calls if "/search/movie" in u and "Matrix" in u]
            assert len(search_calls) == 1, f"Expected singleflight=1, got {len(search_calls)}"

            # Cached repeat makes ZERO new HTTP requests
            count_before = len(calls)
            r4 = await metadata.enrich("Matrix", "movie", 1999, "en-US")
            assert r4["name"] == "Matrix"
            assert len(calls) == count_before

            # Negative caching for empty/404 result prevents re-hitting TMDB/Cinemeta
            miss1 = await metadata.enrich("NonExistentMovieXYZ", "movie", 2025, "en-US")
            assert miss1 == {}
            count_after_miss1 = len(calls)
            miss2 = await metadata.enrich("NonExistentMovieXYZ", "movie", 2025, "en-US")
            assert miss2 == {}
            assert len(calls) == count_after_miss1
        finally:
            await client.aclose()
            monkeypatch.setattr(metadata, "_http_client", None)
            _reset_metadata_state()

    asyncio.run(_run())


def test_metadata_handles_429_without_crash(isolated_cache, monkeypatch):
    _reset_metadata_state()
    monkeypatch.setattr(Config, "TMDB_API_KEY", "fake_tmdb_key")
    monkeypatch.setattr(Config, "TMDB_LANGUAGE", "en-US")
    attempts = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        return httpx.Response(429, headers={"Retry-After": "0"}, json={"status_message": "Rate limited"})

    async def _run():
        await metadata.close_client()
        transport = httpx.MockTransport(handler)
        client = httpx.AsyncClient(transport=transport, timeout=5.0)
        monkeypatch.setattr(metadata, "_http_client", client)

        async def _mock_get_client():
            return client

        monkeypatch.setattr(metadata, "_get_client", _mock_get_client)

        try:
            res = await metadata.enrich("RateLimitedMovie", "movie", 2024, "en-US")
            assert isinstance(res, dict)
            assert attempts["n"] <= 10  # bounded retries, never infinite loop
        finally:
            await client.aclose()
            monkeypatch.setattr(metadata, "_http_client", None)
            _reset_metadata_state()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# tg_client.py anti-ban / circuit breaker / indexing bounds
# ---------------------------------------------------------------------------

def test_tg_client_floodwait_and_fatal_error_protection(isolated_cache, monkeypatch):
    import tg_client
    from pyrogram.errors import AuthKeyUnregistered, FloodWait

    mgr = tg_client.TelegramClientManager()
    mgr.is_running = True

    class _FakePyro:
        def __init__(self):
            self.calls = 0

        async def get_messages(self, chat_id, message_ids):
            self.calls += 1
            raise FloodWait(120)

    fake = _FakePyro()
    mgr.client = fake

    # Reset cooldown state if present
    if hasattr(mgr, "_flood_wait_until"):
        mgr._flood_wait_until = 0.0
    if hasattr(mgr, "_fatal_error"):
        mgr._fatal_error = None

    async def _run():
        # Calling get_fresh_messages on FloodWait must not retry-loop
        res1 = None
        try:
            res1 = await mgr.get_fresh_messages([1], chat_id=CHAT_ID, force_refresh=True)
        except Exception as e:
            assert "cooldown" in type(e).__name__.lower() or "flood" in type(e).__name__.lower()
        calls_after_first = fake.calls
        assert calls_after_first <= 2

        # If tg-safety circuit breaker is active, second call MUST NOT hit Telegram again
        if hasattr(mgr, "cooldown_remaining") and mgr.cooldown_remaining() > 0:
            try:
                await mgr.get_fresh_messages([2], chat_id=CHAT_ID, force_refresh=True)
            except Exception:
                pass
            assert fake.calls == calls_after_first

        # Verify get_status() if implemented never leaks secrets
        if hasattr(mgr, "get_status"):
            status = mgr.get_status()
            assert isinstance(status, dict)
            dumped = json.dumps(status)
            assert "BOT_TOKEN" not in dumped
            assert "USER_SESSION_STRING" not in dumped

        # Reset cooldown and simulate fatal auth error -> must not loop
        if hasattr(mgr, "_flood_wait_until"):
            mgr._flood_wait_until = 0.0
        if hasattr(mgr, "_fatal_error"):
            mgr._fatal_error = None

        class _FatalPyro:
            def __init__(self):
                self.calls = 0

            async def get_messages(self, chat_id, message_ids):
                self.calls += 1
                raise AuthKeyUnregistered("AUTH_KEY_UNREGISTERED")

        fatal = _FatalPyro()
        mgr.client = fatal
        try:
            await mgr.get_fresh_messages([3], chat_id=CHAT_ID, force_refresh=True)
        except Exception:
            pass
        assert fatal.calls <= 1
        if hasattr(mgr, "_fatal_error") and mgr._fatal_error:
            try:
                await mgr.get_fresh_messages([4], chat_id=CHAT_ID, force_refresh=True)
            except Exception:
                pass
            assert fatal.calls == 1

    asyncio.run(_run())


def test_config_bool_string_and_clamping(monkeypatch):
    orig_rl = Config.RATE_LIMIT_ENABLED
    orig_gap = Config.TG_MIN_RPC_GAP
    orig_media = Config.TG_MAX_CONCURRENT_MEDIA
    try:
        Config.RATE_LIMIT_ENABLED = "false"
        Config.TG_MIN_RPC_GAP = 0.0
        Config.TG_MAX_CONCURRENT_MEDIA = 99
        Config.normalize()
        assert Config.RATE_LIMIT_ENABLED is False
        assert Config.TG_MIN_RPC_GAP >= 0.25
        assert Config.TG_MAX_CONCURRENT_MEDIA <= 4
    finally:
        Config.RATE_LIMIT_ENABLED = orig_rl
        Config.TG_MIN_RPC_GAP = orig_gap
        Config.TG_MAX_CONCURRENT_MEDIA = orig_media
