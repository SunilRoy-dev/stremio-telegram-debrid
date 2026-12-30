"""Offline tests for schema v5 upload tagging, passive hooks, family profile paths,
M3U playlist export, wizard config warnings/endpoints, and landing page details.
"""

import asyncio
import datetime
import json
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

import addon
import cache
import catalog
import config_store
import hls
import metadata
import tg_client
import wizard
from config import Config
from tests.conftest import FakeMessage, LocalFileTelegramClient

REPO_ROOT = Path(__file__).resolve().parent.parent
CHAT_ID_A = -1001234567890
CHAT_ID_B = -1009876543210


def _msg_with_opts(
    msg_id: int,
    chat_id: int,
    file_name: str,
    ts: float = 1735689600.0,
    caption: str = "",
    raw_bytes: bytes = b"x" * 1024,
    kind: str = "document",
    mime_type: str = "video/x-matroska",
    edit_date=None,
    media_group_id=None,
    file_unique_id: str = None,
) -> FakeMessage:
    dt = datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc)
    msg = FakeMessage(
        msg_id=msg_id,
        chat_id=chat_id,
        file_name=file_name,
        raw_bytes=raw_bytes,
        kind=kind,
        mime_type=mime_type,
        caption=caption,
        date=dt,
        file_unique_id=file_unique_id,
    )
    if edit_date is not None:
        msg.edit_date = edit_date
    if media_group_id is not None:
        msg.media_group_id = media_group_id
    return msg


class _ZeroRpcSpy(LocalFileTelegramClient):
    """Fails or counts any Telegram discovery/fetch RPC to verify zero-RPC paths."""

    def __init__(self, messages=None):
        super().__init__(messages or [])
        self.search_calls = 0
        self.history_calls = 0
        self.get_messages_calls = 0

    @property
    def total_rpcs(self) -> int:
        return self.search_calls + self.history_calls + self.get_messages_calls

    async def search_messages(self, chat_id, query="", limit=50):
        self.search_calls += 1
        if False:
            yield None

    async def get_chat_history(self, chat_id, limit=50, offset_id=0):
        self.history_calls += 1
        if False:
            yield None

    async def get_messages(self, chat_id, message_ids):
        self.get_messages_calls += 1
        ids = message_ids if isinstance(message_ids, list) else [message_ids]
        return [self.messages[i] for i in ids if i in self.messages]


def _make_mgr(spy: _ZeroRpcSpy, monkeypatch, chat_ids=None) -> tg_client.TelegramClientManager:
    cids = chat_ids or [CHAT_ID_A, CHAT_ID_B]
    monkeypatch.setattr(Config, "TELEGRAM_CHANNEL_ID", ",".join(str(c) for c in cids))
    monkeypatch.setattr(Config, "TG_MIN_RPC_GAP", 0.0)
    mgr = tg_client.TelegramClientManager()
    mgr.client = spy
    mgr.is_running = True
    mgr._resolved_chat_ids = set(cids)
    mgr._last_sync_at = time.time()
    mgr._flood_wait_until = 0.0
    mgr._flood_wait_mono = 0.0
    mgr._fatal_error = None
    return mgr


def _check_inline_scripts_with_node(html_text: str, label: str, tmp_path: Path) -> None:
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node binary required for inline JS syntax check")
    scripts = re.findall(r"<script\b[^>]*>(.*?)</script>", html_text, flags=re.IGNORECASE | re.DOTALL)
    assert scripts, f"No inline <script> blocks found in {label}"
    for idx, body in enumerate(scripts):
        if not body.strip():
            continue
        script_file = tmp_path / f"{label}_{idx}.js"
        script_file.write_text(body, encoding="utf-8")
        res = subprocess.run([node_bin, "--check", str(script_file)], capture_output=True, text=True, timeout=15)
        assert res.returncode == 0, f"node --check failed for {label} script #{idx}:\n{res.stderr}"


