"""Offline regression tests covering audited fixes across all modules.

Uses only neutral synthetic fixtures (no commercial media titles or live network).
"""

import asyncio
import hashlib
import hmac
import io
import json
import os
import re
import shutil
import socket
import subprocess
import time
import urllib.parse
import zipfile
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException
from starlette.datastructures import Headers
from starlette.requests import Request

import addon
import cache
import catalog
import config as config_mod
import config_store
import gdrive
import hls
import metadata
import ratelimit
import search_utils
import streaming
import tg_client
import utils
import wizard
import zip_helper
from config import Config

REPO_ROOT = Path(__file__).resolve().parent.parent
TEST_CHAT_ID = -1001234567890
TEST_API_KEY = "reg-test-api-key"
TEST_CF_URL = "https://proxy.example.workers.dev"
TEST_CF_SECRET = "0123456789abcdef0123"
TEST_ORIGIN_URL = "https://origin.example.com"


def _make_request(
    path: str = "/",
    method: str = "GET",
    query: str = "",
    headers: list[tuple[str, str]] | None = None,
    client_host: str = "127.0.0.1",
) -> Request:
    raw_headers = [
        (k.lower().encode("latin-1"), v.encode("latin-1"))
        for k, v in (headers or [])
    ]
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("utf-8"),
        "query_string": query.encode("utf-8"),
        "headers": raw_headers,
        "client": (client_host, 12345),
        "server": ("testserver", 80),
    }
    return Request(scope)


def _snapshot_config() -> dict:
    return {
        k: v
        for k, v in vars(Config).items()
        if k.isupper()
        and not callable(v)
        and not isinstance(v, (classmethod, staticmethod, property))
    }


def _restore_config(saved: dict) -> None:
    for k, v in saved.items():
        setattr(Config, k, v)


@pytest.fixture
def isolated_env(tmp_path, monkeypatch, isolated_cache):
    data_dir = tmp_path / "data"
    cfg_file = data_dir / "config.json"
    monkeypatch.setattr(config_store, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(config_store, "CONFIG_FILE", str(cfg_file))

    saved_cfg = _snapshot_config()
    Config.API_KEY = ""
    Config.ADDON_URL = TEST_ORIGIN_URL
    Config.RATE_LIMIT_ENABLED = False
    Config.DISABLE_WIZARD = False
    Config.CONFIG_PASSWORD = ""
    Config.TRUST_PROXY_HEADERS = False
    Config.TRUST_PROXY_HOPS = 1
    Config.CF_STREAM_MODE = "off"
    Config.CF_STREAM_URL = ""
    Config.CF_STREAM_SECRET = ""
    Config.CF_STREAM_TTL_HOURS = 24
    Config.GDRIVE_RCLONE_ENABLED = False
    Config.GDRIVE_RCLONE_URL = ""
    Config.GDRIVE_RCLONE_USER = ""
    Config.GDRIVE_RCLONE_PASS = ""
    Config.GDRIVE_RCLONE_ROOT = "/"
    Config.GDRIVE_RCLONE_TTL = 300
    Config.HLS_SEGMENT_TYPE = "ts"
    Config.ENABLE_TVDB = False
    Config.TVDB_API_KEY = ""
    Config.TVDB_PIN = ""
    Config.TMDB_API_KEY = ""
    Config.LOG_CHANNEL_ID = ""
    Config.WATCH_LOG_EVENTS = True

    gdrive.gdrive_client.clear_cache()
    streaming._sub_cache.clear()
    streaming._sub_enc_cache.clear()
    wizard._sessions.clear()
    wizard._failed_logins.clear()
    wizard._global_failed_logins.clear()
    wizard._global_login_failures.clear()
    old_rclone_ts = wizard._last_rclone_test_at
    wizard._last_rclone_test_at = 0.0
    old_fmp4_warned = hls._fmp4_warned
    hls._fmp4_warned = False

    yield data_dir, cfg_file

    gdrive.gdrive_client.clear_cache()
    streaming._sub_cache.clear()
    streaming._sub_enc_cache.clear()
    wizard._sessions.clear()
    wizard._failed_logins.clear()
    wizard._global_failed_logins.clear()
    wizard._global_login_failures.clear()
    wizard._last_rclone_test_at = old_rclone_ts
    hls._fmp4_warned = old_fmp4_warned
    _restore_config(saved_cfg)


def _seed_gdrive_entry(
    file_id: str = "gd_demo_1",
    name: str = "Demo.2024.1080p.mkv",
    size: int = 1024,
    **extra,
) -> dict:
    entry = {
        "id": file_id,
        "kind": "video",
        "name": name,
        "rel_path": name,
        "dir_path": "",
        "show_dir": "",
        "size": size,
        "mime": "video/x-matroska",
        "title": "Demo",
        "year": 2024,
        "media_type": "movie",
        "resolution": "1080p",
    }
    entry.update(extra)
    return entry


class _FakeUpstreamResp:
    def __init__(
        self,
        status_code: int = 200,
        headers: dict | None = None,
        raw_chunks: list[bytes] | None = None,
        raise_on_iter: Exception | None = None,
    ):
        self.status_code = status_code
        self.headers = httpx.Headers(headers or {})
        self._raw_chunks = list(raw_chunks or [b"raw-bytes"])
        self._raise_on_iter = raise_on_iter
        self.closed = False
        self.used_aiter_raw = False
        self.used_aiter_bytes = False

    async def aiter_raw(self, chunk_size: int = 65536):
        self.used_aiter_raw = True
        if self._raise_on_iter is not None:
            raise self._raise_on_iter
        for ch in self._raw_chunks:
            yield ch

    async def aiter_bytes(self, chunk_size: int = 65536):
        self.used_aiter_bytes = True
        raise AssertionError("aiter_bytes must not be used for raw passthrough")
        yield b""  # pragma: no cover

    async def aclose(self):
        self.closed = True


# ---------------------------------------------------------------------------
# 1. GET /stream/gdrive/rclone/... streaming, Content-Encoding, cleanup
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status_code,extra_headers", [
    (200, {"content-length": "9"}),
    (206, {"content-length": "9", "content-range": "bytes 10-18/100"}),
])
def test_stream_gdrive_rclone_ok_and_record_play_defaults(
    isolated_env, monkeypatch, status_code, extra_headers
):
    Config.GDRIVE_RCLONE_ENABLED = True
    Config.GDRIVE_RCLONE_URL = "http://127.0.0.1:8080"
    entry = _seed_gdrive_entry(size=100)
    fake_upstream = _FakeUpstreamResp(
        status_code=status_code,
        headers={
            "content-type": "video/x-matroska",
            "content-encoding": "gzip",
            **extra_headers,
        },
        raw_chunks=[b"\x1f\x8b\x08\x00demo!"],
    )
    play_calls = []

    async def _fake_get_by_id(_fid):
        return entry

    async def _fake_open_stream(method, url, headers=None):
        return fake_upstream

    def _capture_record_play(*args, **kwargs):
        play_calls.append((args, kwargs))
        # Ensure defaults work cleanly when chat_id/msg_id are omitted or None
        assert kwargs.get("chat_id") is None
        assert kwargs.get("msg_id") is None

    monkeypatch.setattr(gdrive.gdrive_client, "get_file_by_id", _fake_get_by_id)
    monkeypatch.setattr(gdrive.gdrive_client, "send_safe_stream_request", _fake_open_stream)
    monkeypatch.setattr(streaming, "record_play", _capture_record_play)

    async def _run():
        transport = httpx.ASGITransport(app=addon.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            r = await ac.get(f"/stream/gdrive/rclone/{entry['id']}/{entry['name']}")
            assert r.status_code == status_code
            assert r.headers.get("content-encoding") == "gzip"
            assert fake_upstream.used_aiter_raw is True
            assert fake_upstream.used_aiter_bytes is False
            assert fake_upstream.closed is True
            assert len(play_calls) == 1

    asyncio.run(_run())


def test_stream_gdrive_rclone_closes_upstream_on_error(isolated_env, monkeypatch):
    Config.GDRIVE_RCLONE_ENABLED = True
    Config.GDRIVE_RCLONE_URL = "http://127.0.0.1:8080"
    entry = _seed_gdrive_entry(size=100)
    fake_upstream = _FakeUpstreamResp(status_code=502, headers={"content-length": "3"})

    async def _fake_get_by_id(_fid):
        return entry

    async def _fake_open_stream(method, url, headers=None):
        return fake_upstream

    monkeypatch.setattr(gdrive.gdrive_client, "get_file_by_id", _fake_get_by_id)
    monkeypatch.setattr(gdrive.gdrive_client, "send_safe_stream_request", _fake_open_stream)

    async def _run():
        transport = httpx.ASGITransport(app=addon.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            r = await ac.get(f"/stream/gdrive/rclone/{entry['id']}/{entry['name']}")
            assert r.status_code == 502
            assert fake_upstream.closed is True

    asyncio.run(_run())


def test_stream_gdrive_rclone_closes_upstream_on_header_exception(isolated_env, monkeypatch):
    Config.GDRIVE_RCLONE_ENABLED = True
    Config.GDRIVE_RCLONE_URL = "http://127.0.0.1:8080"
    entry = _seed_gdrive_entry(size=100)
    fake_upstream = _FakeUpstreamResp(status_code=200, headers={"content-length": "9"})

    async def _fake_get_by_id(_fid):
        return entry

    async def _fake_open_stream(method, url, headers=None):
        return fake_upstream

    def _boom(*_args, **_kwargs):
        raise RuntimeError("boom in record_play")

    monkeypatch.setattr(gdrive.gdrive_client, "get_file_by_id", _fake_get_by_id)
    monkeypatch.setattr(gdrive.gdrive_client, "send_safe_stream_request", _fake_open_stream)
    monkeypatch.setattr(streaming, "record_play", _boom)

    async def _run():
        transport = httpx.ASGITransport(app=addon.app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            r = await ac.get(f"/stream/gdrive/rclone/{entry['id']}/{entry['name']}")
            assert r.status_code == 500
            assert fake_upstream.closed is True

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 2. gdrive.py regressions
# ---------------------------------------------------------------------------


def test_gdrive_dns_pinning_ipv4_ipv6_sni_and_mixed_dns(isolated_env, monkeypatch):
    calls = []

    def _fake_getaddrinfo(host, port, type=0):
        calls.append((host, port))
        if host == "v4.example.test":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]
        if host == "v6.example.test":
            return [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2001:db8::10", port, 0, 0))]
        if host == "mixed.example.test":
            return [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port)),
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", port)),
            ]
        raise socket.gaierror("unknown")

    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo)

    scheme, netloc, orig_host, pinned_v4 = gdrive._resolve_target_url("https://v4.example.test:8443/Media/")
    assert (scheme, netloc, orig_host) == ("https", "v4.example.test:8443", "v4.example.test")
    assert pinned_v4 == "https://93.184.216.34:8443/Media/"

    scheme6, netloc6, orig_host6, pinned_v6 = gdrive._resolve_target_url("https://v6.example.test/Media/")
    assert (scheme6, netloc6, orig_host6) == ("https", "v6.example.test", "v6.example.test")
    assert pinned_v6 == "https://[2001:db8::10]/Media/"

    with pytest.raises(RuntimeError, match="SSRF"):
        gdrive._resolve_target_url("https://mixed.example.test/Media/")

    # Ensure _request_with_redirects resolves DNS once and sends Host + sni_hostname
    calls.clear()
    captured = {}

    class _FakeAsyncClient:
        def build_request(self, method, url, headers=None, extensions=None):
            captured["method"] = method
            captured["url"] = str(url)
            captured["headers"] = dict(headers or {})
            captured["extensions"] = dict(extensions or {})
            return httpx.Request(method, url, headers=headers, extensions=extensions)

        async def send(self, req, auth=None, stream=True):
            return _FakeUpstreamResp(status_code=200)

    monkeypatch.setattr(gdrive.gdrive_client, "get_http_client", lambda: _FakeAsyncClient())

    async def _run():
        resp = await gdrive.gdrive_client.send_safe_stream_request("GET", "https://v4.example.test:8443/Media/demo.mkv")
        assert resp.status_code == 200
        assert calls == [("v4.example.test", 8443)]
        assert captured["url"] == "https://93.184.216.34:8443/Media/demo.mkv"
        assert captured["headers"].get("Host") == "v4.example.test:8443"
        assert captured["extensions"].get("sni_hostname") == "v4.example.test"

    asyncio.run(_run())


