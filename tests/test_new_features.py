"""Offline integration and unit tests for search, overrides, subtitles, sync, HLS tracks, metrics, wizard UX, and repo hygiene."""

import asyncio
import datetime
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from urllib.parse import quote

import httpx
import pytest
from fastapi import FastAPI
from pyrogram.errors import FloodWait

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
CHAT_ID_2 = -1009876543210
HAS_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))

_SKIP_DIRS = {".git", "__pycache__", ".pytest_cache", ".venv", "venv", "node_modules"}
_BINARY_EXTS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".svg",
    ".db", ".sqlite", ".sqlite3", ".wal", ".shm",
    ".pyc", ".pyo", ".so", ".bin", ".zip", ".tar", ".gz",
    ".mp4", ".mkv", ".ts", ".mov", ".avi", ".webm", ".woff", ".woff2", ".ttf",
}

# Build patterns from split pieces so this test file contains no literal restricted names.
_RESTRICTED_REPO_PATTERNS = [
    r"\b" + "".join(["anti", "gravity"]) + r"\b",
    r"\b" + "".join(["clau", "de"]) + r"\b",
    r"\b" + "".join(["gem", "ini"]) + r"\b",
    r"\b" + "".join(["open", "ai"]) + r"\b",
    r"\b" + "".join(["chat", "gpt"]) + r"\b",
    r"\b" + "".join(["gpt", "-", "4"]) + r"\b",
    r"\b" + "".join(["gpt", "-", "5"]) + r"\b",
    r"\b" + "".join(["anthro", "pic"]) + r"\b",
    r"\b" + "".join(["co", "pilot"]) + r"\b",
    r"\b" + "".join(["cur", "sor"]) + r"\s+" + "".join(["a", "i"]) + r"\b",
    r"\b" + "".join(["jet", "ski"]) + r"\b",
    r"\b" + "".join(["deep", "mind"]) + r"\b",
    r"\b" + "".join(["cod", "ex"]) + r"\b",
    r"\b" + "".join(["l", "l", "m"]) + r"\s+" + "".join(["ag", "ent"]) + r"\b",
    r"\b" + "".join(["a", "i"]) + r"[- ]" + "".join(["gen", "erated"]) + r"\b",
    r"\b" + "".join(["a", "i"]) + r"[- ]" + "".join(["ass", "isted"]) + r"\b",
]

_SECRET_EXPORT_KEYS = {
    "API_ID", "API_HASH", "STRING_SESSION", "USER_SESSION_STRING", "BOT_TOKEN",
    "API_KEY", "CONFIG_PASSWORD", "SETUP_TOKEN", "TMDB_API_KEY",
    "TELEGRAM_CHANNEL_ID", "TELEGRAM_LOG_CHANNEL_ID", "LOG_CHANNEL_ID",
    "ADDON_URL", "DISABLE_WIZARD",
}


class _SpyTGClient(LocalFileTelegramClient):
    """Offline Telegram stub counting RPC calls."""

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

    async def get_chat_history(self, chat_id, limit=50):
        self.history_calls += 1
        if False:
            yield None

    async def get_messages(self, chat_id, message_ids):
        self.get_messages_calls += 1
        ids = message_ids if isinstance(message_ids, list) else [message_ids]
        return [self.messages[i] for i in ids if i in self.messages]


def _make_mgr(spy: _SpyTGClient, monkeypatch, channel_ids=None, rpc_gap: float = 0.5):
    ch_ids = list(channel_ids) if channel_ids is not None else [CHAT_ID]
    monkeypatch.setattr(Config, "TELEGRAM_CHANNEL_ID", ",".join(str(c) for c in ch_ids))
    monkeypatch.setattr(Config, "TG_MIN_RPC_GAP", rpc_gap)
    mgr = tg_client.TelegramClientManager()
    mgr.client = spy
    mgr.is_running = True
    mgr._resolved_chat_ids = set(ch_ids)
    mgr._last_sync_at = time.time()
    mgr._flood_wait_until = 0.0
    if hasattr(mgr, "_flood_wait_mono"):
        mgr._flood_wait_mono = 0.0
    if hasattr(mgr, "_fatal_error"):
        mgr._fatal_error = None
    return mgr


def _patch_no_meta_network(monkeypatch):
    import addon

    async def _empty(*args, **kwargs):
        return {}

    async def _forbid_http(*args, **kwargs):
        raise AssertionError("Unexpected live metadata HTTP request")

    monkeypatch.setattr(addon.meta_enricher, "enrich", _empty)
    monkeypatch.setattr(addon.meta_enricher, "enrich_batch", _empty)
    monkeypatch.setattr(addon.meta_enricher, "enrich_batch_with_years", _empty)
    monkeypatch.setattr(metadata, "_get_client", _forbid_http)


def _msg_with_date(
    msg_id,
    chat_id,
    file_name,
    ts_epoch,
    size_bytes=256,
    mime_type="video/x-matroska",
    caption="",
    media_group_id=None,
):
    dt = datetime.datetime.fromtimestamp(ts_epoch, tz=datetime.timezone.utc)
    m = FakeMessage(
        msg_id, chat_id, file_name,
        raw_bytes=b"\x1a\x45\xdf\xa3" + b"0" * max(0, size_bytes - 4),
        mime_type=mime_type,
        caption=caption,
        date=dt,
    )
    if media_group_id is not None:
        m.media_group_id = media_group_id
    return m


def _has_msg_id(meta_id: str, msg_id: int) -> bool:
    return bool(re.search(rf"[_ ,]{msg_id}(?:$|[,_])", meta_id))