@pytest.fixture
def isolated_env(tmp_path, monkeypatch, isolated_cache):
    data_dir = tmp_path / "data"
    cfg_file = data_dir / "config.json"
    monkeypatch.setattr(config_store, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(config_store, "CONFIG_FILE", str(cfg_file))

    saved_cfg = {
        k: v
        for k, v in vars(Config).items()
        if k.isupper() and not callable(v) and not isinstance(v, (classmethod, staticmethod, property))
    }
    monkeypatch.setattr(Config, "API_KEY", "")
    monkeypatch.setattr(Config, "ADDON_URL", "http://test")
    monkeypatch.setattr(Config, "RATE_LIMIT_ENABLED", False)
    monkeypatch.setattr(Config, "DISABLE_WIZARD", False)
    monkeypatch.setattr(Config, "CONFIG_PASSWORD", "")
    monkeypatch.setattr(Config, "TELEGRAM_CHANNEL_ID", f"{CHAT_ID_A},{CHAT_ID_B}")
    monkeypatch.setattr(Config, "ENABLE_ANIME_KITSU", False)
    monkeypatch.setattr(Config, "ENABLE_CHANNEL_CATALOGS", True)
    monkeypatch.setattr(Config, "TRUST_PROXY_HEADERS", False)

    wizard._sessions.clear()
    if hasattr(wizard, "_failed_logins"):
        wizard._failed_logins.clear()
    if hasattr(wizard, "_global_failed_logins"):
        wizard._global_failed_logins.clear()
    wizard._logged_setup_token_id = None

    yield tmp_path, data_dir, cfg_file

    for k, v in saved_cfg.items():
        setattr(Config, k, v)
    wizard._sessions.clear()
    if hasattr(wizard, "_failed_logins"):
        wizard._failed_logins.clear()
    if hasattr(wizard, "_global_failed_logins"):
        wizard._global_failed_logins.clear()
    wizard._logged_setup_token_id = None


# ---------------------------------------------------------------------------
# 1. Schema v4 -> v5 non-destructive migration
# ---------------------------------------------------------------------------


def test_cache_schema_v4_to_v5_migration_preserves_data(tmp_path):
    db_file = tmp_path / "legacy_v4.db"
    raw = sqlite3.connect(str(db_file))
    raw.executescript("""
        PRAGMA user_version = 4;
        CREATE TABLE kv_cache (
            ns TEXT NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL,
            expires REAL NOT NULL DEFAULT 0, PRIMARY KEY (ns, key)
        );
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
            bytes_sent INTEGER NOT NULL DEFAULT 0, profile TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE show_map (
            chat_id TEXT NOT NULL, msg_id INTEGER NOT NULL, show_meta_id TEXT NOT NULL,
            show_name TEXT, updated_at REAL, PRIMARY KEY (chat_id, msg_id)
        );
        CREATE TABLE media_overrides (
            match_key TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '', imdb_id TEXT NOT NULL DEFAULT '',
            year INTEGER, media_type TEXT NOT NULL DEFAULT '', notes TEXT NOT NULL DEFAULT '',
            updated_at REAL NOT NULL DEFAULT 0, poster_url TEXT NOT NULL DEFAULT '',
            description TEXT NOT NULL DEFAULT '', episode_map TEXT NOT NULL DEFAULT '',
            anime_id TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE channel_cursors (
            chat_id TEXT PRIMARY KEY, last_msg_id INTEGER NOT NULL DEFAULT 0,
            last_event_at REAL NOT NULL DEFAULT 0, last_sync_at REAL NOT NULL DEFAULT 0,
            indexed_count INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE bandwidth_monthly (
            month TEXT PRIMARY KEY, bytes_sent INTEGER NOT NULL DEFAULT 0,
            updated_at REAL NOT NULL DEFAULT 0
        );
        INSERT INTO media_overrides (
            match_key, title, imdb_id, year, media_type, notes, updated_at,
            poster_url, description, episode_map, anime_id
        ) VALUES (
            'demo legacy clip', 'Demo Legacy Clip', 'tt1234567', 2024, 'movie', 'kept',
            100.0, 'https://example.com/p.jpg', 'Legacy desc', '', ''
        );
        INSERT INTO watch_sessions (
            file_key, meta_id, display_name, kind, total_bytes, max_pos, last_pos,
            play_count, started_at, last_seen, completed, profile
        ) VALUES (
            'legacy_file_1', 'tgfile_1_1', 'Demo_Clip_01.mkv', 'movie', 2048, 512, 512,
            2, 10.0, 20.0, 0, 'kids'
        );
        INSERT INTO bandwidth_monthly (month, bytes_sent, updated_at)
        VALUES ('2026-12', 4096, 50.0);
    """)
    raw.commit()
    raw.close()

    cache.close()
    cache.init(str(db_file))
    try:
        ver_row = cache.conn.execute("PRAGMA user_version").fetchone()
        assert int(ver_row[0]) == 5

        tbl = cache.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='upload_tags'"
        ).fetchone()
        assert tbl is not None

        indexes = {
            r[0]
            for r in cache.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='upload_tags'"
            ).fetchall()
        }
        assert {
            "idx_upload_tags_imdb",
            "idx_upload_tags_anime",
            "idx_upload_tags_session",
        }.issubset(indexes)

        ov = cache.override_get("demo legacy clip")
        assert ov is not None and ov["title"] == "Demo Legacy Clip"
        assert ov["poster_url"] == "https://example.com/p.jpg"

        cw = cache.get_continue_watching("movie", 10, profile="kids")
        assert len(cw) == 1 and cw[0]["display_name"] == "Demo_Clip_01.mkv"

        bw_row = cache.conn.execute(
            "SELECT bytes_sent FROM bandwidth_monthly WHERE month='2026-12'"
        ).fetchone()
        assert bw_row is not None and int(bw_row[0]) == 4096
    finally:
        cache.close()


# ---------------------------------------------------------------------------
# 2. upload_session_start validation, clamping, persistence, pruning, expiry
# ---------------------------------------------------------------------------


def test_upload_session_validation_clamping_persistence_and_expiry(tmp_path, monkeypatch):
    db_file = tmp_path / "session_test.db"
    cache.close()
    cache.init(str(db_file))
    try:
        # Empty fields rejected
        with pytest.raises(ValueError):
            cache.upload_session_start(title="", imdb_id="", anime_id="")

        # Bad imdb_id / anime_id / poster_url / channel_filter rejected
        for bad_imdb in ("tt12", "tt1234", "ab1234567", "tt1234567890123"):
            with pytest.raises(ValueError):
                cache.upload_session_start(imdb_id=bad_imdb)
        for bad_anime in ("kitsu:0", "kitsu:abc", "imdb:123", "anilist:-5"):
            with pytest.raises(ValueError):
                cache.upload_session_start(anime_id=bad_anime)
        for bad_url in (
            "http://example.com/poster.jpg",
            "javascript:alert(1)",
            "https://example.com/has space.jpg",
        ):
            with pytest.raises(ValueError):
                cache.upload_session_start(title="Demo Clip", poster_url=bad_url)
        for bad_ch in ("@mychannel", "channel_abc", True):
            with pytest.raises(ValueError):
                cache.upload_session_start(title="Demo Clip", channel_filter=bad_ch)

        # Clamping 5..240
        s_low = cache.upload_session_start(title="Demo Low", duration_minutes=1)
        assert s_low["duration_minutes"] == 5
        s_high = cache.upload_session_start(title="Demo High", duration_minutes=999)
        assert s_high["duration_minutes"] == 240
        assert s_high["next_episode"] == 1
        assert s_high["season"] == 1

        # Restart persistence
        sid = s_high["session_id"]
        cache.close()
        cache.init(str(db_file))
        loaded = cache.upload_session_get()
        assert loaded is not None and loaded["session_id"] == sid

        # CACHE_MAX_ENTRIES pruning exemption
        monkeypatch.setattr(Config, "CACHE_MAX_ENTRIES", 200)
        now = time.time()
        with cache._db_lock:
            cache.conn.executemany(
                "INSERT OR REPLACE INTO kv_cache (ns, key, value, expires) VALUES (?, ?, ?, ?)",
                [("search", f"k{i}", "[]", now + 60 + i) for i in range(260)],
            )
            cache._maybe_prune_locked(now, force=True)
            cache.conn.commit()
        assert cache.upload_session_get() is not None
        assert cache.upload_session_get()["session_id"] == sid

        # clear_search_cache and clear_search_caches_only preserve active session
        cache.clear_search_cache()
        assert cache.upload_session_get() is not None
        cache.clear_search_caches_only()
        assert cache.upload_session_get() is not None

        # Expiry auto-delete
        past = time.time() - 60.0
        with cache._db_lock:
            expired_obj = dict(loaded, expires_at=past)
            cache.conn.execute(
                "UPDATE kv_cache SET value=?, expires=? WHERE ns='upload_session' AND key='active'",
                (json.dumps(expired_obj), past),
            )
            cache.conn.commit()
        assert cache.upload_session_get() is None
        row_after = cache.conn.execute(
            "SELECT 1 FROM kv_cache WHERE ns='upload_session' AND key='active'"
        ).fetchone()
        assert row_after is None

        # Stop semantics
        assert cache.upload_session_stop() is False
        cache.upload_session_start(title="Demo Stop", duration_minutes=30)
        assert cache.upload_session_stop() is True
        assert cache.upload_session_get() is None
    finally:
        cache.close()


