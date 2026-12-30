"""Offline tests for Nuvio Collections JSON, per-profile quality/sort rules,
Section 12 match hints, extra season-pack separators, and friendlier bot-mode notice.
"""

import asyncio
import json
import re
import shutil
import subprocess
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

import addon
import cache
import config_store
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
    monkeypatch.setattr(Config, "ENABLE_CHANNEL_CATALOGS", True)
    monkeypatch.setattr(Config, "GDRIVE_RCLONE_ENABLED", False)
    monkeypatch.setattr(Config, "CF_STREAM_MODE", "off")
    monkeypatch.setattr(Config, "CF_STREAM_URL", "")
    monkeypatch.setattr(Config, "CF_STREAM_SECRET", "")

    wizard._sessions.clear()
    yield data_dir
    wizard._sessions.clear()


def _fake_video_msg(chat_id, msg_id, file_name, size=1024, date=1700000000):
    media = SimpleNamespace(
        file_name=file_name, file_size=size, mime_type="video/x-matroska", file_unique_id=f"u{msg_id}"
    )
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


def _wizard_app():
    app = FastAPI()
    app.include_router(wizard.router)
    return app


def test_extra_season_pack_range_separators_and_guards():
    assert utils.parse_season_episode_pairs("Demo.Show.S01E01.to.E04.1080p.mkv") == [
        (1, 1), (1, 2), (1, 3), (1, 4),
    ]
    assert utils.parse_season_episode_pairs("Demo.Show.S01E01 to 03.mkv") == [
        (1, 1), (1, 2), (1, 3),
    ]
    assert utils.parse_season_episode_pairs("Demo.Show.S01E02~E05.720p.mkv") == [
        (1, 2), (1, 3), (1, 4), (1, 5),
    ]
    assert utils.parse_season_episode_pairs("Demo.Show.S01E01 ~ 03.mkv") == [
        (1, 1), (1, 2), (1, 3),
    ]
    assert utils.parse_season_episode_pairs("Demo.Show.S01E01~E03-E05.mkv") == [
        (1, 1), (1, 2), (1, 3), (1, 4), (1, 5),
    ]
    # Standalone E01 to E04 / E01~E04 ranges
    assert utils.parse_season_episode_pairs("Demo.Show.E01.to.E04.1080p.mkv") == [
        (1, 1), (1, 2), (1, 3), (1, 4),
    ]
    assert utils.parse_season_episode_pairs("Demo.Show.E02~E04.mkv") == [
        (1, 2), (1, 3), (1, 4),
    ]
    # False-positive guards remain intact
    assert utils.parse_season_episode_pairs("Demo.Show.S01E01.10bit.4K.mkv") == [(1, 1)]
    assert utils.parse_season_episode_pairs("Demo.Show.S01E01-5.1.mkv") == [(1, 1)]
    assert utils.parse_season_episode_pairs("Demo.Show.S01E01 to 2nd.mkv") == [(1, 1)]
    assert utils.parse_season_episode_pairs("Demo.Show.S01E01 to 1080p.mkv") == [(1, 1)]
    assert utils.parse_season_episode_pairs("Demo.Show.S01E01 to 2025.mkv") == [(1, 1)]
    assert utils.parse_season_episode_pairs("Demo.Show.E01 to 5.1.mkv") == []


def test_nuvio_collections_json_endpoint_compact_and_auth(isolated_env, monkeypatch):
    monkeypatch.setattr(Config, "TELEGRAM_CHANNEL_ID", f"{TEST_CHAT_ID},-1009998887776")
    monkeypatch.setattr(Config, "API_KEY", "secret-key-1")

    async def _run():
        transport = httpx.ASGITransport(app=addon.app)
        async with httpx.AsyncClient(transport=transport, base_url=TEST_ORIGIN_URL) as client:
            # Protected when API_KEY is set
            r_unauth = await client.get("/nuvio-collections.json")
            assert r_unauth.status_code == 403

            # Default manifest ID & compact payload
            r_ok = await client.get("/secret-key-1/nuvio-collections.json")
            assert r_ok.status_code == 200
            assert r_ok.headers.get("cache-control") == "no-store"
            assert r_ok.headers.get("x-content-type-options") == "nosniff"
            assert len(r_ok.content) < 4096
            data = r_ok.json()
            assert isinstance(data, list) and len(data) == 1
            col = data[0]
            assert col["viewMode"] == "TABBED_GRID"
            assert col["pinToTop"] is False
            assert col["showAllTab"] is False
            assert col["focusGlowEnabled"] is True
            folder_titles = [f["title"] for f in col["folders"]]
            assert "Movies" in folder_titles and "Series" in folder_titles and "Channels" in folder_titles
            for f in col["folders"]:
                assert f["tileShape"] in ("POSTER", "LANDSCAPE")
                for src in f["catalogSources"]:
                    assert src["addonId"] == "community.telegram.stremio.addon"
                    assert src["type"] in ("movie", "series")
                    assert src["catalogId"]

            # Profile prefix uses matching profiled addonId
            r_prof = await client.get("/secret-key-1/p/kids/nuvio-collections.json")
            assert r_prof.status_code == 200
            p_data = r_prof.json()
            assert p_data[0]["id"] == "tg-library-kids"
            first_src = p_data[0]["folders"][0]["catalogSources"][0]
            assert first_src["addonId"] == "community.telegram.stremio.addon.p.kids"

    asyncio.run(_run())