@pytest.fixture
def isolated_wizard(tmp_path, monkeypatch, isolated_cache):
    data_dir = tmp_path / "wiz_data"
    cfg_file = data_dir / "config.json"
    monkeypatch.setattr(config_store, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(config_store, "CONFIG_FILE", str(cfg_file))

    for env_key in (
        "CONFIG_PASSWORD", "API_ID", "API_HASH", "API_KEY", "BOT_TOKEN",
        "USER_SESSION_STRING", "TELEGRAM_CHANNEL_ID", "SETUP_TOKEN",
    ):
        monkeypatch.delenv(env_key, raising=False)

    orig = {
        k: getattr(Config, k)
        for k in (
            "DISABLE_WIZARD", "CONFIG_PASSWORD", "API_KEY", "API_ID", "API_HASH",
            "BOT_TOKEN", "USER_SESSION_STRING", "TELEGRAM_CHANNEL_ID", "LOG_CHANNEL_ID",
            "TMDB_API_KEY", "FAST_SEARCH_BUDGET_S", "ENABLE_CHANNEL_CATALOGS",
            "ALBUM_DEBOUNCE_S", "ENABLE_GAP_SYNC",
        )
        if hasattr(Config, k)
    }
    Config.DISABLE_WIZARD = False
    Config.CONFIG_PASSWORD = ""
    wizard._sessions.clear()
    for attr in ("_failed_logins", "_global_failed_logins", "_login_attempts"):
        if hasattr(wizard, attr):
            getattr(wizard, attr).clear()
    wizard._logged_setup_token_id = None

    yield data_dir, cfg_file

    for k, v in orig.items():
        setattr(Config, k, v)
    wizard._sessions.clear()
    for attr in ("_failed_logins", "_global_failed_logins", "_login_attempts"):
        if hasattr(wizard, attr):
            getattr(wizard, attr).clear()
    wizard._logged_setup_token_id = None


# ---------------------------------------------------------------------------
# 1. SQLite FTS5 search & channel_recent_messages
# ---------------------------------------------------------------------------

def test_fts5_search_modes_fallback_and_recent_messages(isolated_cache, monkeypatch):
    base_ts = 1735689600  # 2025-01-01T00:00:00Z
    msgs = [
        _msg_with_date(1, CHAT_ID, "Café_Observatory_2026.mkv", base_ts + 10),
        _msg_with_date(2, CHAT_ID, "Alpine_Expedition_2025.mp4", base_ts + 30, mime_type="video/mp4"),
        _msg_with_date(3, CHAT_ID, "Harbor Timelapse 2024.mkv", base_ts + 20),
        _msg_with_date(4, CHAT_ID_2, "Coastal_Study_2026.mkv", base_ts + 40),
    ]
    cache.channel_upsert_messages(msgs)

    stats = cache.get_stats()
    assert isinstance(stats["fts_enabled"], bool)
    assert "overrides_count" in stats
    assert "channel_cursors_count" in stats

    chats = [CHAT_ID, CHAT_ID_2]
    # Accent folding, prefix, multi-token, typo fallback
    for query, expected_id in [
        ("cafe observatory", 1),
        ("observ", 1),
        ("exped", 2),
        ("alpine 2025", 2),
        ("harbor 2024", 3),
        ("observtory", 1),
        ("exepdition", 2),
    ]:
        rows = cache.channel_query_messages(chats, query, limit=20)
        ids = [m.id for m in rows]
        assert expected_id in ids, f"Query {query!r} missed msg_id {expected_id}: got {ids}"

    # Verify non-FTS fallback returns matching rows cleanly
    monkeypatch.setattr(cache, "_fts_enabled", False)
    assert 1 in [m.id for m in cache.channel_query_messages(chats, "cafe observ", limit=20)]
    assert 2 in [m.id for m in cache.channel_query_messages(chats, "alpine 2025", limit=20)]

    # channel_recent_messages ordering: (date DESC, msg_id DESC)
    assert [r["msg_id"] for r in cache.channel_recent_messages(limit=10, offset=0)] == [4, 2, 3, 1]
    assert [r["msg_id"] for r in cache.channel_recent_messages(limit=2, offset=1)] == [2, 3]
    assert [r["msg_id"] for r in cache.channel_recent_messages(limit=10, offset=0, chat_id=CHAT_ID)] == [2, 3, 1]

    # Delete syncs FTS index
    cache.channel_delete_messages(CHAT_ID, [1])
    monkeypatch.setattr(cache, "_fts_enabled", bool(stats["fts_enabled"]))
    after_del = [m.id for m in cache.channel_query_messages(chats, "observatory", limit=20)]
    assert 1 not in after_del


# ---------------------------------------------------------------------------
# 2. media_overrides CRUD + catalog/meta/stream integration
# ---------------------------------------------------------------------------

def test_media_overrides_crud_and_longest_match(isolated_cache):
    o1 = cache.override_set(
        "Harbor_Clip", title="Harbor Short", imdb_id="tt1111111", year=2024, media_type="movie", notes="short"
    )
    assert o1["match_key"] == "harbor clip"
    assert o1["imdb_id"] == "tt1111111"

    cache.override_set(
        "Harbor Clip Extended", title="Harbor Extended", imdb_id="tt2222222", year=2025, media_type="movie"
    )

    got = cache.override_get("harbor.clip")
    assert got is not None and got["title"] == "Harbor Short"

    # Longest token-bounded match wins
    matched = cache.override_match_text("Harbor.Clip.Extended.1080p.mkv")
    assert matched is not None and matched["title"] == "Harbor Extended"

    # Non-token-bounded substring must not match
    assert cache.override_match_text("HarborClipping.2024.mkv") is None

    assert len(cache.override_list(limit=50)) == 2
    assert cache.get_stats()["overrides_count"] == 2

    assert cache.override_delete("harbor clip") is True
    assert cache.override_delete("harbor clip") is False
    assert cache.override_get("harbor clip") is None
    assert cache.get_stats()["overrides_count"] == 1


def test_media_overrides_across_catalog_meta_and_stream(isolated_cache, monkeypatch):
    import addon

    monkeypatch.setattr(Config, "API_KEY", "")
    monkeypatch.setattr(Config, "RATE_LIMIT_ENABLED", False)
    _patch_no_meta_network(monkeypatch)

    msg = _msg_with_date(101, CHAT_ID, "RAW_CAM_0042.mp4", 1735689600, size_bytes=4096, mime_type="video/mp4")
    spy = _SpyTGClient([msg])
    mgr = _make_mgr(spy, monkeypatch)
    monkeypatch.setattr(addon, "tg_client_manager", mgr)
    monkeypatch.setattr(catalog, "tg_client_manager", mgr)
    monkeypatch.setattr(tg_client, "tg_client_manager", mgr)

    # Simulate already-cached live message (as produced by passive upload handler)
    cache.channel_upsert_messages([msg])
    cache.message_cache_set(msg)
    mgr._live_msg_cache[(str(CHAT_ID), 101)] = msg

    cache.override_set(
        "RAW_CAM_0042",
        title="Harbor Survey",
        imdb_id="tt1234567",
        year=2025,
        media_type="movie",
        notes="camera archive",
    )

    async def _run():
        transport = httpx.ASGITransport(app=addon.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            rc = await ac.get("/catalog/movie/tg-movies.json")
            assert rc.status_code == 200
            target_meta = next((m for m in rc.json()["metas"] if _has_msg_id(m["id"], 101)), None)
            assert target_meta is not None
            assert "Harbor Survey" in target_meta["name"]

            rm = await ac.get(f"/meta/movie/tgfile_{CHAT_ID}_101.json")
            assert rm.status_code == 200
            meta_obj = rm.json()["meta"]
            assert "Harbor Survey" in meta_obj["name"]
            assert "2025" in str(meta_obj.get("releaseInfo", meta_obj.get("year", "")))

            rs = await ac.get("/stream/movie/tt1234567.json")
            assert rs.status_code == 200
            streams = rs.json().get("streams", [])
            assert streams, f"Expected override stream for tt1234567, got: {rs.json()}"
            assert f"/stream/file/{CHAT_ID}/101/" in streams[0]["url"]

        assert spy.total_rpcs == 0

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 3. Companion .srt / .vtt subtitles discovery (0 extra TG RPCs)
# ---------------------------------------------------------------------------

def test_companion_subtitles_discovery_zero_rpc(isolated_cache, monkeypatch):
    import addon

    monkeypatch.setattr(Config, "API_KEY", "")
    monkeypatch.setattr(Config, "RATE_LIMIT_ENABLED", False)
    _patch_no_meta_network(monkeypatch)

    vid = _msg_with_date(201, CHAT_ID, "Coastal_Survey_2026.1080p.mkv", 1735689600, size_bytes=2048)
    sub_en = _msg_with_date(
        202, CHAT_ID, "Coastal_Survey_2026.en.srt", 1735689610, size_bytes=128, mime_type="application/x-subrip"
    )
    sub_fr = _msg_with_date(
        203, CHAT_ID, "Coastal_Survey_2026.fr.vtt", 1735689620, size_bytes=128, mime_type="text/vtt"
    )
    sub_other = _msg_with_date(
        204, CHAT_ID, "Unrelated_Archive_2020.en.srt", 1735689630, size_bytes=128, mime_type="application/x-subrip"
    )
    # Exact-stem isolation edge case: cam_001.mp4 must not cross-match cam_002.eng.srt
    cam_sub1 = _msg_with_date(205, CHAT_ID, "cam_001.eng.srt", 1735689640, size_bytes=64, mime_type="application/x-subrip")
    cam_sub2 = _msg_with_date(206, CHAT_ID, "cam_002.eng.srt", 1735689650, size_bytes=64, mime_type="application/x-subrip")
    split_sub1 = _msg_with_date(207, CHAT_ID, "Cafe_Demo_2025.Part1.vtt", 1735689660, size_bytes=64, mime_type="text/vtt")
    split_sub2 = _msg_with_date(208, CHAT_ID, "Cafe_Demo_2025.eng.srt", 1735689670, size_bytes=64, mime_type="application/x-subrip")

    cache.channel_upsert_messages([vid, sub_en, sub_fr, sub_other, cam_sub1, cam_sub2, split_sub1, split_sub2])
    cache.message_cache_set(vid)

    comp = cache.channel_find_companion_subtitles("Coastal_Survey_2026", limit=20)
    comp_ids = {r["msg_id"] for r in comp}
    assert {202, 203}.issubset(comp_ids)
    assert 204 not in comp_ids

    cam_comp = {r["msg_id"] for r in cache.channel_find_companion_subtitles("cam_001.mp4", limit=20)}
    assert 205 in cam_comp
    assert 206 not in cam_comp

    split_comp = {r["msg_id"] for r in cache.channel_find_companion_subtitles("Cafe_Demo_2025.Part1.mp4", limit=20)}
    assert {207, 208}.issubset(split_comp)

    spy = _SpyTGClient([vid, sub_en, sub_fr, sub_other])
    mgr = _make_mgr(spy, monkeypatch)
    mgr._live_msg_cache[(str(CHAT_ID), 201)] = vid
    monkeypatch.setattr(addon, "tg_client_manager", mgr)
    monkeypatch.setattr(catalog, "tg_client_manager", mgr)
    monkeypatch.setattr(tg_client, "tg_client_manager", mgr)

    async def _run():
        found = await catalog.find_subtitles_for_video(
            "Coastal_Survey_2026.1080p.mkv", cached_messages=[sub_en, sub_fr]
        )
        urls = [s["url"] for s in found]
        assert len(urls) == len(set(urls))
        assert any("/202/" in u for u in urls)
        assert any("/203/" in u for u in urls)
        assert not any("/204/" in u for u in urls)

        transport = httpx.ASGITransport(app=addon.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            rs = await ac.get(f"/subtitles/movie/tgfile_{CHAT_ID}_201.json")
            assert rs.status_code == 200
            sub_urls = [s["url"] for s in rs.json().get("subtitles", [])]
            assert any("/202/" in u for u in sub_urls)
            assert any("/203/" in u for u in sub_urls)
            assert not any("/204/" in u for u in sub_urls)

        assert spy.total_rpcs == 0

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 4. channel_cursors persistence + gap catch-up sync + album debounce
# ---------------------------------------------------------------------------

def test_channel_cursors_persist_across_reopen(tmp_path):
    db_file = tmp_path / "cursor_persist.db"
    cache.close()
    cache.init(str(db_file))
    try:
        cache.channel_upsert_messages([_msg_with_date(10, CHAT_ID, "Clip_A.mkv", 1735689600)])
        cache.channel_cursor_update(CHAT_ID, last_msg_id=10, last_event_at=1735689601.0, last_sync_at=1735689602.0)
        cache.close()

        cache.init(str(db_file))
        cursors = cache.channel_cursors_get()
        assert len(cursors) == 1
        assert cursors[0]["chat_id"] == CHAT_ID
        assert cursors[0]["last_msg_id"] == 10
        assert cursors[0]["indexed_count"] >= 1
    finally:
        cache.close()


def test_gap_sync_one_shot_cooldown_and_album_debounce(isolated_cache, monkeypatch):
    monkeypatch.setattr(Config, "ENABLE_GAP_SYNC", True)
    monkeypatch.setattr(Config, "USER_SESSION_STRING", "dummy_session_for_gap_test")
    monkeypatch.setattr(Config, "TG_SYNC_COOLDOWN", 120)
    monkeypatch.setattr(Config, "ALBUM_DEBOUNCE_S", 2.0)

    spy = _SpyTGClient()
    mgr = _make_mgr(spy, monkeypatch)
    sync_calls = []

    async def _fake_sync(force=False):
        sync_calls.append(force)
        mgr._last_sync_at = time.time()

    monkeypatch.setattr(mgr, "sync_channels", _fake_sync)

    async def _run():
        # Baseline message 100
        await mgr._on_channel_post(spy, _msg_with_date(100, CHAT_ID, "Seq_100.mkv", 1735689600))
        await asyncio.sleep(0.05)
        assert sync_calls == []

        # Contiguous message 101 -> 0 gap syncs
        await mgr._on_channel_post(spy, _msg_with_date(101, CHAT_ID, "Seq_101.mkv", 1735689605))
        await asyncio.sleep(0.05)
        assert sync_calls == []

        # Expire cooldown so gap triggers exactly 1 cooldown-gated sync(force=False)
        mgr._last_sync_at = time.time() - 150
        await mgr._on_channel_post(spy, _msg_with_date(110, CHAT_ID, "Seq_110.mkv", 1735689610))
        await asyncio.sleep(0.05)
        assert sync_calls == [False]

        # Another gap inside cooldown -> still only 1 call
        await mgr._on_channel_post(spy, _msg_with_date(120, CHAT_ID, "Seq_120.mkv", 1735689620))
        await asyncio.sleep(0.05)
        assert sync_calls == [False]

        # Album debounce: 3 messages sharing media_group_id flush immediately on search
        t0 = time.monotonic()
        for mid in (301, 302, 303):
            am = _msg_with_date(
                mid, CHAT_ID, f"Album_Item_{mid}.mkv", 1735689700 + mid, media_group_id="grp_demo_1"
            )
            await mgr._on_channel_post(spy, am)

        results = await mgr.search_messages(query="album item")
        elapsed = time.monotonic() - t0
        assert {m.id for m in results} == {301, 302, 303}
        assert elapsed < 1.2, f"search_messages waited on album debounce ({elapsed:.2f}s)"
        db_ids = {m.id for m in cache.channel_query_messages([CHAT_ID], "album item", limit=10)}
        assert {301, 302, 303}.issubset(db_ids)

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 5. Adaptive DC backoff
# ---------------------------------------------------------------------------

def test_adaptive_dc_backoff_and_health_surface(isolated_cache, monkeypatch):
    import addon

    monkeypatch.setattr(Config, "TG_MIN_RPC_GAP", 0.5)
    spy = _SpyTGClient()
    mgr = _make_mgr(spy, monkeypatch, rpc_gap=0.5)
    monkeypatch.setattr(addon, "tg_client_manager", mgr)

    st0 = mgr.get_status()
    assert st0["flood_streak"] == 0
    assert st0["base_rpc_gap"] == pytest.approx(0.5)
    assert st0["effective_rpc_gap"] == pytest.approx(0.5)
    assert not st0["backoff_warning"]

    mgr.record_rpc_error(FloodWait(5))
    assert mgr.get_status()["flood_streak"] == 1

    mgr.record_rpc_error(FloodWait(5))
    st2 = mgr.get_status()
    assert st2["flood_streak"] >= 2
    assert st2["effective_rpc_gap"] > st2["base_rpc_gap"]
    assert st2["effective_rpc_gap"] <= min(st2["base_rpc_gap"] * 4.0, 10.0)
    assert st2["backoff_warning"] is True

    async def _check_health():
        transport = httpx.ASGITransport(app=addon.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            rh = await ac.get("/health")
            assert rh.status_code == 200
            body = rh.json()
            assert body["effective_rpc_gap"] == pytest.approx(st2["effective_rpc_gap"])
            assert body["backoff_warning"] is True

    asyncio.run(_check_health())

    # Decay back toward base_rpc_gap after clean RPCs (5 per step)
    for _ in range(15):
        mgr.record_rpc_success()
    st_clean = mgr.get_status()
    assert st_clean["effective_rpc_gap"] < st2["effective_rpc_gap"]
    assert st_clean["effective_rpc_gap"] == pytest.approx(st_clean["base_rpc_gap"])
    assert not st_clean["backoff_warning"]


# ---------------------------------------------------------------------------
# 6. clear_search_caches_only preserves user state
# ---------------------------------------------------------------------------

def test_clear_search_caches_only_preserves_user_data(isolated_cache):
    cache.channel_upsert_messages([_msg_with_date(1, CHAT_ID, "Keep_Video.mkv", 1735689600)])
    cache.channel_cursor_update(CHAT_ID, last_msg_id=1, last_event_at=1735689600.0, last_sync_at=1735689600.0)
    cache.override_set("keep video", title="Kept Title", imdb_id="tt1112223", year=2025, media_type="movie")

    cache.cache_set("search", "q1", [{"id": 1}], ttl=3600)
    cache.negative_cache_set("search", "q2", ttl=3600)
    cache.negative_cache_set("tg_search", "q3", ttl=3600)
    cache.negative_cache_set("msg", "c:1", ttl=3600)
    cache.cache_set("meta_tmdb", "movie:tt9999999", {"name": "Keep Me"}, ttl=3600)
    cache.cache_set("wizard_session", "tok_keep", {"exp": time.time() + 3600}, ttl=3600)

    with cache._db_lock:
        cache.conn.execute(
            "INSERT OR REPLACE INTO watch_sessions (file_key, meta_id, display_name, kind, last_seen) "
            "VALUES (?, ?, ?, ?, ?)",
            ("fk_keep", "tgfile_1", "Keep History", "movie", time.time()),
        )
        cache.conn.execute(
            "INSERT OR REPLACE INTO show_map (chat_id, msg_id, show_meta_id, show_name) VALUES (?, ?, ?, ?)",
            (str(CHAT_ID), 1, "show_1", "Kept Show"),
        )
        cache.conn.commit()

    deleted = cache.clear_search_caches_only()
    assert deleted >= 4

    assert cache.cache_get("search", "q1") is None
    assert cache.negative_cache_get("search", "q2") is False
    assert cache.negative_cache_get("tg_search", "q3") is False
    assert cache.negative_cache_get("msg", "c:1") is False

    # Preserved data
    assert cache.cache_get("meta_tmdb", "movie:tt9999999") == {"name": "Keep Me"}
    assert cache.cache_get("wizard_session", "tok_keep") is not None
    assert len(cache.channel_recent_messages(limit=10)) == 1
    assert len(cache.channel_cursors_get()) == 1
    assert cache.override_get("keep video")["title"] == "Kept Title"
    with cache._db_lock:
        assert cache.conn.execute("SELECT COUNT(*) FROM watch_sessions").fetchone()[0] == 1
        assert cache.conn.execute("SELECT COUNT(*) FROM show_map").fetchone()[0] == 1


# ---------------------------------------------------------------------------
# 7. tg-recent, smart genre filters, channel-scoped catalogs, multi-audio entry
# ---------------------------------------------------------------------------

def test_recent_catalog_smart_genres_and_channel_catalogs(isolated_cache, monkeypatch):
    import addon

    monkeypatch.setattr(Config, "API_KEY", "")
    monkeypatch.setattr(Config, "RATE_LIMIT_ENABLED", False)
    monkeypatch.setattr(Config, "ENABLE_CHANNEL_CATALOGS", True)
    _patch_no_meta_network(monkeypatch)

    msgs = [
        _msg_with_date(1, CHAT_ID, "Survey_Alpha_2026.2160p.mkv", 1735690000, size_bytes=5000),
        _msg_with_date(2, CHAT_ID, "Survey_Beta_2025.1080p.mp4", 1735690300, size_bytes=2000, mime_type="video/mp4"),
        _msg_with_date(3, CHAT_ID_2, "Survey_Gamma_2024.720p.mkv", 1735690200, size_bytes=9000),
        _msg_with_date(4, CHAT_ID_2, "Survey_Split_2026.1080p.Part1.mkv", 1735690100, size_bytes=3000),
        _msg_with_date(5, CHAT_ID_2, "Survey_Split_2026.1080p.Part2.mkv", 1735690110, size_bytes=4000),
    ]
    cache.channel_upsert_messages(msgs)

    spy = _SpyTGClient(msgs)
    mgr = _make_mgr(spy, monkeypatch, channel_ids=[CHAT_ID, CHAT_ID_2])
    monkeypatch.setattr(addon, "tg_client_manager", mgr)
    monkeypatch.setattr(catalog, "tg_client_manager", mgr)
    monkeypatch.setattr(tg_client, "tg_client_manager", mgr)
    monkeypatch.setattr(streaming, "tg_client_manager", mgr)
    monkeypatch.setattr(hls, "is_available", lambda: True)

    async def _run():
        transport = httpx.ASGITransport(app=addon.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            rm = await ac.get("/manifest.json")
            assert rm.status_code == 200
            assert str(CHAT_ID) not in rm.text
            assert str(CHAT_ID_2) not in rm.text

            cats = {c["id"]: c for c in rm.json()["catalogs"]}
            assert "tg-recent" in cats
            assert "tg-ch-1" in cats
            assert "tg-ch-2" in cats
            for cid in ("tg-movies", "tg-recent"):
                genre_extra = next((e for e in cats[cid].get("extra", []) if e.get("name") == "genre"), None)
                assert genre_extra is not None
                for opt in ("4K", "1080p", "MKV", "Split/HLS", "Newest", "By Size"):
                    assert opt in genre_extra["options"]

            # tg-recent returns newest first (msg 2 has ts 1735690300)
            rr = await ac.get("/catalog/movie/tg-recent.json")
            assert rr.status_code == 200
            assert _has_msg_id(rr.json()["metas"][0]["id"], 2)

            # Smart genre filters
            r4k = await ac.get("/catalog/movie/tg-movies/genre=4K.json")
            assert r4k.status_code == 200
            assert any(_has_msg_id(m["id"], 1) for m in r4k.json()["metas"])
            assert not any(_has_msg_id(m["id"], 2) for m in r4k.json()["metas"])

            r1080 = await ac.get("/catalog/movie/tg-movies/genre=1080p.json")
            assert r1080.status_code == 200
            assert any(_has_msg_id(m["id"], 2) for m in r1080.json()["metas"])

            rmkv = await ac.get("/catalog/movie/tg-movies/genre=MKV.json")
            assert rmkv.status_code == 200
            assert any(_has_msg_id(m["id"], 1) for m in rmkv.json()["metas"])
            assert not any(_has_msg_id(m["id"], 2) for m in rmkv.json()["metas"])

            rsplit = await ac.get("/catalog/movie/tg-movies/genre=Split%2FHLS.json")
            assert rsplit.status_code == 200
            split_metas = rsplit.json()["metas"]
            assert split_metas
            assert all(_has_msg_id(m["id"], 4) or _has_msg_id(m["id"], 5) for m in split_metas)

            rsize = await ac.get("/catalog/movie/tg-movies/genre=By%20Size.json")
            assert rsize.status_code == 200
            assert _has_msg_id(rsize.json()["metas"][0]["id"], 3)

            rnew = await ac.get("/catalog/movie/tg-movies/genre=Newest.json")
            assert rnew.status_code == 200
            assert _has_msg_id(rnew.json()["metas"][0]["id"], 2)

            # Channel-scoped catalogs isolate channels
            rc1 = await ac.get("/catalog/movie/tg-ch-1.json")
            assert rc1.status_code == 200
            c1_ids = [m["id"] for m in rc1.json()["metas"]]
            assert any(_has_msg_id(i, 1) for i in c1_ids) and not any(_has_msg_id(i, 3) for i in c1_ids)

            rc2 = await ac.get("/catalog/movie/tg-ch-2.json")
            assert rc2.status_code == 200
            c2_ids = [m["id"] for m in rc2.json()["metas"]]
            assert any(_has_msg_id(i, 3) for i in c2_ids) and not any(_has_msg_id(i, 1) for i in c2_ids)

            # Disabling hides channel-scoped catalogs
            Config.ENABLE_CHANNEL_CATALOGS = False
            rm_off = await ac.get("/manifest.json")
            cats_off = {c["id"] for c in rm_off.json()["catalogs"]}
            assert "tg-ch-1" not in cats_off and "tg-ch-2" not in cats_off

        # master.m3u8 separate entry added only when cached hls_plan has >1 audio track
        parts = [msgs[3], msgs[4]]
        cache.cache_set("hls_plan", f"{CHAT_ID_2}:4,5", {
            "version": 3,
            "total_duration": 10.0,
            "audio_tracks": [{"index": 0, "language": "eng"}],
            "subtitle_tracks": [],
            "chapters": [],
        }, ttl=3600)
        s_single = await catalog.build_streams_for_split(CHAT_ID_2, parts, "Survey_Split", "movie", "", "1080p", [])
        assert not any("master.m3u8" in s.get("url", "") for s in s_single)
        assert "playlist.m3u8" in s_single[0]["url"]

        cache.cache_set("hls_plan", f"{CHAT_ID_2}:4,5", {
            "version": 3,
            "total_duration": 10.0,
            "audio_tracks": [{"index": 0, "language": "eng"}, {"index": 1, "language": "spa"}],
            "subtitle_tracks": [{"index": 0, "language": "eng"}],
            "chapters": [{"title": "Start", "start": 0.0, "end": 5.0}],
        }, ttl=3600)
        s_multi = await catalog.build_streams_for_split(CHAT_ID_2, parts, "Survey_Split", "movie", "", "1080p", [])
        assert "playlist.m3u8" in s_multi[0]["url"]
        assert any("master.m3u8" in s.get("url", "") for s in s_multi)

        assert spy.total_rpcs == 0

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 8. Local-only Fast Search budget
# ---------------------------------------------------------------------------

def test_metadata_enrich_batch_with_years_budget_caps_slow_calls(isolated_cache, monkeypatch):
    metadata._l1_cache.clear()
    monkeypatch.setattr(Config, "TMDB_API_KEY", "")
    lang = Config.TMDB_LANGUAGE or "en-US"
    cached_poster = "https://example.invalid/cached.jpg"

    # Pre-seed the real cache entry for "Cached Entry" (2025)
    ck = metadata.cache_key_for("Cached Entry", "movie", 2025, lang)
    metadata._l1_set(f"meta:{ck}", {"poster": cached_poster, "name": "Cached Entry"}, 300.0)

    async def _slow_enrich(title, mtype="movie", year=None, language=None):
        await asyncio.sleep(3.0)
        return {"poster": "https://example.invalid/slow.jpg", "name": title}

    monkeypatch.setattr(metadata, "enrich", _slow_enrich)

    async def _run():
        t0 = time.monotonic()
        res = await metadata.enrich_batch_with_years(
            [
                ("Cached Entry", 2025),
                ("Slow Entry One", 2026),
                ("Slow Entry Two", 2026),
            ],
            mtype="movie",
            budget_s=0.3,
        )
        elapsed = time.monotonic() - t0
        assert elapsed < 1.5, f"budget_s=0.3 was not enforced (took {elapsed:.2f}s)"
        assert res[("cached entry", 2025)]["poster"] == cached_poster
        assert res[("slow entry one", 2026)] == {}
        assert res[("slow entry two", 2026)] == {}

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 9. Enriched /health and /status (zero secret/path/ID leaks)
# ---------------------------------------------------------------------------

def test_health_and_status_enriched_no_leaks(isolated_cache, monkeypatch):
    import addon

    secret_api_hash = "super_secret_hash_value_99"
    secret_bot_token = "123456:SECRET_BOT_TOKEN_XYZ"
    secret_session = "SUPER_SECRET_SESSION_STRING_ABC"
    secret_api_key = "my_private_addon_api_key_42"
    secret_tmdb = "tmdb_secret_key_777"
    secret_pw = "wizard_secret_password_888"
    priv_chat = -1009998887776

    monkeypatch.setattr(Config, "API_HASH", secret_api_hash)
    monkeypatch.setattr(Config, "BOT_TOKEN", secret_bot_token)
    monkeypatch.setattr(Config, "USER_SESSION_STRING", secret_session)
    monkeypatch.setattr(Config, "API_KEY", secret_api_key)
    monkeypatch.setattr(Config, "TMDB_API_KEY", secret_tmdb)
    monkeypatch.setattr(Config, "CONFIG_PASSWORD", secret_pw)
    monkeypatch.setattr(Config, "RATE_LIMIT_ENABLED", False)

    cache.channel_upsert_messages([_msg_with_date(1, priv_chat, "TopSecret_Personal_Clip.mkv", 1735689600)])
    cache.channel_cursor_update(priv_chat, last_msg_id=1, last_event_at=1735689600.0, last_sync_at=1735689600.0)
    cache.override_set("topsecret personal clip", title="Hidden Title", imdb_id="tt5555555", year=2025, media_type="movie")

    spy = _SpyTGClient()
    mgr = _make_mgr(spy, monkeypatch, channel_ids=[priv_chat])
    monkeypatch.setattr(addon, "tg_client_manager", mgr)

    forbidden_substrings = [
        secret_api_hash, secret_bot_token, secret_session, secret_api_key,
        secret_tmdb, secret_pw, str(priv_chat), "TopSecret_Personal_Clip",
        "/home/", "/tmp/",
    ]

    async def _run():
        transport = httpx.ASGITransport(app=addon.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            rh = await ac.get("/health")
            assert rh.status_code == 200
            hbody = rh.json()
            assert isinstance(hbody["ffmpeg_available"], bool)
            assert isinstance(hbody["effective_rpc_gap"], (int, float))
            assert "backoff_warning" in hbody
            for s in forbidden_substrings:
                assert s not in rh.text, f"/health leaked {s!r}"

            ru = await ac.get("/status")
            assert ru.status_code in (401, 403)

            rs = await ac.get(f"/{secret_api_key}/status")
            assert rs.status_code == 200
            sbody = rs.json()
            for key in ("hls", "streaming", "metadata", "channels", "fts_enabled", "overrides_count"):
                assert key in sbody, f"/status missing {key}: {sbody.keys()}"
            assert sbody["overrides_count"] >= 1
            for s in forbidden_substrings:
                assert s not in rs.text, f"/status leaked {s!r}"

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 10. HLS master.m3u8 multi-audio, ?a=, embedded subtitles VTT, chapters.json, stats
# ---------------------------------------------------------------------------

def _make_multitrack_mkv(out_path: Path, dur_s: float, srt_lines: list, chapter_title: str, freq_a: int = 440, freq_b: int = 880):
    srt_path = out_path.with_suffix(".srt")
    srt_path.write_text("\n".join(srt_lines), encoding="utf-8")
    meta_path = out_path.with_suffix(".ffmeta")
    dur_ms = int(dur_s * 1000)
    meta_path.write_text(
        f";FFMETADATA1\n[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND={dur_ms}\ntitle={chapter_title}\n",
        encoding="utf-8",
    )
    cmd = [
        "ffmpeg", "-y", "-v", "error",
        "-f", "lavfi", "-i", f"testsrc2=size=320x180:rate=25:duration={dur_s}",
        "-f", "lavfi", "-i", f"sine=frequency={freq_a}:sample_rate=48000:duration={dur_s}",
        "-f", "lavfi", "-i", f"sine=frequency={freq_b}:sample_rate=48000:duration={dur_s}",
        "-i", str(srt_path),
        "-i", str(meta_path),
        "-map", "0:v:0", "-map", "1:a:0", "-map", "2:a:0", "-map", "3:0",
        "-map_metadata", "4", "-map_chapters", "4",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-g", "25", "-keyint_min", "25",
        "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "64k",
        "-c:s", "srt",
        "-metadata:s:a:0", "language=eng", "-metadata:s:a:0", "title=Primary",
        "-metadata:s:a:1", "language=spa", "-metadata:s:a:1", "title=Secondary",
        "-metadata:s:s:0", "language=eng", "-metadata:s:s:0", "title=Captions",
        str(out_path),
    ]
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
    assert res.returncode == 0, f"ffmpeg synth failed: {res.stderr.decode('utf-8', 'ignore')}"


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg/ffprobe required")
def test_hls_master_multiaudio_subtitles_chapters_and_stats(tmp_path, isolated_cache, monkeypatch):
    p1_path = tmp_path / "part1.mkv"
    p2_path = tmp_path / "part2.mkv"
    _make_multitrack_mkv(
        p1_path, 4.0,
        ["1", "00:00:00,200 --> 00:00:02,000", "Part One Cue", ""],
        "Intro Chapter",
        freq_a=440, freq_b=880,
    )
    _make_multitrack_mkv(
        p2_path, 4.0,
        ["1", "00:00:00,500 --> 00:00:02,500", "Part Two Cue", ""],
        "Followup Chapter",
        freq_a=520, freq_b=1040,
    )

    m1 = FakeMessage(901, CHAT_ID, "Multi_Demo.Part1.mkv", local_path=p1_path)
    m2 = FakeMessage(902, CHAT_ID, "Multi_Demo.Part2.mkv", local_path=p2_path)
    fake_client = _SpyTGClient([m1, m2])

    monkeypatch.setattr(Config, "API_KEY", "hls_secret_key")
    monkeypatch.setattr(hls.tg_client_manager, "client", fake_client)
    monkeypatch.setattr(hls.tg_client_manager, "is_running", True)
    monkeypatch.setattr(hls.tg_client_manager, "_resolved_chat_ids", {CHAT_ID})
    monkeypatch.setattr(hls.tg_client_manager, "_flood_wait_until", 0.0)
    monkeypatch.setattr(hls.tg_client_manager, "_flood_wait_mono", 0.0)
    monkeypatch.setattr(hls.tg_client_manager, "_fatal_error", None)
    monkeypatch.setattr(streaming.tg_client_manager, "client", fake_client)
    monkeypatch.setattr(hls, "is_available", lambda: True)
    hls._seg_cache.clear()
    hls._seg_cache_bytes = 0

    # Seed a stale v2 plan and ensure v3 auto-invalidates it
    cache.cache_set("hls_plan", f"{CHAT_ID}:901,902", {
        "version": 2,
        "parts": [],
        "total_duration": 0.1,
    }, ttl=3600)

    app = FastAPI()
    app.include_router(hls.router)
    app.include_router(streaming.router)

    import socket
    import threading
    import uvicorn

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    monkeypatch.setattr(Config, "PORT", port)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10.0
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    assert server.started, "Ephemeral uvicorn server failed to start"

    try:
        async def _run():
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=60.0) as ac:
                base = f"/stream/hls/{CHAT_ID}/901,902"

                # Auth enforced on all new endpoints
                for ep in ("master.m3u8", "subs/0.m3u8", "subs/0.vtt", "chapters.json"):
                    assert (await ac.get(f"{base}/{ep}")).status_code in (401, 403)

                qs = "?api_key=hls_secret_key"
                r_master = await ac.get(f"{base}/master.m3u8{qs}")
                assert r_master.status_code == 200
                mtxt = r_master.text
                assert "#EXTM3U" in mtxt
                assert "#EXT-X-VERSION:4" in mtxt
                assert "#EXT-X-MEDIA:TYPE=AUDIO" in mtxt
                assert "#EXT-X-MEDIA:TYPE=SUBTITLES" in mtxt
                assert "#EXT-X-STREAM-INF" in mtxt
                audio_lines = [ln for ln in mtxt.splitlines() if ln.startswith("#EXT-X-MEDIA:TYPE=AUDIO")]
                assert len(audio_lines) == 2
                def_audio = next(ln for ln in audio_lines if "DEFAULT=YES" in ln)
                alt_audio = next(ln for ln in audio_lines if "DEFAULT=NO" in ln)
                assert "URI=" not in def_audio, f"Default audio track must omit URI=: {def_audio}"
                assert 'URI="audio/1.m3u8' in alt_audio, f"Alt audio track must point to audio/1.m3u8: {alt_audio}"
                assert "playlist.m3u8?a=0" in mtxt
                assert "api_key=hls_secret_key" in mtxt
                assert "no-cache" in r_master.headers.get("cache-control", "").lower()
                assert r_master.headers.get("x-content-type-options") == "nosniff"
                assert r_master.headers.get("access-control-allow-origin")

                # Verify stale v2 plan was replaced with v4
                stored_plan = cache.cache_get("hls_plan", f"{CHAT_ID}:901,902")
                assert stored_plan is not None and stored_plan.get("version") == 4

                # ?a=0 vs ?a=1 playlists & segments stay distinct
                rp0 = await ac.get(f"{base}/playlist.m3u8?a=0&api_key=hls_secret_key")
                rp1 = await ac.get(f"{base}/playlist.m3u8?a=1&api_key=hls_secret_key")
                assert rp0.status_code == 200 and rp1.status_code == 200
                assert "a=1" in rp1.text

                rs0 = await ac.get(f"{base}/seg/0/0.ts?a=0&api_key=hls_secret_key")
                rs1 = await ac.get(f"{base}/seg/0/0.ts?a=1&api_key=hls_secret_key")
                assert rs0.status_code == 200 and rs1.status_code == 200
                assert len(rs0.content) > 1000 and len(rs1.content) > 1000
                assert rs0.content != rs1.content

                # Embedded subtitle extraction across both parts
                r_sub_m3u8 = await ac.get(f"{base}/subs/0.m3u8{qs}")
                assert r_sub_m3u8.status_code == 200
                assert "no-cache" in r_sub_m3u8.headers.get("cache-control", "").lower()
                assert "0.vtt" in r_sub_m3u8.text

                r_vtt = await ac.get(f"{base}/subs/0.vtt{qs}")
                assert r_vtt.status_code == 200
                assert "WEBVTT" in r_vtt.text
                assert "Part One Cue" in r_vtt.text
                assert "Part Two Cue" in r_vtt.text
                m_ts = re.search(r"(\d{2}):(\d{2}):(\d{2})\.(\d{3})\s*-->.*?\nPart Two Cue", r_vtt.text)
                assert m_ts is not None, f"Could not find Part Two Cue timestamp in:\n{r_vtt.text}"
                cue_sec = int(m_ts.group(1)) * 3600 + int(m_ts.group(2)) * 60 + int(m_ts.group(3)) + int(m_ts.group(4)) / 1000
                assert cue_sec >= 4.0

                # Chapters across both parts
                r_ch = await ac.get(f"{base}/chapters.json{qs}")
                assert r_ch.status_code == 200
                assert "no-cache" in r_ch.headers.get("cache-control", "").lower()
                ch_body = r_ch.json()
                assert ch_body["total_duration"] >= 7.5
                titles = [c["title"] for c in ch_body["chapters"]]
                assert "Intro Chapter" in titles
                assert "Followup Chapter" in titles
                c2 = next(c for c in ch_body["chapters"] if c["title"] == "Followup Chapter")
                assert c2["start"] >= 3.5

            h_stats = hls.get_stats()
            assert set(h_stats.keys()) >= {
                "ffmpeg_available", "active_hls_sessions", "seg_cache_items", "seg_cache_bytes", "temp_disk_bytes"
            }
            assert "/home/" not in json.dumps(h_stats) and "/tmp/" not in json.dumps(h_stats)

            s_stats = streaming.get_stats()
            assert set(s_stats.keys()) >= {"block_cache_items", "block_cache_bytes"}
            assert "/home/" not in json.dumps(s_stats) and "/tmp/" not in json.dumps(s_stats)

        async def _run_and_close():
            try:
                await _run()
            finally:
                await hls.close_all_sessions()

        asyncio.run(_run_and_close())
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)


# ---------------------------------------------------------------------------
# 11. Wizard endpoints & config_store export/import/bounds
# ---------------------------------------------------------------------------

def test_config_store_export_import_and_bounds():
    for sk in _SECRET_EXPORT_KEYS:
        assert sk not in config_store.EXPORTABLE_KEYS

    exported = config_store.export_tuning_settings()
    for sk in _SECRET_EXPORT_KEYS:
        assert sk not in exported

    accepted, rejected = config_store.validate_import_settings({
        "FAST_SEARCH_BUDGET_S": 2.5,
        "ALBUM_DEBOUNCE_S": 1.25,
        "ENABLE_CHANNEL_CATALOGS": False,
        "ENABLE_GAP_SYNC": True,
        "BOT_TOKEN": "999:SHOULD_BE_IGNORED",
        "API_HASH": "secret_ignored",
        "UNKNOWN_FOO": "bar",
    })
    assert accepted["FAST_SEARCH_BUDGET_S"] == pytest.approx(2.5)
    assert accepted["ALBUM_DEBOUNCE_S"] == pytest.approx(1.25)
    assert accepted["ENABLE_CHANNEL_CATALOGS"] is False
    assert accepted["ENABLE_GAP_SYNC"] is True
    for sk in ("BOT_TOKEN", "API_HASH", "UNKNOWN_FOO"):
        assert sk not in accepted

    acc_bad, rej_bad = config_store.validate_import_settings({
        "FAST_SEARCH_BUDGET_S": 999.0,
        "ALBUM_DEBOUNCE_S": -5.0,
    })
    assert "FAST_SEARCH_BUDGET_S" in rej_bad or acc_bad.get("FAST_SEARCH_BUDGET_S", 0) <= 15.0
    assert "ALBUM_DEBOUNCE_S" in rej_bad or acc_bad.get("ALBUM_DEBOUNCE_S", -1) >= 0.0


def test_wizard_health_cache_resync_overrides_export_import(isolated_wizard, monkeypatch):
    app = FastAPI()
    app.include_router(wizard.router)

    spy = _SpyTGClient()
    mgr = _make_mgr(spy, monkeypatch)
    sync_calls = []

    async def _fake_sync(force=False):
        sync_calls.append(force)
        mgr._last_sync_at = time.time()

    monkeypatch.setattr(mgr, "sync_channels", _fake_sync)
    monkeypatch.setattr(mgr, "reconfigure", lambda: asyncio.sleep(0))
    monkeypatch.setattr(tg_client, "tg_client_manager", mgr)
    monkeypatch.setattr(Config, "TG_SYNC_COOLDOWN", 120)
    monkeypatch.setattr(Config, "USER_SESSION_STRING", "dummy_session_for_resync_test")
    monkeypatch.setattr(Config, "API_HASH", "secret_hash_val_xyz")
    monkeypatch.setattr(Config, "BOT_TOKEN", "123:SECRET_TOKEN_XYZ")
    monkeypatch.setattr(Config, "API_KEY", "secret_addon_key_xyz")

    cache.channel_upsert_messages([_msg_with_date(1, CHAT_ID, "Wizard_Private_Clip.mkv", 1735689600)])
    cache.cache_set("search", "wizq", [{"id": 1}], ttl=3600)

    async def _run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            setup_token = config_store.get_or_create_setup_token()
            assert setup_token
            r_claim = await ac.post(
                "/configure/claim",
                json={"password": "strongpassword1!", "setup_token": setup_token},
            )
            assert r_claim.status_code == 200
            token = r_claim.json()["token"]
            hdr = {"x-wizard-token": token}
            csrf_cross = {"origin": "https://evil.example", "sec-fetch-site": "cross-site"}

            # Unauth checks
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as unauth:
                assert (await unauth.get("/configure/health")).status_code == 403
                assert (await unauth.post("/configure/clear-search-cache", json={})).status_code == 403
                assert (await unauth.post("/configure/resync", json={})).status_code == 403
                assert (await unauth.get("/configure/overrides")).status_code == 403
                assert (await unauth.get("/configure/export")).status_code == 403
                assert (await unauth.post("/configure/import", json={})).status_code == 403

            # Cross-site cookie-only requests blocked by CSRF check when x-wizard-token is missing
            assert (await ac.post("/configure/clear-search-cache", headers=csrf_cross, json={})).status_code == 403
            assert (await ac.post("/configure/resync", headers=csrf_cross, json={})).status_code == 403
            assert (await ac.post("/configure/overrides", headers=csrf_cross, json={"match_key": "a"})).status_code == 403
            assert (await ac.post("/configure/import", headers=csrf_cross, json={})).status_code == 403

            # /configure HTML includes new tuning controls
            r_page = await ac.get("/configure")
            assert r_page.status_code == 200
            for k in ("FAST_SEARCH_BUDGET_S", "ENABLE_CHANNEL_CATALOGS", "ALBUM_DEBOUNCE_S", "ENABLE_GAP_SYNC"):
                assert k in r_page.text

            # /configure/health (0 TG RPCs, no secret/path/ID/filename leaks)
            rh = await ac.get("/configure/health")
            assert rh.status_code == 200
            for leak in ("secret_hash_val_xyz", "SECRET_TOKEN_XYZ", "secret_addon_key_xyz", str(CHAT_ID), "Wizard_Private_Clip", "/home/"):
                assert leak not in rh.text
            assert spy.total_rpcs == 0

            # /configure/overrides CRUD + validation + HTML escaping
            assert (await ac.post(
                "/configure/overrides", headers=hdr,
                json={"match_key": "clip one", "title": "Demo", "imdb_id": "invalid"},
            )).status_code == 400
            assert (await ac.post(
                "/configure/overrides", headers=hdr,
                json={"match_key": "clip one", "title": "Demo", "year": 1800},
            )).status_code == 400
            assert (await ac.post(
                "/configure/overrides", headers=hdr,
                json={"match_key": "clip one", "title": "Demo", "media_type": "podcast"},
            )).status_code == 400

            r_ok = await ac.post(
                "/configure/overrides", headers=hdr,
                json={
                    "match_key": "clip one",
                    "title": "<script>alert(1)</script>",
                    "imdb_id": "tt1234567",
                    "year": 2025,
                    "media_type": "movie",
                    "notes": "note",
                },
            )
            assert r_ok.status_code == 200

            r_list = await ac.get("/configure/overrides")
            assert r_list.status_code == 200
            assert any(o["match_key"] == "clip one" for o in r_list.json()["overrides"])

            # Ensure /configure does not reflect unescaped override script tag
            assert "<script>alert(1)</script>" not in (await ac.get("/configure")).text

            r_del = await ac.delete(f"/configure/overrides/{quote('clip one')}", headers=hdr)
            assert r_del.status_code == 200
            assert not any(o["match_key"] == "clip one" for o in (await ac.get("/configure/overrides")).json()["overrides"])

            # /configure/clear-search-cache preserves indexed messages
            rc = await ac.post("/configure/clear-search-cache", headers=hdr, json={})
            assert rc.status_code == 200
            assert cache.cache_get("search", "wizq") is None
            assert len(cache.channel_recent_messages(limit=10)) == 1

            # /configure/resync cooldown 429 + Retry-After
            mgr._last_sync_at = time.time() - 150
            rs1 = await ac.post("/configure/resync", headers=hdr, json={})
            assert rs1.status_code == 200
            assert sync_calls == [False]

            rs2 = await ac.post("/configure/resync", headers=hdr, json={})
            assert rs2.status_code == 429
            assert "retry-after" in {k.lower() for k in rs2.headers.keys()}

            # /configure/export (zero secrets)
            rexp = await ac.get("/configure/export")
            assert rexp.status_code == 200
            exp_data = rexp.json()
            for sk in _SECRET_EXPORT_KEYS:
                assert sk not in exp_data
            assert "secret_hash_val_xyz" not in rexp.text
            assert "SECRET_TOKEN_XYZ" not in rexp.text
            assert "secret_addon_key_xyz" not in rexp.text

            # /configure/import ignores secrets/unknown keys and applies live
            rimp = await ac.post(
                "/configure/import", headers=hdr,
                json={
                    "FAST_SEARCH_BUDGET_S": 3.25,
                    "ENABLE_GAP_SYNC": False,
                    "BOT_TOKEN": "999:INJECTED",
                    "UNKNOWN_KEY": "bad",
                },
            )
            assert rimp.status_code == 200
            assert Config.FAST_SEARCH_BUDGET_S == pytest.approx(3.25)
            assert Config.ENABLE_GAP_SYNC is False
            saved = config_store.load_file_config()
            assert "UNKNOWN_KEY" not in saved
            assert saved.get("BOT_TOKEN") != "999:INJECTED"

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 12. Repo cleanliness (zero restricted agent/model mentions)
# ---------------------------------------------------------------------------

def test_repo_files_have_no_restricted_assistant_mentions():
    hits = []
    for root, dirs, files in os.walk(REPO_ROOT):
        dirs[:] = [d for d in dirs if d not in _SKIP_DIRS]
        for fname in files:
            fpath = Path(root) / fname
            if fpath.suffix.lower() in _BINARY_EXTS:
                continue
            try:
                text = fpath.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            rel = fpath.relative_to(REPO_ROOT).as_posix()
            for pat in _RESTRICTED_REPO_PATTERNS:
                m = re.search(pat, text, flags=re.IGNORECASE)
                if m:
                    line_no = text[:m.start()].count("\n") + 1
                    line = text.splitlines()[line_no - 1].strip()
                    hits.append(f"{rel}:L{line_no} matched /{pat}/: {line[:120]}")
    assert not hits, "Found restricted references in repository files:\n" + "\n".join(hits)