# ---------------------------------------------------------------------------
# 3. Passive tg_client.py hooks (_on_channel_post, _flush_album_keys, delete)
# ---------------------------------------------------------------------------


def test_passive_hooks_skip_non_video_edits_duplicates_splits_undo_delete(isolated_env, monkeypatch):
    spy = _ZeroRpcSpy()
    mgr = _make_mgr(spy, monkeypatch)
    monkeypatch.setattr(tg_client, "tg_client_manager", mgr)
    monkeypatch.setattr(mgr, "_album_debounce_s", lambda: 0.0)

    sess = cache.upload_session_start(
        title="Demo Series",
        imdb_id="tt1234567",
        media_type="series",
        season=1,
        next_episode=1,
        auto_increment=True,
        channel_filter=str(CHAT_ID_A),
        duration_minutes=30,
    )
    assert sess["session_id"]

    async def _run():
        # Non-video files skipped without incrementing next_episode
        for idx, (fname, mime) in enumerate([
            ("Demo_Clip_01.srt", "application/x-subrip"),
            ("Demo_Cover.jpg", "image/jpeg"),
            ("Demo_Notes.nfo", "text/plain"),
        ], start=10):
            await mgr._on_channel_post(
                spy,
                _msg_with_opts(idx, CHAT_ID_A, fname, mime_type=mime, raw_bytes=b"meta"),
            )
        assert cache.upload_session_get()["next_episode"] == 1
        assert cache.upload_session_get()["tagged_count"] == 0

        # Channel filter restricts tagging to CHAT_ID_A
        await mgr._on_channel_post(
            spy,
            _msg_with_opts(99, CHAT_ID_B, "Other_Channel_Clip.mkv", raw_bytes=b"vid"),
        )
        assert cache.upload_tag_get(CHAT_ID_B, 99) is None
        assert cache.upload_session_get()["next_episode"] == 1

        # First valid video -> S01E01
        m1 = _msg_with_opts(101, CHAT_ID_A, "Demo_Clip_01.mkv", raw_bytes=b"v1")
        await mgr._on_channel_post(spy, m1)
        t1 = cache.upload_tag_get(CHAT_ID_A, 101)
        assert t1 is not None and (t1["season"], t1["episode"]) == (1, 1)
        assert cache.upload_session_get()["next_episode"] == 2
        assert cache.upload_session_get()["tagged_count"] == 1

        # Duplicate delivery skipped
        await mgr._on_channel_post(spy, m1)
        assert cache.upload_session_get()["next_episode"] == 2
        assert cache.upload_session_get()["tagged_count"] == 1

        # Edited post skipped (edit_date set)
        m_edit = _msg_with_opts(
            102, CHAT_ID_A, "Demo_Edited.mkv", raw_bytes=b"ve",
            edit_date=datetime.datetime(2026, 1, 2, tzinfo=datetime.timezone.utc),
        )
        await mgr._on_channel_post(spy, m_edit)
        assert cache.upload_tag_get(CHAT_ID_A, 102) is None
        assert cache.upload_session_get()["next_episode"] == 2

        # Split-part uploads (Part 1 / Part 2) share episode 2
        await mgr._on_channel_post(spy, _msg_with_opts(103, CHAT_ID_A, "Show_Part1.mkv", raw_bytes=b"p1"))
        await mgr._on_channel_post(spy, _msg_with_opts(104, CHAT_ID_A, "Show_Part2.mkv", raw_bytes=b"p2"))
        assert cache.upload_tag_get(CHAT_ID_A, 103)["episode"] == 2
        assert cache.upload_tag_get(CHAT_ID_A, 104)["episode"] == 2
        assert cache.upload_session_get()["next_episode"] == 3

        # Split-part uploads (.001 / .002) share episode 3
        await mgr._on_channel_post(spy, _msg_with_opts(105, CHAT_ID_A, "Sample_Reel.mkv.001", raw_bytes=b"r1"))
        await mgr._on_channel_post(spy, _msg_with_opts(106, CHAT_ID_A, "Sample_Reel.mkv.002", raw_bytes=b"r2"))
        assert cache.upload_tag_get(CHAT_ID_A, 105)["episode"] == 3
        assert cache.upload_tag_get(CHAT_ID_A, 106)["episode"] == 3
        assert cache.upload_session_get()["next_episode"] == 4
        assert cache.upload_session_get()["tagged_count"] == 5

        # Undo last removes msg 106, decrements count, and restores episode/split state
        undone = cache.upload_session_undo_last()
        assert undone is not None and undone["msg_id"] == 106
        assert cache.upload_tag_get(CHAT_ID_A, 106) is None
        after_undo = cache.upload_session_get()
        assert after_undo["tagged_count"] == 4
        assert after_undo["next_episode"] == 4
        assert after_undo["last_episode"] == 3
        assert after_undo["last_split_key"] == "sample_reel"
        assert cache.upload_session_undo_last() is None

        # Delete hook removes orphan upload_tags row
        await mgr._on_channel_delete(spy, [m1])
        assert cache.upload_tag_get(CHAT_ID_A, 101) is None

    asyncio.run(_run())
    assert spy.total_rpcs == 0


def test_passive_hook_album_batch_sorted_ascending(isolated_env, monkeypatch):
    spy = _ZeroRpcSpy()
    mgr = _make_mgr(spy, monkeypatch)
    monkeypatch.setattr(tg_client, "tg_client_manager", mgr)
    monkeypatch.setattr(mgr, "_album_debounce_s", lambda: 5.0)

    cache.upload_session_start(
        title="Album Demo",
        imdb_id="tt2345678",
        media_type="series",
        season=1,
        next_episode=1,
        auto_increment=True,
        duration_minutes=30,
    )

    async def _run():
        # Deliver out of order within the same media group
        for mid, fname in [(203, "VID_203.mp4"), (201, "VID_201.mp4"), (202, "VID_202.mp4")]:
            msg = _msg_with_opts(
                mid, CHAT_ID_A, fname, mime_type="video/mp4",
                raw_bytes=b"alb", media_group_id="grp_1",
            )
            await mgr._on_channel_post(spy, msg)

        album_keys = list(mgr._pending_albums.keys())
        assert album_keys
        mgr._flush_album_keys(album_keys)

    asyncio.run(_run())
    assert cache.upload_tag_get(CHAT_ID_A, 201)["episode"] == 1
    assert cache.upload_tag_get(CHAT_ID_A, 202)["episode"] == 2
    assert cache.upload_tag_get(CHAT_ID_A, 203)["episode"] == 3
    assert cache.upload_session_get()["next_episode"] == 4
    assert spy.total_rpcs == 0