def test_profile_prefs_crud_backup_and_stream_filtering(isolated_env):
    # Reject invalid values / empty profile name
    with pytest.raises(ValueError):
        cache.set_profile_prefs("", "720p", "smallest")
    with pytest.raises(ValueError):
        cache.set_profile_prefs("mobile", "999p", "best")
    with pytest.raises(ValueError):
        cache.set_profile_prefs("mobile", "720p", "random")

    saved = cache.set_profile_prefs("Mobile", "4k", "small")
    assert saved["profile"] == "mobile"
    assert saved["max_quality"] == "2160p"
    assert saved["sort_order"] == "smallest"

    cache.set_profile_prefs("travel", "720p", "smallest")
    cache.set_profile_prefs("fresh", "", "newest")

    # Backup round-trip includes profile_prefs, and older v1 backups without it still work
    backup = cache.export_user_data()
    assert len(backup["profile_prefs"]) == 3
    assert cache.delete_profile_prefs("travel") is True
    assert cache.get_profile_prefs("travel")["max_quality"] == ""
    res = cache.import_user_data(backup, merge_strategy="newer_wins")
    assert res["imported_profile_prefs"] == 3
    assert cache.get_profile_prefs("travel")["max_quality"] == "720p"

    legacy_backup = {k: v for k, v in backup.items() if k != "profile_prefs"}
    assert cache.import_user_data(legacy_backup)["imported_profile_prefs"] == 0

    # Stream filtering and sorting with fallback
    matcher = VideoMatcher()
    m_4k = _fake_video_msg(TEST_CHAT_ID, 1, "Sample.Clip.2025.2160p.mkv", size=9000, date=1700000100)
    m_720_big = _fake_video_msg(TEST_CHAT_ID, 2, "Sample.Clip.2025.720p.mkv", size=3000, date=1700000200)
    m_720_small = _fake_video_msg(TEST_CHAT_ID, 3, "Sample.Clip.2025.720p.x265.mkv", size=1200, date=1700000300)
    m_unknown = _fake_video_msg(TEST_CHAT_ID, 4, "Sample.Clip.2025.mkv", size=500, date=1700000050)

    async def _run():
        # Default profile: highest resolution first (2160p first)
        s_def = await addon._score_and_build_streams(
            [m_4k, m_720_big, m_720_small, m_unknown], "tt1111111", "Sample Clip", 2025, None, None, "movie", "", matcher, []
        )
        s_def = addon._finalize_streams(s_def, profile="")
        assert "4K" in s_def[0]["name"] or "2160" in s_def[0]["name"]

        # travel: max 720p, smallest first (keeps unknown resolution; drops 4K)
        s_travel = await addon._score_and_build_streams(
            [m_4k, m_720_big, m_720_small, m_unknown],
            "tt1111111", "Sample Clip", 2025, None, None, "movie", "", matcher, [], profile="travel",
        )
        s_travel = addon._finalize_streams(s_travel, profile="travel")
        assert all("4K" not in s["name"] and "2160p" not in s["title"] for s in s_travel)
        sizes = [s["behaviorHints"]["videoSize"] for s in s_travel]
        assert sizes == sorted(sizes)

        # Fallback: if max_quality drops EVERY copy, keep original unfiltered list
        cache.set_profile_prefs("tiny", "480p", "best")
        s_only_4k = await addon._score_and_build_streams(
            [m_4k], "tt1111111", "Sample Clip", 2025, None, None, "movie", "", matcher, [], profile="tiny"
        )
        s_only_4k = addon._finalize_streams(s_only_4k, profile="tiny")
        assert len(s_only_4k) == 1

        # fresh: newest upload date first (msg 3 has newest date 1700000300)
        s_fresh = await addon._score_and_build_streams(
            [m_4k, m_720_big, m_720_small],
            "tt1111111", "Sample Clip", 2025, None, None, "movie", "", matcher, [], profile="fresh",
        )
        assert "1700000300" not in json.dumps(s_fresh)
        assert "_msg_date" not in json.dumps(s_fresh)
        assert "x265" in s_fresh[0]["title"]

    asyncio.run(_run())


