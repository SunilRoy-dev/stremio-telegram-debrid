"""Offline tests for Telegram stream bingeGroup autoplay, resumable archive backfill, and bot ID-range import."""

import asyncio
import re
import shutil
import sqlite3
import subprocess
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

import addon
import cache
import catalog
import config_store
import tg_client
import utils
import wizard
from config import Config
from search_utils import VideoMatcher

TEST_CHAT_ID = -1001234567890
TEST_ORIGIN_URL = "https://addon.example.com"


@pytest.fixture
def isolated_env(tmp_path, monkeypatch, isolated_cache):
    data_dir = tmp_path / "data"
    cfg_file = data_dir / "config.json"
    monkeypatch.setattr(config_store, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(config_store, "CONFIG_FILE", str(cfg_file))

    monkeypatch.setattr(Config, "API_KEY", "")
    monkeypatch.setattr(Config, "ADDON_URL", TEST_ORIGIN_URL)
    monkeypatch.setattr(Config, "DISABLE_WIZARD", False)
    monkeypatch.setattr(Config, "CONFIG_PASSWORD", "")
    monkeypatch.setattr(Config, "USER_SESSION_STRING", "")
    monkeypatch.setattr(Config, "BOT_TOKEN", "")
    monkeypatch.setattr(Config, "TELEGRAM_CHANNEL_ID", str(TEST_CHAT_ID))
    monkeypatch.setattr(Config, "CF_STREAM_MODE", "off")
    monkeypatch.setattr(Config, "CF_STREAM_URL", "")
    monkeypatch.setattr(Config, "CF_STREAM_SECRET", "")

    wizard._sessions.clear()
    monkeypatch.setattr(wizard, "_last_backfill_at", 0.0)
    monkeypatch.setattr(wizard, "_last_scan_range_at", 0.0)
    yield data_dir
    wizard._sessions.clear()


def _fake_video_msg(chat_id, msg_id, file_name, size=1024, date=1700000000):
    media = SimpleNamespace(file_name=file_name, file_size=size, mime_type="video/x-matroska", file_unique_id=f"u{msg_id}")
    return SimpleNamespace(
        id=msg_id,
        chat=SimpleNamespace(id=chat_id),
        video=media,
        document=None,
        audio=None,
        caption="",
        date=date,
        empty=False,
    )


def test_bingegroup_helpers_and_privacy():
    assert utils.extract_series_binge_key("", fallback_id="tt1234567:1:2") == "tt1234567"
    assert utils.extract_series_binge_key("", fallback_id="kitsu:456:12") == "kitsu:456"
    assert utils.extract_series_binge_key("", fallback_id="tvdb:999:2:4") == "tvdb:999"
    assert utils.extract_series_binge_key("Sample.Show.S01E01.1080p.mkv") == utils.extract_series_binge_key(
        "Sample.Show.S01E02.1080p.mkv"
    )
    assert utils.extract_series_binge_key("Standalone.Demo.2024.1080p.mkv") == ""

    g1 = utils.make_tg_binge_group(TEST_CHAT_ID, "sample show", "1080p")
    g2 = utils.make_tg_binge_group(TEST_CHAT_ID, "sample show", "1080p")
    g_720 = utils.make_tg_binge_group(TEST_CHAT_ID, "sample show", "720p")
    g_hls = utils.make_tg_binge_group(TEST_CHAT_ID, "sample show", "1080p", "hls")
    assert g1 == g2
    assert g1.startswith("tg-")
    assert str(abs(TEST_CHAT_ID)) not in g1
    assert g1 != g_720
    assert g1 != g_hls


def test_stream_builders_emit_bingegroup_for_series_not_movies(isolated_env):
    matcher = VideoMatcher()
    ep1 = _fake_video_msg(TEST_CHAT_ID, 101, "Demo.Series.S01E01.1080p.mkv")
    ep2 = _fake_video_msg(TEST_CHAT_ID, 102, "Demo.Series.S01E02.1080p.mkv")
    mv = _fake_video_msg(TEST_CHAT_ID, 103, "Demo.Feature.2025.1080p.mkv")

    async def _run():
        s1 = await addon._score_and_build_streams(
            [ep1], "tt7654321:1:1", "Demo Series", 2024, 1, 1, "series", "", matcher, []
        )
        s2 = await addon._score_and_build_streams(
            [ep2], "tt7654321:1:2", "Demo Series", 2024, 1, 2, "series", "", matcher, []
        )
        sm = await addon._score_and_build_streams(
            [mv], "tt9999999", "Demo Feature", 2025, None, None, "movie", "", matcher, []
        )
        assert s1 and s2 and sm
        bg1 = s1[0]["behaviorHints"]["bingeGroup"]
        bg2 = s2[0]["behaviorHints"]["bingeGroup"]
        assert bg1 == bg2
        assert bg1.startswith("tg-") and bg1.endswith("-1080p")
        assert str(abs(TEST_CHAT_ID)) not in bg1
        assert "bingeGroup" not in sm[0]["behaviorHints"]

        # Split series raw concat gets -split suffix while standalone movie split gets none
        p1 = _fake_video_msg(TEST_CHAT_ID, 201, "Demo.Series.S01E03.1080p.mkv.001")
        p2 = _fake_video_msg(TEST_CHAT_ID, 202, "Demo.Series.S01E03.1080p.mkv.002")
        bg_base = utils.make_tg_binge_group(TEST_CHAT_ID, "tt7654321", "1080p")
        split_streams = await catalog.build_streams_for_split(
            TEST_CHAT_ID, [p1, p2], "Demo.Series.S01E03.1080p.mkv", "series", "", res_label="1080p",
            binge_group_base=bg_base, binge_show_key="tt7654321",
        )
        assert split_streams[0]["behaviorHints"]["bingeGroup"] == f"{bg_base}-split"

    asyncio.run(_run())


def test_channel_cursors_backfill_columns_and_migration(tmp_path):
    db_file = tmp_path / "legacy.db"
    raw = sqlite3.connect(db_file)
    raw.execute("PRAGMA user_version = 5;")
    raw.execute(
        "CREATE TABLE channel_cursors ("
        "chat_id TEXT PRIMARY KEY, last_msg_id INTEGER NOT NULL DEFAULT 0, "
        "last_event_at REAL NOT NULL DEFAULT 0, last_sync_at REAL NOT NULL DEFAULT 0, "
        "indexed_count INTEGER NOT NULL DEFAULT 0)"
    )
    raw.execute(
        "INSERT INTO channel_cursors VALUES (?, 500, 1.0, 2.0, 10)",
        (str(TEST_CHAT_ID),),
    )
    raw.commit()
    raw.close()

    cache.close()
    cache.DB_PATH = str(db_file)
    cache.init()
    try:
        cache.channel_cursor_update_backfill(TEST_CHAT_ID, oldest_msg_id=300, backfill_done=False)
        cache.channel_cursor_update_backfill(TEST_CHAT_ID, oldest_msg_id=400)  # must not move upward
        cache.channel_cursor_update(TEST_CHAT_ID, last_msg_id=600, last_sync_at=9.0)  # must preserve backfill
        bf = cache.channel_cursor_get_backfill(TEST_CHAT_ID)
        assert bf == {"oldest_msg_id": 300, "backfill_done": False}
        cache.channel_cursor_update_backfill(TEST_CHAT_ID, oldest_msg_id=120, backfill_done=True)
        bf2 = cache.channel_cursor_get_backfill(TEST_CHAT_ID)
        assert bf2 == {"oldest_msg_id": 120, "backfill_done": True}
    finally:
        cache.close()


def test_tg_client_backfill_and_bot_id_range_scan(isolated_env, monkeypatch):
    mgr = tg_client.TelegramClientManager()
    mgr.is_running = True
    mgr._initialized = True
    mgr._fatal_error = False
    mgr._resolved_chat_ids = [TEST_CHAT_ID]
    mgr._stats = {"rpc_calls": 0}
    monkeypatch.setattr(mgr, "cooldown_remaining", lambda: 0.0)
    monkeypatch.setattr(mgr, "record_rpc_success", lambda: None)
    monkeypatch.setattr(mgr, "record_rpc_error", lambda *a, **kw: None)

    async def _noop():
        return True

    monkeypatch.setattr(mgr, "_respect_flood_wait", _noop)
    monkeypatch.setattr(mgr, "_throttle", _noop)

    class _FakeClient:
        def __init__(self):
            self.history_calls = []
            self.get_msg_calls = []

        async def get_chat_history(self, chat_id, limit=100, offset_id=0):
            self.history_calls.append((chat_id, limit, offset_id))
            if offset_id == 0:
                items = [
                    _fake_video_msg(chat_id, 10, "Show.S01E10.1080p.mkv"),
                    _fake_video_msg(chat_id, 9, "Show.S01E09.1080p.mkv"),
                ]
            elif offset_id == 9:
                items = [_fake_video_msg(chat_id, 8, "Show.S01E08.1080p.mkv")]
            else:
                items = []
            for it in items[:limit]:
                yield it

        async def get_messages(self, chat_id, message_ids):
            self.get_msg_calls.append((chat_id, list(message_ids)))
            out = []
            for mid in message_ids:
                if mid in (101, 102):
                    out.append(_fake_video_msg(chat_id, mid, f"Archive.S01E{mid - 100:02d}.720p.mkv"))
                elif mid == 103:
                    out.append(SimpleNamespace(id=103, empty=True, video=None, document=None, audio=None))
                else:
                    out.append(None)
            return out

    fake = _FakeClient()
    mgr.client = fake

    async def _run():
        # Bot-only backfill rejected cleanly
        monkeypatch.setattr(Config, "BOT_TOKEN", "123:ABC")
        monkeypatch.setattr(Config, "USER_SESSION_STRING", "")
        r_bf_bot = await mgr.backfill_older_messages(batch_limit=2)
        assert not r_bf_bot["ok"]
        assert "USER_SESSION_STRING" in r_bf_bot["detail"]

        # Bot-only ID-range import works, skips empty/None, chunks <= 100, enforces <= 500 cap
        r_cap = await mgr.scan_message_id_range(TEST_CHAT_ID, 1, 501)
        assert not r_cap["ok"]
        assert "500" in r_cap["detail"]

        r_range = await mgr.scan_message_id_range(str(TEST_CHAT_ID), 100, 205)
        assert r_range["ok"] is True
        assert r_range["added"] == 2
        assert r_range["found_media"] == 2
        assert r_range["scanned_ids"] == 106
        assert r_range["next_start_id"] == 206
        assert len(fake.get_msg_calls) == 2  # 100 + 6
        assert fake.get_msg_calls[0][0] == TEST_CHAT_ID

        # User-session resumable backward backfill
        monkeypatch.setattr(Config, "USER_SESSION_STRING", "dummy-session")
        cache.clear_channel_messages_and_fts()
        r1 = await mgr.backfill_older_messages(target_chat_id=str(TEST_CHAT_ID), batch_limit=2)
        assert r1["ok"] is True
        assert r1["added"] == 2
        assert r1["has_more"] is True
        assert str(abs(TEST_CHAT_ID)) not in str(r1)

        r2 = await mgr.backfill_older_messages(target_chat_id=TEST_CHAT_ID, batch_limit=2)
        assert r2["ok"] is True
        assert r2["added"] == 1
        assert r2["has_more"] is False
        assert r2["channels_done"] == 1

    asyncio.run(_run())


def test_wizard_backfill_and_scan_range_endpoints_and_ui(isolated_env, monkeypatch):
    tok = wizard._issue_session()
    headers = {"x-wizard-token": tok, "origin": TEST_ORIGIN_URL}

    async def _fake_backfill(target_chat_id=None, batch_limit=100):
        return {
            "ok": True,
            "added": 3,
            "scanned": batch_limit,
            "channels_done": 0,
            "channels_remaining": 1,
            "has_more": True,
            "cooldown": 0.0,
            "channels": [{"slot": 1, "label": "Channel 1", "oldest_msg_id": 50, "backfill_done": False}],
        }

    async def _fake_scan_range(chat_id, start_id, end_id):
        return {
            "ok": True,
            "added": 2,
            "found_media": 2,
            "scanned_ids": end_id - start_id + 1,
            "start_id": start_id,
            "end_id": end_id,
            "next_start_id": end_id + 1,
            "stopped_early": False,
            "cooldown": 0.0,
        }

    monkeypatch.setattr(tg_client.tg_client_manager, "backfill_older_messages", _fake_backfill)
    monkeypatch.setattr(tg_client.tg_client_manager, "scan_message_id_range", _fake_scan_range)

    app = FastAPI()
    app.include_router(wizard.router)

    async def _run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=TEST_ORIGIN_URL) as ac:
            # Unauthorized blocked
            assert (await ac.post("/configure/backfill", json={})).status_code == 403
            assert (await ac.post("/configure/scan-range", json={})).status_code == 403

            # Bot-only backfill returns 400
            r_bot = await ac.post("/configure/backfill", headers=headers, json={"batch_limit": 50})
            assert r_bot.status_code == 400

            # User-session backfill works then hits 15s cooldown
            monkeypatch.setattr(Config, "USER_SESSION_STRING", "dummy")
            r_ok = await ac.post("/configure/backfill", headers=headers, json={"channel_index": 1, "batch_limit": 50})
            assert r_ok.status_code == 200
            assert r_ok.json()["added"] == 3
            assert str(abs(TEST_CHAT_ID)) not in r_ok.text
            r_cd = await ac.post("/configure/backfill", headers=headers, json={"batch_limit": 50})
            assert r_cd.status_code == 429
            assert r_cd.headers.get("retry-after") is not None

            # scan-range validation & success + cooldown
            assert (
                await ac.post("/configure/scan-range", headers=headers, json={"channel_index": 1, "start_id": True, "end_id": 5})
            ).status_code == 400
            assert (
                await ac.post("/configure/scan-range", headers=headers, json={"channel_index": 1, "start_id": 1, "end_id": 600})
            ).status_code == 400
            r_sr = await ac.post(
                "/configure/scan-range", headers=headers, json={"channel_index": 1, "start_id": 1, "end_id": 100}
            )
            assert r_sr.status_code == 200
            assert r_sr.json()["next_start_id"] == 101
            r_sr_cd = await ac.post(
                "/configure/scan-range", headers=headers, json={"channel_index": 1, "start_id": 101, "end_id": 200}
            )
            assert r_sr_cd.status_code == 429

    asyncio.run(_run())

    html = wizard._render_wizard({})
    assert "secBackfill" in html
    assert "btnBackfill" in html
    assert "btnScanRange" in html
    if shutil.which("node"):
        scripts = [
            m.group(1)
            for m in re.finditer(r"<script(?:\s[^>]*)?>(.*?)</script>", html, re.DOTALL | re.IGNORECASE)
            if m.group(1).strip()
        ]
        assert scripts
        for sc in scripts:
            chk = subprocess.run(["node", "--check"], input=sc, text=True, capture_output=True)
            assert chk.returncode == 0, chk.stderr