# ---------------------------------------------------------------------------
# 4. list_unmatched_media excludes tagged files
# ---------------------------------------------------------------------------


def test_list_unmatched_media_excludes_tagged_files(isolated_env):
    m1 = _msg_with_opts(401, CHAT_ID_A, "VID_999.mp4", mime_type="video/mp4")
    m2 = _msg_with_opts(402, CHAT_ID_A, "VID_888.mp4", mime_type="video/mp4")
    cache.channel_upsert_messages([m1, m2])

    before_ids = {it["msg_id"] for it in cache.list_unmatched_media(limit=50)}
    assert {401, 402}.issubset(before_ids)

    cache.upload_tag_set(CHAT_ID_A, 401, title="Tagged Item", media_type="movie")
    after_ids = {it["msg_id"] for it in cache.list_unmatched_media(limit=50)}
    assert 401 not in after_ids
    assert 402 in after_ids


# ---------------------------------------------------------------------------
# 5. v1 backup/restore (export_user_data / import_user_data)
# ---------------------------------------------------------------------------


def test_user_data_backup_restore_upload_tags_atomic(tmp_path):
    db1 = tmp_path / "src.db"
    db2 = tmp_path / "dst.db"

    cache.close()
    cache.init(str(db1))
    try:
        cache.override_set("demo ov", title="Demo Override", imdb_id="tt1111111", media_type="movie")
        cache.upload_tag_set(
            CHAT_ID_A, 501, title="Demo Tag A", imdb_id="tt1234567",
            media_type="movie", poster_url="https://example.com/a.jpg",
        )
        cache.upload_tag_set(
            CHAT_ID_A, 502, title="Demo Tag B", anime_id="kitsu:42",
            media_type="series", season=1, episode=2,
        )
        exported = cache.export_user_data()
        assert exported["version"] == 1
        assert len(exported["upload_tags"]) == 2
        assert {t["msg_id"] for t in exported["upload_tags"]} == {501, 502}
    finally:
        cache.close()

    cache.init(str(db2))
    try:
        # Older v1 payload missing upload_tags imports cleanly
        legacy_payload = {
            "version": 1,
            "media_overrides": [],
            "watch_sessions": [],
            "show_map": [],
        }
        res_legacy = cache.import_user_data(legacy_payload)
        assert res_legacy["imported_upload_tags"] == 0

        # Invalid upload_tag rolls back entire transaction atomically
        bad_payload = {
            "version": 1,
            "media_overrides": [
                {"match_key": "should rollback", "title": "Rollback", "media_type": "movie"}
            ],
            "upload_tags": [
                {"chat_id": str(CHAT_ID_A), "msg_id": 601, "title": "Good Tag", "media_type": "movie"},
                {"chat_id": str(CHAT_ID_A), "msg_id": 602, "title": "Bad Tag", "poster_url": "http://insecure.example/x.jpg"},
            ],
        }
        with pytest.raises(ValueError):
            cache.import_user_data(bad_payload)
        assert cache.override_get("should rollback") is None
        assert cache.upload_tag_get(CHAT_ID_A, 601) is None

        # Valid export restores cleanly
        res_ok = cache.import_user_data(exported)
        assert res_ok["imported_upload_tags"] == 2
        t_a = cache.upload_tag_get(CHAT_ID_A, 501)
        t_b = cache.upload_tag_get(CHAT_ID_A, 502)
        assert t_a is not None and t_a["imdb_id"] == "tt1234567"
        assert t_b is not None and t_b["anime_id"] == "kitsu:42" and t_b["episode"] == 2
    finally:
        cache.close()


# ---------------------------------------------------------------------------
# 6. catalog.py & addon.py zero-RPC tag resolution + catalog/meta rules
# ---------------------------------------------------------------------------