def test_gdrive_clear_cache_cancels_refresh_and_bumps_generation(isolated_env):
    async def _run():
        client = gdrive.RcloneGDriveClient()
        gen_before = client._generation
        started = asyncio.Event()

        async def _slow_refresh():
            started.set()
            await asyncio.sleep(30)

        task = asyncio.create_task(_slow_refresh())
        client._refresh_task = task
        await started.wait()

        client.clear_cache(clear_db=False)
        assert client._generation == gen_before + 1
        assert client._refresh_task is None
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(_run())


def test_gdrive_extract_year_simple():
    assert gdrive._extract_year_simple("Demo.2024.mkv") == 2024
    assert gdrive._extract_year_simple("Demo.2000.mkv") == 2000
    assert gdrive._extract_year_simple("Demo.2039.mkv") == 2039
    assert gdrive._extract_year_simple("Demo.1999.mkv") == 1999
    assert gdrive._extract_year_simple("Demo.20240.mkv") is None
    assert gdrive._extract_year_simple("Demo.2040.mkv") is None


def test_gdrive_parse_rclone_directory_listing_rejects_traversal_and_sibling():
    html_body = """
    <html><body>
      <a href="%5cevil.mkv">bad1</a>
      <a href="demo%00.mkv">bad2</a>
      <a href="%2e%2e/secret.mkv">bad3</a>
      <a href="/Secret/clip.mkv">sibling</a>
      <a href="/Movies/ok.mkv">ok_abs</a>
      <a href="Demo.2024.mkv">ok_rel</a>
    </body></html>
    """
    items = gdrive.parse_rclone_directory_listing(html_body, "text/html", current_dir="Movies")
    names = [i["name"] for i in items]
    assert "ok.mkv" in names
    assert "Demo.2024.mkv" in names
    assert "evil.mkv" not in names
    assert "secret.mkv" not in names
    assert "clip.mkv" not in names


def test_gdrive_max_indexed_entries_inner_loop_and_partial_sync_preserves_last_sync(
    isolated_env, monkeypatch
):
    Config.GDRIVE_RCLONE_ENABLED = True
    Config.GDRIVE_RCLONE_URL = "http://127.0.0.1:8080"
    monkeypatch.setattr(gdrive, "_MAX_INDEXED_ENTRIES", 3)

    client = gdrive.RcloneGDriveClient()
    client._last_sync = 123456.0

    listing = json.dumps([
        {"Name": f"Demo.{i:02d}.2024.mkv", "Size": 100, "IsDir": False, "MimeType": "video/x-matroska"}
        for i in range(1, 8)
    ])

    async def _fake_fetch(_url, max_bytes=gdrive._MAX_LISTING_BYTES):
        return 200, listing, "application/json"

    monkeypatch.setattr(client, "_fetch_text_capped", _fake_fetch)

    async def _run():
        await client.sync_index(force=True)
        assert len(client._videos) == 3
        assert client._last_sync > 123456.0
        assert client._last_error_ts == 0.0
        assert "capped" in client._last_error.lower()

        # A transient subfolder error should still preserve _last_sync and set _last_error_ts
        client._last_sync = 123456.0
        monkeypatch.setattr(gdrive, "_MAX_INDEXED_ENTRIES", 50)

        async def _fake_fetch_partial(url, max_bytes=gdrive._MAX_LISTING_BYTES):
            if url.rstrip("/").endswith("/BadSub"):
                return 500, "err", "text/plain"
            return 200, json.dumps([
                {"Name": "Ok.2024.mkv", "Size": 100, "IsDir": False, "MimeType": "video/x-matroska"},
                {"Name": "BadSub", "Size": 0, "IsDir": True},
            ]), "application/json"

        monkeypatch.setattr(client, "_fetch_text_capped", _fake_fetch_partial)
        await client.sync_index(force=True)
        assert client._last_sync == 123456.0
        assert client._last_error_ts > 0.0
        assert "Partial sync" in client._last_error

    asyncio.run(_run())


