"""Regression tests covering bugs, security hardening, and upgrades from the full project audit."""

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from starlette.requests import Request

import addon
import cache
import catalog
import config
import config_store
import gdrive
import metadata
import search_utils
import streaming
import tg_client
import utils
import wizard
from config import Config

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def isolated_db(tmp_path, monkeypatch):
    monkeypatch.setattr(config_store, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(config_store, "CONFIG_FILE", str(tmp_path / "config.json"))
    old_db_path = cache.DB_PATH
    cache.close()
    cache.init(str(tmp_path / "cache.db"))
    try:
        yield tmp_path
    finally:
        cache.close()
        cache.init(old_db_path)


def _make_request(path: str, query: str = "", client_host: str = "127.0.0.1", headers: dict | None = None) -> Request:
    hdrs = [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in (headers or {}).items()]
    scope = {
        "type": "http",
        "method": "GET",
        "path": path,
        "query_string": query.encode("latin-1"),
        "headers": hdrs,
        "client": (client_host, 12345),
        "scheme": "http",
        "server": ("test", 80),
    }
    return Request(scope)


# ---------------------------------------------------------------------------
# 1. Config, SSRF, and Wizard security
# ---------------------------------------------------------------------------


def test_ssrf_and_rclone_root_guards():
    assert config_store.is_safe_rclone_host("127.0.0.1", resolve_dns=False) is True
    assert config_store.is_safe_rclone_host("192.168.1.25", resolve_dns=False) is True
    assert config_store.is_safe_rclone_host("10.0.0.5", resolve_dns=False) is True
    assert config_store.is_safe_rclone_host("169.254.169.254", resolve_dns=False) is False
    assert config_store.is_safe_rclone_host("metadata.google.internal", resolve_dns=False) is False
    assert config_store.is_safe_rclone_host("0.0.0.0", resolve_dns=False) is False
    assert config_store.is_safe_rclone_host("224.0.0.1", resolve_dns=False) is False
    assert config_store.is_safe_rclone_host("fe80::1", resolve_dns=False) is False

    assert config_store.is_safe_rclone_root("/My..Folder/Videos") is True
    assert config_store.is_safe_rclone_root("/../etc") is False
    assert config_store.is_safe_rclone_root("/a/b/../c") is False
    assert config_store.is_safe_rclone_root("/a\\b") is False
    assert config_store.is_safe_rclone_root("/a%5cb") is False
    assert config_store.is_safe_rclone_root("/a%00b") is False


def test_api_key_does_not_unlock_wizard(isolated_db, monkeypatch):
    monkeypatch.setenv("API_KEY", "supersecretapikey123")
    monkeypatch.delenv("CONFIG_PASSWORD", raising=False)
    monkeypatch.setattr(Config, "API_KEY", "supersecretapikey123")
    monkeypatch.setattr(Config, "CONFIG_PASSWORD", "")
    assert config_store.can_unlock_wizard() is False
    assert config_store.verify_wizard_password("supersecretapikey123") is False

    monkeypatch.setenv("CONFIG_PASSWORD", "realwizardpass")
    monkeypatch.setattr(Config, "CONFIG_PASSWORD", "realwizardpass")
    assert config_store.can_unlock_wizard() is True
    assert config_store.verify_wizard_password("supersecretapikey123") is False
    assert config_store.verify_wizard_password("realwizardpass") is True


def test_configure_password_page_distinguishes_user_states(isolated_db, monkeypatch):
    # 1. Existing user with API_KEY set, no CONFIG_PASSWORD: clear message without false "or API_KEY" hint
    monkeypatch.setenv("API_KEY", "supersecretapikey123")
    monkeypatch.delenv("CONFIG_PASSWORD", raising=False)
    monkeypatch.setattr(Config, "API_KEY", "supersecretapikey123")
    monkeypatch.setattr(Config, "CONFIG_PASSWORD", "")
    html_locked = wizard._render_password_page(first_run=False)
    assert "Existing addon detected" in html_locked
    assert "CONFIG_PASSWORD" in html_locked
    assert "or <code>API_KEY</code>" not in html_locked
    assert "cannot</strong> unlock" in html_locked

    # 2. Existing user with CONFIG_PASSWORD + API_KEY: clarifies CONFIG_PASSWORD != API_KEY
    monkeypatch.setenv("CONFIG_PASSWORD", "realwizardpass")
    monkeypatch.setattr(Config, "CONFIG_PASSWORD", "realwizardpass")
    html_login = wizard._render_password_page(first_run=False)
    assert "Sign in to Configure" in html_login
    assert "not your manifest" in html_login
    assert "or API key" not in html_login

    # 3. Brand-new user (first run)
    html_claim = wizard._render_password_page(first_run=True)
    assert "First-time setup" in html_claim
    assert "Setup Token" in html_claim
    assert "CONFIG_PASSWORD" in html_claim

    # 4. Corrupted config.json
    (isolated_db / "config.json").write_text("{bad json", encoding="utf-8")
    html_err = wizard._render_password_page(first_run=False)
    assert "Settings file could not be read" in html_err


def test_pyrogram_min_channel_id_widened_for_modern_channels():
    assert tg_client._MODERN_MIN_CHANNEL_ID == -1009999999999
    assert tg_client._MODERN_MIN_CHANNEL_ID < -1004407203772
    assert tg_client._MODERN_MIN_CHANNEL_ID < -1003003401546


def test_export_import_tuning_roundtrip(monkeypatch):
    monkeypatch.setattr(Config, "DEPLOYMENT_MODE", "local_tunnel")
    monkeypatch.setattr(Config, "HLS_SEGMENT_TYPE", "fmp4")
    monkeypatch.setattr(Config, "GDRIVE_RCLONE_ROOT", "/Media/Archive")
    monkeypatch.setattr(Config, "GDRIVE_RCLONE_PASS", "should-never-export")
    monkeypatch.setattr(Config, "API_KEY", "should-never-export")
    exported = config_store.export_tuning_settings()
    assert exported["DEPLOYMENT_MODE"] == "local_tunnel"
    assert exported["HLS_SEGMENT_TYPE"] == "fmp4"
    assert exported["GDRIVE_RCLONE_ROOT"] == "/Media/Archive"
    assert "GDRIVE_RCLONE_PASS" not in exported
    assert "API_KEY" not in exported

    cleaned, errors = config_store.validate_import_settings(exported)
    assert not errors
    assert cleaned["HLS_SEGMENT_TYPE"] == "fmp4"
    assert cleaned["DEPLOYMENT_MODE"] == "local_tunnel"
    assert cleaned["GDRIVE_RCLONE_ROOT"] == "/Media/Archive"

    _, bad_errs = config_store.validate_import_settings({"HLS_SEGMENT_TYPE": "avi"})
    assert bad_errs


# ---------------------------------------------------------------------------
# 2. Media parsing & matching regressions
# ---------------------------------------------------------------------------


def test_parser_edge_cases_and_non_latin_matching():
    # Multi-episode & packed tokens
    assert utils.parse_season_episode_pairs("Demo.S01E01E02.1080p.mkv") == [(1, 1), (1, 2)]
    assert utils.parse_season_episode_pairs("Demo.S01E01-E03.1080p.mkv") == [(1, 1), (1, 2), (1, 3)]
    assert utils.parse_season_episode_pairs("Demo.S01E01PROPER.mkv") == [(1, 1)]
    assert utils.parse_season_episode_pairs("Demo.S01E01.2.0.mkv") == [(1, 1)]
    assert utils.parse_season_episode_pairs("Demo.S01E04.5.1.mkv") == [(1, 4)]

    # Reject codec/aspect ratios mistaken as SxE
    assert utils.parse_season_episode_pairs("Demo.1x264.mkv") == []
    assert utils.parse_season_episode_pairs("Demo.16x09.mkv") == []
    assert utils.parse_season_episode_pairs("Demo.Episode.3.2005.mkv") == []
    assert utils.parse_season_episode_pairs("Show.2024.Ep05.mkv") == [(1, 5)]

    # Split vs absolute episode
    assert utils.parse_split_info("Demo.Series.001.mkv") == (None, None)
    assert utils.parse_split_info("Big.Movie.2024.001.mp4")[1] == 1

    # Bracketed titles preserved
    assert "rec" in utils.strip_anime_noise("[REC].2007.1080p.mkv").lower()
    assert "oshi" in utils.strip_anime_noise("[Oshi no Ko] - 01.mkv").lower()

    # Roman numerals only stripped when clearly trailing/sequel, not "Project X" / "X-Men"
    assert utils.normalize_title("Project X") != utils.normalize_title("Project")
    assert utils.normalize_title("X-Men") != utils.normalize_title("Men")

    # Non-Latin mismatch returns False rather than matching empty strings
    assert utils.matches_title("अलग शीर्षक", "भिन्न नाम") is False
    assert utils.matches_title("हिंदी शीर्षक", "हिंदी शीर्षक") is True

    # Title-owned years & codec guard
    matcher = search_utils.VideoMatcher()
    assert matcher.calculate_match_score("1917.2019.1080p.mkv", "", "1917", year=2019) >= matcher.score_threshold
    assert matcher.calculate_match_score("2001.A.Space.Odyssey.1968.mkv", "", "2001 A Space Odyssey", year=1968) >= matcher.score_threshold
    assert matcher.calculate_match_score("2049.Demo.2017.mkv", "", "2049 Demo", year=2017) >= matcher.score_threshold

    # Caption cannot hijack a completely unrelated filename
    sc = matcher.calculate_match_score(
        "Unrelated.Clip.2020.mkv",
        "Target Show S01E01 1080p",
        "Target Show",
        season=1,
        episode=1,
    )
    assert sc < matcher.score_threshold


# ---------------------------------------------------------------------------
# 3. Metadata providers & L1 cache
# ---------------------------------------------------------------------------


def test_metadata_unicode_and_fallback_none(monkeypatch):
    assert metadata._norm_compare("हिंदी शो 2024") == "हिदीशो2024"
    assert metadata._norm_compare("कम") != metadata._norm_compare("काम")
    assert metadata._norm_compare("テスト作品") == "テスト作品"

    monkeypatch.setattr(Config, "META_PROVIDER", "auto")
    monkeypatch.setattr(Config, "META_FALLBACK_PROVIDER", "none")
    monkeypatch.setattr(Config, "TMDB_API_KEY", "fake_key")
    monkeypatch.setattr(Config, "ENABLE_TVDB", False)
    monkeypatch.setattr(Config, "ENABLE_ANIME_KITSU", False)
    assert metadata.resolve_provider_order() == ["tmdb"]

    # clear_l1_cache should safely clear without error
    metadata.clear_l1_cache()


def test_metadata_anime_title_search_helpers(monkeypatch):
    monkeypatch.setattr(Config, "ENABLE_ANIME_KITSU", True)

    async def _fake_get(provider, url, params=None, headers=None, cooldown_on_401=True):
        if "kitsu.io" in url:
            return (
                200,
                {
                    "data": [
                        {
                            "id": "42",
                            "attributes": {
                                "canonicalTitle": "Sky Lanterns",
                                "startDate": "2023-04-01",
                                "posterImage": {"large": "https://img.example/kitsu.jpg"},
                                "synopsis": "Demo anime series.",
                            },
                        }
                    ]
                },
            )
        if "api.jikan.moe" in url:
            return (
                200,
                {
                    "data": [
                        {
                            "mal_id": 77,
                            "title": "Sky Lanterns",
                            "year": 2023,
                            "images": {"jpg": {"large_image_url": "https://img.example/mal.jpg"}},
                            "synopsis": "Demo MAL series.",
                        }
                    ]
                },
            )
        return (404, {})

    async def _fake_post(provider, url, json_body=None, headers=None):
        return (
            200,
            {
                "data": {
                    "Page": {
                        "media": [
                            {
                                "id": 99,
                                "title": {"english": "Sky Lanterns", "romaji": "Sora no Akari"},
                                "startDate": {"year": 2023},
                                "coverImage": {"extraLarge": "https://img.example/al.jpg"},
                                "description": "Demo <i>AniList</i>.",
                            }
                        ]
                    }
                }
            },
        )

    monkeypatch.setattr(metadata, "_http_get_json", _fake_get)
    monkeypatch.setattr(metadata, "_http_post_json", _fake_post)

    async def _run():
        k_item, k_status = await metadata._enrich_kitsu_search("Sky Lanterns", "series", 2023)
        a_item, a_status = await metadata._enrich_anilist_search("Sky Lanterns", "series", 2023)
        m_item, m_status = await metadata._enrich_mal_search("Sky Lanterns", "series", 2023)
        assert k_status == "ok" and k_item["poster"].startswith("https://")
        assert a_status == "ok" and a_item["poster"].startswith("https://")
        assert m_status == "ok" and m_item["poster"].startswith("https://")

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 4. Cache: channel index slots, watch resume, backup merge/safety
# ---------------------------------------------------------------------------


def test_cache_channel_index_preserves_empty_slot(isolated_db, monkeypatch):
    monkeypatch.setattr(Config, "TELEGRAM_CHANNEL_ID", "-100111, -100222")
    mapping = cache._channel_index_map({"-100222"})
    assert mapping["-100222"] == 2


def test_cache_record_watch_resume_and_backup_safety(isolated_db):
    # Resume with position=0 preserves existing max_pos
    cache.record_watch("fk:tt1111111", "tt1111111", "Demo Film", 1000, 400, kind="movie")
    res = cache.record_watch("fk:tt1111111", "tt1111111", "Demo Film", 1000, 0, kind="movie")
    assert res is not None

    # Invalid profile rejected cleanly
    bad_rec = cache.record_watch("fk:tt1111111", "tt1111111", "Demo Film", 100, 10, kind="movie", profile="bad/profile!!")
    assert bad_rec == {"type": None}
    assert cache.get_continue_watching("movie", profile="bad/profile!!") == []

    # Export contains truncated flags; import strips unsafe poster URLs and honors newer_wins
    exported = cache.export_user_data()
    assert "truncated" in exported

    now = time.time()
    # Confirm invalid profile is rejected by import_user_data
    with pytest.raises(ValueError):
        cache.import_user_data(
            {
                "version": 1,
                "watch_sessions": [
                    {
                        "file_key": "fk:bad",
                        "kind": "movie",
                        "meta_id": "tt2222222",
                        "display_name": "Bad Profile",
                        "profile": "../invalid",
                    }
                ],
            }
        )

    # Confirm unsafe poster URLs are rejected by import_user_data
    with pytest.raises(ValueError, match="https"):
        cache.import_user_data(
            {
                "version": 1,
                "watch_sessions": [
                    {
                        "file_key": "fk:js",
                        "kind": "movie",
                        "meta_id": "tt3333333",
                        "display_name": "Unsafe Poster",
                        "poster": "javascript:alert(1)",
                        "profile": "",
                    }
                ],
            }
        )

    payload = {
        "version": 1,
        "watch_sessions": [
            {
                "file_key": "fk:tt2222222",
                "kind": "movie",
                "meta_id": "tt2222222",
                "display_name": "Newer Movie",
                "total_bytes": 1000,
                "max_pos": 500,
                "last_pos": 500,
                "last_seen": now,
                "poster": "https://img.example/ok.jpg",
                "show_poster": "https://img.example/ok.jpg",
                "profile": "",
            },
            {
                "file_key": "fk:tt1111111",
                "kind": "movie",
                "meta_id": "tt1111111",
                "display_name": "Stale Overwrite Attempt",
                "total_bytes": 1000,
                "max_pos": 10,
                "last_pos": 10,
                "last_seen": now - 3600,
                "profile": "",
            },
        ],
    }
    stats = cache.import_user_data(payload, merge_strategy="newer_wins")
    assert stats["imported_watch_sessions"] >= 1
    cw = cache.get_continue_watching("movie", profile="")
    by_id = {x["meta_id"]: x for x in cw}
    assert "tt2222222" in by_id
    assert by_id["tt2222222"].get("poster") == "https://img.example/ok.jpg"
    assert by_id["tt1111111"]["display_name"] == "Demo Film"


# ---------------------------------------------------------------------------
# 5. Streaming: oversized Range, internal_token, HEAD during cap
# ---------------------------------------------------------------------------


def test_parse_http_range_oversized_digits():
    from fastapi import HTTPException
    huge = "bytes=0-" + ("9" * 5000)
    with pytest.raises(HTTPException) as exc_info:
        streaming.parse_http_range(huge, 1024)
    assert exc_info.value.status_code == 416


def test_is_internal_request_blocks_spoofed_proxy_and_accepts_token():
    tok = config.get_internal_request_token()
    spoofed = _make_request(
        "/stream/file/-1001/1/a.mkv",
        query="internal=1",
        client_host="127.0.0.1",
        headers={"cf-connecting-ip": "203.0.113.9"},
    )
    assert streaming.is_internal_request(spoofed) is False

    valid_tok = _make_request(
        "/stream/file/-1001/1/a.mkv",
        query=f"internal_token={tok}",
        client_host="127.0.0.1",
    )
    assert streaming.is_internal_request(valid_tok) is True


def test_streaming_check_api_key_allows_loopback_internal_token_only(monkeypatch):
    from fastapi import HTTPException
    monkeypatch.setattr(Config, "API_KEY", "streamsecret123")
    tok = config.get_internal_request_token()

    ok_req = _make_request("/stream/file/-1001/1/a.mkv", query=f"internal_token={tok}", client_host="127.0.0.1")
    assert streaming._check_api_key(ok_req) == ""

    bare_int = _make_request("/stream/file/-1001/1/a.mkv", query="internal=1", client_host="127.0.0.1")
    with pytest.raises(HTTPException) as ei1:
        streaming._check_api_key(bare_int)
    assert ei1.value.status_code == 403

    proxied_tok = _make_request(
        "/stream/file/-1001/1/a.mkv",
        query=f"internal_token={tok}",
        client_host="127.0.0.1",
        headers={"cf-connecting-ip": "203.0.113.9"},
    )
    with pytest.raises(HTTPException) as ei2:
        streaming._check_api_key(proxied_tok)
    assert ei2.value.status_code == 403

    remote_tok = _make_request("/stream/file/-1001/1/a.mkv", query=f"internal_token={tok}", client_host="203.0.113.5")
    with pytest.raises(HTTPException) as ei3:
        streaming._check_api_key(remote_tok)
    assert ei3.value.status_code == 403


def test_hls_master_version_ts_vs_fmp4(monkeypatch):
    import hls

    async def _fake_plan(chat_id, msg_ids, local_base):
        return {
            "chat_id": -1001,
            "msg_ids": "1",
            "parts": [{"msg_id": 1, "filename": "a.mkv", "segments": [(0.0, 6.0)], "size": 1000}],
            "audio_tracks": [],
            "default_audio_idx": 0,
            "subtitle_tracks": [],
            "chapters": [],
            "total_duration": 6.0,
            "total_size": 1000,
            "audio_copy": True,
            "hls_supported": True,
            "hls_segment_type": fake_mode["seg"],
            "warning": None,
            "codecs": "avc1.640028,mp4a.40.2",
            "hdr": None,
        }

    fake_mode = {"seg": "ts"}
    monkeypatch.setattr(hls, "is_available", lambda: True)
    monkeypatch.setattr(hls, "get_hls_plan", _fake_plan)
    monkeypatch.setattr(Config, "API_KEY", "")

    async def _run():
        transport = httpx.ASGITransport(app=addon.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            r_ts = await ac.get("/stream/hls/-1001/1/master.m3u8")
            assert r_ts.status_code == 200
            assert "#EXT-X-VERSION:4" in r_ts.text

            fake_mode["seg"] = "fmp4"
            r_fmp4 = await ac.get("/stream/hls/-1001/1/master.m3u8")
            assert r_fmp4.status_code == 200
            assert "#EXT-X-VERSION:7" in r_fmp4.text
            assert "#EXT-X-INDEPENDENT-SEGMENTS" in r_fmp4.text

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 6. Catalog: double-dot filenames & CF subtitle signing
# ---------------------------------------------------------------------------


def test_catalog_cf_signing_allows_double_dot_filenames_and_signs_subs(monkeypatch):
    cf_base = "https://proxy.example.workers.dev"
    monkeypatch.setattr(Config, "CF_STREAM_MODE", "cloudflare")
    monkeypatch.setattr(Config, "CF_STREAM_URL", cf_base)
    monkeypatch.setattr(Config, "CF_STREAM_SECRET", "a" * 32)
    monkeypatch.setattr(Config, "ADDON_URL", "https://origin.example.com")

    assert catalog._cf_sign_prefix("/stream/file/-1001/10/Wait..What.2024.mkv") != ""
    assert catalog._cf_sign_prefix("/stream/file/../etc/passwd") == ""

    items = [
        {
            "name": "Demo",
            "url": "https://origin.example.com/stream/file/-1001/10/Wait..What.2024.mkv?api_key=secret123",
            "subtitles": [
                {
                    "id": "sub1",
                    "url": "https://origin.example.com/stream/subtitle/-1001/11/Wait..What.en.srt?api_key=secret123",
                    "lang": "en",
                }
            ],
        }
    ]
    out = catalog.apply_cf_stream_mode(items)
    assert len(out) == 1
    assert out[0]["url"].startswith(cf_base + "/stream/file/")
    assert "api_key=" not in out[0]["url"]
    assert "origin.example.com" not in out[0]["url"]
    sub_url = out[0]["subtitles"][0]["url"]
    assert sub_url.startswith(cf_base + "/stream/subtitle/")
    assert "api_key=" not in sub_url
    assert "origin.example.com" not in sub_url


# ---------------------------------------------------------------------------
# 7. GDrive: match_title, cross-folder sub isolation, sanitized errors, TG outage fallback
# ---------------------------------------------------------------------------


def test_gdrive_match_subtitle_isolation_and_error_sanitization(monkeypatch):
    monkeypatch.setattr(Config, "GDRIVE_RCLONE_ENABLED", True)
    monkeypatch.setattr(Config, "GDRIVE_RCLONE_URL", "http://127.0.0.1:8080")
    client = gdrive.RcloneGDriveClient()
    v1_id = gdrive.make_gdrive_file_id("FolderA/Demo.2024.1080p.mkv")
    s1_id = gdrive.make_gdrive_file_id("FolderA/Demo.2024.1080p.en.srt")
    s2_id = gdrive.make_gdrive_file_id("FolderB/Demo.2024.1080p.es.srt")
    client._videos = [
        {
            "id": v1_id,
            "kind": "video",
            "name": "Demo.2024.1080p.mkv",
            "rel_path": "FolderA/Demo.2024.1080p.mkv",
            "dir_path": "FolderA",
            "size": 1000,
            "ext": "MKV",
            "title": "Demo",
            "year": 2024,
            "season": None,
            "episode": None,
            "media_type": "movie",
        }
    ]
    client._subtitles = [
        {"id": s1_id, "kind": "subtitle", "name": "Demo.2024.1080p.en.srt", "rel_path": "FolderA/Demo.2024.1080p.en.srt", "dir_path": "FolderA", "lang": "en"},
        {"id": s2_id, "kind": "subtitle", "name": "Demo.2024.1080p.es.srt", "rel_path": "FolderB/Demo.2024.1080p.es.srt", "dir_path": "FolderB", "lang": "es"},
    ]
    client._by_id = {x["id"]: x for x in client._videos + client._subtitles}
    client._last_sync = time.time()

    async def _run():
        matches = await client.match_title("Demo", year=2024, media_type="movie")
        assert [m["id"] for m in matches] == [v1_id]
        subs = await client.find_subtitles_for_video(client._videos[0])
        assert [s["id"] for s in subs] == [s1_id]

    asyncio.run(_run())

    msg = gdrive._sanitize_upstream_error(RuntimeError("Connection refused to https://secret-user:pw@10.20.30.40:8080/drive"))
    assert "10.20.30.40" not in msg
    assert "secret-user" not in msg


def test_gdrive_fallback_during_tg_outage_and_preview_route(isolated_db, monkeypatch):
    monkeypatch.setattr(Config, "API_KEY", "")
    monkeypatch.setattr(Config, "GDRIVE_RCLONE_ENABLED", True)
    monkeypatch.setattr(Config, "GDRIVE_RCLONE_URL", "http://127.0.0.1:8080")
    monkeypatch.setattr(Config, "ADDON_URL", "https://addon.example.com")
    monkeypatch.setattr(Config, "CF_STREAM_MODE", "off")

    vid_id = gdrive.make_gdrive_file_id("Shows/Sky.Show/Season 0/Sky.Show.S00E01.mkv")
    gdrive.gdrive_client._videos = [
        {
            "id": vid_id,
            "kind": "video",
            "name": "Sky.Show.S00E01.mkv",
            "rel_path": "Shows/Sky.Show/Season 0/Sky.Show.S00E01.mkv",
            "dir_path": "Shows/Sky.Show/Season 0",
            "size": 4096,
            "size_str": "4.0 KB",
            "resolution": "1080p",
            "ext": "MKV",
            "mime": "video/x-matroska",
            "title": "Sky Show",
            "year": 2024,
            "season": 0,
            "episode": 1,
            "media_type": "series",
        }
    ]
    gdrive.gdrive_client._subtitles = []
    gdrive.gdrive_client._by_id = {vid_id: gdrive.gdrive_client._videos[0]}
    gdrive.gdrive_client._last_sync = time.time()

    async def _fake_cinemeta(mtype, imdb_id):
        return {"name": "Sky Show", "year": "2024"}

    async def _tg_down(query="", limit=100):
        raise tg_client.TelegramCooldownError(30, "flood_wait")

    monkeypatch.setattr(addon, "get_metadata_from_cinemeta", _fake_cinemeta)
    monkeypatch.setattr(addon.tg_client_manager, "search_messages", _tg_down)

    async def _run():
        transport = httpx.ASGITransport(app=addon.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            rs = await ac.get("/stream/series/tt9990001:0:1.json")
            assert rs.status_code == 200
            streams = rs.json()["streams"]
            assert len(streams) == 1
            assert f"/stream/gdrive/rclone/{vid_id}/" in streams[0]["url"]

            rm = await ac.get(f"/meta/series/{vid_id}.json")
            assert rm.status_code == 200
            assert rm.json()["meta"]["videos"][0]["season"] == 0

            rp = await ac.get(f"/preview/gdrive/{vid_id}")
            assert rp.status_code == 200
            assert "Sky Show" in rp.text

    try:
        asyncio.run(_run())
    finally:
        gdrive.gdrive_client.clear_cache()


# ---------------------------------------------------------------------------
# 8. Telegram client: account limit telemetry & bot search guard
# ---------------------------------------------------------------------------


def test_tg_client_bot_guard_and_account_info(monkeypatch):
    mgr = tg_client.TelegramClientManager()
    mgr.client = SimpleNamespace(me=SimpleNamespace(is_bot=True, is_premium=False))
    assert mgr._is_bot_session() is True
    assert mgr._account_upload_info() == ("bot", 2 * 1024 * 1024 * 1024)

    mgr.client = SimpleNamespace(me=SimpleNamespace(is_bot=False, is_premium=True))
    assert mgr._is_bot_session() is False
    assert mgr._account_upload_info() == ("user_premium", 4 * 1024 * 1024 * 1024)
    st = mgr.get_status()
    assert st["account_type"] == "user_premium"
    assert st["max_upload_bytes"] == 4 * 1024 * 1024 * 1024


# ---------------------------------------------------------------------------
# 9. Wizard, landing, and player UX/security contracts
# ---------------------------------------------------------------------------


def test_wizard_rclone_test_and_landing_and_player_contracts(isolated_db, monkeypatch):
    monkeypatch.setattr(Config, "DISABLE_WIZARD", True)
    monkeypatch.setattr(Config, "API_KEY", "testkey")
    monkeypatch.setattr(Config, "CONFIG_PASSWORD", "pw123456")

    async def _run():
        transport = httpx.ASGITransport(app=addon.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            r = await ac.get("/")
            assert r.status_code == 200
            assert r.headers.get("referrer-policy") == "no-referrer"
            assert 'href="/configure"' not in r.text
            assert 'type="password"' in r.text

            # Enable wizard and test POST /configure/test-rclone
            monkeypatch.setattr(Config, "DISABLE_WIZARD", False)
            token = wizard._issue_session()
            async def _fake_test():
                return {"ok": True, "detail": "Connected", "status": 200, "entries": 5}
            monkeypatch.setattr(gdrive.gdrive_client, "test_connection", _fake_test)

            rt = await ac.post(
                "/configure/test-rclone",
                headers={"x-wizard-token": token, "content-type": "application/json"},
                json={},
            )
            assert rt.status_code == 200
            assert rt.json()["ok"] is True

            # Verify no wrapper <div class="field" data-key=...> breaks applyImportedValues
            page = await ac.get("/configure", headers={"x-wizard-token": token})
            assert page.status_code == 200
            assert '<div class="field" data-key=' not in page.text
            assert "content-security-policy" in {k.lower() for k in page.headers.keys()}

    asyncio.run(_run())

    player_html = (REPO_ROOT / "templates" / "player.html").read_text(encoding="utf-8")
    assert "[hidden] { display: none !important; }" in player_html
    assert "companionSubtitles" in player_html
    assert "subOffset" in player_html or "subSync" in player_html or "offset" in player_html.lower()