def test_zero_rpc_stream_and_subtitles_for_tagged_imdb_and_anime(isolated_env, monkeypatch):
    monkeypatch.setattr(Config, "ENABLE_ANIME_KITSU", True)
    spy = _ZeroRpcSpy()
    mgr = _make_mgr(spy, monkeypatch)
    monkeypatch.setattr(addon, "tg_client_manager", mgr)
    monkeypatch.setattr(catalog, "tg_client_manager", mgr)
    monkeypatch.setattr(tg_client, "tg_client_manager", mgr)

    ext_calls = {"cinemeta": 0, "anime": 0}

    async def _spy_cinemeta(media_type, imdb_id):
        ext_calls["cinemeta"] += 1
        return {}

    async def _spy_anime(provider, ext_id, media_type=""):
        ext_calls["anime"] += 1
        return {}

    monkeypatch.setattr(addon, "get_metadata_from_cinemeta", _spy_cinemeta)
    monkeypatch.setattr(addon.meta_enricher, "get_anime_meta", _spy_anime)

    vid_movie = _msg_with_opts(301, CHAT_ID_A, "VID_999.mp4", mime_type="video/mp4", raw_bytes=b"m" * 512)
    sub_movie = _msg_with_opts(302, CHAT_ID_A, "VID_999.en.srt", mime_type="application/x-subrip", raw_bytes=b"1\n00:00:00,000 --> 00:00:01,000\nHi\n")
    vid_anime = _msg_with_opts(303, CHAT_ID_A, "VID_888.mp4", mime_type="video/mp4", raw_bytes=b"a" * 512)
    sub_anime = _msg_with_opts(304, CHAT_ID_A, "VID_888.eng.srt", mime_type="application/x-subrip", raw_bytes=b"1\n00:00:00,000 --> 00:00:01,000\nYo\n")
    cache.channel_upsert_messages([vid_movie, sub_movie, vid_anime, sub_anime])

    cache.upload_tag_set(
        CHAT_ID_A, 301, title="Demo Tagged Feature", imdb_id="tt1234567", media_type="movie", year=2025,
    )
    cache.upload_tag_set(
        CHAT_ID_A, 303, title="Demo Tagged Clip", anime_id="kitsu:42", media_type="series", season=1, episode=2,
    )

    async def _run():
        transport = httpx.ASGITransport(app=addon.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            r_ms = await ac.get("/stream/movie/tt1234567.json")
            assert r_ms.status_code == 200
            ms_streams = r_ms.json()["streams"]
            assert len(ms_streams) == 1
            assert f"/stream/file/{CHAT_ID_A}/301/" in ms_streams[0]["url"]
            assert len(ms_streams[0]["subtitles"]) == 1
            assert f"/stream/subtitle/{CHAT_ID_A}/302/" in ms_streams[0]["subtitles"][0]["url"]

            r_msub = await ac.get("/subtitles/movie/tt1234567.json")
            assert r_msub.status_code == 200
            assert len(r_msub.json()["subtitles"]) == 1

            r_as = await ac.get("/stream/series/kitsu:42:2.json")
            assert r_as.status_code == 200
            as_streams = r_as.json()["streams"]
            assert len(as_streams) == 1
            assert f"/stream/file/{CHAT_ID_A}/303/" in as_streams[0]["url"]
            assert len(as_streams[0]["subtitles"]) == 1
            assert f"/stream/subtitle/{CHAT_ID_A}/304/" in as_streams[0]["subtitles"][0]["url"]

            r_asub = await ac.get("/subtitles/series/kitsu:42:2.json")
            assert r_asub.status_code == 200
            assert len(r_asub.json()["subtitles"]) == 1

            assert spy.total_rpcs == 0
            assert ext_calls["cinemeta"] == 0
            assert ext_calls["anime"] == 0

            # Episode mismatch returns empty streams cleanly
            r_miss_anime = await ac.get("/stream/series/kitsu:42:9.json")
            assert r_miss_anime.status_code == 200
            assert r_miss_anime.json()["streams"] == []

            r_miss_imdb = await ac.get("/stream/series/tt1234567:1:5.json")
            assert r_miss_imdb.status_code == 200
            assert r_miss_imdb.json()["streams"] == []

            assert spy.total_rpcs == 0

    asyncio.run(_run())


def test_catalog_and_meta_apply_tags_override_priority_and_https_poster(isolated_env, monkeypatch):
    spy = _ZeroRpcSpy()
    mgr = _make_mgr(spy, monkeypatch)
    monkeypatch.setattr(addon, "tg_client_manager", mgr)
    monkeypatch.setattr(catalog, "tg_client_manager", mgr)
    monkeypatch.setattr(tg_client, "tg_client_manager", mgr)

    async def _noop_enrich(*args, **kwargs):
        return {}

    monkeypatch.setattr(addon.meta_enricher, "enrich", _noop_enrich)
    monkeypatch.setattr(addon.meta_enricher, "enrich_batch", _noop_enrich)
    monkeypatch.setattr(addon.meta_enricher, "enrich_batch_with_years", _noop_enrich)

    m_mov = _msg_with_opts(701, CHAT_ID_A, "Demo_Movie_S01E01.mkv", ts=1735689601.0)
    m_ep1 = _msg_with_opts(702, CHAT_ID_A, "VID_702.mp4", mime_type="video/mp4", ts=1735689602.0)
    m_ep2 = _msg_with_opts(703, CHAT_ID_A, "VID_703.mp4", mime_type="video/mp4", ts=1735689603.0)
    cache.channel_upsert_messages([m_mov, m_ep1, m_ep2])
    cache.message_cache_set_many([m_mov, m_ep1, m_ep2])

    # Fuzzy override that tag must beat
    cache.override_set(
        "demo movie s01e01",
        title="Fuzzy Wrong Title",
        year=1999,
        poster_url="https://example.com/fuzzy.jpg",
        description="Fuzzy desc",
        media_type="movie",
    )
    # Tag movie with S01E01 filename -> stays in movie catalog
    cache.upload_tag_set(
        CHAT_ID_A, 701,
        title="Tag Beats Fuzzy",
        year=2026,
        media_type="movie",
        poster_url="https://example.com/tag.jpg",
        description="Tag desc wins",
    )
    # Inject unsafe non-HTTPS poster directly into DB for msg 702 to confirm HTTPS-only enforcement
    cache.upload_tag_set(
        CHAT_ID_A, 702,
        title="Grouped Demo Series",
        media_type="series",
        season=1,
        episode=1,
        description="Series tag desc",
    )
    with cache._db_lock:
        cache.conn.execute(
            "UPDATE upload_tags SET poster_url='http://insecure.example/bad.jpg' WHERE chat_id=? AND msg_id=?",
            (str(CHAT_ID_A), 702),
        )
        cache.conn.commit()
    cache.upload_tag_set(
        CHAT_ID_A, 703,
        title="Grouped Demo Series",
        media_type="series",
        season=1,
        episode=2,
        description="Series tag desc",
    )
    with cache._db_lock:
        cache.conn.execute(
            "UPDATE upload_tags SET poster_url='javascript:alert(1)' WHERE chat_id=? AND msg_id=?",
            (str(CHAT_ID_A), 703),
        )
        cache.conn.commit()

    async def _run():
        transport = httpx.ASGITransport(app=addon.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            r_mov = await ac.get("/catalog/movie/tg-movies.json")
            assert r_mov.status_code == 200
            mov_metas = r_mov.json()["metas"]
            assert any(m["name"] == "Tag Beats Fuzzy" for m in mov_metas)
            mov_entry = next(m for m in mov_metas if m["name"] == "Tag Beats Fuzzy")
            assert mov_entry["poster"] == "https://example.com/tag.jpg"
            assert mov_entry["releaseInfo"] == "2026"
            assert "Tag desc wins" in mov_entry["description"]

            r_ser = await ac.get("/catalog/series/tg-series.json")
            assert r_ser.status_code == 200
            ser_metas = r_ser.json()["metas"]
            assert all(m["name"] != "Tag Beats Fuzzy" for m in ser_metas)
            ser_entry = next(m for m in ser_metas if m["name"] == "Grouped Demo Series")
            assert "http://insecure.example" not in (ser_entry.get("poster") or "")
            assert "javascript:" not in (ser_entry.get("poster") or "")

            # meta_handler on tgfile_
            r_mfile = await ac.get(f"/meta/movie/tgfile_{CHAT_ID_A}_701.json")
            assert r_mfile.status_code == 200
            mf = r_mfile.json()["meta"]
            assert mf["name"] == "Tag Beats Fuzzy"
            assert mf["poster"] == "https://example.com/tag.jpg"
            assert mf["releaseInfo"] == "2026"
            assert "Tag desc wins" in mf["description"]

            # meta_handler on tgshow_
            r_mshow = await ac.get(f"/meta/series/{ser_entry['id']}.json")
            assert r_mshow.status_code == 200
            ms = r_mshow.json()["meta"]
            assert ms["name"] == "Grouped Demo Series"
            assert len(ms["videos"]) == 2
            assert [(v["season"], v["episode"]) for v in ms["videos"]] == [(1, 1), (1, 2)]
            assert "http://insecure.example" not in (ms.get("poster") or "")
            assert "javascript:" not in (ms.get("poster") or "")
            assert "Series tag desc" in ms["description"]

    asyncio.run(_run())
    assert spy.total_rpcs == 0


# ---------------------------------------------------------------------------
# 7. Path-based family watch profiles & rate-limit bucket classification
# ---------------------------------------------------------------------------


def test_profile_path_middleware_and_rate_limit_classification(isolated_env, monkeypatch):
    spy = _ZeroRpcSpy()
    mgr = _make_mgr(spy, monkeypatch)
    monkeypatch.setattr(addon, "tg_client_manager", mgr)
    monkeypatch.setattr(catalog, "tg_client_manager", mgr)
    monkeypatch.setattr(tg_client, "tg_client_manager", mgr)
    monkeypatch.setattr(Config, "API_KEY", "testkey123")

    m_vid = _msg_with_opts(801, CHAT_ID_A, "Demo_Profile_Clip.mkv")
    cache.channel_upsert_messages([m_vid])
    cache.message_cache_set_many([m_vid])

    async def _run():
        transport = httpx.ASGITransport(app=addon.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            # API key enforced
            assert (await ac.get("/p/kids/manifest.json")).status_code == 403

            # Valid keyed profile manifest
            r_man = await ac.get("/testkey123/p/kids/manifest.json")
            assert r_man.status_code == 200
            man = r_man.json()
            assert man["id"] == "community.telegram.stremio.addon.p.kids"
            assert "SunilRoy-dev" in man["name"]
            assert "(kids)" in man["name"]

            # OPTIONS CORS * preserved
            r_opt = await ac.options(
                "/testkey123/p/kids/manifest.json",
                headers={
                    "Origin": "https://web.stremio.com",
                    "Access-Control-Request-Method": "GET",
                },
            )
            assert r_opt.status_code in (200, 204)
            assert r_opt.headers.get("access-control-allow-origin") == "*"

            # Stream URL propagates profile=kids
            r_str = await ac.get(f"/testkey123/p/kids/stream/movie/tgfile_{CHAT_ID_A}_801.json")
            assert r_str.status_code == 200
            streams = r_str.json()["streams"]
            assert streams and "profile=kids" in streams[0]["url"]

            # Preview propagates profile=kids
            r_prev = await ac.get(f"/testkey123/p/kids/preview/{CHAT_ID_A}/801")
            assert r_prev.status_code == 200
            assert "profile=kids" in r_prev.text

            # Catalog continues working and preserves %26 / %3F / %2B
            seen_raw_extra = []
            orig_extract = addon._extract_raw_extra

            def _capture_extra(req, fallback, marker):
                val = orig_extract(req, fallback, marker)
                seen_raw_extra.append(val)
                return val

            monkeypatch.setattr(addon, "_extract_raw_extra", _capture_extra)
            r_cat = await ac.get("/testkey123/p/kids/catalog/movie/tg-movies/search=A%26B%3FC%2BD.json")
            assert r_cat.status_code == 200
            assert seen_raw_extra and "A%26B%3FC%2BD" in seen_raw_extra[-1]
            monkeypatch.setattr(addon, "_extract_raw_extra", orig_extract)

            # Reject traversal, uppercase, and reserved prefixes directly in ASGI middleware
            # (httpx normalizes unencoded /../ dot-segments client-side per RFC 3986)
            for raw_bad in (
                "/testkey123/p/../manifest.json",
                "/testkey123/p/kids/../secret/manifest.json",
                "/testkey123/p/kids/catalog/movie/tg-movies/../../manifest.json",
                "/testkey123/p/Kids/manifest.json",
                "/configure/p/kids/manifest.json",
                "/stream/p/kids/manifest.json",
                "/p/p/kids/manifest.json",
            ):
                seen_scopes = []

                async def _inner_app(scope, receive, send):
                    seen_scopes.append(scope)

                mw = addon._ProfilePathMiddleware(_inner_app)
                await mw(
                    {"type": "http", "path": raw_bad, "raw_path": raw_bad.encode("latin-1")},
                    lambda: None,
                    lambda msg: None,
                )
                assert len(seen_scopes) == 1
                assert seen_scopes[0]["path"] == raw_bad
                assert not (seen_scopes[0].get("state") or {}).get("profile")

            for bad_path in (
                "/testkey123/p/%2e%2e/manifest.json",
                "/testkey123/p/Kids/manifest.json",
                "/configure/p/kids/manifest.json",
                "/stream/p/kids/manifest.json",
                "/p/p/kids/manifest.json",
            ):
                r_bad = await ac.get(bad_path)
                assert r_bad.status_code in (400, 403, 404), f"Expected rejection for {bad_path}, got {r_bad.status_code}"

            # Rate limit bucket classification: /playlist.m3u and /p/kids/playlist.m3u -> "api"
            buckets = []

            async def _spy_rl(req, bucket):
                buckets.append((req.url.path, bucket))
                return True, 100, {}

            monkeypatch.setattr(Config, "RATE_LIMIT_ENABLED", True)
            monkeypatch.setattr(addon, "check_rate_limit", _spy_rl)
            assert (await ac.get("/testkey123/playlist.m3u")).status_code == 200
            assert (await ac.get("/testkey123/p/kids/playlist.m3u")).status_code == 200
            assert all(b == "api" for _, b in buckets)
            assert len(buckets) == 2

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 8. GET /playlist.m3u export
# ---------------------------------------------------------------------------


def test_playlist_m3u_security_grouping_and_sanitization(isolated_env, monkeypatch):
    spy = _ZeroRpcSpy()
    mgr = _make_mgr(spy, monkeypatch)
    monkeypatch.setattr(addon, "tg_client_manager", mgr)
    monkeypatch.setattr(catalog, "tg_client_manager", mgr)
    monkeypatch.setattr(Config, "API_KEY", "plsecret")
    monkeypatch.setattr(hls, "is_available", lambda: False)

    msgs = [
        _msg_with_opts(901, CHAT_ID_A, "Demo_Single.mp4", mime_type="video/mp4", ts=1735689601.0),
        _msg_with_opts(902, CHAT_ID_A, "Show_Part1.mkv", ts=1735689602.0),
        _msg_with_opts(903, CHAT_ID_A, "Show_Part2.mkv", ts=1735689603.0),
        _msg_with_opts(904, CHAT_ID_A, "Demo_Sub.en.srt", mime_type="application/x-subrip", ts=1735689604.0),
        _msg_with_opts(905, CHAT_ID_A, "Demo_Info.nfo", mime_type="text/plain", ts=1735689605.0),
        _msg_with_opts(906, CHAT_ID_A, "Demo_Poster.jpg", mime_type="image/jpeg", ts=1735689606.0),
    ]
    cache.channel_upsert_messages(msgs)

    # Inject control characters and quote into tag title (simulate dirty imported row)
    cache.upload_tag_set(CHAT_ID_A, 901, title="Safe Title", media_type="movie")
    with cache._db_lock:
        cache.conn.execute(
            "UPDATE upload_tags SET title=? WHERE chat_id=? AND msg_id=?",
            ('Clean\r\n#EXTINF:-1,Forged\x00"Quote', str(CHAT_ID_A), 901),
        )
        cache.conn.commit()

    async def _run():
        transport = httpx.ASGITransport(app=addon.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            assert (await ac.get("/playlist.m3u")).status_code == 403

            r = await ac.get("/plsecret/playlist.m3u")
            assert r.status_code == 200
            ct = r.headers.get("content-type", "").lower()
            assert "audio/x-mpegurl" in ct and "charset=utf-8" in ct
            assert "no-store" in r.headers.get("cache-control", "").lower()
            assert r.headers.get("x-content-type-options", "").lower() == "nosniff"

            text = r.text
            assert text.startswith("#EXTM3U\n")
            assert "Demo_Sub.en.srt" not in text
            assert "Demo_Info.nfo" not in text
            assert "Demo_Poster.jpg" not in text
            assert "\r" not in text
            assert "\x00" not in text
            extinf_lines = [ln for ln in text.splitlines() if ln.startswith("#EXTINF:")]
            assert len(extinf_lines) == 2  # single video + 1 grouped split
            assert f"/stream/split/{CHAT_ID_A}/902,903/" in text
            assert 'tvg-name="Clean #EXTINF:-1,Forged Quote"' in text
            assert "\n#EXTINF:-1,Forged" not in text

    asyncio.run(_run())
    assert spy.total_rpcs == 0


# ---------------------------------------------------------------------------
# 9. wizard.py config warnings + 7 new endpoints + UI/JS checks
# ---------------------------------------------------------------------------


def _req_with_host(host: str):
    return SimpleNamespace(headers={"host": host}, url=SimpleNamespace(hostname=host.split(":")[0]))


def test_wizard_config_warnings_all_rules_and_no_secret_leaks():
    # Rule 1: BOT_TOKEN only
    w_bot = wizard._build_config_warnings({
        "BOT_TOKEN": "123456:SECRET_BOT_TOK",
        "USER_SESSION_STRING": "",
        "MONTHLY_BANDWIDTH_WARN_GB": 0,
        "MONTHLY_BANDWIDTH_CAP_GB": 0,
        "ENABLE_ANIME_KITSU": False,
        "ADDON_URL": "https://demo.example.com",
        "TELEGRAM_CHANNEL_ID": str(CHAT_ID_A),
    })
    assert any("2 GB" in w["title"] for w in w_bot)
    assert "SECRET_BOT_TOK" not in json.dumps(w_bot)
    assert str(CHAT_ID_A) not in json.dumps(w_bot)

    w_both = wizard._build_config_warnings({
        "BOT_TOKEN": "123456:SECRET_BOT_TOK",
        "USER_SESSION_STRING": "SESSION_SECRET_VALUE",
    })
    assert not any("2 GB" in w["title"] for w in w_both)
    assert "SESSION_SECRET_VALUE" not in json.dumps(w_both)

    # Rule 2: Bandwidth warn >= cap
    w_bw = wizard._build_config_warnings({
        "MONTHLY_BANDWIDTH_WARN_GB": 50.0,
        "MONTHLY_BANDWIDTH_CAP_GB": 50.0,
    })
    assert any("Bandwidth warning" in w["title"] for w in w_bw)
    w_bw_ok = wizard._build_config_warnings({
        "MONTHLY_BANDWIDTH_WARN_GB": 40.0,
        "MONTHLY_BANDWIDTH_CAP_GB": 50.0,
    })
    assert not any("Bandwidth warning" in w["title"] for w in w_bw_ok)

    # Rule 3: Anime lookup enabled info tip
    w_anime = wizard._build_config_warnings({"ENABLE_ANIME_KITSU": True})
    assert any(w["level"] == "info" and "Anime" in w["title"] for w in w_anime)
    w_anime_off = wizard._build_config_warnings({"ENABLE_ANIME_KITSU": False})
    assert not any("Anime" in w["title"] for w in w_anime_off)

    # Rule 4: Localhost ADDON_URL accessed from non-loopback host
    w_local = wizard._build_config_warnings(
        {"ADDON_URL": "http://localhost:8000"},
        request=_req_with_host("demo.example.com"),
    )
    assert any("localhost" in w["title"] for w in w_local)
    w_local_loop = wizard._build_config_warnings(
        {"ADDON_URL": "http://localhost:8000"},
        request=_req_with_host("127.0.0.1:8000"),
    )
    assert not any("localhost" in w["title"] for w in w_local_loop)
    w_https = wizard._build_config_warnings(
        {"ADDON_URL": "https://demo.example.com"},
        request=_req_with_host("demo.example.com"),
    )
    assert not any("localhost" in w["title"] for w in w_https)


def test_wizard_upload_endpoints_security_ui_and_js_syntax(isolated_env, monkeypatch):
    tmp_path, _, _ = isolated_env
    config_store.save_file_config({
        "API_ID": "12345",
        "API_HASH": "abcdef0123456789",
        "BOT_TOKEN": "12345:MYSECRETTOKEN",
        "TELEGRAM_CHANNEL_ID": f"{CHAT_ID_A},{CHAT_ID_B}",
        "CONFIG_PASSWORD": "strongpassword1!",
        "ADDON_URL": "https://demo.example.com",
    })
    Config.apply_file_overrides()

    test_app = FastAPI()
    test_app.include_router(wizard.router)
    token = wizard._issue_session()
    auth_hdr = {"x-wizard-token": token}

    async def _run():
        transport = httpx.ASGITransport(app=test_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            # 1. Auth 403 without session
            assert (await ac.get("/configure/upload-session")).status_code == 403
            assert (await ac.post("/configure/upload-session/start", json={})).status_code == 403
            assert (await ac.post("/configure/upload-session/stop", json={})).status_code == 403
            assert (await ac.post("/configure/upload-session/undo", json={})).status_code == 403
            assert (await ac.get("/configure/upload-tags")).status_code == 403
            assert (await ac.post("/configure/upload-tags", json={})).status_code == 403
            assert (await ac.delete("/configure/upload-tags/1/100")).status_code == 403

            # 2. CSRF 403 (cookie-only + cross-site header)
            csrf_hdr = {"sec-fetch-site": "cross-site"}
            ac.cookies.set(wizard.WIZARD_COOKIE, token, path="/configure")
            for method, path in [
                ("POST", "/configure/upload-session/start"),
                ("POST", "/configure/upload-session/stop"),
                ("POST", "/configure/upload-session/undo"),
                ("POST", "/configure/upload-tags"),
                ("DELETE", "/configure/upload-tags/1/100"),
            ]:
                r_csrf = await ac.request(method, path, headers=csrf_hdr, json={})
                assert r_csrf.status_code == 403, f"Expected CSRF 403 on {method} {path}"
            ac.cookies.clear()

            # 3. 415 non-JSON (form-encoded)
            form_hdr = {**auth_hdr, "content-type": "application/x-www-form-urlencoded"}
            for method, path in [
                ("POST", "/configure/upload-session/start"),
                ("POST", "/configure/upload-session/stop"),
                ("POST", "/configure/upload-session/undo"),
                ("POST", "/configure/upload-tags"),
                ("DELETE", "/configure/upload-tags/1/100"),
            ]:
                r_415 = await ac.request(method, path, headers=form_hdr, content="a=1")
                assert r_415.status_code == 415, f"Expected 415 on {method} {path}"

            # 4. 400 invalid input
            r_bad_sess = await ac.post(
                "/configure/upload-session/start",
                headers=auth_hdr,
                json={"title": "Demo", "imdb_id": "invalid"},
            )
            assert r_bad_sess.status_code == 400

            r_bad_tag = await ac.post(
                "/configure/upload-tags",
                headers=auth_hdr,
                json={"channel_index": 1, "msg_id": 100, "poster_url": "http://bad.example/x.jpg", "title": "X"},
            )
            assert r_bad_tag.status_code == 400

            r_bad_del = await ac.delete("/configure/upload-tags/abc/xyz", headers=auth_hdr)
            assert r_bad_del.status_code == 400

            # 5. 404 unknown channel / tag
            r_404_ch = await ac.post(
                "/configure/upload-tags",
                headers=auth_hdr,
                json={"channel_index": 99, "msg_id": 100, "title": "Demo", "media_type": "movie"},
            )
            assert r_404_ch.status_code == 404
            r_404_del_ch = await ac.delete("/configure/upload-tags/99/100", headers=auth_hdr)
            assert r_404_del_ch.status_code == 404
            r_404_del_tag = await ac.delete("/configure/upload-tags/1/99999", headers=auth_hdr)
            assert r_404_del_tag.status_code == 404

            # 6. Full flow & zero raw private chat_id leaks
            r_start = await ac.post(
                "/configure/upload-session/start",
                headers=auth_hdr,
                json={
                    "title": "Wizard Demo Show",
                    "imdb_id": "tt1234567",
                    "media_type": "series",
                    "season": 1,
                    "next_episode": 1,
                    "channel_index": 1,
                    "duration_minutes": 30,
                },
            )
            assert r_start.status_code == 200
            r_get = await ac.get("/configure/upload-session", headers=auth_hdr)
            assert r_get.status_code == 200
            assert r_get.json()["session"]["channel_index"] == 1

            # Quick-tag an episode
            r_tag = await ac.post(
                "/configure/upload-tags",
                headers=auth_hdr,
                json={
                    "channel_index": 1,
                    "msg_id": 111,
                    "title": "Wizard Tagged Clip",
                    "imdb_id": "tt7654321",
                    "media_type": "movie",
                    "poster_url": "https://example.com/p.jpg",
                },
            )
            assert r_tag.status_code == 200

            r_list = await ac.get("/configure/upload-tags", headers=auth_hdr)
            assert r_list.status_code == 200
            assert len(r_list.json()["tags"]) == 1

            # Auto-tag one message via cache so undo has an item to revert
            cache.upload_tag_apply_to_messages([_msg_with_opts(112, CHAT_ID_A, "Demo_Auto.mkv")])
            r_undo = await ac.post("/configure/upload-session/undo", headers=auth_hdr)
            assert r_undo.status_code == 200
            assert r_undo.json()["undone"]["msg_id"] == 112

            r_del = await ac.delete("/configure/upload-tags/1/111", headers=auth_hdr)
            assert r_del.status_code == 200 and r_del.json()["deleted"] is True

            r_stop = await ac.post("/configure/upload-session/stop", headers=auth_hdr)
            assert r_stop.status_code == 200 and r_stop.json()["stopped"] is True

            for resp in (r_start, r_get, r_tag, r_list, r_undo, r_del, r_stop):
                assert str(CHAT_ID_A) not in resp.text
                assert str(CHAT_ID_B) not in resp.text

            # Render /configure HTML and verify markers + no raw chat_id leaks + node --check
            ac.cookies.set(wizard.WIZARD_COOKIE, token, path="/configure")
            r_page = await ac.get("/configure")
            assert r_page.status_code == 200
            assert 'id="profileLinksBox"' in r_page.text
            assert 'id="secUploadSession"' in r_page.text
            id_lines = [
                ln for ln in r_page.text.splitlines()
                if str(CHAT_ID_A) in ln or str(CHAT_ID_B) in ln
            ]
            assert all('id="f_TELEGRAM_CHANNEL_ID"' in ln for ln in id_lines), (
                f"Unexpected raw chat_id leak in /configure HTML: {id_lines}"
            )
            _check_inline_scripts_with_node(r_page.text, "configure", tmp_path)

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 10. Landing page details
# ---------------------------------------------------------------------------


def test_landing_page_compatibility_and_attribution(isolated_env):
    async def _run():
        transport = httpx.ASGITransport(app=addon.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            r = await ac.get("/")
            assert r.status_code == 200
            html = r.text
            assert "Nuvio" in html
            assert "/p/name/manifest.json" in html
            assert "SunilRoy-dev" in html
            assert "PolyForm NC 1.0.0" in html
            assert "https://github.com/SunilRoy-dev/stremio-telegram-debrid" in html

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 11. Neutrality & hygiene check on this test module
# ---------------------------------------------------------------------------


def test_new_test_file_neutrality_and_hygiene():
    text = Path(__file__).read_text(encoding="utf-8")
    banned_tokens = [
        "anti" + "gravity",
        "cla" + "ude",
        "gem" + "ini",
        "open" + "ai",
        "chat" + "gpt",
        "cop" + "ilot",
        "co-authored-" + "by",
        "money " + "heist",
        "attack on " + "titan",
        "pir" + "acy",
        "tor" + "rent",
    ]
    lower = text.lower()
    for tok in banned_tokens:
        assert tok not in lower, f"Disallowed token found in test file: {tok}"