def test_gdrive_shows_demo_s01e01_matches_demo(isolated_env, monkeypatch):
    Config.GDRIVE_RCLONE_ENABLED = True
    Config.GDRIVE_RCLONE_URL = "http://127.0.0.1:8080"
    client = gdrive.RcloneGDriveClient()
    client._last_sync = time.time()
    client._videos = [
        _seed_gdrive_entry(
            file_id="gd_ep1",
            name="S01E01.mkv",
            rel_path="Shows/Demo/S01E01.mkv",
            dir_path="Shows/Demo",
            show_dir="Demo",
            title="S01E01",
            media_type="series",
            year=None,
            season=1,
            episode=1,
        )
    ]
    client._by_id = {"gd_ep1": client._videos[0]}

    async def _run():
        matches = await client.match_title("Demo", season=1, episode=1, media_type="series")
        assert [m["id"] for m in matches] == ["gd_ep1"]

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 3. config_store.py / config.py SSRF and traversal regressions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("ip_str", [
    "0.0.0.0",
    "0.1.2.3",
    "100.100.100.200",
    "fd00:ec2::254",
    "64:ff9b::169.254.169.254",
])
def test_config_store_ssrf_ip_blocks(ip_str):
    import ipaddress
    assert config_store.is_blocked_ssrf_ip(ipaddress.ip_address(ip_str)) is True


@pytest.mark.parametrize("host", [
    "2852039166",
    "0xa9fea9fe",
    "0251.0376.0251.0376",
    "169.254.43518",
])
def test_config_store_and_config_reject_noncanonical_ipv4(host):
    assert config_store._is_noncanonical_ipv4_host(host) is True
    assert config_store.is_safe_rclone_host(host, resolve_dns=False) is False
    assert config_mod._normalize_rclone_url(f"http://{host}:8080") == ""


def test_config_store_is_safe_rclone_root_multi_encoded_traversal():
    assert config_store.is_safe_rclone_root("/%25252e%25252e/etc") is False
    assert config_store.is_safe_rclone_root("/Videos/Demo") is True


# ---------------------------------------------------------------------------
# 4. addon.py & catalog.py regressions
# ---------------------------------------------------------------------------


def test_cf_proxy_stream_path_and_sign_prefix_parity():
    valid = "/stream/file/-100123/42/demo.mkv"
    assert addon._is_cf_proxy_stream_path(valid) is True
    assert catalog._cf_sign_prefix(valid) == "/stream/file/-100123/42"

    bad_paths = [
        "//stream/file/-100123/42/demo.mkv",
        "/stream/file/-100123%2f999/42/demo.mkv",
        "/stream/file/-100123%252f999/42/demo.mkv",
        "/stream/file/-100123/42/%25252e%25252e/secret",
        "/stream/file/-100123/42/foo%5cbar.mkv",
        "/stream/file/-100123/42/foo%00bar.mkv",
        "/stream/file/-100123/42",
    ]
    for p in bad_paths:
        assert addon._is_cf_proxy_stream_path(p) is False, p
        assert catalog._cf_sign_prefix(p) == "", p


def test_apply_cf_stream_mode_strips_preview_url_in_cloudflare_mode(isolated_env):
    Config.CF_STREAM_MODE = "cloudflare"
    Config.CF_STREAM_URL = TEST_CF_URL
    Config.CF_STREAM_SECRET = TEST_CF_SECRET
    Config.CF_STREAM_TTL_HOURS = 12

    raw_url = f"{TEST_ORIGIN_URL}/stream/file/{TEST_CHAT_ID}/10/demo.mkv"
    out = catalog.apply_cf_stream_mode([
        {
            "name": "Demo",
            "title": "Demo.2024.mkv",
            "url": raw_url,
            "previewUrl": f"{TEST_ORIGIN_URL}/preview/{TEST_CHAT_ID}/10",
            "subtitles": [],
        }
    ])
    assert len(out) == 1
    assert "previewUrl" not in out[0]
    assert out[0]["url"].startswith(TEST_CF_URL)


def test_preview_gdrive_player_headers_and_cf_signed_copy_url(isolated_env, monkeypatch):
    Config.GDRIVE_RCLONE_ENABLED = True
    Config.GDRIVE_RCLONE_URL = "http://127.0.0.1:8080"
    Config.CF_STREAM_MODE = "cloudflare"
    Config.CF_STREAM_URL = TEST_CF_URL
    Config.CF_STREAM_SECRET = TEST_CF_SECRET
    entry = _seed_gdrive_entry()

    async def _fake_get_by_id(_fid):
        return entry

    async def _fake_subs(_entry):
        return []

    monkeypatch.setattr(gdrive.gdrive_client, "get_file_by_id", _fake_get_by_id)
    monkeypatch.setattr(gdrive.gdrive_client, "find_subtitles_for_video", _fake_subs)

    async def _run():
        transport = httpx.ASGITransport(app=addon.app)
        async with httpx.AsyncClient(transport=transport, base_url=TEST_ORIGIN_URL) as ac:
            r = await ac.get(f"/preview/gdrive/{entry['id']}")
            assert r.status_code == 200
            assert r.headers.get("x-content-type-options") == "nosniff"
            assert r.headers.get("referrer-policy") == "no-referrer"
            assert r.headers.get("cache-control") == "no-store"
            assert r.headers.get("x-robots-tag") == "noindex, nofollow"
            assert TEST_CF_URL in r.text
            assert "s=" in r.text
            assert "e=" in r.text

    asyncio.run(_run())


def test_direct_gdrive_stream_preserves_profile_and_subs(isolated_env, monkeypatch):
    Config.GDRIVE_RCLONE_ENABLED = True
    Config.GDRIVE_RCLONE_URL = "http://127.0.0.1:8080"
    entry = _seed_gdrive_entry(file_id="gdrive_direct_1")
    sub = {"id": "gdrive_sub_1", "kind": "subtitle", "name": "Demo.2024.en.srt", "lang": "en"}

    async def _fake_get_by_id(_fid):
        return entry

    async def _fake_subs(_entry):
        return [sub]

    monkeypatch.setattr(gdrive.gdrive_client, "get_file_by_id", _fake_get_by_id)
    monkeypatch.setattr(gdrive.gdrive_client, "find_subtitles_for_video", _fake_subs)

    async def _run():
        transport = httpx.ASGITransport(app=addon.app)
        async with httpx.AsyncClient(transport=transport, base_url=TEST_ORIGIN_URL) as ac:
            r = await ac.get("/p/family/stream/movie/gdrive_direct_1.json")
            assert r.status_code == 200
            streams = r.json()["streams"]
            assert len(streams) == 1
            assert "profile=family" in streams[0]["url"]
            assert len(streams[0].get("subtitles", [])) == 1
            assert "gdrive_sub_1" in streams[0]["subtitles"][0]["url"]

    asyncio.run(_run())


