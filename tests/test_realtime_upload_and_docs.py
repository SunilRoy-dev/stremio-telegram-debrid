"""Tests for docs/UI neutrality and zero-RPC real-time upload -> search -> stream flow."""

import asyncio
import io
import re
import time
import zipfile
from pathlib import Path

import httpx
import pytest

import cache
import catalog
import hls
import streaming
import tg_client
import zip_helper
from config import Config
from tests.conftest import FakeMessage, LocalFileTelegramClient

CHAT_ID = -1001234567890
GROUP_CHAT_ID = -1009876543210
REPO_ROOT = Path(__file__).resolve().parent.parent

# Commercial titles / tracker names / piracy-release phrasing forbidden in public docs/UI
_FORBIDDEN_DOC_PATTERNS = [
    r"\bpiracy\b",
    r"\btorrent(?:s|ing)?\b",
    r"\bweb-?dl\b",
    r"\bweb-?rip\b",
    r"\bblu-?ray\b",
    r"\bbd-?rip\b",
    r"\bbr-?rip\b",
    r"\bdvd-?rip\b",
    r"\bcam-?rip\b",
    r"\bremux\b",
    r"\bhdtv\b",
    r"\byts\b",
    r"\brarbg\b",
    r"\b1337x\b",
    r"\bpirate\s*bay\b",
    r"\binception\b",
    r"\binterstellar\b",
    r"\bdune\b",
    r"\bavengers\b",
    r"\bbreaking\s+bad\b",
    r"\bgame\s+of\s+thrones\b",
    r"\bstranger\s+things\b",
    r"\bjohn\s+wick\b",
    r"\bthe\s+matrix\b",
    r"\btitanic\b",
    r"\bavatar\b",
    r"\boppenheimer\b",
    r"\bbarbie\b",
    r"\bdark\s+knight\b",
    r"\bspider-?man\b",
    r"\bbatman\b",
    r"\bnaruto\b",
    r"\bone\s+piece\b",
    r"\bdexter\b",
    r"\bseverance\b",
    r"\bwednesday\b",
    r"\bgodfather\b",
    r"\bpulp\s+fiction\b",
    r"\bstar\s+wars\b",
    r"\bharry\s+potter\b",
    r"\blord\s+of\s+the\s+rings\b",
]


@pytest.mark.parametrize("rel_path", ["README.md", "templates/landing.html"])
def test_docs_and_landing_no_commercial_titles_or_piracy_framing(rel_path):
    """Read-only check that README.md and landing.html stay neutral personal-media docs."""
    text = (REPO_ROOT / rel_path).read_text(encoding="utf-8")
    hits = []
    for pat in _FORBIDDEN_DOC_PATTERNS:
        m = re.search(pat, text, flags=re.IGNORECASE)
        if m:
            line_no = text[:m.start()].count("\n") + 1
            line = text.splitlines()[line_no - 1].strip()
            hits.append(f"{rel_path}:L{line_no} matched /{pat}/: {line[:120]}")
    assert not hits, f"{rel_path} contains forbidden commercial/piracy terms:\n" + "\n".join(hits)


class _SpyTelegramClient(LocalFileTelegramClient):
    """Counts RPCs that must NOT fire on real-time indexed uploads."""

    def __init__(self, messages=None):
        super().__init__(messages or [])
        self.search_rpc_calls = 0
        self.history_rpc_calls = 0
        self.get_messages_rpc_calls = 0
        self.search_gate = None
        self.search_started = None

    @property
    def total_discovery_rpcs(self) -> int:
        return self.search_rpc_calls + self.history_rpc_calls

    @property
    def total_all_rpcs(self) -> int:
        return self.search_rpc_calls + self.history_rpc_calls + self.get_messages_rpc_calls

    async def search_messages(self, chat_id, query="", limit=50):
        self.search_rpc_calls += 1
        if self.search_started is not None:
            self.search_started.set()
        if self.search_gate is not None:
            await self.search_gate.wait()
        if False:
            yield None

    async def get_chat_history(self, chat_id, limit=50):
        self.history_rpc_calls += 1
        if False:
            yield None

    async def get_messages(self, chat_id, message_ids):
        self.get_messages_rpc_calls += 1
        ids = message_ids if isinstance(message_ids, list) else [message_ids]
        return [self.messages[i] for i in ids if i in self.messages]


def _make_manager(spy: _SpyTelegramClient, monkeypatch, channel_ids=None):
    ch_ids = channel_ids or [CHAT_ID, GROUP_CHAT_ID]
    monkeypatch.setattr(Config, "TELEGRAM_CHANNEL_ID", ",".join(str(c) for c in ch_ids))
    monkeypatch.setattr(Config, "TG_MIN_RPC_GAP", 0.0)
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


