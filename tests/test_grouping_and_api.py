"""Unit and integration tests for search_utils, utils, catalog, streaming, zip_helper, and addon API."""

import asyncio
import datetime
import io
import zipfile
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI, HTTPException

import cache
import catalog
import streaming
import utils
import zip_helper
from config import Config
from search_utils import (
    RES_4K,
    RES_480P,
    RES_720P,
    RES_1080P,
    RES_UNKNOWN,
    VideoMatcher,
    extract_season_episode_pair,
    extract_standalone_episode,
    normalize_text,
    parse_video_resolution,
)
from tests.conftest import FakeMessage, LocalFileTelegramClient

CHAT_ID = -1001234567890


# ---------------------------------------------------------------------------
# search_utils.py
# ---------------------------------------------------------------------------

def test_search_utils_normalization_and_parsing():
    assert normalize_text("Amélie.2001.1080p.mkv") == "amelie 2001 1080p"
    assert extract_season_episode_pair("Show.Name.S02E14.1080p.mkv") == (2, 14)
    assert extract_season_episode_pair("Show.2x05.mkv") == (2, 5)
    assert extract_season_episode_pair("Serie.Temporada.1.Capitulo.9.mp4") == (1, 9)
    assert extract_standalone_episode("Anime.Episode.12.mkv") == 12
    assert extract_standalone_episode("Drama.Cap.04.mp4") == 4

    assert parse_video_resolution("Movie.2024.2160p.WEB-DL.mkv") == RES_4K
    assert parse_video_resolution("Movie.4K.UHD.mkv") == RES_4K
    assert parse_video_resolution("Movie.1080p.BluRay.mkv") == RES_1080P
    assert parse_video_resolution("Movie.720p.HD.mkv") == RES_720P
    assert parse_video_resolution("Movie.480p.SD.mkv") == RES_480P
    assert parse_video_resolution("Movie.random.mkv") == RES_UNKNOWN


def test_video_matcher_scores_and_queries():
    matcher = VideoMatcher()
    assert matcher.calculate_match_score("Inception.2010.1080p.mkv", "", "Inception", year=2010) >= 80
    assert matcher.calculate_match_score("Other.Movie.2010.mkv", "", "Inception", year=2010) == 0
    assert matcher.calculate_match_score("Dark.S01E03.1080p.mkv", "", "Dark", season=1, episode=3) >= 80
    assert matcher.calculate_match_score("Dark.S01E04.1080p.mkv", "", "Dark", season=1, episode=3) == 0
    movie_score = matcher.calculate_match_score("Dune.2021.mkv", "", "Dune", year=2021)
    ep_penalty_score = matcher.calculate_match_score("Dune.S01E01.2021.mkv", "", "Dune", year=2021)
    assert movie_score > ep_penalty_score

    mq = matcher.make_movie_search_queries("Dune: Part Two", 2024)
    assert "dune part two 2024" in mq
    assert "dune part two" in mq
    assert len(mq) == len(set(mq))

    sq = matcher.make_series_search_queries("Severance", 1, 2)
    assert "severance s01e02" in sq
    assert "severance 1x02" in sq
    assert len(sq) == len(set(sq))


# ---------------------------------------------------------------------------
# utils.py
# ---------------------------------------------------------------------------

def test_utils_format_size_and_mime():
    assert utils.format_size(0) == "0 B"
    assert utils.format_size(512) == "512.00 B"
    assert utils.format_size(1024) == "1.00 KB"
    assert utils.format_size(5 * 1024 ** 3) == "5.00 GB"
    assert utils.format_size(2 * 1024 ** 4) == "2.00 TB"

    assert utils.is_video_file("film.MKV") is True
    assert utils.is_video_file("subs.srt") is False
    assert utils.is_subtitle_file("film.en.srt") is True
    assert utils.infer_video_mime("film.mkv", "application/octet-stream") == "video/x-matroska"
    assert utils.infer_video_mime("film.ts", "application/octet-stream") == "video/mp2t"
    assert utils.infer_video_mime("film.mp4", None) == "video/mp4"