def test_playlist_m3u_reserves_gdrive_slots_behind_500_tg_items(isolated_env, monkeypatch):
    Config.GDRIVE_RCLONE_ENABLED = True
    Config.GDRIVE_RCLONE_URL = "http://127.0.0.1:8080"
    tg_rows = [
        {
            "chat_id": TEST_CHAT_ID,
            "msg_id": i,
            "kind": "document",
            "file_name": f"TG.Item.{i:04d}.mkv",
            "file_size": 1000,
            "mime_type": "video/x-matroska",
            "caption": "",
            "date": 1700000000 + i,
        }
        for i in range(1, 521)
    ]
    gd_entries = [
        _seed_gdrive_entry(file_id=f"gd_p_{i}", name=f"GD.Item.{i}.mkv", title=f"GD Item {i}")
        for i in range(1, 6)
    ]

    monkeypatch.setattr(cache, "channel_recent_messages", lambda limit=500, offset=0: tg_rows, raising=False)

    async def _fake_gd_videos(media_type=None):
        return gd_entries

    monkeypatch.setattr(gdrive.gdrive_client, "get_videos", _fake_gd_videos)

    async def _run():
        transport = httpx.ASGITransport(app=addon.app)
        async with httpx.AsyncClient(transport=transport, base_url=TEST_ORIGIN_URL) as ac:
            r = await ac.get("/playlist.m3u")
            assert r.status_code == 200
            assert r.text.startswith("#EXTM3U")
            assert "GD Item 1" in r.text
            assert "GD Item 5" in r.text
            extinf_count = sum(1 for ln in r.text.splitlines() if ln.startswith("#EXTINF:"))
            assert extinf_count == 500

    asyncio.run(_run())


def test_meta_handler_case_insensitive_show_dir(isolated_env, monkeypatch):
    Config.GDRIVE_RCLONE_ENABLED = True
    Config.GDRIVE_RCLONE_URL = "http://127.0.0.1:8080"
    ep1 = _seed_gdrive_entry(
        file_id="gdrive_s1e1",
        name="Demo.S01E01.mkv",
        show_dir="DemoShow",
        dir_path="Shows/DemoShow",
        title="DemoShow",
        media_type="series",
        season=1,
        episode=1,
    )
    ep2 = _seed_gdrive_entry(
        file_id="gdrive_s1e2",
        name="Demo.S01E02.mkv",
        show_dir="demoshow",
        dir_path="Shows/demoshow",
        title="DemoShow",
        media_type="series",
        season=1,
        episode=2,
    )

    async def _fake_get_by_id(_fid):
        return ep1

    async def _fake_videos(media_type=None):
        return [ep1, ep2]

    monkeypatch.setattr(gdrive.gdrive_client, "get_file_by_id", _fake_get_by_id)
    monkeypatch.setattr(gdrive.gdrive_client, "get_videos", _fake_videos)

    async def _run():
        res = await addon.meta_handler("series", "gdrive_s1e1")
        videos = res["meta"]["videos"]
        assert len(videos) == 2

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 5. wizard.py regressions
# ---------------------------------------------------------------------------


def test_wizard_save_returns_base_url_and_test_rclone_cooldown(isolated_env, monkeypatch):
    tok = wizard._issue_session()
    headers = {"x-wizard-token": tok, "origin": TEST_ORIGIN_URL}

    def _noop_reconfigure():
        return None

    async def _noop_async_reconfigure():
        return None

    async def _fake_test_conn():
        return {"ok": True, "count": 2, "detail": "Connected"}

    import tg_client
    monkeypatch.setattr(wizard, "_last_reconfigure_at", 0.0)
    monkeypatch.setattr(tg_client.tg_client_manager, "reconfigure", _noop_async_reconfigure)
    monkeypatch.setattr(wizard, "_on_reconfigure", _noop_reconfigure)
    monkeypatch.setattr(gdrive.gdrive_client, "test_connection", _fake_test_conn)

    from fastapi import FastAPI
    app = FastAPI()
    app.include_router(wizard.router)

    async def _run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=TEST_ORIGIN_URL) as ac:
            r_save = await ac.post(
                "/configure/save",
                headers=headers,
                json={
                    "API_ID": "123456",
                    "API_HASH": "0123456789abcdef0123456789abcdef",
                    "BOT_TOKEN": "123456789:ABCDEF_ghijkl-mnopqr",
                    "TELEGRAM_CHANNEL_ID": str(TEST_CHAT_ID),
                    "ADDON_URL": TEST_ORIGIN_URL,
                    "API_KEY": "",
                },
            )
            assert r_save.status_code == 200, r_save.text
            body = r_save.json()
            assert body["base_url"] == TEST_ORIGIN_URL
            assert body["manifest_url"] == f"{TEST_ORIGIN_URL}/manifest.json"
            assert "https:/" not in body["base_url"].replace("https://", "")

            r1 = await ac.post("/configure/test-rclone", headers=headers, json={})
            assert r1.status_code == 200
            r2 = await ac.post("/configure/test-rclone", headers=headers, json={})
            assert r2.status_code == 429
            assert r2.headers.get("retry-after") is not None

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 6. hls.py, streaming.py, zip_helper.py regressions
# ---------------------------------------------------------------------------


def test_hls_webvtt_header_evicted_segment_effective_type_and_head_playlist(isolated_env, caplog):
    vtt = hls._shift_and_merge_vtt([("WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nHello\n", 0.0)])
    assert vtt.startswith("WEBVTT\nX-TIMESTAMP-MAP=MPEGTS:0,LOCAL:00:00:00.000\n\n")

    sess = hls._PartSession(
        key=("k",),
        plan={"parts": [{"index": 0, "duration": 10.0, "msg_id": 1}]},
        p_idx=0,
        base_s_idx=0,
        local_base="http://127.0.0.1:7860",
    )
    sess.last_served_idx = 5
    sess.max_emitted_idx = 8
    sess.proc = SimpleNamespace(returncode=None)
    assert sess.can_serve(4) is False
    assert sess.can_serve(5) is False
    assert sess.can_serve(6) is True

    Config.HLS_SEGMENT_TYPE = "fmp4"
    hls._fmp4_warned = False
    with caplog.at_level("WARNING"):
        assert hls._effective_hls_segment_type() == "ts"
    assert any("fmp4" in rec.message.lower() for rec in caplog.records)

    route = next(
        r for r in hls.router.routes
        if getattr(r, "path", "") == "/stream/hls/{chat_id}/{message_ids}/subs/{sub_idx}.m3u8"
    )
    assert "HEAD" in route.methods
    assert "GET" in route.methods


def test_streaming_record_play_defaults_utf32_range_internal_and_sub_cache_key(isolated_env, monkeypatch):
    # record_play defaults allow omitting chat_id and msg_id
    monkeypatch.setattr(streaming.tg_client_manager, "send_watch_log", lambda *a, **kw: None)
    req = _make_request("/stream/gdrive/rclone/id/demo.mkv", method="GET")
    streaming.record_play(req, "gdrive:id", "id", "demo.mkv", 100, 0)

    # UTF-32-LE / UTF-32-BE BOM decoding
    text = "Hello World"
    raw_le = b"\xff\xfe\x00\x00" + text.encode("utf-32-le")
    raw_be = b"\x00\x00\xfe\xff" + text.encode("utf-32-be")
    assert streaming.decode_subtitle_to_utf8(raw_le) == (text.encode("utf-8"), "utf-32-le")
    assert streaming.decode_subtitle_to_utf8(raw_be) == (text.encode("utf-8"), "utf-32-be")

    # >20-digit Range with total_size=0 returns 416
    with pytest.raises(HTTPException) as exc_info:
        streaming.parse_http_range("bytes=0-1234567890123456789012345", 0)
    assert exc_info.value.status_code == 416

    # is_internal_request rejects proxied internal_token
    tok = config_mod.get_internal_request_token()
    proxied_req = _make_request(
        "/stream/file/1/2/demo.mkv",
        query=f"internal_token={tok}",
        headers=[("X-Forwarded-For", "203.0.113.9")],
        client_host="127.0.0.1",
    )
    direct_req = _make_request(
        "/stream/file/1/2/demo.mkv",
        query=f"internal_token={tok}",
        client_host="127.0.0.1",
    )
    assert streaming.is_internal_request(proxied_req) is False
    assert streaming.is_internal_request(direct_req) is True

    # tg_subtitle_proxy cache key separates text vs binary
    msg = SimpleNamespace(
        id=77,
        chat=SimpleNamespace(id=TEST_CHAT_ID),
        document=SimpleNamespace(file_unique_id="u77", file_size=20, file_name="demo.srt", mime_type="text/plain"),
        video=None,
        audio=None,
        photo=None,
    )

    async def _fake_get_fresh_msg(_mid, chat_id=None):
        return msg

    async def _fake_stream_media(_msg, offset=0, limit=1):
        yield b"\xff\xfe" + "Hi".encode("utf-16-le")

    fake_client = SimpleNamespace(stream_media=_fake_stream_media)
    monkeypatch.setattr(streaming.tg_client_manager, "get_fresh_message", _fake_get_fresh_msg)
    monkeypatch.setattr(streaming.tg_client_manager, "client", fake_client)
    monkeypatch.setattr(streaming.tg_client_manager, "is_running", True)

    async def _run_sub():
        r_txt = await streaming.tg_subtitle_proxy(
            str(TEST_CHAT_ID), 77, "demo.srt",
            _make_request(f"/stream/subtitle/{TEST_CHAT_ID}/77/demo.srt"),
        )
        r_bin = await streaming.tg_subtitle_proxy(
            str(TEST_CHAT_ID), 77, "demo.sup",
            _make_request(f"/stream/subtitle/{TEST_CHAT_ID}/77/demo.sup"),
        )
        assert r_txt.body == b"Hi"
        assert r_bin.body.startswith(b"\xff\xfe")
        assert len(streaming._sub_cache) == 2

    asyncio.run(_run_sub())


