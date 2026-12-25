"""Comprehensive offline tests for anime metadata, episode remapping, subtitle encoding,
bandwidth tracking/caps, family watch profiles, player enhancements, wizard tools, and CI workflow.
"""

import asyncio
import datetime
import json
import os
import re
import shutil
import sqlite3
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from starlette.exceptions import HTTPException as StarletteHTTPException

import addon
import cache
import catalog
import config as config_mod
import config_store
import hls
import metadata
import search_utils
import streaming
import tg_client
import utils
import wizard
from config import Config
from tests.conftest import FakeMessage, LocalFileTelegramClient

REPO_ROOT = Path(__file__).resolve().parent.parent
CHAT_ID = -1009876543210


# ---------------------------------------------------------------------------
# Helpers & fixtures
# ---------------------------------------------------------------------------


def _msg_with_date(
    msg_id: int,
    chat_id: int,
    file_name: str,
    ts: float = 1735689600.0,
    caption: str = "",
    raw_bytes: bytes = b"x" * 1024,
    kind: str = "document",
    mime_type: str = "video/x-matroska",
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


class _SpyTGClient:
    """Tracks Telegram RPC calls to assert zero-RPC local paths."""

    def __init__(self, messages=None):
        self.messages = {m.id: m for m in (messages or [])}
        self.search_calls = 0
        self.get_messages_calls = 0
        self.history_calls = 0

    async def search_messages(self, chat_id, query="", limit=100):
        self.search_calls += 1
        q = (query or "").lower()
        out = []
        for m in self.messages.values():
            fn = utils.get_message_filename(m).lower()
            cap = (m.caption or "").lower()
            if not q or q in fn or q in cap:
                out.append(m)
        return out[:limit]

    async def get_messages(self, chat_id, message_ids):
        self.get_messages_calls += 1
        ids = message_ids if isinstance(message_ids, list) else [message_ids]
        return [self.messages[i] for i in ids if i in self.messages]

    async def get_chat_history(self, chat_id, limit=50, offset_id=0):
        self.history_calls += 1
        for mid in sorted(self.messages.keys(), reverse=True):
            if offset_id and mid >= offset_id:
                continue
            yield self.messages[mid]


def _make_mgr(spy, monkeypatch, channel_ids=None, **cfg_overrides):
    ch_ids = list(channel_ids) if channel_ids is not None else [CHAT_ID]
    monkeypatch.setattr(Config, "TELEGRAM_CHANNEL_ID", ",".join(str(c) for c in ch_ids))
    monkeypatch.setattr(Config, "TG_MIN_RPC_GAP", 0.0)
    monkeypatch.setattr(Config, "API_ID", 12345)
    monkeypatch.setattr(Config, "API_HASH", "0123456789abcdef")
    monkeypatch.setattr(Config, "USER_SESSION_STRING", "fake_session_string")
    for k, v in cfg_overrides.items():
        monkeypatch.setattr(Config, k, v)
    mgr = tg_client.TelegramClientManager()
    mgr.client = spy
    mgr.is_running = True
    mgr._resolved_chat_ids = {c for c in ch_ids if isinstance(c, int)}
    mgr._last_sync_at = time.time()
    mgr._flood_wait_until = 0.0
    mgr._flood_wait_mono = 0.0
    mgr._transient_backoff_mono = 0.0
    mgr._cooldown_reason = ""
    mgr._flood_streak = 0
    mgr._fatal_error = None
    return mgr


def _wire_mgr(mgr, monkeypatch):
    for mod in (addon, catalog, tg_client, streaming, hls):
        if hasattr(mod, "tg_client_manager"):
            monkeypatch.setattr(mod, "tg_client_manager", mgr)


@pytest.fixture
def isolated_env(tmp_path, isolated_cache, monkeypatch):
    """Isolate SQLite cache, config_store, metadata caches, streaming caches, and wizard sessions."""
    data_dir = tmp_path / "data"
    cfg_file = data_dir / "config.json"
    monkeypatch.setattr(config_store, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(config_store, "CONFIG_FILE", str(cfg_file))

    for env_key in (
        "CONFIG_PASSWORD", "API_ID", "API_HASH", "API_KEY", "BOT_TOKEN",
        "USER_SESSION_STRING", "TELEGRAM_CHANNEL_ID", "SETUP_TOKEN",
        "ENABLE_ANIME_KITSU", "PREFERRED_SUB_LANG",
        "MONTHLY_BANDWIDTH_WARN_GB", "MONTHLY_BANDWIDTH_CAP_GB",
    ):
        monkeypatch.delenv(env_key, raising=False)

    monkeypatch.setattr(Config, "DISABLE_WIZARD", False)
    monkeypatch.setattr(Config, "CONFIG_PASSWORD", "")
    monkeypatch.setattr(Config, "API_KEY", "")
    monkeypatch.setattr(Config, "ADDON_URL", "http://test")
    monkeypatch.setattr(Config, "ENABLE_ANIME_KITSU", False)
    monkeypatch.setattr(Config, "PREFERRED_SUB_LANG", "")
    monkeypatch.setattr(Config, "MONTHLY_BANDWIDTH_WARN_GB", 0.0)
    monkeypatch.setattr(Config, "MONTHLY_BANDWIDTH_CAP_GB", 0.0)
    monkeypatch.setattr(Config, "TRUST_PROXY_HEADERS", False)

    # Reset caches & cooldowns
    metadata._l1_cache.clear()
    for p in metadata._ALL_PROVIDERS:
        metadata._provider_last_call[p] = 0.0
        metadata._provider_cooldown_until[p] = 0.0
        metadata._provider_cooldown_kind[p] = ""
        metadata._provider_consec_errors[p] = 0
    for k in list(metadata._stats.keys()):
        metadata._stats[k] = 0

    streaming._sub_cache.clear()
    streaming._sub_enc_cache.clear()
    streaming._block_cache.clear()
    hls._seg_cache.clear()
    hls._seg_cache_bytes = 0
    hls._inflight.clear()
    hls._plan_inflight.clear()
    with cache._bw_lock:
        cache._pending_bw_bytes.clear()
        cache._last_bw_flush_mono = 0.0

    wizard._sessions.clear()
    if hasattr(wizard, "_failed_logins"):
        wizard._failed_logins.clear()
    if hasattr(wizard, "_global_failed_logins"):
        wizard._global_failed_logins.clear()
    if hasattr(wizard, "_login_attempts"):
        wizard._login_attempts.clear()
    wizard._logged_setup_token_id = None

    yield tmp_path, data_dir, cfg_file

    with cache._bw_lock:
        cache._pending_bw_bytes.clear()
        cache._last_bw_flush_mono = 0.0
    streaming._sub_cache.clear()
    streaming._sub_enc_cache.clear()
    streaming._block_cache.clear()
    metadata._l1_cache.clear()
    wizard._sessions.clear()
    if hasattr(wizard, "_failed_logins"):
        wizard._failed_logins.clear()
    if hasattr(wizard, "_global_failed_logins"):
        wizard._global_failed_logins.clear()
    wizard._logged_setup_token_id = None


def _make_full_app():
    app = FastAPI()
    app.add_exception_handler(StarletteHTTPException, addon.http_exception_handler)
    app.include_router(streaming.router)
    app.include_router(hls.router)
    app.include_router(wizard.router)
    return app


def _extract_inline_scripts(html_text: str) -> list[str]:
    scripts = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", html_text, flags=re.S | re.I)
    return [s for s in scripts if s.strip()]


def _assert_js_syntax_valid(js_code: str, tmp_path: Path, name: str = "inline.js"):
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node binary required for inline JS syntax check")
    script_file = tmp_path / name
    script_file.write_text(js_code, encoding="utf-8")
    res = subprocess.run([node_bin, "--check", str(script_file)], capture_output=True, text=True, timeout=15)
    assert res.returncode == 0, f"node --check failed on {name}:\n{res.stderr}"


# ---------------------------------------------------------------------------
# 1. config.py & config_store.py
# ---------------------------------------------------------------------------


def test_config_and_config_store_new_settings_bounds_export_import(isolated_env):
    assert config_mod._env_bool("NON_EXISTENT_ANIME_FLAG_XYZ", "false") is False
    assert config_mod._normalize_lang_code("en") == "en"
    assert config_mod._normalize_lang_code("jpn") == "jpn"
    assert config_mod._normalize_lang_code(" HI ") == "hi"
    assert config_mod._normalize_lang_code("english") == ""
    assert config_mod._normalize_lang_code("12") == ""
    assert config_mod._normalize_lang_code(123) == ""

    new_keys = (
        "ENABLE_ANIME_KITSU",
        "PREFERRED_SUB_LANG",
        "MONTHLY_BANDWIDTH_WARN_GB",
        "MONTHLY_BANDWIDTH_CAP_GB",
    )
    for k in new_keys:
        assert k in config_store.WIZARD_KEYS
        assert k in config_store.EXPORTABLE_KEYS

    # Default value of ENABLE_ANIME_KITSU is False (checked on isolated_env baseline)
    assert Config.ENABLE_ANIME_KITSU is False

    # sanitize_file_config keeps valid values and drops invalid ones
    sanitized = config_store.sanitize_file_config({
        "ENABLE_ANIME_KITSU": True,
        "PREFERRED_SUB_LANG": "hin",
        "MONTHLY_BANDWIDTH_WARN_GB": 50.5,
        "MONTHLY_BANDWIDTH_CAP_GB": 100.0,
    })
    assert sanitized["ENABLE_ANIME_KITSU"] is True
    assert sanitized["PREFERRED_SUB_LANG"] == "hin"
    assert sanitized["MONTHLY_BANDWIDTH_WARN_GB"] == pytest.approx(50.5)
    assert sanitized["MONTHLY_BANDWIDTH_CAP_GB"] == pytest.approx(100.0)

    dropped = config_store.sanitize_file_config({
        "PREFERRED_SUB_LANG": "INVALID_LANG",
    })
    assert "PREFERRED_SUB_LANG" not in dropped

    # validate_config_dict accepts valid and rejects invalid lang/bounds
    base_cfg = {
        "API_ID": 12345,
        "API_HASH": "0123456789abcdef",
        "BOT_TOKEN": "123456:ABCDEF_valid_token",
        "TELEGRAM_CHANNEL_ID": "-1001234567890",
    }
    assert config_store.validate_config_dict({
        **base_cfg,
        "PREFERRED_SUB_LANG": "eng",
        "MONTHLY_BANDWIDTH_WARN_GB": 10.0,
        "MONTHLY_BANDWIDTH_CAP_GB": 25.0,
    }) == []
    errs = config_store.validate_config_dict({
        **base_cfg,
        "PREFERRED_SUB_LANG": "EN",
        "MONTHLY_BANDWIDTH_WARN_GB": -1.0,
        "MONTHLY_BANDWIDTH_CAP_GB": 100_001.0,
    })
    assert any("PREFERRED_SUB_LANG" in e for e in errs)
    assert any("MONTHLY_BANDWIDTH_WARN_GB" in e for e in errs)
    assert any("MONTHLY_BANDWIDTH_CAP_GB" in e for e in errs)

    # export_tuning_settings & validate_import_settings round-trip
    Config.ENABLE_ANIME_KITSU = True
    Config.PREFERRED_SUB_LANG = "jpn"
    Config.MONTHLY_BANDWIDTH_WARN_GB = 20.0
    Config.MONTHLY_BANDWIDTH_CAP_GB = 80.0
    exported = config_store.export_tuning_settings()
    assert exported["ENABLE_ANIME_KITSU"] is True
    assert exported["PREFERRED_SUB_LANG"] == "jpn"
    assert exported["MONTHLY_BANDWIDTH_WARN_GB"] == pytest.approx(20.0)
    assert exported["MONTHLY_BANDWIDTH_CAP_GB"] == pytest.approx(80.0)

    clean, imp_errs = config_store.validate_import_settings(exported)
    assert imp_errs == {}
    assert clean["ENABLE_ANIME_KITSU"] is True
    assert clean["PREFERRED_SUB_LANG"] == "jpn"
    assert clean["MONTHLY_BANDWIDTH_WARN_GB"] == pytest.approx(20.0)
    assert clean["MONTHLY_BANDWIDTH_CAP_GB"] == pytest.approx(80.0)

    bad_clean, bad_errs = config_store.validate_import_settings({
        "PREFERRED_SUB_LANG": "english",
        "MONTHLY_BANDWIDTH_WARN_GB": -0.5,
        "MONTHLY_BANDWIDTH_CAP_GB": 150_000.0,
    })
    assert "PREFERRED_SUB_LANG" in bad_errs
    assert "MONTHLY_BANDWIDTH_WARN_GB" in bad_errs
    assert "MONTHLY_BANDWIDTH_CAP_GB" in bad_errs
    assert "PREFERRED_SUB_LANG" not in bad_clean


# ---------------------------------------------------------------------------
# 2. cache.py schema v4 migration, media_overrides, episode_map, backup v1
# ---------------------------------------------------------------------------


def test_cache_schema_v4_migration_from_v3(tmp_path):
    db_file = tmp_path / "legacy_v3.db"
    raw = sqlite3.connect(str(db_file))
    raw.executescript("""
        PRAGMA user_version = 3;
        CREATE TABLE kv_cache (ns TEXT NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL, expires REAL NOT NULL DEFAULT 0, PRIMARY KEY (ns, key));
        CREATE TABLE channel_messages (
            chat_id TEXT NOT NULL, msg_id INTEGER NOT NULL, kind TEXT, file_name TEXT,
            file_size INTEGER, mime_type TEXT, caption TEXT, date REAL, norm_text TEXT,
            file_unique_id TEXT DEFAULT '', PRIMARY KEY (chat_id, msg_id)
        );
        CREATE TABLE watch_sessions (
            file_key TEXT PRIMARY KEY, meta_id TEXT, display_name TEXT, poster TEXT, kind TEXT,
            show_meta_id TEXT, show_name TEXT, show_poster TEXT, total_bytes INTEGER,
            max_pos INTEGER, last_pos INTEGER, play_count INTEGER, started_at REAL,
            last_seen REAL, completed INTEGER, seek_count INTEGER NOT NULL DEFAULT 0,
            bytes_sent INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE show_map (chat_id TEXT NOT NULL, msg_id INTEGER NOT NULL, show_meta_id TEXT NOT NULL, show_name TEXT, updated_at REAL, PRIMARY KEY (chat_id, msg_id));
        CREATE TABLE media_overrides (
            match_key TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '', imdb_id TEXT NOT NULL DEFAULT '',
            year INTEGER, media_type TEXT NOT NULL DEFAULT '', notes TEXT NOT NULL DEFAULT '',
            updated_at REAL NOT NULL DEFAULT 0
        );
        CREATE TABLE channel_cursors (chat_id TEXT PRIMARY KEY, last_msg_id INTEGER NOT NULL DEFAULT 0, last_event_at REAL NOT NULL DEFAULT 0, last_sync_at REAL NOT NULL DEFAULT 0, indexed_count INTEGER NOT NULL DEFAULT 0);
        INSERT INTO media_overrides (match_key, title, imdb_id, year, media_type, notes, updated_at)
        VALUES ('legacy video', 'Legacy Video', 'tt1234567', 2020, 'movie', 'kept', 100.0);
        INSERT INTO watch_sessions (file_key, meta_id, display_name, kind, total_bytes, max_pos, last_pos, play_count, started_at, last_seen, completed)
        VALUES ('legacy_key_1', 'tgfile_1_1', 'Legacy Video.mkv', 'movie', 1000, 300, 300, 1, 10.0, 20.0, 0);
    """)
    raw.commit()
    raw.close()

    cache.close()
    cache.init(str(db_file))
    try:
        ver_row = cache.conn.execute("PRAGMA user_version").fetchone()
        assert int(ver_row[0]) == 5
        ov_cols = {r[1] for r in cache.conn.execute("PRAGMA table_info(media_overrides)").fetchall()}
        assert {"poster_url", "description", "episode_map", "anime_id"}.issubset(ov_cols)
        ws_cols = {r[1] for r in cache.conn.execute("PRAGMA table_info(watch_sessions)").fetchall()}
        assert "profile" in ws_cols
        bw_table = cache.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='bandwidth_monthly'"
        ).fetchone()
        assert bw_table is not None

        # Existing rows preserved with empty defaults for new columns
        ov = cache.override_get("legacy video")
        assert ov is not None and ov["title"] == "Legacy Video"
        assert ov["poster_url"] == "" and ov["description"] == "" and ov["episode_map"] == "" and ov["anime_id"] == ""
        items = cache.get_continue_watching("movie", 10, profile="")
        assert len(items) == 1 and items[0]["display_name"] == "Legacy Video.mkv"
    finally:
        cache.close()


def test_cache_overrides_validation_episode_map_anime_lookup_and_backup(isolated_env):
    # Reject invalid poster_url schemes and unsafe values
    for bad_url in (
        "http://example.com/poster.jpg",
        "javascript:alert(1)",
        "https://example.com/has space.jpg",
        "https://example.com/bad\\path.jpg",
        "https://example.com/" + "a" * 500,
    ):
        with pytest.raises(ValueError):
            cache.override_set("bad poster", poster_url=bad_url)

    # Reject invalid anime_id
    for bad_aid in ("imdb:123", "kitsu:abc", "kitsu:", "anilist:-5"):
        with pytest.raises(ValueError):
            cache.override_set("bad anime", anime_id=bad_aid)

    # Episode map validation
    canon, err = cache.validate_episode_map({"2:1": "1:14", "2:2-4": "1:15-17", "3*": "abs:+24"})
    assert err == ""
    assert json.loads(canon) == {"2:1": "1:14", "2:2-4": "1:15-17", "3*": "abs:+24"}

    for bad_map in (
        "{not json",
        ["list"],
        {"2:1": 14},
        {"2:1-4": "1:14-15"},  # span mismatch
        {"2*": "offset24"},
        {"02:01": "1:14", "2:1": "1:15"},  # duplicate normalized key
        {"bad": "1:1"},
    ):
        _, bad_err = cache.validate_episode_map(bad_map)
        assert bad_err

    # Valid override with all new fields
    saved = cache.override_set(
        "Demo Anime",
        title="Demo Anime",
        media_type="series",
        year=2025,
        poster_url="https://images.example/demo_anime.jpg",
        description="Line 1\x07Line 2",
        anime_id="Kitsu:42",
        episode_map={
            "2:1": "1:14",
            "2:1-9": "1:14-22",
            "2:3-5": "1:103-105",
            "2*": "abs:+24",
        },
    )
    assert saved["anime_id"] == "kitsu:42"
    assert saved["poster_url"] == "https://images.example/demo_anime.jpg"
    assert "\x07" not in saved["description"]

    # resolve_override_episode precedence: exact > narrowest range > broader range > season offset > unmapped
    assert cache.resolve_override_episode(saved, 2, 1) == {
        "target_season": 1, "target_episode": 14, "target_abs": None, "mapped": True,
    }
    assert cache.resolve_override_episode(saved, 2, 4) == {
        "target_season": 1, "target_episode": 104, "target_abs": None, "mapped": True,
    }
    assert cache.resolve_override_episode(saved, 2, 8) == {
        "target_season": 1, "target_episode": 21, "target_abs": None, "mapped": True,
    }
    assert cache.resolve_override_episode(saved, 2, 12) == {
        "target_season": None, "target_episode": None, "target_abs": 36, "mapped": True,
    }
    assert cache.resolve_override_episode(saved, 3, 1) == {
        "target_season": None, "target_episode": None, "target_abs": None, "mapped": False,
    }

    # override_list_for_anime
    matches = cache.override_list_for_anime("KITSU:42")
    assert len(matches) == 1 and matches[0]["match_key"] == "demo anime"
    assert cache.override_list_for_anime("invalid:42") == []
    assert cache.override_list_for_anime("kitsu:999") == []

    # Record profile watch session & round-trip v1 backup/restore
    cache.record_watch(
        file_key="movie_key_1",
        meta_id="tgfile_1_10",
        display_name="My Video.mp4",
        kind="movie",
        total_bytes=1000,
        position=400,
        chat_id=CHAT_ID,
        msg_id=10,
        profile="alice",
    )
    backup = cache.export_user_data()
    assert backup["version"] == 1
    ov_b = next(o for o in backup["media_overrides"] if o["match_key"] == "demo anime")
    assert ov_b["poster_url"] == "https://images.example/demo_anime.jpg"
    assert ov_b["anime_id"] == "kitsu:42"
    assert ov_b["description"] == "Line 1Line 2"
    assert json.loads(ov_b["episode_map"])["2:1"] == "1:14"
    ws_b = next(w for w in backup["watch_sessions"] if w["profile"] == "alice")
    assert ws_b["file_key"] == "p:alice:movie_key_1"

    # Clear tables and restore
    with cache._db_lock:
        cache.conn.execute("DELETE FROM media_overrides")
        cache.conn.execute("DELETE FROM watch_sessions")
        cache.conn.commit()
    cache._overrides_cache = None
    assert cache.override_list_for_anime("kitsu:42") == []
    assert cache.get_continue_watching("movie", 10, profile="alice") == []

    res = cache.import_user_data(backup)
    assert res["imported_overrides"] == 1
    assert res["imported_watch_sessions"] == 1
    restored_ov = cache.override_list_for_anime("kitsu:42")[0]
    assert restored_ov["poster_url"] == "https://images.example/demo_anime.jpg"
    assert restored_ov["description"] == "Line 1Line 2"
    assert json.loads(restored_ov["episode_map"])["2*"] == "abs:+24"
    alice_cw = cache.get_continue_watching("movie", 10, profile="alice")
    assert len(alice_cw) == 1 and alice_cw[0]["profile"] == "alice"


# ---------------------------------------------------------------------------
# 3. utils.py & search_utils.py
# ---------------------------------------------------------------------------


def test_utils_anime_noise_abs_episode_sub_lang_and_direct_play():
    # strip_anime_noise
    assert utils.strip_anime_noise("[SubGroup] Demo Anime - 01 [1080p] [A1B2C3D4].mkv") == "Demo Anime - 01 [1080p].mkv"
    assert utils.strip_anime_noise("[GroupA][GroupB] Sample Series - 12 (deadbeef).mp4") == "Sample Series - 12.mp4"
    assert utils.strip_anime_noise("[01] Demo Anime.mkv") == "[01] Demo Anime.mkv"
    assert utils.strip_anime_noise("[1/2] Demo Movie.mkv") == "[1/2] Demo Movie.mkv"
    assert utils.strip_anime_noise("(1/2) Demo Movie.mkv") == "(1/2) Demo Movie.mkv"
    assert utils.strip_anime_noise("[S01E01] Demo Anime [1234ABCD].mkv") == "[S01E01] Demo Anime.mkv"

    # parse_absolute_episode: accepted forms
    assert utils.parse_absolute_episode("[Group] Demo Anime - 25 [1080p] [A1B2C3D4].mkv") == 25
    assert utils.parse_absolute_episode("[Group] Demo Anime - 025v2 [720p].mkv") == 25
    assert utils.parse_absolute_episode("Demo Anime Ep 25 1080p.mkv") == 25
    assert utils.parse_absolute_episode("[01] Demo Anime 1080p.mkv") == 1
    assert utils.parse_absolute_episode("Demo Anime #07.mkv") == 7

    # parse_absolute_episode: rejected forms
    assert utils.parse_absolute_episode("Demo Film 2024 1080p x265 10bit AAC2.0.mkv") is None
    assert utils.parse_absolute_episode("Demo Film 1999 720p.mkv") is None
    assert utils.parse_absolute_episode("Demo Film 2160p x264 DDP5.1.mkv") is None
    assert utils.parse_absolute_episode("Demo Film Part 1 (1/2).mkv") is None
    assert utils.parse_absolute_episode("Demo Film 1080p.mkv.001") is None
    assert utils.parse_absolute_episode("Demo Film S01E05 1080p.mkv") is None

    # normalize_subtitle_lang
    assert utils.normalize_subtitle_lang("en") == "eng"
    assert utils.normalize_subtitle_lang("eng") == "eng"
    assert utils.normalize_subtitle_lang("English") == "eng"
    assert utils.normalize_subtitle_lang("hi") == "hin"
    assert utils.normalize_subtitle_lang("Hindi") == "hin"
    assert utils.normalize_subtitle_lang("ja") == "jpn"
    assert utils.normalize_subtitle_lang("pt-BR") == "por"
    assert utils.normalize_subtitle_lang("en.forced") == "eng"
    assert utils.normalize_subtitle_lang("xyzzy") == "xyz"
    assert utils.normalize_subtitle_lang("") == ""

    # is_direct_play_friendly
    assert utils.is_direct_play_friendly("h264", "aac", hdr=False) == (True, "Direct-Play")
    assert utils.is_direct_play_friendly("avc1", "ac3", hdr=False) == (True, "Direct-Play")
    assert utils.is_direct_play_friendly("x264", "mp3", hdr=False) == (True, "Direct-Play")
    assert utils.is_direct_play_friendly("hevc", "aac", hdr=False) == (False, "Modern Player")
    assert utils.is_direct_play_friendly("av1", "aac", hdr=False) == (False, "Modern Player")
    assert utils.is_direct_play_friendly("vp9", "aac", hdr=False) == (False, "Modern Player")
    assert utils.is_direct_play_friendly("h264", "truehd", hdr=False) == (False, "Modern Player")
    assert utils.is_direct_play_friendly("h264", "dts-hd", hdr=False) == (False, "Modern Player")
    assert utils.is_direct_play_friendly("h264", "aac", hdr=True) == (False, "Modern Player")
    assert utils.is_direct_play_friendly("", "", hdr=False) == (True, "")


def test_video_matcher_alt_titles_and_abs_episode():
    matcher = search_utils.VideoMatcher(score_threshold=55)

    score_alt_abs = matcher.calculate_match_score(
        filename="[Group] Mirai Monogatari - 25v2 [1080p] [A1B2C3D4].mkv",
        caption="",
        title="Demo Anime",
        season=2,
        episode=1,
        alt_titles=["Mirai Monogatari"],
        abs_episode=25,
    )
    assert score_alt_abs >= 80

    # Wrong absolute episode must return 0
    score_wrong_abs = matcher.calculate_match_score(
        filename="[Group] Mirai Monogatari - 26 [1080p] [A1B2C3D4].mkv",
        caption="",
        title="Demo Anime",
        season=2,
        episode=1,
        alt_titles=["Mirai Monogatari"],
        abs_episode=25,
    )
    assert score_wrong_abs == 0

    # Matching with abs_episode only (season=None, episode=None)
    score_abs_only = matcher.calculate_match_score(
        filename="[Group] Demo Anime - 12 [720p].mkv",
        caption="",
        title="Demo Anime",
        abs_episode=12,
    )
    assert score_abs_only >= 80


# ---------------------------------------------------------------------------
# 4. metadata.py
# ---------------------------------------------------------------------------


def test_metadata_parse_anime_id():
    assert metadata.parse_anime_id("kitsu:123") == ("kitsu", "123", None, None)
    assert metadata.parse_anime_id("kitsu:123:25") == ("kitsu", "123", 1, 25)
    assert metadata.parse_anime_id("kitsu:123:2:5") == ("kitsu", "123", 2, 5)
    assert metadata.parse_anime_id("anilist:456:12") == ("anilist", "456", 1, 12)
    assert metadata.parse_anime_id("MAL:789:3") == ("mal", "789", 1, 3)

    for bad in ("tt1234567", "unknown:123", "kitsu:0", "kitsu:abc", "kitsu:1:0", "kitsu:1:2:3:4", ""):
        assert metadata.parse_anime_id(bad) == ("", "", None, None)


def test_metadata_get_anime_meta_disabled_and_mocked_providers(isolated_env, monkeypatch):
    calls = []

    async def _fake_get(provider, url, params=None, headers=None):
        calls.append(("GET", provider, url))
        if provider == "kitsu" and url.endswith("/101"):
            return 200, {
                "data": {
                    "attributes": {
                        "canonicalTitle": "Demo Anime",
                        "titles": {"en": "Demo Anime", "en_jp": "Mirai Demo"},
                        "abbreviatedTitles": ["DA"],
                        "startDate": "2024-04-01",
                        "synopsis": "<p>Story &amp; adventure.<br/>Part two.</p>",
                        "episodeCount": 12,
                        "subtype": "TV",
                        "posterImage": {"large": "https://media.example/kitsu.jpg"},
                    }
                }
            }
        if provider == "mal" and url.endswith("/303"):
            return 200, {
                "data": {
                    "title_english": "Sample Anime",
                    "title": "Sample Romaji",
                    "title_synonyms": ["SA"],
                    "year": 2023,
                    "synopsis": "MAL <b>summary</b>.",
                    "episodes": 24,
                    "type": "Movie",
                    "images": {"jpg": {"large_image_url": "https://media.example/mal.jpg"}},
                }
            }
        if url.endswith("/404"):
            return 404, None
        if url.endswith("/429"):
            metadata._set_provider_cooldown(provider, 60.0, "rate_limit")
            return 429, None
        return 500, None

    async def _fake_post(provider, url, json_body=None, headers=None):
        calls.append(("POST", provider, url, json_body))
        if provider == "anilist":
            return 200, {
                "data": {
                    "Media": {
                        "id": 202,
                        "format": "TV",
                        "title": {"english": "Graph Anime", "romaji": "Graph Romaji", "native": "グラフ"},
                        "synonyms": ["GA"],
                        "seasonYear": 2025,
                        "episodes": 13,
                        "coverImage": {"large": "https://media.example/anilist.jpg"},
                        "description": "Line 1<br><i>Line 2</i>",
                    }
                }
            }
        return 500, None

    monkeypatch.setattr(metadata, "_http_get_json", _fake_get)
    monkeypatch.setattr(metadata, "_http_post_json", _fake_post)

    async def _run():
        # Disabled flag -> zero HTTP calls
        Config.ENABLE_ANIME_KITSU = False
        assert await metadata.get_anime_meta("kitsu", "101") == {}
        assert calls == []
        assert metadata.get_stats()["anime_enabled"] is False

        # Enable and test all 3 providers + caching
        Config.ENABLE_ANIME_KITSU = True
        km = await metadata.get_anime_meta("kitsu", "101")
        assert km["id"] == "kitsu:101"
        assert km["title"] == "Demo Anime"
        assert "Mirai Demo" in km["alt_titles"] and "DA" in km["alt_titles"]
        assert km["year"] == 2024
        assert km["episode_count"] == 12
        assert km["media_type"] == "series"
        assert km["poster"] == "https://media.example/kitsu.jpg"
        assert "Story & adventure." in km["description"] and "<p>" not in km["description"]
        assert len(calls) == 1 and calls[0][0] == "GET"

        # Second call served from cache (0 new HTTP calls)
        assert await metadata.get_anime_meta("kitsu", "101") == km
        assert len(calls) == 1

        am = await metadata.get_anime_meta("anilist", "202")
        assert am["id"] == "anilist:202"
        assert am["title"] == "Graph Anime"
        assert "Graph Romaji" in am["alt_titles"]
        assert am["year"] == 2025
        assert am["episode_count"] == 13
        assert calls[-1][0] == "POST"
        assert calls[-1][2] == "https://graphql.anilist.co"
        assert calls[-1][3]["variables"] == {"id": 202}

        mm = await metadata.get_anime_meta("mal", "303")
        assert mm["id"] == "mal:303"
        assert mm["title"] == "Sample Anime"
        assert mm["media_type"] == "movie"
        assert mm["poster"] == "https://media.example/mal.jpg"
        assert "<b>" not in mm["description"]

        # 404 negative cache persists in SQLite
        assert await metadata.get_anime_meta("kitsu", "404") == {}
        assert cache.cache_get("meta", "anime_meta:kitsu:404") == {}
        n_before = len(calls)
        assert await metadata.get_anime_meta("kitsu", "404") == {}
        assert len(calls) == n_before

        # 429 cooldown does NOT poison SQLite cache
        assert await metadata.get_anime_meta("mal", "429") == {}
        assert cache.cache_get("meta", "anime_meta:mal:429") is None
        stats = metadata.get_stats()
        assert stats["anime_enabled"] is True
        assert set(stats["provider_cooldown_s"].keys()) == {"tmdb", "cinemeta", "kitsu", "anilist", "mal"}
        assert stats["provider_cooldown_s"]["mal"] > 0

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 5. addon.py & catalog.py
# ---------------------------------------------------------------------------


def test_manifest_anime_prefixes_flag(isolated_env):
    Config.ENABLE_ANIME_KITSU = False
    m_off = addon.get_manifest()
    stream_off = next(r for r in m_off["resources"] if r["name"] == "stream")
    sub_off = next(r for r in m_off["resources"] if r["name"] == "subtitles")
    for p in ("kitsu:", "anilist:", "mal:"):
        assert p not in stream_off["idPrefixes"]
        assert p not in sub_off["idPrefixes"]

    Config.ENABLE_ANIME_KITSU = True
    m_on = addon.get_manifest()
    stream_on = next(r for r in m_on["resources"] if r["name"] == "stream")
    sub_on = next(r for r in m_on["resources"] if r["name"] == "subtitles")
    for p in ("kitsu:", "anilist:", "mal:"):
        assert p in stream_on["idPrefixes"]
        assert p in sub_on["idPrefixes"]


def test_anime_stream_and_subtitles_override_remap_zero_rpc(isolated_env, monkeypatch):
    ep14 = _msg_with_date(11, CHAT_ID, "Demo.Anime.S01E14.1080p.mkv")
    ep25 = _msg_with_date(12, CHAT_ID, "[SubGroup] Sample.Series - 25 [1080p] [A1B2C3D4].mkv")
    sub_hi = _msg_with_date(13, CHAT_ID, "Demo.Anime.S01E14.1080p.hi.srt", mime_type="text/plain")
    sub_en = _msg_with_date(14, CHAT_ID, "Demo.Anime.S01E14.1080p.en.srt", mime_type="text/plain")
    cache.channel_upsert_messages([ep14, ep25, sub_hi, sub_en])

    cache.override_set(
        "Demo Anime",
        title="Demo Anime",
        media_type="series",
        anime_id="kitsu:101",
        episode_map={"2:1": "1:14"},
    )
    cache.override_set(
        "Sample Series",
        title="Sample Series",
        media_type="series",
        anime_id="anilist:202",
        episode_map={"2*": "abs:+24"},
    )

    spy = _SpyTGClient([ep14, ep25, sub_hi, sub_en])
    mgr = _make_mgr(spy, monkeypatch)
    _wire_mgr(mgr, monkeypatch)

    http_calls = []

    async def _fail_meta(*args, **kwargs):
        http_calls.append(args)
        raise AssertionError("Should not call remote anime API when override matches locally")

    monkeypatch.setattr(metadata, "get_anime_meta", _fail_meta)
    monkeypatch.setattr(Config, "ENABLE_ANIME_KITSU", True)
    monkeypatch.setattr(Config, "PREFERRED_SUB_LANG", "eng")

    async def _run():
        transport = httpx.ASGITransport(app=addon.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            # S02E01 remapped -> S01E14 (0 TG RPCs, 0 HTTP calls)
            rs1 = await ac.get("/stream/series/kitsu:101:2:1.json?profile=alice")
            assert rs1.status_code == 200
            st1 = rs1.json()["streams"]
            assert len(st1) >= 1
            assert "Demo.Anime.S01E14.1080p.mkv" in st1[0]["title"]
            assert "profile=alice" in st1[0]["url"]

            # S02* -> abs:+24 so S02E01 matches "- 25"
            rs2 = await ac.get("/stream/series/anilist:202:2:1.json")
            assert rs2.status_code == 200
            st2 = rs2.json()["streams"]
            assert len(st2) >= 1
            assert "25" in st2[0]["title"]

            # subtitles_handler routes kitsu: override with PREFERRED_SUB_LANG sorting
            rsub = await ac.get("/subtitles/series/kitsu:101:2:1.json")
            assert rsub.status_code == 200
            subs = rsub.json()["subtitles"]
            assert len(subs) == 2
            assert utils.normalize_subtitle_lang(subs[0]["lang"]) == "eng"

            # When disabled, returns empty list
            Config.ENABLE_ANIME_KITSU = False
            rs_off = await ac.get("/stream/series/kitsu:101:2:1.json")
            assert rs_off.status_code == 200 and rs_off.json()["streams"] == []
            rsub_off = await ac.get("/subtitles/series/kitsu:101:2:1.json")
            assert rsub_off.status_code == 200 and rsub_off.json()["subtitles"] == []

    asyncio.run(_run())
    assert spy.search_calls == 0
    assert spy.get_messages_calls == 0
    assert spy.history_calls == 0
    assert http_calls == []


def test_catalog_meta_poster_description_sub_lang_and_preset_hints(isolated_env, monkeypatch):
    assert catalog.safe_https_url("https://cdn.example/p.jpg") == "https://cdn.example/p.jpg"
    for bad in ("http://cdn.example/p.jpg", "javascript:alert(1)", "https://user:pass@cdn.example/p.jpg", "https://bad host/p.jpg"):
        assert catalog.safe_https_url(bad) == ""

    assert catalog.playback_preset_hint("h264", "aac", "MP4", "") == "[Direct-Play]"
    assert catalog.playback_preset_hint("hevc", "aac", "MKV", "") == "[Modern Player]"
    assert catalog.playback_preset_hint("h264", "aac", "MP4", "HDR10") == "[Modern Player]"
    assert catalog.playback_preset_hint("", "", "MKV", "") == ""

    m_unmatched = _msg_with_date(21, CHAT_ID, "Unmatched.Custom.Film.2025.1080p.mkv")
    cache.channel_upsert_messages([m_unmatched])
    cache.override_set(
        "Unmatched Custom Film",
        title="Unmatched Custom Film",
        media_type="movie",
        poster_url="https://cdn.example/custom_poster.jpg",
        description="Custom synopsis for an unmatched upload.",
    )
    spy = _SpyTGClient([m_unmatched])
    mgr = _make_mgr(spy, monkeypatch)
    _wire_mgr(mgr, monkeypatch)

    async def _no_enrich(*args, **kwargs):
        return {}

    monkeypatch.setattr(metadata, "enrich", _no_enrich)
    monkeypatch.setattr(metadata, "enrich_batch_with_years", lambda items, **kw: asyncio.sleep(0, result={}))

    # Seed companion subtitles to test PREFERRED_SUB_LANG sorting directly
    sub_fr = _msg_with_date(22, CHAT_ID, "My.Video.2025.fr.srt", mime_type="text/plain")
    sub_hi = _msg_with_date(23, CHAT_ID, "My.Video.2025.hi.srt", mime_type="text/plain")
    sub_en = _msg_with_date(24, CHAT_ID, "My.Video.2025.en.srt", mime_type="text/plain")
    cache.channel_upsert_messages([sub_fr, sub_hi, sub_en])

    async def _run():
        Config.PREFERRED_SUB_LANG = "hi"
        subs = await catalog.find_subtitles_for_video("My.Video.2025.mkv")
        assert len(subs) == 3
        assert utils.normalize_subtitle_lang(subs[0]["lang"]) == "hin"

        transport = httpx.ASGITransport(app=addon.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            rc = await ac.get("/catalog/movie/tg-movies.json")
            assert rc.status_code == 200
            metas = rc.json()["metas"]
            item = next(x for x in metas if x["name"] == "Unmatched Custom Film")
            assert item["poster"] == "https://cdn.example/custom_poster.jpg"
            assert "Custom synopsis for an unmatched upload." in item["description"]

            rm = await ac.get(f"/meta/movie/tgfile_{CHAT_ID}_21.json")
            assert rm.status_code == 200
            meta_obj = rm.json()["meta"]
            assert meta_obj["poster"] == "https://cdn.example/custom_poster.jpg"
            assert "Custom synopsis for an unmatched upload." in meta_obj["description"]

    asyncio.run(_run())


def test_health_status_and_503_plain_english_alerts_and_bandwidth(isolated_env, monkeypatch):
    spy = _SpyTGClient()
    mgr = _make_mgr(spy, monkeypatch)
    _wire_mgr(mgr, monkeypatch)

    # Simulate active rate limit cooldown
    mgr._flood_wait_mono = time.monotonic() + 45.0
    mgr._flood_wait_until = time.time() + 45.0
    alert_obj = mgr.user_friendly_status_message()
    assert alert_obj["level"] == "warn"
    assert "45" in alert_obj["message"] or "pause" in alert_obj["message"].lower()

    Config.MONTHLY_BANDWIDTH_WARN_GB = 0.001
    Config.MONTHLY_BANDWIDTH_CAP_GB = 10.0
    cache.add_bandwidth_bytes(2 * 1024 * 1024)

    async def _run():
        transport = httpx.ASGITransport(app=addon.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            rh = await ac.get("/health")
            assert rh.status_code == 200
            h = rh.json()
            assert "telegram_alert" in h and h["telegram_alert"]["level"] in ("warn", "warning")
            assert h["telegram_alert"]["message"]
            assert h["bandwidth"]["status"] == "warn"
            assert h["bandwidth"]["bytes_sent"] == 2 * 1024 * 1024

            rst = await ac.get("/status")
            assert rst.status_code == 200
            st = rst.json()
            assert st["telegram_alert"]["level"] in ("warn", "warning")
            assert st["telegram_alert"]["message"]
            assert st["bandwidth"]["status"] == "warn"

            # Verify HTTP 503 exception handler returns plain-English detail + action
            @addon.app.get("/_test_503_probe")
            async def _probe_503():
                raise StarletteHTTPException(status_code=503, detail="Temporarily paused")

            try:
                r503 = await ac.get("/_test_503_probe")
                assert r503.status_code == 503
                body = r503.json()
                assert body.get("detail") and body.get("action")
                assert "Traceback" not in r503.text
            finally:
                addon.app.router.routes[:] = [
                    r for r in addon.app.router.routes if getattr(r, "path", "") != "/_test_503_probe"
                ]

        # _cooldown_response variants
        resp_bw = addon._cooldown_response(3600, {"streams": []}, kind="bandwidth")
        assert resp_bw.status_code == 503
        bw_json = json.loads(resp_bw.body)
        assert "bandwidth" in bw_json["detail"].lower()
        assert bw_json["action"]

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 6. streaming.py & hls.py: subtitle encoding + bandwidth cap enforcement
# ---------------------------------------------------------------------------


def test_decode_subtitle_to_utf8_and_vobsub_proxy(isolated_env, monkeypatch):
    sample_utf8 = "1\n00:00:01,000 --> 00:00:02,000\nCafé — привет\n"
    out, enc = streaming.decode_subtitle_to_utf8(b"\xef\xbb\xbf" + sample_utf8.encode("utf-8"))
    assert enc == "utf-8-sig" and out == sample_utf8.encode("utf-8")

    out, enc = streaming.decode_subtitle_to_utf8(b"\xff\xfe" + sample_utf8.encode("utf-16-le"))
    assert enc == "utf-16-le" and out == sample_utf8.encode("utf-8")

    out, enc = streaming.decode_subtitle_to_utf8(b"\xfe\xff" + sample_utf8.encode("utf-16-be"))
    assert enc == "utf-16-be" and out == sample_utf8.encode("utf-8")

    ascii_sub = "1\n00:00:01,000 --> 00:00:02,000\nHello world!\n"
    out, enc = streaming.decode_subtitle_to_utf8(ascii_sub.encode("utf-16-le"))
    assert enc == "utf-16-le" and out == ascii_sub.encode("utf-8")

    out, enc = streaming.decode_subtitle_to_utf8(ascii_sub.encode("utf-16-be"))
    assert enc == "utf-16-be" and out == ascii_sub.encode("utf-8")

    out, enc = streaming.decode_subtitle_to_utf8(sample_utf8.encode("utf-8"))
    assert enc == "utf-8" and out == sample_utf8.encode("utf-8")

    cp1252_bytes = "1\n00:00:01,000 --> 00:00:02,000\nPrice: 10€ “ok”\n".encode("cp1252")
    out, enc = streaming.decode_subtitle_to_utf8(cp1252_bytes)
    assert enc == "cp1252" and "10€" in out.decode("utf-8")

    # Byte 0x81 is undefined in cp1252, so decoder must fall back to iso-8859-1
    iso_bytes = b"1\n00:00:01,000 --> 00:00:02,000\nTest \x81\xe9\n"
    out, enc = streaming.decode_subtitle_to_utf8(iso_bytes)
    assert enc == "iso-8859-1" and "\x81é" in out.decode("utf-8")

    # Proxy header X-Subtitle-Encoding + binary VobSub .sub untouched
    vobsub_bytes = b"\x00\x00\x01\xba" + b"\x11\x22\x33\x44" * 16
    m_cp = FakeMessage(31, CHAT_ID, "Sample.cp1252.srt", raw_bytes=cp1252_bytes, mime_type="text/plain")
    m_vob = FakeMessage(32, CHAT_ID, "Sample.vobsub.sub", raw_bytes=vobsub_bytes, mime_type="application/octet-stream")
    fake_client = LocalFileTelegramClient([m_cp, m_vob])
    mgr = _make_mgr(fake_client, monkeypatch)

    async def _get_msg(msg_id, chat_id=None, force_refresh=False):
        return fake_client.messages.get(int(msg_id))

    async def _get_msgs(msg_ids, chat_id=None, force_refresh=False):
        return [fake_client.messages[int(i)] for i in msg_ids if int(i) in fake_client.messages]

    monkeypatch.setattr(mgr, "get_fresh_message", _get_msg)
    monkeypatch.setattr(mgr, "get_fresh_messages", _get_msgs)
    _wire_mgr(mgr, monkeypatch)
    app = _make_full_app()

    async def _run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            r1 = await ac.get(f"/stream/subtitle/{CHAT_ID}/31/Sample.cp1252.srt")
            assert r1.status_code == 200
            assert r1.headers.get("x-subtitle-encoding") == "cp1252"
            assert "10€" in r1.content.decode("utf-8")

            # Cache hit preserves X-Subtitle-Encoding
            r1_cached = await ac.get(f"/stream/subtitle/{CHAT_ID}/31/Sample.cp1252.srt")
            assert r1_cached.status_code == 200
            assert r1_cached.headers.get("x-subtitle-encoding") == "cp1252"

            rv = await ac.get(f"/stream/subtitle/{CHAT_ID}/32/Sample.vobsub.sub")
            assert rv.status_code == 200
            assert rv.headers.get("x-subtitle-encoding") == "binary"
            assert rv.headers.get("content-type", "").startswith("application/octet-stream")
            assert rv.content == vobsub_bytes

    asyncio.run(_run())


def test_bandwidth_tracker_buffering_flush_and_http_503_caps(isolated_env, monkeypatch):
    # Buffering below 1 MB stays in memory until flush
    cache.add_bandwidth_bytes(1024, month="2026-12")
    row_before = cache.conn.execute("SELECT bytes_sent FROM bandwidth_monthly WHERE month='2026-12'").fetchone()
    assert row_before is None
    assert cache.get_monthly_bandwidth("2026-12")["bytes_sent"] == 1024

    # Crossing 1 MB triggers automatic flush to SQLite
    cache.add_bandwidth_bytes(1024 * 1024, month="2026-12")
    row_after = cache.conn.execute("SELECT bytes_sent FROM bandwidth_monthly WHERE month='2026-12'").fetchone()
    assert row_after is not None and row_after[0] == 1024 + 1024 * 1024

    # Status transitions: ok -> warn -> cap_exceeded
    Config.MONTHLY_BANDWIDTH_WARN_GB = 0.0005  # ~512 KB
    Config.MONTHLY_BANDWIDTH_CAP_GB = 0.01     # ~10 MB
    assert cache.get_monthly_bandwidth("2026-12")["status"] == "warn"
    assert cache.get_monthly_bandwidth("2026-11")["status"] == "ok"

    # Push current UTC month over cap
    cur_month = cache._current_month_key()
    Config.MONTHLY_BANDWIDTH_WARN_GB = 0.0001
    Config.MONTHLY_BANDWIDTH_CAP_GB = 0.0005
    cache.add_bandwidth_bytes(1024 * 1024, month=cur_month)
    assert cache.get_monthly_bandwidth(cur_month)["status"] == "cap_exceeded"

    m_vid = FakeMessage(41, CHAT_ID, "My.Video.mp4", raw_bytes=b"V" * 4096, mime_type="video/mp4")
    m_p2 = FakeMessage(42, CHAT_ID, "My.Video.mp4.002", raw_bytes=b"W" * 4096, mime_type="application/octet-stream")
    fake_client = LocalFileTelegramClient([m_vid, m_p2])
    mgr = _make_mgr(fake_client, monkeypatch)

    async def _get_msg(msg_id, chat_id=None, force_refresh=False):
        return fake_client.messages.get(int(msg_id))

    async def _get_msgs(msg_ids, chat_id=None, force_refresh=False):
        return [fake_client.messages[int(i)] for i in msg_ids if int(i) in fake_client.messages]

    monkeypatch.setattr(mgr, "get_fresh_message", _get_msg)
    monkeypatch.setattr(mgr, "get_fresh_messages", _get_msgs)
    _wire_mgr(mgr, monkeypatch)
    app = _make_full_app()

    # Stub HLS info plan so /info.json works without invoking ffmpeg
    async def _fake_plan(chat_id, message_ids, local_base):
        return {
            "chat_id": str(chat_id),
            "msg_ids": str(message_ids),
            "total_duration": 10.0,
            "vcodec": "h264",
            "acodec": "aac",
            "hdr": "",
            "hls_supported": True,
            "parts": [{"msg_id": 41, "filename": "My.Video.mp4", "segments": [(0.0, 10.0)], "start_time": 0.0, "fmt_start": 0.0, "offset_time": 0.0}],
            "audio_tracks": [],
            "subtitles": [],
            "chapters": [],
        }

    monkeypatch.setattr(hls, "get_hls_plan", _fake_plan)
    monkeypatch.setattr(hls, "is_available", lambda: True)

    async def _run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            for path in (
                f"/stream/file/{CHAT_ID}/41/My.Video.mp4",
                f"/stream/split/{CHAT_ID}/41,42/My.Video.mp4",
                f"/stream/zip/{CHAT_ID}/41/inside.mp4",
                f"/stream/hls/{CHAT_ID}/41/seg/0/0.ts",
                f"/stream/hls/{CHAT_ID}/41/audio/0/0/0.ts",
            ):
                r = await ac.get(path)
                assert r.status_code == 503, f"Expected 503 on {path}, got {r.status_code}"
                body = r.json()
                assert "bandwidth" in body["detail"].lower()
                assert r.headers.get("retry-after") == "3600"

            # ?internal=1 and /info.json are exempted from cap enforcement
            before_bytes = cache.get_monthly_bandwidth(cur_month)["bytes_sent"]
            r_int = await ac.get(f"/stream/file/{CHAT_ID}/41/My.Video.mp4?internal=1")
            assert r_int.status_code == 200 and len(r_int.content) == 4096
            assert cache.get_monthly_bandwidth(cur_month)["bytes_sent"] == before_bytes

            r_info = await ac.get(f"/stream/hls/{CHAT_ID}/41/info.json")
            assert r_info.status_code == 200

            # Raising cap allows playback and counts outbound bytes
            Config.MONTHLY_BANDWIDTH_CAP_GB = 1.0
            r_ok = await ac.get(f"/stream/file/{CHAT_ID}/41/My.Video.mp4")
            assert r_ok.status_code == 200 and len(r_ok.content) == 4096
            assert cache.get_monthly_bandwidth(cur_month)["bytes_sent"] == before_bytes + 4096

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 7. Family watch profiles (?profile=<name>)
# ---------------------------------------------------------------------------


def test_family_watch_profiles_isolation_and_forwarding(isolated_env, monkeypatch):
    assert cache.normalize_profile("Alice") == "alice"
    assert cache.normalize_profile("kid_1-tv") == "kid_1-tv"
    assert cache.normalize_profile("bad name!") == ""
    assert cache.normalize_profile("") == ""

    cache.record_watch("file_shared", "tgfile_1_1", "Shared Movie A", kind="movie", total_bytes=1000, position=200, profile="")
    cache.record_watch("file_shared", "tgfile_1_2", "Alice Movie B", kind="movie", total_bytes=1000, position=500, profile="alice")
    cache.record_watch("file_shared", "tgfile_1_3", "Bob Movie C", kind="movie", total_bytes=1000, position=700, profile="bob")

    # Empty profile keeps legacy file_key untouched (no p:: prefix)
    keys = {r[0] for r in cache.conn.execute("SELECT file_key FROM watch_sessions").fetchall()}
    assert keys == {"file_shared", "p:alice:file_shared", "p:bob:file_shared"}
    assert cache.list_profiles() == ["alice", "bob"]

    assert [x["display_name"] for x in cache.get_continue_watching("movie", profile="")] == ["Shared Movie A"]
    assert [x["display_name"] for x in cache.get_continue_watching("movie", profile="alice")] == ["Alice Movie B"]
    assert [x["display_name"] for x in cache.get_continue_watching("movie", profile="bob")] == ["Bob Movie C"]

    # Forwarding in stream_qs, build_preview_url, HLS _query_suffix, catalog continue, and /preview/ resumeKey
    assert "profile=alice" in catalog.stream_qs("k1", "movie", profile="alice")
    assert "profile=" not in catalog.stream_qs("k1", "movie", profile="")
    assert "profile=bob" in catalog.build_preview_url(CHAT_ID, "51", "k1", profile="bob")

    fake_req = SimpleNamespace(query_params={"profile": "alice", "type": "series"})
    assert "profile=alice" in hls._query_suffix("k1", fake_req)

    m_ep1 = _msg_with_date(51, CHAT_ID, "Sample.Series.S01E01.1080p.mkv")
    cache.channel_upsert_messages([m_ep1])
    spy = _SpyTGClient([m_ep1])
    mgr = _make_mgr(spy, monkeypatch)
    _wire_mgr(mgr, monkeypatch)

    async def _run():
        transport = httpx.ASGITransport(app=addon.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            rc_a = await ac.get("/catalog/movie/tg-continue-movie.json?profile=alice")
            rc_b = await ac.get("/catalog/movie/tg-continue-movie.json?profile=bob")
            rc_d = await ac.get("/catalog/movie/tg-continue-movie.json")
            assert [m["name"] for m in rc_a.json()["metas"]] == ["Alice Movie B"]
            assert [m["name"] for m in rc_b.json()["metas"]] == ["Bob Movie C"]
            assert [m["name"] for m in rc_d.json()["metas"]] == ["Shared Movie A"]

            rp_alice = await ac.get(f"/preview/{CHAT_ID}/51?profile=alice")
            assert rp_alice.status_code == 200
            assert f'"resumeKey":"alice:{CHAT_ID}:51"' in rp_alice.text or f'"resumeKey": "alice:{CHAT_ID}:51"' in rp_alice.text
            assert "profile=alice" in rp_alice.text

            rp_def = await ac.get(f"/preview/{CHAT_ID}/51")
            assert rp_def.status_code == 200
            assert f'"resumeKey":"{CHAT_ID}:51"' in rp_def.text or f'"resumeKey": "{CHAT_ID}:51"' in rp_def.text

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 8. templates/player.html & /preview/
# ---------------------------------------------------------------------------


def test_player_html_enhancements_up_next_zero_rpc_and_node_check(isolated_env, monkeypatch):
    ep1 = _msg_with_date(61, CHAT_ID, "Sample.Series.S01E01.720p.mkv")
    ep2 = _msg_with_date(62, CHAT_ID, "Sample.Series.S01E02.720p.mkv")
    cache.channel_upsert_messages([ep1, ep2])
    spy = _SpyTGClient([ep1, ep2])
    mgr = _make_mgr(spy, monkeypatch)
    _wire_mgr(mgr, monkeypatch)

    async def _run():
        transport = httpx.ASGITransport(app=addon.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            r = await ac.get(f"/preview/{CHAT_ID}/61?profile=alice")
            assert r.status_code == 200
            html = r.text

            # UI controls & features present
            assert 'id="speedSelect"' in html
            assert 'id="resumeBanner"' in html
            assert 'id="startOverBtn"' in html
            assert 'id="upNextBtn"' in html
            assert 'id="errorBanner"' in html
            assert "ArrowLeft" in html and "ArrowRight" in html
            assert "Space" in html
            assert "localStorage" in html
            assert "format503FromPayload" in html and "handle503Response" in html
            # Up Next points to ep 62 with profile forwarded
            assert f"/preview/{CHAT_ID}/62?profile=alice" in html
            assert "Up Next: S01E02" in html

            # Extract inline JS and verify syntax with node --check
            scripts = _extract_inline_scripts(html)
            assert len(scripts) >= 1
            for idx, code in enumerate(scripts):
                _assert_js_syntax_valid(code, isolated_env[0], name=f"player_inline_{idx}.js")

    asyncio.run(_run())
    # Up Next resolution used SQLite index only (0 search/history RPCs)
    assert spy.search_calls == 0
    assert spy.history_calls == 0


# ---------------------------------------------------------------------------
# 9. wizard.py UI, overrides validation, match-test & unmatched
# ---------------------------------------------------------------------------


def _claim_wizard_headers(ac):
    async def _claim():
        tok = config_store.get_or_create_setup_token()
        r = await ac.post("/configure/claim", json={"password": "strongpassword1!", "setup_token": tok})
        assert r.status_code == 200
        return {"x-wizard-token": r.json()["token"]}
    return _claim()


def test_wizard_alerts_bandwidth_overrides_match_test_and_unmatched(isolated_env, monkeypatch):
    # Index an unmatched anime upload and verify no TG RPCs are made
    m_anime = _msg_with_date(71, CHAT_ID, "[SubGroup] Demo Anime - 01 [1080p] [A1B2C3D4].mkv")
    cache.channel_upsert_messages([m_anime])

    spy = _SpyTGClient([m_anime])
    mgr = _make_mgr(spy, monkeypatch)
    # Trigger flood-wait alert so banner renders active warning
    mgr._flood_wait_mono = time.monotonic() + 30.0
    mgr._flood_wait_until = time.time() + 30.0
    _wire_mgr(mgr, monkeypatch)
    monkeypatch.setattr(tg_client, "tg_client_manager", mgr)

    Config.MONTHLY_BANDWIDTH_WARN_GB = 0.001
    Config.MONTHLY_BANDWIDTH_CAP_GB = 1.0
    cache.add_bandwidth_bytes(2 * 1024 * 1024)

    app = FastAPI()
    app.include_router(wizard.router)

    async def _run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            hdr = await _claim_wizard_headers(ac)

            # Wizard HTML includes #statusAlertBanner and #bandwidthCard
            r_page = await ac.get("/configure")
            assert r_page.status_code == 200
            assert 'id="statusAlertBanner"' in r_page.text
            assert 'id="bandwidthCard"' in r_page.text

            # /configure/health returns alert + bandwidth
            rh = await ac.get("/configure/health", headers=hdr)
            assert rh.status_code == 200
            h = rh.json()
            assert h["alert"]["level"] == "warn"
            assert h["alert"]["message"]
            assert h["bandwidth"]["status"] == "warning"

            # /configure/overrides validation (reject http://, javascript:, bad episode_map)
            for bad_payload in (
                {"match_key": "k1", "poster_url": "http://example.com/a.jpg"},
                {"match_key": "k2", "poster_url": "javascript:alert(1)"},
                {"match_key": "k3", "anime_id": "invalid:123"},
                {"match_key": "k4", "episode_map": "{bad json"},
            ):
                r_bad = await ac.post("/configure/overrides", headers=hdr, json=bad_payload)
                assert r_bad.status_code == 400, f"Expected 400 for {bad_payload}"

            r_ok = await ac.post(
                "/configure/overrides",
                headers=hdr,
                json={
                    "match_key": "Sample Remap",
                    "title": "Sample Remap",
                    "media_type": "series",
                    "poster_url": "https://cdn.example/remap.jpg",
                    "description": "Override description",
                    "anime_id": "kitsu:777",
                    "episode_map": {"2:1": "1:14"},
                },
            )
            assert r_ok.status_code == 200
            assert r_ok.json()["override"]["anime_id"] == "kitsu:777"

            # POST /configure/match-test (0 RPCs, strips fansub/CRC, applies remap, scores vs 55)
            rmt = await ac.post(
                "/configure/match-test",
                headers=hdr,
                json={
                    "filename": "[SubGroup] Sample Remap S02E01 [1080p] [A1B2C3D4].mkv",
                    "title": "Sample Remap",
                    "season": 2,
                    "episode": 1,
                },
            )
            assert rmt.status_code == 200
            mt = rmt.json()
            assert mt["ok"] is True
            assert "[SubGroup]" not in mt["cleaned_text"]
            assert "A1B2C3D4" not in mt["cleaned_text"]
            assert mt["override"]["matched"] is True
            assert mt["override"]["remapped_episode"] == "S01E14"
            assert mt["matcher"]["threshold"] == 55
            assert mt["matcher"]["score"] >= 55
            assert mt["matcher"]["matched"] is True
            assert mt["verdict"]

            # GET /configure/unmatched (0 RPCs, fansub-stripped key, masked chat ID)
            ru = await ac.get("/configure/unmatched", headers=hdr)
            assert ru.status_code == 200
            body_text = ru.text
            assert str(CHAT_ID) not in body_text
            u_items = ru.json()["items"]
            assert len(u_items) == 1
            assert u_items[0]["suggested_match_key"] == "demo anime"
            assert re.fullmatch(r"Channel \d+", u_items[0]["channel_label"])

    asyncio.run(_run())
    assert spy.search_calls == 0
    assert spy.get_messages_calls == 0
    assert spy.history_calls == 0


# ---------------------------------------------------------------------------
# 10. .github/workflows/tests.yml
# ---------------------------------------------------------------------------


def test_github_workflow_tests_yml_valid_and_clean():
    wf_path = REPO_ROOT / ".github" / "workflows" / "tests.yml"
    assert wf_path.exists()
    text = wf_path.read_text(encoding="utf-8")

    ruby_bin = shutil.which("ruby")
    if not ruby_bin:
        pytest.skip("ruby binary required for YAML check")
    res = subprocess.run(
        [ruby_bin, "-ryaml", "-e", "d = YAML.load_file(ARGV[0]); raise 'not a Hash' unless d.is_a?(Hash)", str(wf_path)],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert res.returncode == 0, f"Invalid YAML in tests.yml: {res.stderr}"

    assert "permissions:" in text and "contents: read" in text
    assert "ffmpeg" in text
    assert "py_compile *.py" in text
    assert "pytest" in text

    from tests.test_new_features import _RESTRICTED_REPO_PATTERNS
    for pat in _RESTRICTED_REPO_PATTERNS:
        assert re.search(pat, text, flags=re.IGNORECASE) is None, f"Restricted mention matched {pat}"