@pytest.mark.parametrize("filename,expected_part", [
    ("Big.Movie.2024.1080p.Part1.mkv", 1),
    ("Big.Movie.2024.1080p.Part10.mkv", 10),
    ("Big.Movie.2024.1080p.pt2.mkv", 2),
    ("Big.Movie.2024.CD1.avi", 1),
    ("Big.Movie.2024.Disc 2.mkv", 2),
    ("Big.Movie.2024.Part 1 of 3.mkv", 1),
    ("Big.Movie.2024.Part 2/3.mkv", 2),
    ("Big.Movie.2024.mkv.001", 1),
    ("Big.Movie.2024.mkv.002", 2),
    ("Big.Movie.2024.001.mp4", 1),
    ("Big.Movie.2024.zip.003", 3),
])
def test_parse_split_info_valid_variants(filename, expected_part):
    base, part = utils.parse_split_info(filename)
    assert base is not None
    assert part == expected_part


@pytest.mark.parametrize("filename", [
    "Regular.Movie.2024.1080p.mkv",
    "Movie.2024.mkv",
    "Movie.1080.mp4",
    "Show.S01E05.1080p.mkv",
])
def test_parse_split_info_non_splits(filename):
    base, part = utils.parse_split_info(filename)
    assert base is None and part is None


def test_utils_filename_fallback_and_matching():
    msg = FakeMessage(1, CHAT_ID, "video.mp4", caption="Awesome Movie 2024 1080p\nExtra line")
    assert utils.get_message_filename(msg) == "Awesome Movie 2024 1080p"

    assert utils.parse_season_episode("Breaking.Bad.S05E14.1080p.mkv") == (5, 14)
    assert utils.matches_episode("Breaking.Bad.S05E14.1080p.mkv", 5, 14) is True
    assert utils.matches_episode("Breaking.Bad.S05E13.1080p.mkv", 5, 14) is False
    assert utils.matches_subtitle("Dune.2021.1080p.mkv", "Dune.2021.1080p.eng.srt") is True
    assert utils.matches_title("Dune.Part.II.2024.mkv", "Dune Part 2") is True


# ---------------------------------------------------------------------------
# catalog.py
# ---------------------------------------------------------------------------

def test_catalog_split_sorting_part1_to_part10():
    """Ensure numeric sort order Part 1, Part 2, ..., Part 10 (not lexicographical)."""
    msgs = [
        FakeMessage(100 + p, CHAT_ID, f"Epic.Film.2024.1080p.Part{p}.mkv", raw_bytes=b"0" * 100)
        for p in [10, 2, 1, 9, 3, 8, 4, 7, 5, 6]
    ]
    grouped = catalog.group_tg_messages(msgs)
    assert len(grouped) == 1
    base_name, parts = grouped[0]
    assert "Epic.Film.2024.1080p" in base_name
    assert [m.id for m in parts] == [100 + p for p in range(1, 11)]


def test_catalog_prevents_false_merge_different_resolutions_and_duplicate_parts():
    m1080_1 = FakeMessage(1, CHAT_ID, "Dune.2024.1080p.Part1.mkv", raw_bytes=b"a" * 10)
    m1080_2 = FakeMessage(2, CHAT_ID, "Dune.2024.1080p.Part2.mkv", raw_bytes=b"a" * 10)
    m720_1 = FakeMessage(3, CHAT_ID, "Dune.2024.720p.Part1.mkv", raw_bytes=b"b" * 10)
    m720_2 = FakeMessage(4, CHAT_ID, "Dune.2024.720p.Part2.mkv", raw_bytes=b"b" * 10)
    dup_1080_1 = FakeMessage(5, CHAT_ID, "Dune.2024.1080p.Part1.mkv", raw_bytes=b"c" * 10)

    grouped = catalog.group_tg_messages([m1080_1, m720_2, m1080_2, m720_1, dup_1080_1])
    tuples = [g for g in grouped if isinstance(g, tuple)]
    singles = [g for g in grouped if not isinstance(g, tuple)]
    assert len(tuples) == 2
    assert len(singles) == 1
    assert singles[0].id == 5