def test_streaming_zero_byte_zip_deflated_and_eof_block_chunk_size_zero(isolated_env, monkeypatch):
    # is_eof_block with chunk_size=0 must not cache partial block as EOF
    cached_puts = []
    monkeypatch.setattr(streaming, "_block_cache_put", lambda k, v: cached_puts.append((k, v)))
    monkeypatch.setattr(streaming, "_block_cache_get", lambda _k: None)

    msg = SimpleNamespace(
        id=99,
        chat=SimpleNamespace(id=TEST_CHAT_ID),
        document=SimpleNamespace(file_unique_id="u99", file_size=0, file_name="demo.mkv"),
        video=None,
        audio=None,
    )

    async def _fake_stream(_msg, offset=0, limit=1):
        yield b"tiny"

    monkeypatch.setattr(streaming.tg_client_manager, "client", SimpleNamespace(stream_media=_fake_stream))

    async def _run_parts():
        block, _ = await streaming._fetch_block_with_msg(
            msg, 0, client=SimpleNamespace(stream_media=_fake_stream), chat_id=TEST_CHAT_ID
        )
        assert block == b"tiny"
        assert cached_puts == []

    asyncio.run(_run_parts())

    # 0-byte ZIP_DEFLATED returns Content-Length: 0
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("empty.mkv", b"")
    info = zipfile.ZipInfo("empty.mkv")
    info.compress_type = zipfile.ZIP_DEFLATED
    info.file_size = 0
    info.header_offset = 0

    async def _fake_list_zip(_client, _msgs):
        return [info]

    async def _fake_get_fresh_msgs(mids, chat_id=None):
        return [msg]

    monkeypatch.setattr(streaming, "list_zip_files", _fake_list_zip)
    monkeypatch.setattr(streaming.tg_client_manager, "get_fresh_messages", _fake_get_fresh_msgs)
    monkeypatch.setattr(streaming.tg_client_manager, "is_running", True)

    async def _run_zip():
        req = _make_request(f"/stream/zip/{TEST_CHAT_ID}/99/empty.mkv", method="HEAD")
        resp = await streaming.tg_zip_stream_proxy(str(TEST_CHAT_ID), "99", "empty.mkv", req)
        assert resp.status_code == 200
        assert resp.headers.get("content-length") == "0"
        assert resp.headers.get("accept-ranges") == "none"

    asyncio.run(_run_zip())


def test_zip_helper_offset_bounds_and_waiter_isolation(isolated_env, monkeypatch):
    class _FakeReader:
        total_size = 40

        def __init__(self, header_bytes: bytes):
            self._header = header_bytes

        async def read_range(self, start: int, end: int) -> bytes:
            return self._header[start:end + 1]

    hdr = bytearray(30)
    hdr[0:4] = b"PK\x03\x04"
    hdr[26:28] = (20).to_bytes(2, "little")
    hdr[28:30] = (0).to_bytes(2, "little")
    with pytest.raises(ValueError, match="exceeds archive size"):
        asyncio.run(zip_helper.get_zip_entry_data_offset(_FakeReader(bytes(hdr)), 0))

    # Waiter isolation: cancelling one waiter does not cancel the other waiter
    zip_helper._zip_list_inflight.clear()
    started = asyncio.Event()
    release = asyncio.Event()
    dummy_entry = zipfile.ZipInfo("demo.mkv")
    dummy_entry.file_size = 10
    dummy_entry.header_offset = 0

    async def _fake_run_sync(fn, reader, loop, stop_event, abandon_on_cancel=False):
        started.set()
        await release.wait()
        return [dummy_entry], True

    class _FakeZipReader:
        def __init__(self, _client, _msgs):
            self.total_size = 100
            self.had_read_error = False

        async def fetch_block(self, _part, _idx):
            return b"PK\x03\x04" + b"\x00" * 20

    monkeypatch.setattr(zip_helper, "TelegramSeekableReader", _FakeZipReader)
    monkeypatch.setattr(zip_helper.anyio.to_thread, "run_sync", _fake_run_sync)

    msg = SimpleNamespace(
        id=101,
        chat=SimpleNamespace(id=TEST_CHAT_ID),
        document=SimpleNamespace(file_unique_id="u101", file_size=100, file_name="a.zip"),
        video=None,
        audio=None,
    )

    async def _run_waiters():
        t1 = asyncio.create_task(zip_helper.list_zip_files(object(), [msg]))
        await started.wait()
        t2 = asyncio.create_task(zip_helper.list_zip_files(object(), [msg]))
        await asyncio.sleep(0)
        t1.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t1
        release.set()
        res = await t2
        assert [e.filename for e in res] == ["demo.mkv"]

    asyncio.run(_run_waiters())


# ---------------------------------------------------------------------------
# 7. tg_client, cache, ratelimit, metadata, search_utils, utils regressions
# ---------------------------------------------------------------------------


def test_tg_client_duplicate_identity_reconfigure_rollback_and_watch_log_escape(
    isolated_env, monkeypatch
):
    mgr = tg_client.TelegramClientManager()
    mgr.is_running = True
    mgr._cred_fingerprint = mgr._normalize_cred_fingerprint("111", "aaa", "123:TOK", "")
    mgr._identity_fingerprint = mgr._normalize_identity_fingerprint("123:TOK", "")

    async def _run():
        res = await mgr.test_credentials("222", "bbb", session_string="", bot_token="123:TOK")
        assert res["ok"] is False
        assert "already active" in res["detail"].lower()

        # reconfigure() rolls back _identity_fingerprint & _fatal_error and clears _pending_gaps
        old_id_fp = mgr._identity_fingerprint
        old_fatal = {"type": "OLD_ERR", "detail": "old"}
        mgr._fatal_error = dict(old_fatal)
        mgr._pending_gaps = {TEST_CHAT_ID: (10, 20)}
        Config.API_ID = "333"
        Config.API_HASH = "ccc"
        Config.BOT_TOKEN = "999:NEW"
        Config.USER_SESSION_STRING = ""
        Config.TELEGRAM_CHANNEL_ID = str(TEST_CHAT_ID)

        monkeypatch.setattr(mgr, "_build_client", lambda: SimpleNamespace(is_connected=False))

        async def _noop_stop():
            return None

        async def _fail_start():
            raise RuntimeError("start failed")

        monkeypatch.setattr(mgr, "_stop_locked", _noop_stop)
        monkeypatch.setattr(mgr, "_start_locked", _fail_start)

        with pytest.raises(RuntimeError, match="start failed"):
            await mgr.reconfigure()

        assert mgr._identity_fingerprint == old_id_fp
        assert mgr._fatal_error == old_fatal
        assert mgr._pending_gaps == {}

        # send_watch_log escapes Markdown metacharacters in extra
        sent = []
        Config.LOG_CHANNEL_ID = str(TEST_CHAT_ID)
        Config.WATCH_LOG_EVENTS = True
        mgr._fatal_error = None
        mgr.is_running = True
        mgr.client = SimpleNamespace(
            send_message=lambda *args, **kw: asyncio.sleep(0, result=sent.append(kw.get("text") or (args[1] if len(args) > 1 else "")))
        )
        await mgr.send_watch_log("play", "demo.mkv", extra="*bold* _ital_ [link] `code`")
        assert len(sent) == 1
        assert r"\*bold\* \_ital\_ \[link\] \`code\`" in sent[0]

    asyncio.run(_run())


