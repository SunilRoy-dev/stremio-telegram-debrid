"""Offline QA suite for TVDB v4, configurable metadata providers, Cloudflare Worker
stream proxying, origin X-CF-Proxy-Secret auth, wizard integration, and manifests.
"""

import asyncio
import datetime
import hashlib
import hmac
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

import addon
import cache
import catalog
import config_store
import hls
import metadata
import streaming
import tg_client
import wizard
from config import Config
from tests.conftest import FakeMessage, LocalFileTelegramClient

REPO_ROOT = Path(__file__).resolve().parent.parent
CHAT_ID = -1001234567890
TEST_API_KEY = "my-secret-api-key"
TEST_CF_SECRET = "0123456789abcdef0123"
TEST_CF_URL = "https://proxy.example.workers.dev"
TEST_ORIGIN_URL = "https://origin.example.com"
TEST_TVDB_KEY = "tvdb-test-key-abcdef"
TEST_TVDB_PIN = "pin-tvdb-secret-7741"
TEST_TVDB_TOKEN = "eyJ0eXAiOiJKV1QiLCJhbGciOiJIUzI1NiJ9.stubtoken"

NINE_NEW_KEYS = (
    "META_PROVIDER",
    "META_FALLBACK_PROVIDER",
    "ENABLE_TVDB",
    "TVDB_API_KEY",
    "TVDB_PIN",
    "CF_STREAM_MODE",
    "CF_STREAM_URL",
    "CF_STREAM_SECRET",
    "CF_STREAM_TTL_HOURS",
)

ALL_CONFIG_BACKUP_KEYS = NINE_NEW_KEYS + (
    "API_KEY",
    "TMDB_API_KEY",
    "ENABLE_ANIME_KITSU",
    "ADDON_URL",
    "DISABLE_WIZARD",
    "CONFIG_PASSWORD",
    "RATE_LIMIT_ENABLED",
    "ENABLE_CHANNEL_CATALOGS",
    "API_ID",
    "API_HASH",
    "BOT_TOKEN",
    "USER_SESSION_STRING",
    "TELEGRAM_CHANNEL_ID",
)


def _base_valid_cfg(**overrides) -> dict:
    cfg = {
        "API_ID": "123456",
        "API_HASH": "0123456789abcdef0123456789abcdef",
        "BOT_TOKEN": "123456789:ABCDEF_ghijkl-mnopqr",
        "TELEGRAM_CHANNEL_ID": str(CHAT_ID),
        "ADDON_URL": TEST_ORIGIN_URL,
    }
    cfg.update(overrides)
    return cfg


def _make_msg(
    msg_id: int,
    file_name: str,
    raw_bytes: bytes = b"V" * 2048,
    chat_id: int = CHAT_ID,
    caption: str = "",
    mime_type: str = "video/x-matroska",
    kind: str = "document",
    ts: float = 1735689600.0,
) -> FakeMessage:
    dt = datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc)
    return FakeMessage(
        msg_id=msg_id,
        chat_id=chat_id,
        file_name=file_name,
        raw_bytes=raw_bytes,
        kind=kind,
        mime_type=mime_type,
        caption=caption,
        date=dt,
    )


def _reset_metadata_state():
    metadata._l1_cache.clear()
    metadata._tvdb_token_cache.update({"cred_hash": "", "token": "", "expires": 0.0})
    for prov in metadata._ALL_PROVIDERS:
        metadata._provider_last_call[prov] = 0.0
        metadata._provider_cooldown_until[prov] = 0.0
        metadata._provider_cooldown_kind[prov] = ""
        metadata._provider_consec_errors[prov] = 0
    for k in metadata._stats:
        metadata._stats[k] = 0


def _import_config_with_env(extra_env: dict) -> dict:
    env = os.environ.copy()
    for k in NINE_NEW_KEYS:
        env.pop(k, None)
    env.update(extra_env)
    code = (
        "import json; from config import Config; "
        f"keys = {list(NINE_NEW_KEYS)!r}; "
        "print(json.dumps({k: getattr(Config, k) for k in keys}))"
    )
    res = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(res.stdout.strip())


def _extract_inline_scripts(html_text: str) -> list[str]:
    scripts = []
    for match in re.finditer(r"<script(?:\s[^>]*)?>(.*?)</script>", html_text, re.DOTALL | re.IGNORECASE):
        body = match.group(1)
        if body.strip():
            scripts.append(body)
    return scripts


@pytest.fixture
def clean_state(tmp_path, monkeypatch, isolated_cache):
    """Isolate config_store, Config attributes, metadata caches, and wizard sessions."""
    data_dir = tmp_path / "data"
    cfg_file = data_dir / "config.json"
    monkeypatch.setattr(config_store, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(config_store, "CONFIG_FILE", str(cfg_file))

    for env_key in NINE_NEW_KEYS + (
        "CONFIG_PASSWORD",
        "API_ID",
        "API_HASH",
        "API_KEY",
        "BOT_TOKEN",
        "USER_SESSION_STRING",
        "TELEGRAM_CHANNEL_ID",
        "TMDB_API_KEY",
        "ENABLE_ANIME_KITSU",
        "SETUP_TOKEN",
    ):
        monkeypatch.delenv(env_key, raising=False)

    saved = {k: getattr(Config, k) for k in ALL_CONFIG_BACKUP_KEYS}
    Config.META_PROVIDER = "auto"
    Config.META_FALLBACK_PROVIDER = "cinemeta"
    Config.ENABLE_TVDB = False
    Config.TVDB_API_KEY = ""
    Config.TVDB_PIN = ""
    Config.CF_STREAM_MODE = "off"
    Config.CF_STREAM_URL = ""
    Config.CF_STREAM_SECRET = ""
    Config.CF_STREAM_TTL_HOURS = 24
    Config.API_KEY = ""
    Config.TMDB_API_KEY = ""
    Config.ENABLE_ANIME_KITSU = False
    Config.ADDON_URL = TEST_ORIGIN_URL
    Config.DISABLE_WIZARD = False
    Config.CONFIG_PASSWORD = ""
    Config.RATE_LIMIT_ENABLED = False
    Config.ENABLE_CHANNEL_CATALOGS = False

    _reset_metadata_state()
    wizard._sessions.clear()
    wizard._failed_logins.clear()
    wizard._global_failed_logins.clear()
    wizard._global_login_failures.clear()

    yield data_dir, cfg_file

    for k, v in saved.items():
        setattr(Config, k, v)
    _reset_metadata_state()
    wizard._sessions.clear()
    wizard._failed_logins.clear()
    wizard._global_failed_logins.clear()
    wizard._global_login_failures.clear()


# ---------------------------------------------------------------------------
# 1. Config env parsing & normalize()
# ---------------------------------------------------------------------------

def test_config_env_defaults():
    got = _import_config_with_env({})
    assert got == {
        "META_PROVIDER": "auto",
        "META_FALLBACK_PROVIDER": "cinemeta",
        "ENABLE_TVDB": False,
        "TVDB_API_KEY": "",
        "TVDB_PIN": "",
        "CF_STREAM_MODE": "off",
        "CF_STREAM_URL": "",
        "CF_STREAM_SECRET": "",
        "CF_STREAM_TTL_HOURS": 24,
    }


def test_config_env_valid_values():
    got = _import_config_with_env({
        "META_PROVIDER": "  TVDB ",
        "META_FALLBACK_PROVIDER": "NONE",
        "ENABLE_TVDB": "yes",
        "TVDB_API_KEY": f"  {TEST_TVDB_KEY}  ",
        "TVDB_PIN": f"  {TEST_TVDB_PIN} ",
        "CF_STREAM_MODE": " BOTH ",
        "CF_STREAM_URL": f"  {TEST_CF_URL}/  ",
        "CF_STREAM_SECRET": f"  {TEST_CF_SECRET}  ",
        "CF_STREAM_TTL_HOURS": "72",
    })
    assert got["META_PROVIDER"] == "tvdb"
    assert got["META_FALLBACK_PROVIDER"] == "none"
    assert got["ENABLE_TVDB"] is True
    assert got["TVDB_API_KEY"] == TEST_TVDB_KEY
    assert got["TVDB_PIN"] == TEST_TVDB_PIN
    assert got["CF_STREAM_MODE"] == "both"
    assert got["CF_STREAM_URL"] == TEST_CF_URL
    assert got["CF_STREAM_SECRET"] == TEST_CF_SECRET
    assert got["CF_STREAM_TTL_HOURS"] == 72


def test_config_env_invalid_rejection_and_clamping():
    low = _import_config_with_env({
        "META_PROVIDER": "bogus",
        "META_FALLBACK_PROVIDER": "auto",  # not allowed as fallback
        "ENABLE_TVDB": "maybe",
        "CF_STREAM_MODE": "edge",
        "CF_STREAM_URL": "http://insecure.example.workers.dev",
        "CF_STREAM_TTL_HOURS": "0",
    })
    assert low["META_PROVIDER"] == "auto"
    assert low["META_FALLBACK_PROVIDER"] == "cinemeta"
    assert low["ENABLE_TVDB"] is False
    assert low["CF_STREAM_MODE"] == "off"
    assert low["CF_STREAM_URL"] == ""
    assert low["CF_STREAM_TTL_HOURS"] == 1

    high = _import_config_with_env({
        "CF_STREAM_URL": f"https://user:pass@proxy.example.workers.dev",
        "CF_STREAM_TTL_HOURS": "999",
    })
    assert high["CF_STREAM_URL"] == ""
    assert high["CF_STREAM_TTL_HOURS"] == 168


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "http://proxy.example.workers.dev",
        "https://user@proxy.example.workers.dev",
        "https://user:pass@proxy.example.workers.dev",
        "https://proxy.example.workers.dev?a=1",
        "https://proxy.example.workers.dev#frag",
        "https://proxy.example.workers.dev/bad path",
        "https://proxy.example.workers.dev/\nnewline",
        "https://proxy.example.workers.dev:99999",
        "https://" + "a" * 300 + ".example.com",
        None,
        12345,
    ],
)
def test_config_normalize_rejects_bad_cf_urls(clean_state, bad_url):
    Config.CF_STREAM_URL = bad_url
    Config.normalize()
    assert Config.CF_STREAM_URL == ""