def test_catalog_build_show_groups_and_helpers():
    assert catalog.parse_media_id("tgfile_-100999_42") == ("-100999", "42", False)
    assert catalog.parse_media_id("tgfile_split_-100999_1,2,3") == ("-100999", "1,2,3", True)
    assert catalog.parse_media_id("tgshow_-100999_10,11") == ("-100999", "10,11", False)
    with pytest.raises(ValueError):
        catalog.parse_media_id("invalid_id")

    assert catalog.parse_catalog_extra("search=Dune&genre=Sci-Fi&skip=25") == {
        "search": "Dune", "genre": "Sci-Fi", "skip": 25,
    }
    assert catalog.genre_matches(["Science Fiction"], "Sci-Fi") is True
    assert catalog.genre_matches(["Comedy"], "Horror") is False

    ep_msgs = [
        FakeMessage(12, CHAT_ID, "Show.Name.S01E01.Part2.mkv", raw_bytes=b"x" * 20),
        FakeMessage(11, CHAT_ID, "Show.Name.S01E01.Part1.mkv", raw_bytes=b"x" * 20),
        FakeMessage(13, CHAT_ID, "Show.Name.S01E02.mkv", raw_bytes=b"x" * 20),
    ]
    shows = catalog.build_show_groups(ep_msgs)
    assert len(shows) == 1
    eps = shows[0]["episodes_list"]
    assert len(eps) == 2
    assert eps[0]["msg_ids"] == "11,12"
    assert eps[0]["id"].startswith("tgfile_split_")
    assert eps[1]["msg_ids"] == "13"


def test_catalog_build_streams_for_split_standalone_and_raw(isolated_cache, monkeypatch):
    import hls
    from tg_client import tg_client_manager

    # Standalone MKV parts -> HLS full + individual Part 1/2 & Part 2/2
    mkv_head = b"\x1a\x45\xdf\xa3" + b"\x00" * 64
    p1 = FakeMessage(21, CHAT_ID, "Movie.2024.1080p.Part1.mkv", raw_bytes=mkv_head + b"1" * 1000)
    p2 = FakeMessage(22, CHAT_ID, "Movie.2024.1080p.Part2.mkv", raw_bytes=mkv_head + b"2" * 2000)
    fake_client = LocalFileTelegramClient([p1, p2])
    monkeypatch.setattr(tg_client_manager, "client", fake_client)
    monkeypatch.setattr(hls, "is_available", lambda: True)

    streams = asyncio.run(
        catalog.build_streams_for_split(CHAT_ID, [p1, p2], "Movie.2024.1080p.mkv", "movie", "", "1080p", [])
    )
    assert len(streams) == 3
    assert "/stream/hls/" in streams[0]["url"]
    assert streams[0]["_file_size"] == p1.media.file_size + p2.media.file_size
    assert "Part 1/2" in streams[1]["name"]
    assert "Part 2/2" in streams[2]["name"]
    assert streams[1]["behaviorHints"]["bingeGroup"] == streams[2]["behaviorHints"]["bingeGroup"]

    # Raw binary split (.001/.002) -> /stream/split/
    r1 = FakeMessage(31, CHAT_ID, "Movie.2024.mkv.001", raw_bytes=b"A" * 500)
    r2 = FakeMessage(32, CHAT_ID, "Movie.2024.mkv.002", raw_bytes=b"B" * 500)
    fake_client2 = LocalFileTelegramClient([r1, r2])
    monkeypatch.setattr(tg_client_manager, "client", fake_client2)

    raw_streams = asyncio.run(
        catalog.build_streams_for_split(CHAT_ID, [r1, r2], "Movie.2024.mkv", "movie", "", "1080p", [])
    )
    assert len(raw_streams) == 1
    assert "/stream/split/" in raw_streams[0]["url"]
    assert raw_streams[0]["_file_size"] == 1000


# ---------------------------------------------------------------------------
# streaming.py
# ---------------------------------------------------------------------------