def test_tg_client_cross_dc_and_cdn_auth_create_error_does_not_evict_primary(monkeypatch):
    mgr = tg_client.TelegramClientManager()
    recorded = []
    monkeypatch.setattr(
        mgr,
        "record_rpc_error",
        lambda err, client=None, api_id=None, dc_id=None: recorded.append((type(err).__name__, dc_id)),
    )
    monkeypatch.setattr(mgr, "raise_if_blocked", lambda: None)
    monkeypatch.setattr(mgr, "pace_media_chunk", lambda _n: asyncio.sleep(0))
    monkeypatch.setattr(mgr, "record_rpc_success", lambda **_kw: None)
    monkeypatch.setattr(tg_client, "tg_client_manager", mgr)

    from pyrogram.file_id import FileType

    class _FailAuth:
        def __init__(self, client, dc_id, test_mode):
            self.dc_id = dc_id

        async def create(self):
            raise RuntimeError(f"auth failed on DC{self.dc_id}")

    monkeypatch.setattr(tg_client, "Auth", _FailAuth)

    class _FakeStorage:
        async def dc_id(self):
            return 1

        async def test_mode(self):
            return False

        async def auth_key(self):
            return b"k"

    # 1) Cross-DC Auth.create() failure records error with target dc_id=2
    fake_self = SimpleNamespace(
        api_id=123,
        storage=_FakeStorage(),
        media_sessions={},
        media_sessions_lock=asyncio.Lock(),
    )
    fid_cross = SimpleNamespace(
        file_type=FileType.DOCUMENT,
        media_id=1,
        access_hash=2,
        file_reference=b"",
        thumbnail_size="",
        dc_id=2,
    )

    async def _run_cross():
        with pytest.raises(RuntimeError, match="auth failed on DC2"):
            async for _ in tg_client._patched_get_file(fake_self, fid_cross, limit=1, offset=0):
                pass

    asyncio.run(_run_cross())
    assert recorded == [("RuntimeError", 2)]

    # 2) CDN Auth.create() failure records error with CDN dc_id=5 without evicting DC1 session
    recorded.clear()

    class _FakeUploadFile:
        pass

    class _FakeCdnRedirect:
        def __init__(self, dc_id=5):
            self.dc_id = dc_id
            self.file_token = b"t"
            self.encryption_key = b"k" * 32
            self.encryption_iv = b"i" * 16
            self.file_hashes = []

    monkeypatch.setattr(
        tg_client.raw.types,
        "upload",
        SimpleNamespace(
            File=_FakeUploadFile,
            FileCdnRedirect=_FakeCdnRedirect,
            CdnFileReuploadNeeded=type("CdnFileReuploadNeeded", (), {}),
        ),
        raising=False,
    )

    class _CdnRedirectSession:
        async def invoke(self, _req, sleep_threshold=0):
            return _FakeCdnRedirect(dc_id=5)

        async def stop(self):
            return None

    primary_sess = _CdnRedirectSession()
    fake_self_cdn = SimpleNamespace(
        api_id=123,
        storage=_FakeStorage(),
        media_sessions={1: primary_sess},
        media_sessions_lock=asyncio.Lock(),
    )
    fid_home = SimpleNamespace(
        file_type=FileType.DOCUMENT,
        media_id=1,
        access_hash=2,
        file_reference=b"",
        thumbnail_size="",
        dc_id=1,
    )

    async def _run_cdn():
        with pytest.raises(RuntimeError, match="auth failed on DC5"):
            async for _ in tg_client._patched_get_file(fake_self_cdn, fid_home, limit=1, offset=0):
                pass

    asyncio.run(_run_cdn())
    assert recorded == [("RuntimeError", 5)]
    assert fake_self_cdn.media_sessions.get(1) is primary_sess


def test_cache_delete_count_bandwidth_lock_companion_sub_and_import_validation(isolated_env):
    msg = {
        "chat_id": TEST_CHAT_ID,
        "msg_id": 10,
        "kind": "document",
        "file_name": "Sample Show s01 e05.en.srt",
        "file_size": 500,
        "mime_type": "text/plain",
        "caption": "",
        "date": 1700000000,
    }
    cache.channel_upsert_messages([msg])
    subs = cache.channel_find_companion_subtitles("Sample Show s01 e05.mkv", chat_id=TEST_CHAT_ID)
    assert len(subs) == 1
    assert subs[0]["msg_id"] == 10
    subs_compact_video = cache.channel_find_companion_subtitles("Sample.Show.S01E05.mkv", chat_id=TEST_CHAT_ID)
    assert len(subs_compact_video) == 1
    assert subs_compact_video[0]["msg_id"] == 10

    msg_compact = {
        "chat_id": TEST_CHAT_ID,
        "msg_id": 11,
        "kind": "document",
        "file_name": "Another.Show.S02E03.en.srt",
        "file_size": 500,
        "mime_type": "text/plain",
        "caption": "",
        "date": 1700000001,
    }
    cache.channel_upsert_messages([msg_compact])
    subs_spaced_video = cache.channel_find_companion_subtitles("Another Show s02 e03.mkv", chat_id=TEST_CHAT_ID)
    assert len(subs_spaced_video) == 1
    assert subs_spaced_video[0]["msg_id"] == 11
    assert cache.channel_delete_messages(TEST_CHAT_ID, [11]) == 1

    assert cache.channel_delete_messages(TEST_CHAT_ID, [10]) == 1
    assert cache.channel_delete_messages(TEST_CHAT_ID, [10]) == 0
    assert cache.channel_delete_messages(TEST_CHAT_ID, []) == 0

    bw = cache.get_monthly_bandwidth("2026-12")
    assert bw["bytes_sent"] == 0
    cache.close()
    assert cache._bw_db_cache == {}

    # Re-open DB for import_user_data validation
    cache.init()
    with pytest.raises(ValueError, match="merge_strategy"):
        cache.import_user_data({"version": 1}, merge_strategy="invalid_mode")


def test_metadata_yearless_retry_errors_and_tvdb_singleflight_key(isolated_env, monkeypatch):
    Config.TMDB_API_KEY = "tmdb-demo"
    Config.ENABLE_TVDB = True
    Config.TVDB_API_KEY = "tvdb-demo"
    Config.TVDB_PIN = "1234"
    metadata._provider_cooldown_until["tmdb"] = 0.0
    metadata._provider_cooldown_kind["tmdb"] = ""
    metadata._provider_cooldown_until["tvdb"] = 0.0
    metadata._provider_cooldown_kind["tvdb"] = ""

    # TMDB year-less retry 401/500/503 must not return 'miss'
    for err_status, expected_kind in [(401, "auth"), (403, "auth"), (500, "transient"), (503, "transient")]:
        calls = {"n": 0}

        async def _fake_tmdb_get(_provider, _url, params=None, headers=None, cooldown_on_401=True):
            calls["n"] += 1
            if calls["n"] == 1:
                return 200, {"results": []}
            return err_status, {}

        monkeypatch.setattr(metadata, "_http_get_json", _fake_tmdb_get)
        res, kind = asyncio.run(metadata._enrich_tmdb("Demo", "movie", 2024, "en-US"))
        assert res == {}
        assert kind == expected_kind

    # TVDB year-less retry 401/500/503 must not return 'miss'
    for err_status, expected_kind in [(401, "auth"), (403, "auth"), (500, "transient"), (503, "transient")]:
        calls = {"n": 0}

        async def _fake_tvdb_get(_path, params=None):
            calls["n"] += 1
            if calls["n"] == 1:
                return 200, {"data": []}
            return err_status, {}

        monkeypatch.setattr(metadata, "_tvdb_get_json", _fake_tvdb_get)
        res, kind = asyncio.run(metadata._enrich_tvdb_search("Demo", "series", 2024))
        assert res == {}
        assert kind == expected_kind

    # TVDB singleflight key does not append ':refresh' so concurrent calls share one fetch
    sf_keys = []
    orig_sf = metadata._singleflight

    async def _capture_sf(key, fn):
        sf_keys.append(key)
        return "tok-123"

    metadata._tvdb_token_cache.update({"cred_hash": "", "token": "", "expires": 0.0})
    monkeypatch.setattr(metadata, "_singleflight", _capture_sf)
    asyncio.run(metadata._get_tvdb_token(force_refresh=False))
    asyncio.run(metadata._get_tvdb_token(force_refresh=True, failed_token="old"))
    assert len(sf_keys) == 2
    assert sf_keys[0] == sf_keys[1]
    assert ":refresh" not in sf_keys[1]
    monkeypatch.setattr(metadata, "_singleflight", orig_sf)