def test_config_normalize_clamps_and_strips_all_nine_keys(clean_state):
    Config.META_PROVIDER = "invalid"
    Config.META_FALLBACK_PROVIDER = "unknown"
    Config.ENABLE_TVDB = "1"
    Config.TVDB_API_KEY = f"  {TEST_TVDB_KEY}  "
    Config.TVDB_PIN = f"  {TEST_TVDB_PIN}  "
    Config.CF_STREAM_MODE = "CLOUDFLARE"
    Config.CF_STREAM_URL = f"  {TEST_CF_URL}/// "
    Config.CF_STREAM_SECRET = f"  {TEST_CF_SECRET}  "
    Config.CF_STREAM_TTL_HOURS = -10
    Config.normalize()

    assert Config.META_PROVIDER == "auto"
    assert Config.META_FALLBACK_PROVIDER == "cinemeta"
    assert Config.ENABLE_TVDB is True
    assert Config.TVDB_API_KEY == TEST_TVDB_KEY
    assert Config.TVDB_PIN == TEST_TVDB_PIN
    assert Config.CF_STREAM_MODE == "cloudflare"
    assert Config.CF_STREAM_URL == TEST_CF_URL
    assert Config.CF_STREAM_SECRET == TEST_CF_SECRET
    assert Config.CF_STREAM_TTL_HOURS == 1

    Config.CF_STREAM_TTL_HOURS = True
    Config.normalize()
    assert Config.CF_STREAM_TTL_HOURS == 24

    Config.CF_STREAM_TTL_HOURS = 500
    Config.normalize()
    assert Config.CF_STREAM_TTL_HOURS == 168


# ---------------------------------------------------------------------------
# 2. config_store.py
# ---------------------------------------------------------------------------

def test_config_store_key_lists_and_secret_masking():
    for key in NINE_NEW_KEYS:
        assert key in config_store.WIZARD_KEYS

    for exp_key in (
        "META_PROVIDER",
        "META_FALLBACK_PROVIDER",
        "ENABLE_TVDB",
        "CF_STREAM_MODE",
        "CF_STREAM_TTL_HOURS",
    ):
        assert exp_key in config_store.EXPORTABLE_KEYS

    for excluded in ("TVDB_API_KEY", "TVDB_PIN", "CF_STREAM_URL", "CF_STREAM_SECRET"):
        assert excluded not in config_store.EXPORTABLE_KEYS

    for secret_key in ("TVDB_API_KEY", "TVDB_PIN", "CF_STREAM_SECRET"):
        assert secret_key in config_store._SECRET_KEYS

    assert config_store.mask_value("TVDB_PIN", "123456") == "••••••••••"
    masked_key = config_store.mask_value("TVDB_API_KEY", TEST_TVDB_KEY)
    assert masked_key.startswith("••••••••")
    assert TEST_TVDB_KEY not in masked_key
    assert masked_key.endswith(TEST_TVDB_KEY[-3:])
    masked_cf = config_store.mask_value("CF_STREAM_SECRET", TEST_CF_SECRET)
    assert masked_cf.startswith("••••••••")
    assert TEST_CF_SECRET not in masked_cf
    assert config_store.mask_value("CF_STREAM_SECRET", "") == ""


def test_config_store_validate_config_dict():
    assert config_store.validate_config_dict(_base_valid_cfg()) == []

    # CF off -> short secret and empty URL are allowed
    assert config_store.validate_config_dict(
        _base_valid_cfg(CF_STREAM_MODE="off", CF_STREAM_URL="", CF_STREAM_SECRET="short")
    ) == []

    # CF enabled without URL -> secret length rule not triggered
    assert config_store.validate_config_dict(
        _base_valid_cfg(CF_STREAM_MODE="cloudflare", CF_STREAM_URL="", CF_STREAM_SECRET="")
    ) == []

    # CF enabled with URL -> requires len(CF_STREAM_SECRET) >= 16
    for mode in ("cloudflare", "both"):
        errs_empty = config_store.validate_config_dict(
            _base_valid_cfg(CF_STREAM_MODE=mode, CF_STREAM_URL=TEST_CF_URL, CF_STREAM_SECRET="")
        )
        assert any("CF_STREAM_SECRET" in e and "16" in e for e in errs_empty)
        errs_short = config_store.validate_config_dict(
            _base_valid_cfg(CF_STREAM_MODE=mode, CF_STREAM_URL=TEST_CF_URL, CF_STREAM_SECRET="a" * 15)
        )
        assert any("CF_STREAM_SECRET" in e and "16" in e for e in errs_short)
        assert config_store.validate_config_dict(
            _base_valid_cfg(CF_STREAM_MODE=mode, CF_STREAM_URL=TEST_CF_URL, CF_STREAM_SECRET="a" * 16)
        ) == []

    errs_bad = config_store.validate_config_dict(
        _base_valid_cfg(
            META_PROVIDER="nope",
            META_FALLBACK_PROVIDER="auto",
            CF_STREAM_MODE="invalid",
            CF_STREAM_URL="http://bad.example.com",
            CF_STREAM_TTL_HOURS=200,
            TVDB_API_KEY="has space",
            TVDB_PIN="has\nnewline",
            CF_STREAM_SECRET="x" * 257,
        )
    )
    assert any("META_PROVIDER" in e for e in errs_bad)
    assert any("META_FALLBACK_PROVIDER" in e for e in errs_bad)
    assert any("CF_STREAM_MODE" in e for e in errs_bad)
    assert any("CF_STREAM_URL" in e for e in errs_bad)
    assert any("CF_STREAM_TTL_HOURS" in e for e in errs_bad)
    assert any("TVDB_API_KEY" in e for e in errs_bad)
    assert any("TVDB_PIN" in e for e in errs_bad)
    assert any("CF_STREAM_SECRET" in e for e in errs_bad)