def test_streaming_range_and_headers():
    assert streaming.parse_http_range(None, 100) == (0, 99, False)
    assert streaming.parse_http_range("bytes=10-20", 100) == (10, 20, True)
    assert streaming.parse_http_range("bytes=90-", 100) == (90, 99, True)
    assert streaming.parse_http_range("bytes=-10", 100) == (90, 99, True)
    assert streaming.parse_http_range("bytes=0-500", 100) == (0, 99, True)
    assert streaming.parse_http_range("bytes=invalid", 100) == (0, 99, False)
    with pytest.raises(HTTPException) as exc:
        streaming.parse_http_range("bytes=100-120", 100)
    assert exc.value.status_code == 416
    with pytest.raises(HTTPException) as exc2:
        streaming.parse_http_range("bytes=-0", 100)
    assert exc2.value.status_code == 416

    hdrs = streaming.build_stream_headers('Film "Été".mkv', 10, 19, 100, True)
    assert hdrs["Content-Length"] == "10"
    assert hdrs["Content-Range"] == "bytes 10-19/100"
    assert hdrs["Accept-Ranges"] == "bytes"
    assert "filename*=UTF-8''" in hdrs["Content-Disposition"]

    assert streaming._looks_like_container_header(b"\x1a\x45\xdf\xa3" + b"\x00" * 16, "a.mkv") is True
    assert streaming._looks_like_container_header(b"\x00\x00\x00\x18ftypisom", "a.mp4") is True
    assert streaming._looks_like_container_header(b"\x1a\x45\xdf\xa3" + b"\x00" * 16, "a.ts") is False
    assert streaming._looks_like_container_header(b"randomdata123456", "a.bin") is False


def test_streaming_proxy_206_and_split_concat(isolated_cache, monkeypatch):
    from tg_client import tg_client_manager

    streaming._block_cache.clear()
    part1_bytes = b"0123456789" * 100  # 1000 bytes
    part2_bytes = b"abcdefghij" * 100  # 1000 bytes
    m1 = FakeMessage(51, CHAT_ID, "Split.mkv.001", raw_bytes=part1_bytes)
    m2 = FakeMessage(52, CHAT_ID, "Split.mkv.002", raw_bytes=part2_bytes)
    by_id = {51: m1, 52: m2}
    fake_client = LocalFileTelegramClient([m1, m2])

    async def _get_msg(mid, chat_id=None, force_refresh=False):
        return by_id.get(mid)

    async def _get_msgs(mids, chat_id=None, force_refresh=False):
        return [by_id[m] for m in mids if m in by_id]

    monkeypatch.setattr(tg_client_manager, "client", fake_client)
    monkeypatch.setattr(tg_client_manager, "get_fresh_message", _get_msg)
    monkeypatch.setattr(tg_client_manager, "get_fresh_messages", _get_msgs)
    monkeypatch.setattr(tg_client_manager, "send_watch_log", AsyncMock())

    app = FastAPI()
    app.include_router(streaming.router)

    async def _run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            # Single file Range 206
            r = await ac.get(f"/stream/file/{CHAT_ID}/51/Split.mkv.001", headers={"Range": "bytes=10-29"})
            assert r.status_code == 206
            assert r.headers["content-range"] == "bytes 10-29/1000"
            assert r.content == part1_bytes[10:30]

            # HEAD request
            rh = await ac.head(f"/stream/file/{CHAT_ID}/51/Split.mkv.001", headers={"Range": "bytes=0-9"})
            assert rh.status_code == 206
            assert rh.headers["content-length"] == "10"
            assert rh.content == b""

            # Split range crossing boundary between part 1 and part 2
            rs = await ac.get(
                f"/stream/split/{CHAT_ID}/51,52/Split.mkv",
                headers={"Range": "bytes=990-1009"},
            )
            assert rs.status_code == 206
            assert rs.headers["content-range"] == "bytes 990-1009/2000"
            assert rs.content == part1_bytes[990:1000] + part2_bytes[0:10]

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# zip_helper.py
# ---------------------------------------------------------------------------