def test_realtime_upload_channel_group_edit_replace_and_api_headers(isolated_cache, monkeypatch):
    """
    Covers:
    - Initial empty search populates neg:search
    - Real-time _on_channel_post for channel AND group chat
    - Caption edit & same-msg_id file_unique_id replacement
    - Hyphenated / accented / apostrophe filenames + extensionless video-MIME Document
    - FastAPI /catalog/ and /stream/ return fresh result with Cache-Control: no-store & cacheMaxAge: 0
    - ZERO extra Telegram RPCs (search_messages / get_chat_history / get_messages)
    """
    import addon

    monkeypatch.setattr(Config, "API_KEY", "")
    monkeypatch.setattr(Config, "RATE_LIMIT_ENABLED", False)

    spy = _SpyTelegramClient()
    mgr = _make_manager(spy, monkeypatch)
    monkeypatch.setattr(addon, "tg_client_manager", mgr)
    monkeypatch.setattr(catalog, "tg_client_manager", mgr)
    monkeypatch.setattr(tg_client, "tg_client_manager", mgr)

    async def _noop_enrich(*args, **kwargs):
        return {}

    async def _noop_enrich_batch(*args, **kwargs):
        return {}

    monkeypatch.setattr(addon.meta_enricher, "enrich", _noop_enrich)
    monkeypatch.setattr(addon.meta_enricher, "enrich_batch", _noop_enrich_batch)
    monkeypatch.setattr(addon.meta_enricher, "enrich_batch_with_years", _noop_enrich_batch)

    async def _run():
        # Seed 201 indexed filler items (> TG_INITIAL_SYNC_LIMIT=200) so TG search fallback + neg:search execute cleanly
        filler = [
            FakeMessage(1000 + i, CHAT_ID, f"Archive_Item_{i:03d}.mkv", raw_bytes=b"0" * 64)
            for i in range(201)
        ]
        cache.channel_upsert_messages(filler)

        # 1. Search before upload -> empty, populates neg:search
        miss_initial = await mgr.search_messages(query="quantum demo")
        assert miss_initial == []
        assert cache.negative_cache_get("search", "quantum demo:50") is True
        rpcs_after_miss = spy.total_all_rpcs

        # 2. Upload in channel (no edited keyword yet)
        uploaded = FakeMessage(
            501, CHAT_ID, "Sample_Clip_2026.mkv",
            raw_bytes=b"\x1a\x45\xdf\xa3" + b"0" * 512,
            caption="",
            file_unique_id="uniq_v1",
        )
        spy.messages[501] = uploaded
        await mgr._on_channel_post(spy, uploaded)
        assert [m.id for m in await mgr.search_messages(query="sample clip")] == [501]
        assert spy.total_all_rpcs == rpcs_after_miss

        # 3. Caption edit adds the previously negative-cached term "quantum demo"
        edited = FakeMessage(
            501, CHAT_ID, "Sample_Clip_2026.mkv",
            raw_bytes=b"\x1a\x45\xdf\xa3" + b"0" * 512,
            caption="Quantum Demo 2026 1080p",
            file_unique_id="uniq_v1",
        )
        spy.messages[501] = edited
        await mgr._on_channel_post(spy, edited)
        assert [m.id for m in await mgr.search_messages(query="quantum demo")] == [501]
        assert spy.total_all_rpcs == rpcs_after_miss

        # 4. Same-msg_id file_unique_id media replacement updates live & SQLite msg caches
        replaced = FakeMessage(
            501, CHAT_ID, "Quantum_Replaced_2026.mkv",
            raw_bytes=b"\x1a\x45\xdf\xa3" + b"R" * 768,
            caption="Quantum Replaced 2026 1080p",
            file_unique_id="uniq_v2",
        )
        spy.messages[501] = replaced
        await mgr._on_channel_post(spy, replaced)
        cached_msg = cache.message_cache_get(CHAT_ID, 501)
        assert cached_msg is not None
        assert cached_msg.media.file_name == "Quantum_Replaced_2026.mkv"
        assert spy.total_all_rpcs == rpcs_after_miss

        # 5. Private group upload + hyphenated, accented, apostrophe, and extensionless video-MIME docs
        special_msgs = [
            FakeMessage(502, GROUP_CHAT_ID, "My-Video-2025.mp4", raw_bytes=b"x" * 256, mime_type="video/mp4"),
            FakeMessage(503, CHAT_ID, "Café_2025.mp4", raw_bytes=b"x" * 256, mime_type="video/mp4"),
            FakeMessage(504, CHAT_ID, "Don't.Stop.2025.mp4", raw_bytes=b"x" * 256, mime_type="video/mp4"),
            FakeMessage(
                505, GROUP_CHAT_ID, "Extensionless Demo 2025",
                raw_bytes=b"\x1a\x45\xdf\xa3" + b"x" * 256,
                kind="document",
                mime_type="video/x-matroska",
                caption="Extensionless Demo 2025",
            ),
        ]
        for sm in special_msgs:
            spy.messages[sm.id] = sm
            await mgr._on_channel_post(spy, sm)
        assert spy.total_all_rpcs == rpcs_after_miss

        # Verify FastAPI catalog & stream endpoints + Cache-Control: no-store + cacheMaxAge: 0
        transport = httpx.ASGITransport(app=addon.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            r_man = await ac.get("/manifest.json")
            assert r_man.status_code == 200
            assert "no-store" in r_man.headers.get("cache-control", "").lower()

            for q, expected_id in [
                ("quantum%20replaced", 501),
                ("my%20video%202025", 502),
                ("cafe%202025", 503),
                ("dont%20stop", 504),
                ("extensionless%20demo", 505),
            ]:
                rc = await ac.get(f"/catalog/movie/tg-movies/search={q}.json")
                assert rc.status_code == 200
                assert "no-store" in rc.headers.get("cache-control", "").lower()
                body = rc.json()
                assert body.get("cacheMaxAge") == 0
                assert any(f"_{expected_id}" in m["id"] for m in body["metas"]), (
                    f"Query '{q}' missing msg {expected_id}: {body['metas']}"
                )

            # Check /stream/ for replaced msg 501 AND extensionless video-MIME document 505
            for cid, mid in [(CHAT_ID, 501), (GROUP_CHAT_ID, 505)]:
                rs = await ac.get(f"/stream/movie/tgfile_{cid}_{mid}.json")
                assert rs.status_code == 200
                assert "no-store" in rs.headers.get("cache-control", "").lower()
                sbody = rs.json()
                assert sbody.get("cacheMaxAge") == 0
                assert sbody.get("streams"), f"No streams returned for {cid}:{mid}: {sbody}"
                assert f"/stream/file/{cid}/{mid}/" in sbody["streams"][0]["url"]

        # ZERO extra Telegram RPCs across the entire flow!
        assert spy.total_all_rpcs == rpcs_after_miss, (
            f"Unexpected TG RPCs: search={spy.search_rpc_calls}, "
            f"history={spy.history_rpc_calls}, get_messages={spy.get_messages_rpc_calls}"
        )

    asyncio.run(_run())


def test_realtime_part2_upload_immediately_exposes_hls_and_parts(isolated_cache, monkeypatch):
    """Part 2 uploaded seconds after Part 1 immediately groups into [HLS · 2 Parts] + Part 1/2 + Part 2/2."""
    mkv_head = b"\x1a\x45\xdf\xa3" + b"\x00" * 64
    p1 = FakeMessage(601, CHAT_ID, "Demo_Project_2026.Part1.mkv", raw_bytes=mkv_head + b"1" * 1024)
    p2 = FakeMessage(602, CHAT_ID, "Demo_Project_2026.Part2.mkv", raw_bytes=mkv_head + b"2" * 1024)

    spy = _SpyTelegramClient([p1, p2])
    mgr = _make_manager(spy, monkeypatch)
    monkeypatch.setattr(tg_client, "tg_client_manager", mgr)
    monkeypatch.setattr(catalog, "tg_client_manager", mgr)
    monkeypatch.setattr(streaming, "tg_client_manager", mgr)
    monkeypatch.setattr(hls, "is_available", lambda: True)

    async def _run():
        await mgr._on_channel_post(spy, p1)
        assert [m.id for m in await mgr.search_messages(query="demo project")] == [601]
        assert spy.total_all_rpcs == 0

        await mgr._on_channel_post(spy, p2)
        res2 = await mgr.search_messages(query="demo project")
        assert {m.id for m in res2} == {601, 602}
        assert spy.total_all_rpcs == 0

        grouped = catalog.group_tg_messages(res2)
        assert len(grouped) == 1
        base_name, parts = grouped[0]
        assert [m.id for m in parts] == [601, 602]

        streams = await catalog.build_streams_for_split(
            CHAT_ID, parts, base_name, "movie", "", "1080p", []
        )
        assert len(streams) == 3
        assert f"/stream/hls/{CHAT_ID}/601,602/playlist.m3u8" in streams[0]["url"]
        assert "Part 1/2" in streams[1]["name"]
        assert "Part 2/2" in streams[2]["name"]
        assert spy.total_all_rpcs == 0

    asyncio.run(_run())


def test_midflight_search_does_not_poison_negative_cache(isolated_cache, monkeypatch):
    """If an upload arrives while a TG search is in flight returning [], neg:search must NOT be written."""
    spy = _SpyTelegramClient()
    mgr = _make_manager(spy, monkeypatch)

    async def _run():
        filler = [
            FakeMessage(2000 + i, CHAT_ID, f"Archive_Item_{i:03d}.mkv", raw_bytes=b"0" * 64)
            for i in range(201)
        ]
        cache.channel_upsert_messages(filler)

        spy.search_started = asyncio.Event()
        spy.search_gate = asyncio.Event()

        search_task = asyncio.create_task(mgr.search_messages(query="late arrival"))
        await asyncio.wait_for(spy.search_started.wait(), timeout=5.0)

        # Upload arrives mid-flight while TG search is still waiting
        late_msg = FakeMessage(701, CHAT_ID, "Late_Arrival_2026.mkv", raw_bytes=b"\x1a\x45\xdf\xa3" + b"L" * 256)
        spy.messages[701] = late_msg
        await mgr._on_channel_post(spy, late_msg)

        # Release the stale empty TG search
        spy.search_gate.set()
        await asyncio.wait_for(search_task, timeout=5.0)

        # Immediately repeat search -> MUST find msg 701 with 0 additional RPCs and NO poisoned neg:search!
        calls_before = spy.total_discovery_rpcs
        found = await mgr.search_messages(query="late arrival")
        assert [m.id for m in found] == [701]
        assert spy.total_discovery_rpcs == calls_before

    asyncio.run(_run())


def test_same_msgid_replacement_invalidates_zip_streaming_and_hls_caches(isolated_cache, monkeypatch):
    """Replacing media under the same msg_id (new file_unique_id) invalidates zip, streaming, and hls caches."""
    # Build a valid small ZIP payload
    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w") as zf:
        zf.writestr("clip.mp4", b"ZIP_PAYLOAD_" * 50, compress_type=zipfile.ZIP_STORED)
    zip_bytes = zbuf.getvalue()
    mkv_bytes = b"\x1a\x45\xdf\xa3" + b"\x00" * 128

    async def _run():
        # 1. zip_helper: non-ZIP (neg cached) -> replaced with valid ZIP under same msg_id
        m_bad = FakeMessage(801, CHAT_ID, "item.zip", raw_bytes=b"NOT_A_ZIP", file_unique_id="z_v1")
        assert await zip_helper.list_zip_files(LocalFileTelegramClient([m_bad]), [m_bad]) == []

        m_good = FakeMessage(801, CHAT_ID, "item.zip", raw_bytes=zip_bytes, file_unique_id="z_v2")
        entries = await zip_helper.list_zip_files(LocalFileTelegramClient([m_good]), [m_good])
        assert [e.filename for e in entries] == ["clip.mp4"]

        # 2. streaming: raw split_probe False -> replaced with standalone MKV under same msg_id
        p1 = FakeMessage(802, CHAT_ID, "Show.Part1.bin", raw_bytes=b"RAW" * 50, file_unique_id="s1")
        p2_raw = FakeMessage(803, CHAT_ID, "Show.Part2.bin", raw_bytes=b"RAW" * 50, file_unique_id="s2_v1")
        monkeypatch.setattr(streaming.tg_client_manager, "client", LocalFileTelegramClient([p1, p2_raw]))
        assert await streaming.is_standalone_container_parts(CHAT_ID, [p1, p2_raw]) is False

        p2_mkv = FakeMessage(803, CHAT_ID, "Show.Part2.mkv", raw_bytes=mkv_bytes, file_unique_id="s2_v2")
        monkeypatch.setattr(streaming.tg_client_manager, "client", LocalFileTelegramClient([p1, p2_mkv]))
        assert await streaming.is_standalone_container_parts(CHAT_ID, [p1, p2_mkv]) is True

        # 3. hls: cached plan & segment invalidated when file_uid in _live_msg_cache changes
        hls._seg_cache.clear()
        hls._seg_cache_bytes = 0
        cache.cache_set("hls_plan", f"{CHAT_ID}:804", {
            "version": 2,
            "chat_id": str(CHAT_ID),
            "msg_ids": "804",
            "parts": [{"msg_id": 804, "file_uid": "h_v1", "size": 100, "duration": 10.0, "segments": [(0.0, 10.0)]}],
            "total_duration": 10.0,
            "total_size": 100,
        }, ttl=3600)
        hls._cache_put_segment((str(CHAT_ID), "804", 0, 0), b"OLD_SEG")
        hls.invalidate_message_caches(CHAT_ID, 804)
        assert cache.cache_get("hls_plan", f"{CHAT_ID}:804") is None
        assert (str(CHAT_ID), "804", 0, 0) not in hls._seg_cache

    asyncio.run(_run())