def test_ratelimit_client_ip_uses_getlist(isolated_env):
    Config.TRUST_PROXY_HEADERS = True
    Config.TRUST_PROXY_HOPS = 1
    req = _make_request(
        "/manifest.json",
        headers=[
            ("X-Forwarded-For", "198.51.100.1"),
            ("X-Forwarded-For", "203.0.113.7"),
        ],
        client_host="10.0.0.1",
    )
    assert ratelimit._client_ip(req) == "203.0.113.7"


def test_utils_multi_ep_suffix_decimal_abs_ep_and_redos():
    for fname, expected in [
        ("Sample.S01E01.10bit.mkv", [(1, 1)]),
        ("Sample.S01E01.4K.mkv", [(1, 1)]),
        ("Sample.S01E01-5.1.mkv", [(1, 1)]),
        ("Sample.S01E01-2.0.mkv", [(1, 1)]),
        ("Sample.S01E01.2nd.mkv", [(1, 1)]),
    ]:
        assert utils.parse_season_episode_pairs(fname) == expected, fname

    assert utils.parse_absolute_episode("Sample Show 100 05 [1080p].mkv") == 5

    # ReDoS bounded runtime check
    evil_sub = "Demo." + " ".join(["en"] * 80) + "!.srt"
    t0 = time.monotonic()
    utils.matches_subtitle("Demo.mkv", evil_sub)
    assert (time.monotonic() - t0) < 0.5


def test_search_utils_rejects_conflicting_se_and_abs_episode():
    matcher = search_utils.VideoMatcher()
    s_exact = matcher.calculate_match_score(
        "Sample.Show.S02E01.1080p.mkv", "", "Sample Show", season=2, episode=1, abs_episode=25
    )
    s_conflict = matcher.calculate_match_score(
        "Sample.Show.S02E05 - 25.mkv", "", "Sample Show", season=2, episode=1, abs_episode=25
    )
    assert s_conflict < s_exact


# ---------------------------------------------------------------------------
# 8. deployment/cloudflare/worker.js Node ESM smoke tests
# ---------------------------------------------------------------------------


def test_cloudflare_worker_security_regressions():
    if not shutil.which("node"):
        pytest.skip("node not available")
    worker_url = (REPO_ROOT / "deployment" / "cloudflare" / "worker.js").as_uri()
    script = f"""
import assert from "node:assert/strict";
import worker from {json.dumps(worker_url)};

const SECRET = {json.dumps(TEST_CF_SECRET)};
const ORIGIN = {json.dumps(TEST_ORIGIN_URL)};
const WORKER_ORIGIN = {json.dumps(TEST_CF_URL)};

async function sign(prefix, exp) {{
  const key = await crypto.subtle.importKey(
    "raw",
    new TextEncoder().encode(SECRET),
    {{ name: "HMAC", hash: "SHA-256" }},
    false,
    ["sign"]
  );
  const sigBuf = await crypto.subtle.sign("HMAC", key, new TextEncoder().encode(`${{prefix}}:${{exp}}`));
  return Array.from(new Uint8Array(sigBuf)).map((b) => b.toString(16).padStart(2, "0")).join("").slice(0, 32);
}}

const env = {{ ORIGIN_URL: ORIGIN, CF_STREAM_SECRET: SECRET }};
const exp = String(Math.floor(Date.now() / 1000) + 3600);

// Triple-encoded traversal -> 400
{{
  const p = "/stream/file/1/2/%25252e%25252e/secret.mkv";
  const sig = await sign("/stream/file/1/2", exp);
  const r = await worker.fetch(new Request(`${{WORKER_ORIGIN}}${{p}}?e=${{exp}}&s=${{sig}}`), env);
  assert.equal(r.status, 400);
}}

// Double-encoded slash -> 403 (parseSignPrefix); double-encoded backslash -> 400 (hasUnsafePath)
for (const [badSeg, expectedStatus] of [["1%252f9", 403], ["1%255c9", 400]]) {{
  const p = `/stream/file/${{badSeg}}/2/demo.mkv`;
  const sig = await sign(`/stream/file/${{badSeg}}/2`, exp);
  const r = await worker.fetch(new Request(`${{WORKER_ORIGIN}}${{p}}?e=${{exp}}&s=${{sig}}`), env);
  assert.equal(r.status, expectedStatus, badSeg);
}}

// x-subtitle-encoding header forwarded & exposed
{{
  const origFetch = globalThis.fetch;
  globalThis.fetch = async () => new Response("Hello", {{
    status: 200,
    headers: {{ "content-type": "text/plain", "x-subtitle-encoding": "utf-32-le" }},
  }});
  try {{
    const p = "/stream/subtitle/1/2/demo.srt";
    const sig = await sign("/stream/subtitle/1/2", exp);
    const r = await worker.fetch(new Request(`${{WORKER_ORIGIN}}${{p}}?e=${{exp}}&s=${{sig}}`), env);
    assert.equal(r.status, 200);
    assert.equal(r.headers.get("x-subtitle-encoding"), "utf-32-le");
    assert.match(r.headers.get("access-control-expose-headers") || "", /X-Subtitle-Encoding/i);
  }} finally {{
    globalThis.fetch = origFetch;
  }}
}}

// Skip .m3u8 rewrite on non-HLS path, 206 status, and >10MB content-length
{{
  const origFetch = globalThis.fetch;
  const playlistBody = "#EXTM3U\\n#EXTINF:5,\\nhttps://user:pass@origin.example.com/stream/hls/1/2/seg0.ts\\n";
  try {{
    // Non-HLS path
    globalThis.fetch = async () => new Response(playlistBody, {{
      status: 200,
      headers: {{ "content-type": "application/vnd.apple.mpegurl" }},
    }});
    let r = await worker.fetch(new Request(`${{WORKER_ORIGIN}}/stream/file/1/2/list.m3u8?e=${{exp}}&s=${{await sign("/stream/file/1/2", exp)}}`), env);
    assert.equal(await r.text(), playlistBody);

    // 206 partial response
    globalThis.fetch = async () => new Response(playlistBody, {{
      status: 206,
      headers: {{ "content-type": "application/vnd.apple.mpegurl", "content-range": "bytes 0-10/100" }},
    }});
    r = await worker.fetch(new Request(`${{WORKER_ORIGIN}}/stream/hls/1/2/index.m3u8?e=${{exp}}&s=${{await sign("/stream/hls/1/2", exp)}}`), env);
    assert.equal(await r.text(), playlistBody);

    // >10MB content-length
    globalThis.fetch = async () => new Response(playlistBody, {{
      status: 200,
      headers: {{ "content-type": "application/vnd.apple.mpegurl", "content-length": String(11 * 1024 * 1024) }},
    }});
    r = await worker.fetch(new Request(`${{WORKER_ORIGIN}}/stream/hls/1/2/index.m3u8?e=${{exp}}&s=${{await sign("/stream/hls/1/2", exp)}}`), env);
    assert.equal(await r.text(), playlistBody);

    // Normal HLS 200 clears user:pass@ when signing
    globalThis.fetch = async () => new Response(playlistBody, {{
      status: 200,
      headers: {{ "content-type": "application/vnd.apple.mpegurl" }},
    }});
    r = await worker.fetch(new Request(`${{WORKER_ORIGIN}}/stream/hls/1/2/index.m3u8?e=${{exp}}&s=${{await sign("/stream/hls/1/2", exp)}}`), env);
    const rewritten = await r.text();
    assert.ok(!rewritten.includes("user:pass@"), rewritten);
    assert.ok(rewritten.includes("s="), rewritten);
    assert.ok(rewritten.includes("e="), rewritten);
  }} finally {{
    globalThis.fetch = origFetch;
  }}
}}
console.log("WORKER_OK");
"""
    res = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, f"worker smoke test failed:\nSTDOUT:{res.stdout}\nSTDERR:{res.stderr}"
    assert "WORKER_OK" in res.stdout