def test_config_store_sanitize_export_import(clean_state):
    raw = {
        "META_PROVIDER": " TVDB ",
        "META_FALLBACK_PROVIDER": " NONE ",
        "ENABLE_TVDB": "true",
        "TVDB_API_KEY": f" {TEST_TVDB_KEY} ",
        "TVDB_PIN": "bad pin",
        "CF_STREAM_MODE": " BOTH ",
        "CF_STREAM_URL": f" {TEST_CF_URL}/ ",
        "CF_STREAM_SECRET": f" {TEST_CF_SECRET} ",
        "CF_STREAM_TTL_HOURS": "48",
    }
    clean = config_store.sanitize_file_config(raw)
    assert clean["META_PROVIDER"] == "tvdb"
    assert clean["META_FALLBACK_PROVIDER"] == "none"
    assert clean["ENABLE_TVDB"] is True
    assert clean["TVDB_API_KEY"] == TEST_TVDB_KEY
    assert "TVDB_PIN" not in clean
    assert clean["CF_STREAM_MODE"] == "both"
    assert clean["CF_STREAM_URL"] == TEST_CF_URL
    assert clean["CF_STREAM_SECRET"] == TEST_CF_SECRET
    assert clean["CF_STREAM_TTL_HOURS"] == 48

    bad = config_store.sanitize_file_config({
        "META_PROVIDER": "nope",
        "META_FALLBACK_PROVIDER": "auto",
        "CF_STREAM_MODE": "edge",
        "CF_STREAM_URL": "https://proxy.example.workers.dev?x=1",
        "CF_STREAM_SECRET": "a\tb",
        "TVDB_API_KEY": "x" * 257,
        "ENABLE_TVDB": "not-a-bool",
    })
    assert bad == {}

    assert config_store.save_file_config(clean) is True
    exported = config_store.export_tuning_settings()
    assert exported["META_PROVIDER"] == "tvdb"
    assert exported["META_FALLBACK_PROVIDER"] == "none"
    assert exported["ENABLE_TVDB"] is True
    assert exported["CF_STREAM_MODE"] == "both"
    assert exported["CF_STREAM_TTL_HOURS"] == 48
    for forbidden in ("TVDB_API_KEY", "TVDB_PIN", "CF_STREAM_URL", "CF_STREAM_SECRET"):
        assert forbidden not in exported

    valid, errs = config_store.validate_import_settings({
        "META_PROVIDER": "cinemeta",
        "META_FALLBACK_PROVIDER": "tvdb",
        "ENABLE_TVDB": True,
        "CF_STREAM_MODE": "cloudflare",
        "CF_STREAM_TTL_HOURS": 12,
        "TVDB_API_KEY": "should-drop",
        "TVDB_PIN": "should-drop",
        "CF_STREAM_URL": TEST_CF_URL,
        "CF_STREAM_SECRET": TEST_CF_SECRET,
        "UNKNOWN_KEY": "drop",
    })
    assert errs == {}
    assert valid == {
        "META_PROVIDER": "cinemeta",
        "META_FALLBACK_PROVIDER": "tvdb",
        "ENABLE_TVDB": True,
        "CF_STREAM_MODE": "cloudflare",
        "CF_STREAM_TTL_HOURS": 12,
    }

    bad_valid, bad_errs = config_store.validate_import_settings({
        "META_PROVIDER": 123,
        "META_FALLBACK_PROVIDER": "auto",
        "ENABLE_TVDB": "maybe",
        "CF_STREAM_MODE": "proxy",
        "CF_STREAM_TTL_HOURS": 169,
    })
    assert bad_valid == {}
    assert set(bad_errs.keys()) == {
        "META_PROVIDER",
        "META_FALLBACK_PROVIDER",
        "ENABLE_TVDB",
        "CF_STREAM_MODE",
        "CF_STREAM_TTL_HOURS",
    }


# ---------------------------------------------------------------------------
# 3. metadata.py (TVDB v4 + provider routing)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "raw_id,expected",
    [
        ("tvdb:12345", ("12345", None, None)),
        ("TVDB:99", ("99", None, None)),
        ("tvdb:12345:12", ("12345", 1, 12)),
        ("tvdb:12345:2:5", ("12345", 2, 5)),
        ("tvdb:12345:0:1", ("12345", 0, 1)),
        ("tvdb:0", ("", None, None)),
        ("tvdb:-5", ("", None, None)),
        ("tvdb:12345:0", ("", None, None)),
        ("tvdb:12345:2:0", ("", None, None)),
        ("tvdb:12345:1:2:3", ("", None, None)),
        ("tvdb:١٢٣", ("", None, None)),
        ("kitsu:123", ("", None, None)),
        ("tt1234567", ("", None, None)),
        ("", ("", None, None)),
        (None, ("", None, None)),
    ],
)
def test_parse_tvdb_id(raw_id, expected):
    assert metadata.parse_tvdb_id(raw_id) == expected


def test_tvdb_enabled_and_provider_order(clean_state):
    assert metadata.tvdb_enabled() is False
    assert metadata.resolve_provider_order() == ["cinemeta"]

    Config.TMDB_API_KEY = "tmdb-demo"
    assert metadata.resolve_provider_order() == ["tmdb", "cinemeta"]

    Config.TVDB_API_KEY = TEST_TVDB_KEY
    assert metadata.tvdb_enabled() is False
    Config.META_PROVIDER = "tvdb"
    Config.META_FALLBACK_PROVIDER = "cinemeta"
    assert metadata.resolve_provider_order() == ["cinemeta"]

    Config.META_FALLBACK_PROVIDER = "none"
    assert metadata.resolve_provider_order() == []

    Config.ENABLE_TVDB = True
    assert metadata.tvdb_enabled() is True
    assert metadata.resolve_provider_order() == ["tvdb"]

    Config.META_FALLBACK_PROVIDER = "cinemeta"
    assert metadata.resolve_provider_order() == ["tvdb", "cinemeta"]

    Config.META_PROVIDER = "auto"
    Config.META_FALLBACK_PROVIDER = "tvdb"
    assert metadata.resolve_provider_order() == ["tmdb", "cinemeta", "tvdb"]

    Config.META_PROVIDER = "kitsu"
    Config.META_FALLBACK_PROVIDER = "cinemeta"
    Config.ENABLE_ANIME_KITSU = True
    assert metadata.resolve_provider_order() == ["kitsu", "cinemeta"]


def test_metadata_tvdb_disabled_makes_zero_network_calls(clean_state, monkeypatch):
    calls = []

    async def fake_request(*args, **kwargs):
        calls.append((args, kwargs))
        return 200, {}

    monkeypatch.setattr(metadata, "_http_request_json", fake_request)

    async def run():
        assert await metadata.get_tvdb_meta("54321", "series") == {}
        assert await metadata.search_tvdb_title("Harbor Signal", "series", 2022) == {}

    asyncio.run(run())
    assert calls == []