def test_zip_helper_stored_and_deflated_and_nonzip(isolated_cache):
    buf = io.BytesIO()
    stored_payload = b"STORED_VIDEO_CONTENT_" * 200
    deflated_payload = b"DEFLATED_VIDEO_DATA_" * 300
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("stored.mp4", stored_payload, compress_type=zipfile.ZIP_STORED)
        zf.writestr("deflated.mkv", deflated_payload, compress_type=zipfile.ZIP_DEFLATED)
    zip_bytes = buf.getvalue()

    mid = len(zip_bytes) // 2
    m1 = FakeMessage(61, CHAT_ID, "Archive.zip.001", raw_bytes=zip_bytes[:mid])
    m2 = FakeMessage(62, CHAT_ID, "Archive.zip.002", raw_bytes=zip_bytes[mid:])
    fake_client = LocalFileTelegramClient([m1, m2])

    async def _run():
        entries = await zip_helper.list_zip_files(fake_client, [m1, m2])
        names = {e.filename: e for e in entries}
        assert set(names.keys()) == {"stored.mp4", "deflated.mkv"}

        reader = zip_helper.TelegramSeekableReader(fake_client, [m1, m2])
        off = await zip_helper.get_zip_entry_data_offset(reader, names["stored.mp4"].header_offset)
        raw_slice = await reader.read_range(off, off + len(stored_payload) - 1)
        assert raw_slice == stored_payload

        chunks = []
        async for ch in zip_helper.zip_compressed_generator(reader, "deflated.mkv", 10, 59):
            chunks.append(ch)
        assert b"".join(chunks) == deflated_payload[10:60]

        # Non-ZIP file returns []
        nonzip = FakeMessage(63, CHAT_ID, "plain.mkv", raw_bytes=b"NOT_A_ZIP_FILE_CONTENT")
        assert await zip_helper.list_zip_files(LocalFileTelegramClient([nonzip]), [nonzip]) == []

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# addon.py FastAPI endpoints
# ---------------------------------------------------------------------------