# ---------------------------------------------------------------------------
# 9. templates/player.html, templates/landing.html, README.md checks
# ---------------------------------------------------------------------------


def test_templates_and_readme_regressions():
    from string import Template

    player_html = (REPO_ROOT / "templates" / "player.html").read_text(encoding="utf-8")
    assert "SunilRoy-dev" in player_html
    assert "PolyForm NC 1.0.0" in player_html
    assert "https://github.com/SunilRoy-dev/stremio-telegram-debrid" in player_html

    rendered_player = Template(player_html).safe_substitute(config_json="{}")
    if shutil.which("node"):
        scripts = [
            m.group(1)
            for m in re.finditer(r"<script(?:\s[^>]*)?>(.*?)</script>", rendered_player, re.DOTALL | re.IGNORECASE)
            if m.group(1).strip()
        ]
        assert scripts
        for idx, sc in enumerate(scripts):
            chk = subprocess.run(["node", "--check"], input=sc, text=True, capture_output=True)
            assert chk.returncode == 0, f"player.html inline script {idx} failed node --check: {chk.stderr}"

    landing_html = (REPO_ROOT / "templates" / "landing.html").read_text(encoding="utf-8")
    assert '"[::1]"' in landing_html

    readme_text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "#hugging-face-spaces" not in readme_text
    assert "service-specific-terms-application-services" in readme_text


def test_regression_review_followup_fixes(isolated_env, monkeypatch):
    import tg_client

    # 1. utils.parse_season_episode_pairs: keep valid continuations, still reject audio specs
    assert utils.parse_season_episode_pairs("Show.S01E01-02.1.mkv") == [(1, 1), (1, 2)]
    assert utils.parse_season_episode_pairs("Show.S01E01-2.1080p.DD-2.0.mkv") == [(1, 1), (1, 2)]
    assert utils.parse_season_episode_pairs("Show.S01E01-5.1.mkv") == [(1, 1)]
    assert utils.parse_season_episode_pairs("Show.S01E01-2.0.mkv") == [(1, 1)]

    # 2. gdrive._do_sync_index: hitting _MAX_INDEXED_ENTRIES persists & sets _last_sync (no 30s retry loop)
    monkeypatch.setattr(Config, "GDRIVE_RCLONE_ENABLED", True)
    monkeypatch.setattr(Config, "GDRIVE_RCLONE_URL", "http://127.0.0.1:18080")
    monkeypatch.setattr(Config, "GDRIVE_RCLONE_TTL", 300)
    monkeypatch.setattr(gdrive, "_MAX_INDEXED_ENTRIES", 2)
    idx = gdrive.RcloneGDriveClient()
    persisted = {"count": 0}

    async def _fake_fetch(_url, max_bytes=gdrive._MAX_LISTING_BYTES):
        items = [
            {"Name": "Clip1.mkv", "Size": 100, "IsDir": False},
            {"Name": "Clip2.mkv", "Size": 200, "IsDir": False},
            {"Name": "Clip3.mkv", "Size": 300, "IsDir": False},
        ]
        return 200, json.dumps(items), "application/json"

    monkeypatch.setattr(idx, "_fetch_text_capped", _fake_fetch)
    monkeypatch.setattr(idx, "_persist_index", lambda: persisted.__setitem__("count", persisted["count"] + 1))
    asyncio.run(idx._do_sync_index(force=True))
    assert len(idx._videos) == 2
    assert idx._last_sync > 0
    assert idx._last_error_ts == 0.0
    assert "capped" in idx._last_error.lower()
    assert persisted["count"] == 1

    # 3. tg_client._pending_gaps: exhausted empty gap pops; partial drain preserves higher concurrent gap
    mgr = tg_client.TelegramClientManager()
    mgr.is_running = True
    mgr._initialized = True
    mgr._fatal_error = False
    mgr._channel_last_msg_id = {}
    mgr._resolved_chat_ids = [TEST_CHAT_ID]
    mgr._unresolved_channels = set()
    mgr._stats = {"rpc_calls": 0}
    mgr._last_sync_at = 0.0
    monkeypatch.setattr(Config, "USER_SESSION_STRING", "dummy-session")
    monkeypatch.setattr(Config, "TG_INITIAL_SYNC_LIMIT", 2)
    monkeypatch.setattr(Config, "TG_INCREMENTAL_SYNC_LIMIT", 2)
    monkeypatch.setattr(mgr, "cooldown_remaining", lambda: 0.0)
    monkeypatch.setattr(mgr, "record_rpc_success", lambda: None)
    monkeypatch.setattr(mgr, "record_rpc_error", lambda *a, **kw: None)

    async def _noop():
        return True

    monkeypatch.setattr(mgr, "_respect_flood_wait", _noop)
    monkeypatch.setattr(mgr, "_throttle", _noop)

    class _FakeMsg:
        def __init__(self, mid):
            self.id = mid
            self.video = None
            self.document = None

    class _FakeClient:
        def __init__(self, history_by_offset):
            self._history_by_offset = history_by_offset

        async def get_chat_history(self, chat_id, limit=200, offset_id=0):
            if offset_id in self._history_by_offset:
                items = self._history_by_offset[offset_id]
                if callable(items):
                    items = items()
                for m in items[:limit]:
                    yield m

    # Case 3a: empty gap exhausted (0 messages yielded) -> popped, never loops forever
    mgr.client = _FakeClient({50: []})
    mgr._pending_gaps = {TEST_CHAT_ID: (10, 50)}
    asyncio.run(mgr.sync_channels(force=True))
    assert TEST_CHAT_ID not in mgr._pending_gaps

    # Case 3b: partial drain (seen_count == limit == 2, min_seen_id == 48) while concurrent sync raises upper bound to 90
    def _raise_and_return():
        mgr._pending_gaps[TEST_CHAT_ID] = (10, 90)
        return [_FakeMsg(49), _FakeMsg(48)]

    mgr.client = _FakeClient({50: _raise_and_return})
    mgr._pending_gaps = {TEST_CHAT_ID: (10, 50)}
    asyncio.run(mgr.sync_channels(force=True))
    assert mgr._pending_gaps.get(TEST_CHAT_ID) == (10, 90)

    # 4. worker.js parseSignPrefix rejects triple-encoded separator (%25252F)
    if shutil.which("node"):
        worker_url = (REPO_ROOT / "deployment" / "cloudflare" / "worker.js").resolve().as_uri()
        js = f"""
import assert from "node:assert/strict";
import worker from {worker_url!r};
const env = {{ ORIGIN_URL: "https://origin.example.com", CF_STREAM_SECRET: "super-secret-key-123456" }};
const r = await worker.fetch(new Request("https://worker.example.com/stream/file/-100123%25252F45/67/v.mkv?e=9999999999&s=00000000000000000000000000000000"), env);
assert.equal(r.status, 403);
console.log("TRIPLE_ENC_OK");
"""
        res = subprocess.run(["node", "--input-type=module", "-e", js], capture_output=True, text=True)
        assert res.returncode == 0, f"worker triple-encode test failed: {res.stdout}\n{res.stderr}"
        assert "TRIPLE_ENC_OK" in res.stdout