def test_metadata_tvdb_login_pin_token_cache_401_refresh_and_404_neg_cache(clean_state, monkeypatch):
    Config.ENABLE_TVDB = True
    Config.TVDB_API_KEY = TEST_TVDB_KEY
    Config.TVDB_PIN = TEST_TVDB_PIN

    calls = []
    token_seq = [f"{TEST_TVDB_TOKEN}-1", f"{TEST_TVDB_TOKEN}-2"]
    series_401_once = {"done": False}

    class FakeResponse:
        def __init__(self, status_code: int, body: dict):
            self.status_code = status_code
            self._body = body
            self.headers = {}

        def json(self):
            return self._body

    class FakeAsyncClient:
        async def post(self, url, json=None, headers=None):
            return await self._dispatch("POST", url, params=None, json=json, headers=headers)

        async def get(self, url, params=None, headers=None):
            return await self._dispatch("GET", url, params=params, json=None, headers=headers)

        async def _dispatch(self, method, url, params=None, json=None, headers=None):
            calls.append((method, url, params, json, dict(headers or {})))
            if url.endswith("/login"):
                tok = token_seq.pop(0)
                return FakeResponse(200, {"data": {"token": tok}})
            if url.endswith("/series/54321/extended"):
                if not series_401_once["done"]:
                    series_401_once["done"] = True
                    return FakeResponse(401, {"message": "expired"})
                return FakeResponse(200, {
                    "data": {
                        "id": 54321,
                        "name": "Harbor Signal",
                        "year": "2022",
                        "overview": "<p>Signal station drama.</p>",
                        "image": "https://img.example.com/poster.jpg",
                        "genres": [{"name": "Drama"}, {"name": "Mystery"}],
                        "aliases": [{"name": "Signal at Harbor"}],
                        "remoteIds": [{"sourceName": "IMDB", "id": "tt1234567"}],
                        "artworks": [{"type": 3, "image": "https://img.example.com/bg.jpg"}],
                    }
                })
            if url.endswith("/series/99999/extended"):
                return FakeResponse(404, {"message": "not found"})
            if url.endswith("/search"):
                return FakeResponse(200, {
                    "data": [{
                        "tvdb_id": "54321",
                        "name": "Harbor Signal",
                        "year": "2022",
                        "overview": "Station story.",
                        "image_url": "https://img.example.com/p2.jpg",
                        "aliases": ["Signal Harbor"],
                        "remote_ids": [{"sourceName": "IMDB", "id": "tt1234567"}],
                    }]
                })
            return FakeResponse(404, {})

    async def fake_get_client():
        return FakeAsyncClient()

    async def fake_pace(prov):
        return None

    monkeypatch.setattr(metadata, "_get_client", fake_get_client)
    monkeypatch.setattr(metadata, "_pace_provider", fake_pace)

    async def run():
        # 1) Triggers login with PIN, gets 401 once, refreshes token, succeeds with no 300s cooldown
        meta = await metadata.get_tvdb_meta("tvdb:54321", "series")
        assert meta["name"] == "Harbor Signal"
        assert meta["year"] == 2022
        assert meta["imdb_id"] == "tt1234567"
        assert meta["provider"] == "tvdb"
        assert meta["background"] == "https://img.example.com/bg.jpg"
        assert metadata._provider_cooldown_remaining("tvdb") == 0.0

        login_calls = [c for c in calls if c[1].endswith("/login")]
        assert len(login_calls) == 2
        assert login_calls[0][3] == {"apikey": TEST_TVDB_KEY, "pin": TEST_TVDB_PIN}
        assert login_calls[1][3] == {"apikey": TEST_TVDB_KEY, "pin": TEST_TVDB_PIN}

        # Verify 20h token cache reused by search_tvdb_title without a third /login
        search_res = await metadata.search_tvdb_title("Harbor Signal", "series", 2022)
        assert search_res["name"] == "Harbor Signal"
        assert search_res["imdb_id"] == "tt1234567"
        assert len([c for c in calls if c[1].endswith("/login")]) == 2
        assert metadata._tvdb_token_cache["token"] == f"{TEST_TVDB_TOKEN}-2"
        assert metadata._tvdb_token_cache["expires"] > time.monotonic() + (19 * 3600)

        # Verify 404 negative cache prevents repeated network calls
        assert await metadata.get_tvdb_meta("99999", "series") == {}
        count_after_first_404 = len(calls)
        assert await metadata.get_tvdb_meta("99999", "series") == {}
        assert len(calls) == count_after_first_404

    asyncio.run(run())


def test_metadata_anime_skip_and_batch_fallback_and_stats(clean_state, monkeypatch):
    # Disabled stats exclude tvdb cooldown entry
    st_off = metadata.get_stats()
    assert st_off["tvdb_enabled"] is False
    assert st_off["meta_provider"] == "auto"
    assert st_off["meta_fallback_provider"] == "cinemeta"
    assert "tvdb" not in st_off["provider_cooldown_s"]

    # Anime primary skips to cinemeta fallback inside _enrich_one
    Config.ENABLE_ANIME_KITSU = True
    Config.META_PROVIDER = "kitsu"
    Config.META_FALLBACK_PROVIDER = "cinemeta"

    async def fake_cinemeta(title, mtype, year):
        return ({"name": title, "year": year, "provider": "cinemeta"}, "ok")

    monkeypatch.setattr(metadata, "_enrich_cinemeta_search", fake_cinemeta)

    async def run_anime_skip():
        res, state = await metadata._enrich_one("Glass Meridian", "series", 2023, "en-US")
        assert state == "ok"
        assert res["provider"] == "cinemeta"

    asyncio.run(run_anime_skip())

    # Batch fallback on TVDB error
    _reset_metadata_state()
    Config.ENABLE_TVDB = True
    Config.TVDB_API_KEY = TEST_TVDB_KEY
    Config.META_PROVIDER = "tvdb"
    Config.META_FALLBACK_PROVIDER = "cinemeta"

    async def failing_tvdb(title, mtype, year):
        raise RuntimeError("tvdb upstream down")

    monkeypatch.setattr(metadata, "_enrich_tvdb_search", failing_tvdb)

    async def run_batch():
        batch = await metadata.enrich_batch_with_years(
            [("Northbound Express", 2021)],
            mtype="movie",
        )
        assert batch[("northbound express", 2021)]["provider"] == "cinemeta"
        assert batch[("northbound express", 2021)]["name"] == "Northbound Express"

    asyncio.run(run_batch())

    st_on = metadata.get_stats()
    assert st_on["tvdb_enabled"] is True
    assert st_on["meta_provider"] == "tvdb"
    assert st_on["meta_fallback_provider"] == "cinemeta"
    assert "tvdb" in st_on["provider_cooldown_s"]


# ---------------------------------------------------------------------------
# 4. catalog.py (CF stream helpers)
# ---------------------------------------------------------------------------

def test_catalog_cf_stream_enabled_and_sign_prefix(clean_state):
    assert catalog.is_cf_stream_enabled() is False

    Config.CF_STREAM_MODE = "cloudflare"
    Config.CF_STREAM_URL = TEST_CF_URL
    Config.CF_STREAM_SECRET = "short"
    assert catalog.is_cf_stream_enabled() is False

    Config.CF_STREAM_SECRET = TEST_CF_SECRET
    Config.CF_STREAM_URL = "http://proxy.example.workers.dev"
    assert catalog.is_cf_stream_enabled() is False

    Config.CF_STREAM_URL = TEST_CF_URL
    assert catalog.is_cf_stream_enabled() is True

    for kind in ("file", "split", "zip", "subtitle", "hls"):
        assert (
            catalog._cf_sign_prefix(f"/stream/{kind}/{CHAT_ID}/42/extra/path.mkv")
            == f"/stream/{kind}/{CHAT_ID}/42"
        )

    for bad_path in (
        "",
        "stream/file/-100/42/v.mkv",
        "/stream/other/-100/42/v.mkv",
        "/stream/file/-100/../v.mkv",
        "/stream/file/-100/42/a\\b.mkv",
        "/stream/file/-100/42/a\x00b.mkv",
        "/stream/file/-100",
        "/manifest.json",
    ):
        assert catalog._cf_sign_prefix(bad_path) == ""