def test_wizard_profiles_api_unmatched_hints_and_bot_notice(isolated_env, monkeypatch):
    # Bot-mode notice is now calm "info" and mentions Section 14
    warnings = wizard._build_config_warnings(
        {"BOT_TOKEN": "123456:TESTTOKEN", "USER_SESSION_STRING": ""}
    )
    bot_notes = [w for w in warnings if "Bot token" in w["title"]]
    assert len(bot_notes) == 1
    assert bot_notes[0]["level"] == "info"
    assert "Section 14" in bot_notes[0]["message"]

    # Unmatched hints cover all plain-English categories
    norm = wizard._normalize_unmatched_items([
        {"channel_index": 1, "msg_id": 1, "file_name": "video_01.mp4", "media_type": "movie"},
        {"channel_index": 1, "msg_id": 2, "file_name": "Demo.Feature.2025.mkv.001", "media_type": "movie"},
        {"channel_index": 1, "msg_id": 3, "file_name": "[Group] Sample Title [1080p][ABCD1234].mkv", "media_type": "movie"},
        {"channel_index": 1, "msg_id": 4, "file_name": "Sample Show Episode 05.mkv", "media_type": "series"},
        {"channel_index": 1, "msg_id": 5, "file_name": "Plain Title Without Date.mkv", "media_type": "movie"},
        {"channel_index": 1, "msg_id": 6, "file_name": "Sample Film 2024.mkv", "media_type": "movie"},
    ])
    hints = {it["msg_id"]: it["hint"] for it in norm}
    assert "Generic filename" in hints[1]
    assert "Split file part" in hints[2]
    assert "Extra tags or CRC" in hints[3]
    assert "No S01E01" in hints[4]
    assert "No year" in hints[5]
    assert "Add Override" in hints[6]

    # Wizard profile endpoints require auth + CSRF and persist rules
    token = wizard._issue_session()
    headers = {"x-wizard-token": token, "origin": TEST_ORIGIN_URL}
    app = _wizard_app()

    async def _run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=TEST_ORIGIN_URL) as client:
            assert (await client.get("/configure/profiles")).status_code == 403
            r_post = await client.post(
                "/configure/profiles",
                headers={**headers, "content-type": "application/json"},
                json={"profile": "tv", "max_quality": "1080p", "sort_order": "best"},
            )
            assert r_post.status_code == 200 and r_post.json()["profile"]["max_quality"] == "1080p"

            r_list = await client.get("/configure/profiles", headers={"x-wizard-token": token})
            assert r_list.status_code == 200
            assert any(p["profile"] == "tv" for p in r_list.json()["profiles"])

            r_bad = await client.delete("/configure/profiles/bad!name", headers=headers)
            assert r_bad.status_code == 400

            r_del = await client.delete("/configure/profiles/tv", headers=headers)
            assert r_del.status_code == 200 and r_del.json()["deleted"] is True

    asyncio.run(_run())


def test_wizard_rendered_js_syntax(isolated_env, tmp_path):
    if not shutil.which("node"):
        pytest.skip("node not installed")
    html = wizard._render_wizard({})
    assert "pfNuvioUrl" in html
    assert "btnSaveProfileRule" in html
    assert "showAlert(" not in html
    scripts = re.findall(r"<script[^>]*>(.*?)</script>", html, flags=re.DOTALL | re.IGNORECASE)
    assert scripts
    js_path = tmp_path / "wizard_check.js"
    js_path.write_text("\n;\n".join(scripts), encoding="utf-8")
    proc = subprocess.run(["node", "--check", str(js_path)], capture_output=True, text=True)
    assert proc.returncode == 0, f"JS syntax error: {proc.stderr}"