def test_addon_endpoints_auth_ratelimit_and_catalog(isolated_cache, monkeypatch):
    import addon
    import ratelimit
    from tg_client import tg_client_manager

    orig_key = Config.API_KEY
    orig_rl = Config.RATE_LIMIT_ENABLED
    orig_rl_req = Config.RATE_LIMIT_REQUESTS
    Config.API_KEY = "secret123"
    Config.RATE_LIMIT_ENABLED = False
    ratelimit._hits.clear()

    m1 = FakeMessage(71, CHAT_ID, "Inception.2010.1080p.mkv", raw_bytes=b"0" * 5000)

    async def _fake_search(query="", limit=100, chat_ids=None, **kwargs):
        return [m1]

    async def _fake_enrich(title, mtype="movie", year=None, language=None):
        return {"name": title, "year": year or 2010, "genres": ["Action"], "poster": None}

    async def _fake_enrich_batch(titles, mtype="movie", language=None):
        return {t.lower(): {"name": t, "genres": ["Action"]} for t in titles}

    monkeypatch.setattr(tg_client_manager, "search_messages", _fake_search)
    monkeypatch.setattr(addon.meta_enricher, "enrich", _fake_enrich)
    monkeypatch.setattr(addon.meta_enricher, "enrich_batch", _fake_enrich_batch)
    monkeypatch.setattr(addon, "tg_client_manager", tg_client_manager)

    async def _run():
        transport = httpx.ASGITransport(app=addon.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            # Manifest unauthorized vs authorized
            assert (await ac.get("/manifest.json")).status_code == 403
            r_man = await ac.get("/secret123/manifest.json")
            assert r_man.status_code == 200
            assert r_man.json()["id"] == "community.telegram.stremio.addon"

            # Catalog unauthorized vs authorized
            assert (await ac.get("/catalog/movie/tg-movies.json")).status_code == 403
            r_cat = await ac.get("/secret123/catalog/movie/tg-movies.json")
            assert r_cat.status_code == 200
            assert isinstance(r_cat.json()["metas"], list)

            # Meta endpoint
            r_meta = await ac.get(f"/secret123/meta/movie/tgfile_{CHAT_ID}_71.json")
            assert r_meta.status_code == 200
            assert "meta" in r_meta.json()

            # Health endpoint (if exposed after addon-api update)
            r_health = await ac.get("/health")
            assert r_health.status_code in (200, 404)

            # Rate limiting returns 429 with Retry-After
            Config.RATE_LIMIT_ENABLED = True
            Config.RATE_LIMIT_REQUESTS = 1
            ratelimit._hits.clear()
            r1 = await ac.get("/secret123/catalog/movie/tg-movies.json")
            r2 = await ac.get("/secret123/catalog/movie/tg-movies.json")
            assert r1.status_code == 200
            assert r2.status_code == 429
            assert "retry-after" in {k.lower() for k in r2.headers.keys()}

    try:
        asyncio.run(_run())
    finally:
        Config.API_KEY = orig_key
        Config.RATE_LIMIT_ENABLED = orig_rl
        Config.RATE_LIMIT_REQUESTS = orig_rl_req
        ratelimit._hits.clear()


def test_addon_api_regressions_health_status_ssrf_and_floodwait(isolated_cache, monkeypatch):
    import addon
    import ratelimit
    from tg_client import tg_client_manager, TelegramCooldownError

    orig_key = Config.API_KEY
    orig_rl = Config.RATE_LIMIT_ENABLED
    orig_rl_req = Config.RATE_LIMIT_REQUESTS
    Config.API_KEY = "secret123"
    Config.RATE_LIMIT_ENABLED = False
    ratelimit._hits.clear()

    # Regression checks on utils / search_utils
    assert utils.parse_split_info("Movie.Part.1080p.mkv") == (None, None)
    assert utils.parse_split_info("Movie.1of2.mkv")[1] == 1
    assert utils.parse_split_info("Movie.Part.2.of.3.mkv")[1] == 2
    assert utils.parse_season_episode("John.Wick.Chapter.4.2023.1080p.mkv") == (None, None)
    assert parse_video_resolution("Wednesday.S01E01.mkv") == RES_UNKNOWN
    assert parse_video_resolution("Shadow.2022.mkv") == RES_UNKNOWN
    assert VideoMatcher().calculate_match_score("Titanic.1997.mkv", "", "It") == 0

    # FloodWait / TelegramCooldownError -> HTTP 503 + Retry-After
    async def _cooldown_search(*args, **kwargs):
        raise TelegramCooldownError(retry_after=37, reason="FloodWait")

    monkeypatch.setattr(tg_client_manager, "search_messages", _cooldown_search)
    monkeypatch.setattr(addon, "tg_client_manager", tg_client_manager)

    async def _run():
        transport = httpx.ASGITransport(app=addon.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            # /health is unauth & exposes no secrets
            rh = await ac.get("/health")
            assert rh.status_code == 200
            assert "secret123" not in rh.text

            # /status requires API key when configured & strips db_path
            assert (await ac.get("/status")).status_code == 403
            rs = await ac.get("/status?api_key=secret123")
            assert rs.status_code == 200
            assert "db_path" not in rs.text
            assert "secret123" not in rs.text

            # SSRF / malformed IMDb ID rejected cleanly (no Cinemeta call)
            r_bad = await ac.get("/secret123/stream/movie/tt..invalid.json")
            assert r_bad.status_code == 200
            assert r_bad.json() == {"streams": []}

            # TelegramCooldownError surfaces 503 + Retry-After
            r_cd = await ac.get("/secret123/catalog/movie/tg-movies.json")
            assert r_cd.status_code == 503
            assert "retry-after" in {k.lower() for k in r_cd.headers.keys()}

            # Early 429 includes CORS header
            Config.RATE_LIMIT_ENABLED = True
            Config.RATE_LIMIT_REQUESTS = 1
            ratelimit._hits.clear()
            await ac.get("/secret123/catalog/movie/tg-movies.json")
            r_429 = await ac.get("/secret123/catalog/movie/tg-movies.json")
            assert r_429.status_code == 429
            assert r_429.headers.get("access-control-allow-origin") == "*"

    try:
        asyncio.run(_run())
    finally:
        Config.API_KEY = orig_key
        Config.RATE_LIMIT_ENABLED = orig_rl
        Config.RATE_LIMIT_REQUESTS = orig_rl_req
        ratelimit._hits.clear()