def test_catalog_sign_cf_stream_url_and_apply_mode(clean_state):
    Config.CF_STREAM_MODE = "both"
    Config.CF_STREAM_URL = TEST_CF_URL
    Config.CF_STREAM_SECRET = TEST_CF_SECRET
    Config.CF_STREAM_TTL_HOURS = 12

    raw = f"{TEST_ORIGIN_URL}/stream/file/{CHAT_ID}/42/sample_video.mkv?api_key={TEST_API_KEY}&e=1&s=deadbeef&type=movie&profile=kids"
    signed = catalog.sign_cf_stream_url(raw)
    parsed = urllib.parse.urlsplit(signed)
    assert f"{parsed.scheme}://{parsed.netloc}" == TEST_CF_URL
    assert parsed.path == f"/stream/file/{CHAT_ID}/42/sample_video.mkv"

    qs = urllib.parse.parse_qs(parsed.query)
    assert "api_key" not in qs
    assert qs["type"] == ["movie"]
    assert qs["profile"] == ["kids"]
    assert len(qs["e"]) == 1 and len(qs["s"]) == 1
    exp = int(qs["e"][0])
    sig = qs["s"][0]
    assert re.fullmatch(r"[0-9a-f]{32}", sig)
    expected_sig = hmac.new(
        TEST_CF_SECRET.encode("utf-8"),
        f"/stream/file/{CHAT_ID}/42:{exp}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()[:32]
    assert sig == expected_sig

    now = int(time.time())
    assert now + 11 * 3600 <= exp <= now + 13 * 3600

    # TTL clamping: 0 -> 1h, 999 -> 168h, bool -> 24h
    for ttl_in, min_h, max_h in ((0, 0.5, 1.5), (-5, 0.5, 1.5), (999, 167, 169), (True, 23, 25)):
        s_url = catalog.sign_cf_stream_url(raw, ttl_hours=ttl_in)
        s_exp = int(urllib.parse.parse_qs(urllib.parse.urlsplit(s_url).query)["e"][0])
        assert now + min_h * 3600 <= s_exp <= now + max_h * 3600

    stream_url = f"{TEST_ORIGIN_URL}/stream/file/{CHAT_ID}/42/sample_video.mkv?api_key={TEST_API_KEY}"
    preview_url = f"{TEST_ORIGIN_URL}/preview/{CHAT_ID}/42?api_key={TEST_API_KEY}"
    items = [
        {
            "name": "TG 1080p",
            "title": "Sample\n1.0 GB",
            "url": stream_url,
            "behaviorHints": {"bingeGroup": "tg-1080p"},
        },
        {
            "name": "TG 1080p",
            "title": "Sample\n1.0 GB",
            "url": stream_url,
            "behaviorHints": {"bingeGroup": "tg-1080p"},
        },
        {"name": "Already [CF]", "title": "Single [CF]", "url": stream_url},
        {"name": "External", "externalUrl": "https://example.org/info"},
        {"name": "Preview", "url": preview_url},
    ]

    # Mode off -> unchanged
    Config.CF_STREAM_MODE = "off"
    assert catalog.apply_cf_stream_mode(items) is items

    # Mode cloudflare -> CF only, skips externalUrl & preview, no duplicate [CF] or URLs
    Config.CF_STREAM_MODE = "cloudflare"
    cf_only = catalog.apply_cf_stream_mode(items)
    urls = [x.get("url") for x in cf_only if "url" in x]
    assert len(urls) == len(set(urls))
    assert any(x.get("externalUrl") == "https://example.org/info" for x in cf_only)
    assert preview_url in urls
    assert stream_url not in urls
    cf_entry = next(x for x in cf_only if x.get("name") == "TG 1080p [CF]")
    assert cf_entry["title"] == "Sample\n[CF] 1.0 GB"
    assert cf_entry["behaviorHints"]["bingeGroup"] == "tg-1080p-cf"
    assert items[0]["behaviorHints"]["bingeGroup"] == "tg-1080p"  # original not mutated
    assert cf_entry["name"].count("[CF]") == 1
    assert cf_entry["title"].count("[CF]") == 1

    # Mode both -> CF + direct origin, no duplicate URLs
    Config.CF_STREAM_MODE = "both"
    both = catalog.apply_cf_stream_mode(items)
    both_urls = [x.get("url") for x in both if "url" in x]
    assert len(both_urls) == len(set(both_urls))
    assert stream_url in both_urls
    assert preview_url in both_urls
    assert any(u.startswith(TEST_CF_URL + "/stream/file/") for u in both_urls)
    assert any(x.get("behaviorHints", {}).get("bingeGroup") == "tg-1080p-cf" for x in both)
    assert any(x.get("behaviorHints", {}).get("bingeGroup") == "tg-1080p" for x in both)


# ---------------------------------------------------------------------------
# 5. addon.py + streaming.py + hls.py
# ---------------------------------------------------------------------------

def test_manifest_tvdb_prefix_gating(clean_state):
    for enable, key, expected in (
        (False, "", False),
        (False, TEST_TVDB_KEY, False),
        (True, "", False),
        (True, TEST_TVDB_KEY, True),
    ):
        Config.ENABLE_TVDB = enable
        Config.TVDB_API_KEY = key
        manifest = addon.get_manifest()
        resources = {r["name"]: r for r in manifest["resources"]}
        assert ("tvdb:" in resources["stream"]["idPrefixes"]) is expected
        assert ("tvdb:" in resources["subtitles"]["idPrefixes"]) is expected


def test_stream_and_subtitles_handlers_tvdb_and_cf_mode(clean_state, monkeypatch):
    Config.ENABLE_TVDB = True
    Config.TVDB_API_KEY = TEST_TVDB_KEY
    Config.CF_STREAM_MODE = "cloudflare"
    Config.CF_STREAM_URL = TEST_CF_URL
    Config.CF_STREAM_SECRET = TEST_CF_SECRET
    Config.API_KEY = TEST_API_KEY

    vid_tvdb = _make_msg(10, "Harbor.Signal.S01E01.1080p.mkv")
    sub_tvdb = _make_msg(11, "Harbor.Signal.S01E01.1080p.eng.srt", raw_bytes=b"1\n00:00:01,000 --> 00:00:02,000\nHi\n", mime_type="application/x-subrip")
    vid_imdb = _make_msg(20, "Cedar.Ridge.S01E02.720p.mkv")
    sub_imdb = _make_msg(21, "Cedar.Ridge.S01E02.720p.eng.srt", raw_bytes=b"1\n00:00:01,000 --> 00:00:02,000\nHello\n", mime_type="application/x-subrip")
    vid_tg = _make_msg(30, "Glass.Meridian.2024.1080p.mkv")
    vid_anime = _make_msg(40, "Northbound.Express.01.1080p.mkv")

    cache.channel_upsert_messages([vid_tvdb, sub_tvdb, vid_imdb, sub_imdb, vid_tg, vid_anime])
    for m in (vid_tvdb, sub_tvdb, vid_imdb, sub_imdb, vid_tg, vid_anime):
        cache.message_cache_set(m)

    # Note: cache.upload_tags_for_id only stores/matches imdb_id and kitsu/anilist/mal anime_id (not tvdb:).
    cache.upload_tag_set(
        CHAT_ID, 20, title="Cedar Ridge", media_type="series", imdb_id="tt2222222", season=1, episode=2
    )
    cache.upload_tag_set(
        CHAT_ID, 40, title="Northbound Express", media_type="series", anime_id="kitsu:777", season=1, episode=1
    )
    Config.ENABLE_ANIME_KITSU = True

    async def fake_tvdb_meta(tvdb_id, media_type="series"):
        if str(tvdb_id) == "65432":
            return {"name": "Cedar Ridge", "year": 2023, "imdb_id": "tt2222222", "alt_titles": []}
        if str(tvdb_id) == "54321":
            return {"name": "Harbor Signal", "year": 2022, "imdb_id": None, "alt_titles": []}
        return {}

    async def fake_get_message(msg_id, chat_id=None):
        return {10: vid_tvdb, 20: vid_imdb, 30: vid_tg, 40: vid_anime}.get(int(msg_id))

    async def fake_search_messages(query="", limit=100):
        if "harbor" in str(query).lower():
            return [vid_tvdb, sub_tvdb]
        return []

    monkeypatch.setattr(metadata, "get_tvdb_meta", fake_tvdb_meta)
    monkeypatch.setattr(tg_client.tg_client_manager, "get_message", fake_get_message)
    monkeypatch.setattr(tg_client.tg_client_manager, "search_messages", fake_search_messages)

    async def run():
        transport = httpx.ASGITransport(app=addon.app)
        async with httpx.AsyncClient(transport=transport, base_url=TEST_ORIGIN_URL) as client:
            for path in (
                f"/{TEST_API_KEY}/stream/movie/tgfile_{CHAT_ID}_30.json",
                f"/{TEST_API_KEY}/stream/series/tt2222222:1:2.json",
                f"/{TEST_API_KEY}/stream/series/kitsu:777:1.json",
                f"/{TEST_API_KEY}/stream/series/tvdb:54321:1:1.json",  # tvdb -> title search fallback
                f"/{TEST_API_KEY}/stream/series/tvdb:65432:1:2.json",  # tvdb -> imdb local tag fallback
            ):
                resp = await client.get(path)
                assert resp.status_code == 200, path
                streams = resp.json()["streams"]
                assert streams, f"Expected stream for {path}"
                assert all(s["url"].startswith(TEST_CF_URL + "/stream/") for s in streams), path
                assert all("api_key=" not in s["url"] for s in streams), path

            # Subtitles: tvdb title search fallback & tvdb -> imdb local tag fallback
            sub1 = await client.get(f"/{TEST_API_KEY}/subtitles/series/tvdb:54321:1:1.json")
            assert sub1.status_code == 200
            assert len(sub1.json()["subtitles"]) == 1

            sub2 = await client.get(f"/{TEST_API_KEY}/subtitles/series/tvdb:65432:1:2.json")
            assert sub2.status_code == 200
            assert len(sub2.json()["subtitles"]) == 1

            # Disabled TVDB returns empty
            Config.ENABLE_TVDB = False
            dis_s = await client.get(f"/{TEST_API_KEY}/stream/series/tvdb:54321:1:1.json")
            dis_sub = await client.get(f"/{TEST_API_KEY}/subtitles/series/tvdb:54321:1:1.json")
            assert dis_s.json()["streams"] == []
            assert dis_sub.json()["subtitles"] == []

    asyncio.run(run())


def test_cf_proxy_secret_origin_auth_end_to_end(clean_state, monkeypatch):
    Config.API_KEY = TEST_API_KEY
    Config.CF_STREAM_SECRET = TEST_CF_SECRET

    sample_msg = _make_msg(42, "sample_video.mkv", raw_bytes=b"0123456789ABCDEF" * 64)
    fake_tg = LocalFileTelegramClient([sample_msg])

    streaming._block_cache.clear()

    async def fake_get_fresh_message(msg_id, chat_id=None, force_refresh=False):
        return sample_msg if int(msg_id) == 42 else None

    async def fake_watch_log(*args, **kwargs):
        return None

    async def fake_get_hls_plan(chat_id, message_ids, local_base):
        return {
            "total_duration": 10.0,
            "total_size": 1024,
            "codecs": "avc1.64001f,mp4a.40.2",
            "audio_tracks": [
                {"index": 0, "language": "eng", "title": "English", "channels": 2, "default": True},
                {"index": 1, "language": "jpn", "title": "Alt", "channels": 2, "default": False},
            ],
            "subtitle_tracks": [
                {"index": 0, "language": "eng", "title": "English"},
            ],
            "parts": [{"segments": [(0.0, 5.0), (5.0, 10.0)]}],
        }

    monkeypatch.setattr(tg_client.tg_client_manager, "client", fake_tg)
    monkeypatch.setattr(tg_client.tg_client_manager, "get_fresh_message", fake_get_fresh_message)
    monkeypatch.setattr(tg_client.tg_client_manager, "send_watch_log", fake_watch_log)
    monkeypatch.setattr(hls, "is_available", lambda: True)
    monkeypatch.setattr(hls, "get_hls_plan", fake_get_hls_plan)
    monkeypatch.setattr(hls, "_ensure_hls_supported", lambda plan: None)

    seen_stream_returns = []
    seen_hls_returns = []
    orig_stream_check = streaming._check_api_key
    orig_hls_check = hls._check_api_key

    def wrapped_stream_check(req, api_key=""):
        ret = orig_stream_check(req, api_key)
        seen_stream_returns.append(ret)
        return ret

    def wrapped_hls_check(req, api_key=""):
        ret = orig_hls_check(req, api_key)
        seen_hls_returns.append(ret)
        return ret

    monkeypatch.setattr(streaming, "_check_api_key", wrapped_stream_check)
    monkeypatch.setattr(hls, "_check_api_key", wrapped_hls_check)

    async def run():
        transport = httpx.ASGITransport(app=addon.app)
        async with httpx.AsyncClient(transport=transport, base_url=TEST_ORIGIN_URL) as client:
            valid_hdr = {"X-CF-Proxy-Secret": TEST_CF_SECRET}
            bad_hdr = {"X-CF-Proxy-Secret": "wrong-secret-0123456789"}

            # 1) Valid X-CF-Proxy-Secret on /stream/file/ accepted and returns ""
            r_file = await client.get(
                f"/stream/file/{CHAT_ID}/42/sample_video.mkv",
                headers={**valid_hdr, "Range": "bytes=0-15"},
            )
            assert r_file.status_code in (200, 206)
            assert r_file.content.startswith(b"0123456789ABCDEF")
            assert seen_stream_returns == [""]

            # 2) Valid X-CF-Proxy-Secret on HLS master & playlist accepted, returns "", no API_KEY leak
            r_master = await client.get(f"/stream/hls/{CHAT_ID}/42/master.m3u8", headers=valid_hdr)
            assert r_master.status_code == 200
            assert TEST_API_KEY not in r_master.text
            assert "api_key=" not in r_master.text

            r_pl = await client.get(f"/stream/hls/{CHAT_ID}/42/playlist.m3u8", headers=valid_hdr)
            assert r_pl.status_code == 200
            assert TEST_API_KEY not in r_pl.text
            assert "api_key=" not in r_pl.text
            assert seen_hls_returns == ["", ""]

            # 3) Invalid X-CF-Proxy-Secret gets 403 when API_KEY missing
            assert (await client.get(f"/stream/file/{CHAT_ID}/42/sample_video.mkv", headers=bad_hdr)).status_code == 403
            assert (await client.get(f"/stream/hls/{CHAT_ID}/42/master.m3u8", headers=bad_hdr)).status_code == 403

            # 4) Short secret (<16 chars) rejected even when header matches
            Config.CF_STREAM_SECRET = "too-short"
            assert (
                await client.get(
                    f"/stream/file/{CHAT_ID}/42/sample_video.mkv",
                    headers={"X-CF-Proxy-Secret": "too-short"},
                )
            ).status_code == 403
            Config.CF_STREAM_SECRET = TEST_CF_SECRET

            # 5) Non-stream routes must NEVER accept X-CF-Proxy-Secret as API_KEY substitute
            assert (await client.get("/status", headers=valid_hdr)).status_code == 403
            assert (await client.get("/manifest.json", headers=valid_hdr)).status_code == 403
            assert (await client.get("/playlist.m3u", headers=valid_hdr)).status_code == 403

            r_cfg = await client.get("/configure", headers=valid_hdr)
            assert r_cfg.status_code == 200
            assert 'id="btnSave"' not in r_cfg.text  # still locked login/claim page
            assert ('id="loginForm"' in r_cfg.text or 'id="claimForm"' in r_cfg.text)

            # 6) Traversal path must not set cf_proxy_authed
            assert addon._is_cf_proxy_stream_path("/stream/file/../status") is False
            assert addon._is_cf_proxy_stream_path("/stream/file/a\\b") is False
            assert addon._is_cf_proxy_stream_path("/stream/file/a\x00b") is False

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 6. deployment/cloudflare/worker.js cross-language Node.js ESM smoke test
# ---------------------------------------------------------------------------

def test_cloudflare_worker_cross_language_smoke(clean_state):
    if not shutil.which("node"):
        pytest.skip("node binary not installed")

    Config.CF_STREAM_MODE = "cloudflare"
    Config.CF_STREAM_URL = TEST_CF_URL
    Config.CF_STREAM_SECRET = TEST_CF_SECRET
    Config.CF_STREAM_TTL_HOURS = 12

    signed_urls = {
        "file": catalog.sign_cf_stream_url(
            f"{TEST_ORIGIN_URL}/stream/file/{CHAT_ID}/42/sample_video.mkv?api_key={TEST_API_KEY}&type=movie&profile=kids"
        ),
        "split": catalog.sign_cf_stream_url(
            f"{TEST_ORIGIN_URL}/stream/split/{CHAT_ID}/42,43/sample_video.mkv?api_key={TEST_API_KEY}"
        ),
        "zip": catalog.sign_cf_stream_url(
            f"{TEST_ORIGIN_URL}/stream/zip/{CHAT_ID}/44/episode.mkv?api_key={TEST_API_KEY}"
        ),
        "subtitle": catalog.sign_cf_stream_url(
            f"{TEST_ORIGIN_URL}/stream/subtitle/{CHAT_ID}/45/track.srt?api_key={TEST_API_KEY}"
        ),
        "hls": catalog.sign_cf_stream_url(
            f"{TEST_ORIGIN_URL}/stream/hls/{CHAT_ID}/42/master.m3u8?api_key={TEST_API_KEY}&type=movie"
        ),
    }
    assert all(signed_urls.values())

    # Expired URL signed with the exact same algorithm
    exp_past = int(time.time()) - 60
    past_sig = hmac.new(
        TEST_CF_SECRET.encode("utf-8"),
        f"/stream/file/{CHAT_ID}/42:{exp_past}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()[:32]
    expired_url = f"{TEST_CF_URL}/stream/file/{CHAT_ID}/42/sample_video.mkv?e={exp_past}&s={past_sig}"

    # Wrong-prefix replay (signed for msg 42, requested on msg 43)
    parsed_file = urllib.parse.urlsplit(signed_urls["file"])
    wrong_prefix_url = f"{TEST_CF_URL}/stream/file/{CHAT_ID}/43/sample_video.mkv?{parsed_file.query}"

    # Tampered signature
    tampered_sig = ("0" if parsed_file.query[-1] != "0" else "1")
    tampered_url = f"{TEST_CF_URL}{parsed_file.path}?{parsed_file.query[:-1]}{tampered_sig}"

    worker_uri = (REPO_ROOT / "deployment" / "cloudflare" / "worker.js").as_uri()
    payload = json.dumps({
        "workerUri": worker_uri,
        "originUrl": TEST_ORIGIN_URL,
        "secret": TEST_CF_SECRET,
        "apiKey": TEST_API_KEY,
        "signed": signed_urls,
        "expired": expired_url,
        "wrongPrefix": wrong_prefix_url,
        "tampered": tampered_url,
        "cfUrl": TEST_CF_URL,
        "chatId": str(CHAT_ID),
    })

    js = r"""
import assert from "node:assert/strict";

const cfg = JSON.parse(process.argv[1]);
const { default: worker } = await import(cfg.workerUri);

const env = { ORIGIN_URL: cfg.originUrl, CF_STREAM_SECRET: cfg.secret };
const recorded = [];
let nextResponseFactory = (url, opts) =>
  new Response("ok-bytes", {
    status: 200,
    headers: { "content-type": "video/x-matroska", "content-length": "8" },
  });

globalThis.fetch = async (url, opts) => {
  recorded.push({ url, opts });
  return nextResponseFactory(url, opts);
};

// 1) All 5 Python-signed URLs accepted byte-for-byte
for (const [kind, signedUrl] of Object.entries(cfg.signed)) {
  recorded.length = 0;
  const resp = await worker.fetch(new Request(signedUrl, { headers: { Range: "bytes=0-15" } }), env);
  assert.equal(resp.status, 200, `${kind} should succeed`);
  assert.equal(resp.headers.get("cache-control"), "no-store");
  assert.equal(recorded.length, 1);
  const call = recorded[0];
  const u = new URL(call.url);
  assert.equal(u.origin, cfg.originUrl);
  assert.equal(u.searchParams.has("e"), false, `${kind} must strip e`);
  assert.equal(u.searchParams.has("s"), false, `${kind} must strip s`);
  assert.equal(u.searchParams.has("api_key"), false, `${kind} must strip api_key`);
  assert.equal(call.opts.headers.get("X-CF-Proxy-Secret"), cfg.secret);
  assert.equal(call.opts.headers.get("range"), "bytes=0-15");
  assert.equal(call.opts.cf.cacheTtl, 0);
  assert.equal(call.opts.cf.cacheEverything, false);
  if (kind === "file") {
    assert.equal(u.searchParams.get("type"), "movie");
    assert.equal(u.searchParams.get("profile"), "kids");
  }
}

// 2) Reject expired, tampered, wrong-prefix, forbidden paths, traversal, methods, unconfigured
assert.equal((await worker.fetch(new Request(cfg.expired), env)).status, 403);
assert.equal((await worker.fetch(new Request(cfg.tampered), env)).status, 403);
assert.equal((await worker.fetch(new Request(cfg.wrongPrefix), env)).status, 403);

for (const badPath of [
  "/manifest.json",
  "/status",
  "/configure",
  `/stream/other/${cfg.chatId}/42/file.mkv`,
  `/stream/file/${cfg.chatId}/42`,
]) {
  assert.equal((await worker.fetch(new Request(`${cfg.cfUrl}${badPath}`), env)).status, 403, badPath);
}

recorded.length = 0;
for (const traversal of [
  `/stream/file/${cfg.chatId}/42/%252e%252e/secret`,
  `/stream/file/${cfg.chatId}/42/a%5cb`,
  `/stream/file/${cfg.chatId}/42/a%00b`,
]) {
  assert.equal((await worker.fetch(new Request(`${cfg.cfUrl}${traversal}`), env)).status, 400, traversal);
}

for (const normRejected of [
  `/stream/file/${cfg.chatId}/42/%2e%2e/secret`,
  `/stream/file/${cfg.chatId}%2f99/42/x.mkv`,
]) {
  assert.equal((await worker.fetch(new Request(`${cfg.cfUrl}${normRejected}`), env)).status, 403, normRejected);
}
assert.equal(recorded.length, 0, "rejected traversal paths must never hit origin");

assert.equal((await worker.fetch(new Request(cfg.signed.file, { method: "OPTIONS" }), env)).status, 204);
assert.equal((await worker.fetch(new Request(cfg.signed.file, { method: "POST" }), env)).status, 405);
assert.equal(
  (await worker.fetch(new Request(cfg.signed.file), { ORIGIN_URL: cfg.originUrl, CF_STREAM_SECRET: "short" })).status,
  503
);

// 3) .m3u8 playlist rewriting (relative, same-origin, request-origin, URI="...", external, data:/skd:)
const hlsParsed = new URL(cfg.signed.hls);
const expVal = hlsParsed.searchParams.get("e");
const sigVal = hlsParsed.searchParams.get("s");
nextResponseFactory = () =>
  new Response(
    [
      "#EXTM3U",
      `#EXT-X-MEDIA:TYPE=AUDIO,URI="audio/1.m3u8?a=1&api_key=${cfg.apiKey}"`,
      `#EXT-X-KEY:METHOD=AES-128,URI="skd://key-id"`,
      `#EXT-X-MAP:URI="data:text/plain;base64,AAAA"`,
      `playlist.m3u8?a=0&api_key=${cfg.apiKey}`,
      `${cfg.originUrl}/stream/hls/${cfg.chatId}/42/seg/0/0.ts?api_key=${cfg.apiKey}&type=movie`,
      `${cfg.cfUrl}/stream/hls/${cfg.chatId}/42/seg/0/1.ts?e=1&s=old`,
      "https://external.example.net/seg/other.ts",
    ].join("\n"),
    {
      status: 200,
      headers: {
        "content-type": "application/vnd.apple.mpegurl",
        "content-length": "999",
      },
    }
  );

const hlsResp = await worker.fetch(new Request(cfg.signed.hls), env);
assert.equal(hlsResp.status, 200);
assert.equal(hlsResp.headers.get("content-length"), null);
assert.equal(hlsResp.headers.get("cache-control"), "no-store");
const body = await hlsResp.text();
assert.equal(body.includes(cfg.apiKey), false);
assert.equal(body.includes("api_key="), false);
assert.match(body, new RegExp(`URI="audio/1\\.m3u8\\?a=1&e=${expVal}&s=${sigVal}"`));
assert.match(body, /URI="skd:\/\/key-id"/);
assert.match(body, /URI="data:text\/plain;base64,AAAA"/);
assert.match(body, new RegExp(`playlist\\.m3u8\\?a=0&e=${expVal}&s=${sigVal}`));
assert.match(body, new RegExp(`${cfg.cfUrl.replace(/\./g, "\\.")}/stream/hls/${cfg.chatId}/42/seg/0/0\\.ts\\?type=movie&e=${expVal}&s=${sigVal}`));
assert.equal(body.includes(cfg.originUrl), false);
assert.match(body, new RegExp(`${cfg.cfUrl.replace(/\./g, "\\.")}/stream/hls/${cfg.chatId}/42/seg/0/1\\.ts\\?e=${expVal}&s=${sigVal}`));
assert.match(body, /https:\/\/external\.example\.net\/seg\/other\.ts/);

// HEAD on .m3u8 returns empty body
const headResp = await worker.fetch(new Request(cfg.signed.hls, { method: "HEAD" }), env);
assert.equal(headResp.status, 200);
assert.equal(await headResp.text(), "");

console.log("WORKER_SMOKE_OK");
"""
    res = subprocess.run(
        ["node", "--input-type=module", "-e", js, payload],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=True,
    )
    assert "WORKER_SMOKE_OK" in res.stdout


# ---------------------------------------------------------------------------
# 7. wizard.py (warnings, no_echo, blank-secret preservation, inline JS)
# ---------------------------------------------------------------------------

def test_wizard_warnings_no_echo_save_and_js(clean_state):
    # Warnings: TVDB selected without active credentials
    w_tvdb = wizard._build_config_warnings(
        {"META_PROVIDER": "tvdb", "ENABLE_TVDB": False, "TVDB_API_KEY": ""}
    )
    assert any("TVDB" in w["title"] for w in w_tvdb)

    w_tvdb_fb = wizard._build_config_warnings(
        {"META_FALLBACK_PROVIDER": "tvdb", "ENABLE_TVDB": True, "TVDB_API_KEY": ""}
    )
    assert any("TVDB" in w["title"] for w in w_tvdb_fb)

    w_tvdb_ok = wizard._build_config_warnings(
        {"META_PROVIDER": "tvdb", "ENABLE_TVDB": True, "TVDB_API_KEY": TEST_TVDB_KEY}
    )
    assert not any("TVDB" in w["title"] for w in w_tvdb_ok)
    assert TEST_TVDB_KEY not in json.dumps(w_tvdb_ok)

    # Warnings: CF incomplete
    w_cf_no_url = wizard._build_config_warnings(
        {"CF_STREAM_MODE": "cloudflare", "CF_STREAM_URL": "", "CF_STREAM_SECRET": TEST_CF_SECRET}
    )
    assert any("Cloudflare" in w["title"] for w in w_cf_no_url)
    assert TEST_CF_SECRET not in json.dumps(w_cf_no_url)

    w_cf_short = wizard._build_config_warnings(
        {"CF_STREAM_MODE": "both", "CF_STREAM_URL": TEST_CF_URL, "CF_STREAM_SECRET": "short-secret"}
    )
    assert any("Cloudflare" in w["title"] for w in w_cf_short)
    assert "short-secret" not in json.dumps(w_cf_short)

    w_cf_ok = wizard._build_config_warnings(
        {"CF_STREAM_MODE": "both", "CF_STREAM_URL": TEST_CF_URL, "CF_STREAM_SECRET": TEST_CF_SECRET}
    )
    assert not any("Cloudflare" in w["title"] for w in w_cf_ok)
    assert TEST_CF_SECRET not in json.dumps(w_cf_ok)
    assert TEST_CF_URL not in json.dumps(w_cf_ok)

    wizard_cf_secret = "cf-wizard-secret-xyz-9876"

    # Seed config file with secrets and wizard password
    base_saved = _base_valid_cfg(
        CONFIG_PASSWORD="owner-password-123",
        META_PROVIDER="tvdb",
        META_FALLBACK_PROVIDER="cinemeta",
        ENABLE_TVDB=True,
        TVDB_API_KEY=TEST_TVDB_KEY,
        TVDB_PIN=TEST_TVDB_PIN,
        CF_STREAM_MODE="both",
        CF_STREAM_URL=TEST_CF_URL,
        CF_STREAM_SECRET=wizard_cf_secret,
        CF_STREAM_TTL_HOURS=24,
    )
    assert config_store.save_file_config(base_saved) is True
    Config.apply_file_overrides()

    from fastapi import FastAPI
    app = FastAPI()
    app.include_router(wizard.router)
    tok = wizard._issue_session()

    async def run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=TEST_ORIGIN_URL) as client:
            headers = {"x-wizard-token": tok, "origin": TEST_ORIGIN_URL}

            # GET /configure HTML: no_echo=True -> secret values never echoed
            r_page = await client.get("/configure", headers=headers)
            assert r_page.status_code == 200
            html = r_page.text
            for secret_val in (TEST_TVDB_KEY, TEST_TVDB_PIN, wizard_cf_secret):
                assert secret_val not in html
            for key in ("TVDB_API_KEY", "TVDB_PIN", "CF_STREAM_SECRET"):
                m = re.search(rf'<input[^>]*id="f_{key}"[^>]*>', html)
                assert m is not None, f"missing input for {key}"
                tag = m.group(0)
                assert 'value=""' in tag
                assert 'data-had-value="0"' in tag
                assert "Saved — leave blank to keep current" in tag

            # Inline <script> blocks pass node --check
            if shutil.which("node"):
                scripts = _extract_inline_scripts(html)
                assert scripts
                for idx, sc in enumerate(scripts):
                    chk = subprocess.run(
                        ["node", "--check"],
                        input=sc,
                        text=True,
                        capture_output=True,
                    )
                    assert chk.returncode == 0, f"script {idx} failed node --check: {chk.stderr}"

            # POST /configure/save with blank secrets preserves existing values in config.json
            save_payload = _base_valid_cfg(
                META_PROVIDER="tvdb",
                META_FALLBACK_PROVIDER="cinemeta",
                ENABLE_TVDB=True,
                TVDB_API_KEY="",
                TVDB_PIN="",
                CF_STREAM_MODE="both",
                CF_STREAM_URL=TEST_CF_URL,
                CF_STREAM_SECRET="",
                CF_STREAM_TTL_HOURS=36,
            )
            r_save = await client.post("/configure/save", json=save_payload, headers=headers)
            assert r_save.status_code == 200, r_save.text
            assert r_save.json()["ok"] is True

            reloaded = config_store.load_file_config()
            assert reloaded["TVDB_API_KEY"] == TEST_TVDB_KEY
            assert reloaded["TVDB_PIN"] == TEST_TVDB_PIN
            assert reloaded["CF_STREAM_SECRET"] == wizard_cf_secret
            assert reloaded["CF_STREAM_TTL_HOURS"] == 36
            assert Config.TVDB_API_KEY == TEST_TVDB_KEY
            assert Config.TVDB_PIN == TEST_TVDB_PIN
            assert Config.CF_STREAM_SECRET == wizard_cf_secret

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 8. Deployment manifests (app.json, render.yaml, docker-compose.yml)
# ---------------------------------------------------------------------------

def _load_yaml_file(path: Path) -> dict:
    try:
        import yaml  # type: ignore
        return yaml.safe_load(path.read_text(encoding="utf-8"))
    except ImportError:
        if not shutil.which("ruby"):
            pytest.skip("Neither PyYAML nor ruby available to parse YAML")
        res = subprocess.run(
            ["ruby", "-ryaml", "-rjson", "-e", "puts JSON.generate(YAML.load_file(ARGV[0]))", str(path)],
            capture_output=True,
            text=True,
            check=True,
        )
        return json.loads(res.stdout)


def test_deployment_manifests_contain_all_nine_keys_with_safe_defaults():
    app_json = json.loads((REPO_ROOT / "app.json").read_text(encoding="utf-8"))
    env_defs = app_json["env"]
    for key in NINE_NEW_KEYS:
        assert key in env_defs, f"app.json missing {key}"
        assert env_defs[key].get("required") is False
    assert env_defs["META_PROVIDER"]["value"] == "auto"
    assert env_defs["META_FALLBACK_PROVIDER"]["value"] == "cinemeta"
    assert env_defs["ENABLE_TVDB"]["value"] == "false"
    assert env_defs["CF_STREAM_MODE"]["value"] == "off"
    assert env_defs["CF_STREAM_TTL_HOURS"]["value"] == "24"
    for secret_key in ("TVDB_API_KEY", "TVDB_PIN", "CF_STREAM_SECRET", "CF_STREAM_URL"):
        assert not env_defs[secret_key].get("value")

    render_data = _load_yaml_file(REPO_ROOT / "render.yaml")
    render_env = {entry["key"]: entry for entry in render_data["services"][0]["envVars"]}
    for key in NINE_NEW_KEYS:
        assert key in render_env, f"render.yaml missing {key}"
    assert render_env["META_PROVIDER"]["value"] == "auto"
    assert render_env["META_FALLBACK_PROVIDER"]["value"] == "cinemeta"
    assert render_env["ENABLE_TVDB"]["value"] == "false"
    assert render_env["CF_STREAM_MODE"]["value"] == "off"
    assert render_env["CF_STREAM_URL"]["value"] == ""
    assert render_env["CF_STREAM_TTL_HOURS"]["value"] == "24"
    for secret_key in ("TVDB_API_KEY", "TVDB_PIN", "CF_STREAM_SECRET"):
        assert render_env[secret_key].get("sync") is False
        assert "value" not in render_env[secret_key]

    compose_data = _load_yaml_file(REPO_ROOT / "docker-compose.yml")
    service = next(iter(compose_data["services"].values()))
    env_map = {}
    for entry in service["environment"]:
        k, v = entry.split("=", 1)
        env_map[k] = v
    for key in NINE_NEW_KEYS:
        assert key in env_map, f"docker-compose.yml missing {key}"
    assert env_map["META_PROVIDER"] == "${META_PROVIDER:-auto}"
    assert env_map["META_FALLBACK_PROVIDER"] == "${META_FALLBACK_PROVIDER:-cinemeta}"
    assert env_map["ENABLE_TVDB"] == "${ENABLE_TVDB:-false}"
    assert env_map["TVDB_API_KEY"] == "${TVDB_API_KEY:-}"
    assert env_map["TVDB_PIN"] == "${TVDB_PIN:-}"
    assert env_map["CF_STREAM_MODE"] == "${CF_STREAM_MODE:-off}"
    assert env_map["CF_STREAM_URL"] == "${CF_STREAM_URL:-}"
    assert env_map["CF_STREAM_SECRET"] == "${CF_STREAM_SECRET:-}"
    assert env_map["CF_STREAM_TTL_HOURS"] == "${CF_STREAM_TTL_HOURS:-24}"
