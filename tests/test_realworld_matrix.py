"""Real-world offline QA verification matrix for stremio-telegram-debrid.

Covers standalone remuxed splits, raw byte-sliced splits, 4K HEVC 10-bit +
low-memory caps + single-segment >64 MB backpressure, AV1/VP9 rejection &
Direct-first ordering, multi-audio EAC3/Opus/AAC master playlists with genuine
audio-only renditions, long (>130s) videos with mid-file seeks, concurrent
players, non-reset MKV subtitle offset alignment, watchdog session reaping,
and targeted regressions for routing, filtering, metadata, wizard, security,
and repo hygiene.

ZERO live Telegram or TMDB network calls. Uses synthetic ffmpeg/ffprobe media,
mocked Telegram clients, httpx TestClient/ASGITransport, and an ephemeral
localhost uvicorn server for ffmpeg/ffprobe loopback tests.
"""

import asyncio
import datetime
import io
import json
import os
import re
import shutil
import socket
import subprocess
import threading
import time
import zipfile
from pathlib import Path
from urllib.parse import quote

import httpx
import pytest
import uvicorn
from fastapi import FastAPI

import addon
import cache
import catalog
import config_store
import hls
import metadata
import streaming
import tg_client
import utils
import wizard
from config import Config
from tests.conftest import FakeMessage, LocalFileTelegramClient

REPO_ROOT = Path(__file__).resolve().parent.parent
CHAT_ID = -1001234567890
CHAT_ID_2 = -1009876543210
HAS_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def _has_encoder(name: str) -> bool:
    if not HAS_FFMPEG:
        return False
    res = subprocess.run(
        ["ffmpeg", "-hide_banner", "-encoders"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=15,
    )
    return res.returncode == 0 and re.search(rf"\b{re.escape(name)}\b", res.stdout.decode("utf-8", "ignore")) is not None


HAS_LIBX265 = _has_encoder("libx265")
HAS_VP9 = _has_encoder("libvpx-vp9")
HAS_AV1 = _has_encoder("libsvtav1") or _has_encoder("libaom-av1")
AV1_ENCODER = "libsvtav1" if _has_encoder("libsvtav1") else ("libaom-av1" if _has_encoder("libaom-av1") else None)


def _run_cmd(args: list, timeout: int = 90) -> subprocess.CompletedProcess:
    return subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)


def _ffprobe_bytes(data: bytes, tmp_path: Path, name: str = "probe.ts", entries: str = "stream=codec_type,codec_name,pix_fmt,width,height,channels,start_time,duration:format=format_name,start_time,duration") -> dict:
    p = tmp_path / name
    p.write_bytes(data)
    res = _run_cmd([
        "ffprobe", "-v", "error", "-print_format", "json",
        "-show_entries", entries, str(p),
    ], timeout=30)
    assert res.returncode == 0, f"ffprobe failed on {name}: {res.stderr.decode('utf-8', 'ignore')}"
    return json.loads(res.stdout.decode("utf-8", "ignore"))


def _ffprobe_first_video_pts(data: bytes, tmp_path: Path, name: str = "seg.ts") -> float:
    p = tmp_path / name
    p.write_bytes(data)
    res = _run_cmd([
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "packet=pts_time,dts_time", "-read_intervals", "%+#20",
        "-print_format", "json", str(p),
    ], timeout=30)
    assert res.returncode == 0, f"ffprobe packets failed: {res.stderr.decode('utf-8', 'ignore')}"
    pkts = json.loads(res.stdout.decode("utf-8", "ignore")).get("packets") or []
    pts_vals = []
    for pkt in pkts:
        raw = pkt.get("pts_time")
        if raw is not None:
            pts_vals.append(float(raw))
    assert pts_vals, f"No video PTS found in {name}"
    return min(pts_vals)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _start_ephemeral_server(app: FastAPI, monkeypatch):
    port = _free_port()
    monkeypatch.setattr(Config, "PORT", port)
    monkeypatch.setattr(Config, "ADDON_URL", f"http://127.0.0.1:{port}")
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10.0
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    assert server.started, "Ephemeral uvicorn server failed to start"
    return server, thread, port


def _stop_server(server, thread):
    server.should_exit = True
    thread.join(timeout=5.0)


def _parse_playlist_segments(m3u8_text: str) -> list:
    segs = []
    cur_dur = None
    for line in m3u8_text.splitlines():
        s = line.strip()
        if s.startswith("#EXTINF:"):
            cur_dur = float(s[8:].split(",", 1)[0])
        elif s and not s.startswith("#") and cur_dur is not None:
            segs.append((cur_dur, s))
            cur_dur = None
    return segs


def _patch_no_meta(monkeypatch):
    async def _empty(*args, **kwargs):
        return {}

    async def _forbid_http(*args, **kwargs):
        raise AssertionError("Unexpected live metadata HTTP request")

    monkeypatch.setattr(addon.meta_enricher, "enrich", _empty)
    monkeypatch.setattr(addon.meta_enricher, "enrich_batch", _empty)
    monkeypatch.setattr(addon.meta_enricher, "enrich_batch_with_years", _empty)
    monkeypatch.setattr(metadata, "_get_client", _forbid_http)


def _reset_hls_state():
    hls._seg_cache.clear()
    hls._seg_cache_bytes = 0
    hls._sub_cache.clear()
    hls._sub_cache_bytes = 0
    hls._inflight.clear()
    hls._sub_inflight.clear()
    hls._plan_inflight.clear()
    hls._prefetch_tasks.clear()
    hls._sessions.clear()
    streaming._block_cache.clear()
    streaming._sub_cache.clear()
    streaming._probe_fail_until.clear()


class _SpyTG(LocalFileTelegramClient):
    def __init__(self, messages=None, block_size: int = 1024 * 1024):
        super().__init__(messages or [], block_size=block_size)
        self.search_calls = 0
        self.history_calls = 0
        self.get_messages_calls = 0
        self.history_kwargs_log = []

    @property
    def total_rpcs(self) -> int:
        return self.search_calls + self.history_calls + self.get_messages_calls

    async def search_messages(self, chat_id, query="", limit=50):
        self.search_calls += 1
        if False:
            yield None

    async def get_chat_history(self, chat_id, limit=50, offset_id=0):
        self.history_calls += 1
        self.history_kwargs_log.append((chat_id, limit, offset_id))
        for mid in sorted(self.messages.keys(), reverse=True):
            if offset_id and mid >= offset_id:
                continue
            yield self.messages[mid]

    async def get_messages(self, chat_id, message_ids):
        self.get_messages_calls += 1
        ids = message_ids if isinstance(message_ids, list) else [message_ids]
        return [self.messages[i] for i in ids if i in self.messages]


def _make_mgr(spy, monkeypatch, channel_ids=None, **cfg_overrides):
    ch_ids = list(channel_ids) if channel_ids is not None else [CHAT_ID]
    monkeypatch.setattr(Config, "TELEGRAM_CHANNEL_ID", ",".join(str(c) for c in ch_ids))
    monkeypatch.setattr(Config, "TG_MIN_RPC_GAP", 0.0)
    for k, v in cfg_overrides.items():
        monkeypatch.setattr(Config, k, v)
    mgr = tg_client.TelegramClientManager()
    mgr.client = spy
    mgr.is_running = True
    mgr._resolved_chat_ids = {c for c in ch_ids if isinstance(c, int)}
    mgr._last_sync_at = time.time()
    mgr._flood_wait_until = 0.0
    mgr._flood_wait_mono = 0.0
    mgr._fatal_error = None
    return mgr


def _wire_mgr(mgr, monkeypatch):
    for mod in (addon, catalog, tg_client, streaming, hls):
        if hasattr(mod, "tg_client_manager"):
            monkeypatch.setattr(mod, "tg_client_manager", mgr)


def _synth_simple_video(out_path: Path, dur_s: float = 12.0, fps: int = 25, gop: int = 25, freq: int = 440, size: str = "320x180", start_offset: float = 0.0, srt_lines=None):
    cmd = [
        "ffmpeg", "-y", "-v", "error",
        "-f", "lavfi", "-i", f"testsrc2=size={size}:rate={fps}:duration={dur_s}",
        "-f", "lavfi", "-i", f"sine=frequency={freq}:sample_rate=48000:duration={dur_s}",
    ]
    maps = ["-map", "0:v:0", "-map", "1:a:0"]
    sub_args = []
    if srt_lines:
        srt_path = out_path.with_suffix(".srt")
        srt_path.write_text("\n".join(srt_lines), encoding="utf-8")
        cmd.extend(["-i", str(srt_path)])
        maps.extend(["-map", "2:0"])
        sub_args = ["-c:s", "srt", "-metadata:s:s:0", "language=eng", "-metadata:s:s:0", "title=English"]
    cmd.extend(maps)
    cmd.extend([
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-profile:v", "main", "-bf", "2",
        "-g", str(gop), "-keyint_min", str(gop), "-sc_threshold", "0",
        "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "64k",
    ])
    cmd.extend(sub_args)
    if start_offset > 0:
        cmd.extend(["-output_ts_offset", f"{start_offset:.6f}"])
    if out_path.suffix.lower() == ".mp4":
        cmd.extend(["-movflags", "+faststart"])
    cmd.append(str(out_path))
    res = _run_cmd(cmd, timeout=90)
    assert res.returncode == 0, f"ffmpeg synth failed for {out_path.name}: {res.stderr.decode('utf-8', 'ignore')}"
    return out_path


# ---------------------------------------------------------------------------
# 1. Standalone remuxed split parts (.part1.mkv/.part2.mkv, .part1.mp4/.part2.mp4)
# ---------------------------------------------------------------------------

@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg/ffprobe required")
@pytest.mark.parametrize("ext,mime,id1,id2", [
    (".mkv", "video/x-matroska", 101, 102),
    (".mp4", "video/mp4", 111, 112),
])
def test_standalone_split_end_to_end_catalog_meta_stream_hls(tmp_path, isolated_cache, monkeypatch, ext, mime, id1, id2):
    p1 = _synth_simple_video(tmp_path / f"Field_Clip_2026.part1{ext}", dur_s=12.0, freq=440)
    p2 = _synth_simple_video(tmp_path / f"Field_Clip_2026.part2{ext}", dur_s=12.0, freq=660)

    m1 = FakeMessage(id1, CHAT_ID, f"Field_Clip_2026.part1{ext}", local_path=p1, mime_type=mime)
    m2 = FakeMessage(id2, CHAT_ID, f"Field_Clip_2026.part2{ext}", local_path=p2, mime_type=mime)
    spy = _SpyTG([m1, m2])
    mgr = _make_mgr(spy, monkeypatch)
    _wire_mgr(mgr, monkeypatch)
    monkeypatch.setattr(Config, "API_KEY", "")
    monkeypatch.setattr(Config, "RATE_LIMIT_ENABLED", False)
    _patch_no_meta(monkeypatch)
    _reset_hls_state()
    cache.channel_upsert_messages([m1, m2])
    cache.message_cache_set_many([m1, m2])
    mgr._live_msg_cache[f"{CHAT_ID}:{id1}"] = (time.time(), m1)
    mgr._live_msg_cache[f"{CHAT_ID}:{id2}"] = (time.time(), m2)

    server, thread, port = _start_ephemeral_server(addon.app, monkeypatch)
    try:
        async def _run():
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=60.0) as ac:
                rc = await ac.get("/catalog/movie/tg-movies.json")
                assert rc.status_code == 200
                metas = rc.json()["metas"]
                item = next((m for m in metas if f"{id1},{id2}" in m["id"]), None)
                assert item is not None, f"Grouped split missing from catalog: {metas}"
                assert item["id"] == f"tgfile_split_{CHAT_ID}_{id1},{id2}"

                rm = await ac.get(f"/meta/movie/{item['id']}.json")
                assert rm.status_code == 200
                assert rm.json()["meta"]["id"] == item["id"]

                rs = await ac.get(f"/stream/movie/{item['id']}.json")
                assert rs.status_code == 200
                streams = rs.json()["streams"]
                assert len(streams) == 3
                hls_url = streams[0]["url"]
                assert f"/stream/hls/{CHAT_ID}/{id1},{id2}/playlist.m3u8" in hls_url
                assert "Part 1/2" in streams[1]["name"]
                assert "Part 2/2" in streams[2]["name"]

                rp = await ac.get(hls_url)
                assert rp.status_code == 200
                segs = _parse_playlist_segments(rp.text)
                assert len(segs) >= 4, f"Expected >=4 segments, got {segs}"

                base = f"/stream/hls/{CHAT_ID}/{id1},{id2}/"
                meas = []
                for idx, (extinf, uri) in enumerate(segs):
                    rseg = await ac.get(base + uri)
                    assert rseg.status_code == 200
                    assert len(rseg.content) > 1000
                    info = _ffprobe_bytes(rseg.content, tmp_path, name=f"split_{ext[1:]}_{idx}.ts")
                    types = {s["codec_type"] for s in info.get("streams", [])}
                    assert {"video", "audio"}.issubset(types)
                    meas.append((idx, round(extinf, 3), round(float(info["format"]["duration"]), 3), len(rseg.content)))
                print(f"FFPROBE split{ext}: segs={meas}")

        async def _run_and_close():
            try:
                await _run()
            finally:
                await hls.close_all_sessions()

        asyncio.run(_run_and_close())
    finally:
        _stop_server(server, thread)


# ---------------------------------------------------------------------------
# 2. Raw binary byte-split files (.mkv.001 / .mkv.002 cut mid-file)
# ---------------------------------------------------------------------------

@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg/ffprobe required")
def test_raw_binary_byte_split_range_shortread_and_hls_422(tmp_path, isolated_cache, monkeypatch):
    full_mkv = _synth_simple_video(tmp_path / "full_raw.mkv", dur_s=8.0, fps=25, gop=25)
    raw_data = full_mkv.read_bytes()
    cut = len(raw_data) // 2
    assert not raw_data[cut:].startswith(b"\x1a\x45\xdf\xa3")

    m1 = FakeMessage(201, CHAT_ID, "Raw_Split_2026.mkv.001", raw_bytes=raw_data[:cut])
    m2 = FakeMessage(202, CHAT_ID, "Raw_Split_2026.mkv.002", raw_bytes=raw_data[cut:])
    spy = _SpyTG([m1, m2])
    mgr = _make_mgr(spy, monkeypatch)
    _wire_mgr(mgr, monkeypatch)
    monkeypatch.setattr(Config, "API_KEY", "")
    monkeypatch.setattr(Config, "RATE_LIMIT_ENABLED", False)
    _reset_hls_state()
    streaming._block_cache.clear()

    app = FastAPI()
    app.include_router(streaming.router)
    app.include_router(hls.router)
    server, thread, port = _start_ephemeral_server(app, monkeypatch)
    try:
        async def _run():
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=60.0) as ac:
                # HTTP 206 Range strictly spanning Part 1 -> Part 2 boundary
                r_start = max(0, cut - 128)
                r_end = min(len(raw_data) - 1, cut + 127)
                rr = await ac.get(
                    f"/stream/split/{CHAT_ID}/201,202/Raw_Split_2026.mkv",
                    headers={"Range": f"bytes={r_start}-{r_end}"},
                )
                assert rr.status_code == 206
                assert rr.headers["content-range"] == f"bytes {r_start}-{r_end}/{len(raw_data)}"
                assert rr.content == raw_data[r_start:r_end + 1]

                # Full decode over /stream/split/ HTTP endpoint via ffprobe + ffmpeg
                split_url = f"http://127.0.0.1:{port}/stream/split/{CHAT_ID}/201,202/Raw_Split_2026.mkv"
                probe = _run_cmd(["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", split_url])
                assert probe.returncode == 0, probe.stderr.decode("utf-8", "ignore")
                pdata = json.loads(probe.stdout.decode("utf-8", "ignore"))
                assert float(pdata["format"]["duration"]) >= 7.5
                print(f"FFPROBE raw_split: dur={pdata['format']['duration']} cut={cut}/{len(raw_data)} streams={[s['codec_name'] for s in pdata['streams']]}")
                dec = _run_cmd(["ffmpeg", "-v", "error", "-i", split_url, "-f", "null", "-"])
                assert dec.returncode == 0, dec.stderr.decode("utf-8", "ignore")

                # /stream/hls/ MUST reject raw .001/.002 with 422 and never cache a 7-day plan
                rh = await ac.get(f"/stream/hls/{CHAT_ID}/201,202/playlist.m3u8")
                assert rh.status_code == 422
                assert cache.cache_get("hls_plan", f"{CHAT_ID}:201,202") is None

            # Verify short-read aborts cleanly without splicing Part 2 into Part 1's offset
            streaming._block_cache.clear()
            p1_bytes = b"A" * 2048
            p2_bytes = b"B" * 2048

            class _ShortReadClient:
                async def stream_media(self, msg, offset=0, limit=0):
                    if msg.id == 301:
                        yield p1_bytes[:1024]  # short read!
                    else:
                        yield p2_bytes

            short_m1 = FakeMessage(301, CHAT_ID, "Short.mkv.001", raw_bytes=p1_bytes)
            short_m2 = FakeMessage(302, CHAT_ID, "Short.mkv.002", raw_bytes=p2_bytes)
            monkeypatch.setattr(streaming.tg_client_manager, "client", _ShortReadClient())
            chunks = [
                {"msg": short_m1, "size": len(p1_bytes), "start_byte": 0, "end_byte": len(p1_bytes) - 1},
                {"msg": short_m2, "size": len(p2_bytes), "start_byte": len(p1_bytes), "end_byte": len(p1_bytes) + len(p2_bytes) - 1},
            ]
            out = bytearray()
            async for blk in streaming.stream_telegram_parts(CHAT_ID, chunks, 0, len(p1_bytes) + len(p2_bytes) - 1):
                out.extend(blk)
            assert bytes(out) == p1_bytes[:1024]
            assert b"B" not in out

        async def _run_and_close():
            try:
                await _run()
            finally:
                await hls.close_all_sessions()

        asyncio.run(_run_and_close())
    finally:
        _stop_server(server, thread)


# ---------------------------------------------------------------------------
# 3. 4K HEVC 10-bit, >64 MB single-segment backpressure, MEMORY_MODE=low caps
# ---------------------------------------------------------------------------

def test_memory_mode_low_caps_all_caches(monkeypatch):
    monkeypatch.setattr(Config, "MEMORY_MODE", "low")
    monkeypatch.setattr(Config, "RATE_LIMIT_MAX_KEYS", 10000)
    assert Config.is_low_memory() is True
    assert Config.block_cache_max_bytes() == 16 * 1024 * 1024
    assert Config.seg_cache_max_bytes() == 12 * 1024 * 1024
    assert Config.sub_cache_max_bytes() == 4 * 1024 * 1024
    assert Config.hls_session_disk_bytes() == 48 * 1024 * 1024
    assert Config.hls_max_sessions() == 1
    assert Config.hls_idle_ttl_s() == pytest.approx(15.0)
    assert Config.effective_rate_limit_max_keys() == 2000

    monkeypatch.setattr(Config, "MEMORY_MODE", "standard")
    assert Config.is_low_memory() is False
    assert Config.block_cache_max_bytes() == 32 * 1024 * 1024
    assert Config.seg_cache_max_bytes() == 32 * 1024 * 1024
    assert Config.sub_cache_max_bytes() == 8 * 1024 * 1024
    assert Config.hls_session_disk_bytes() == 128 * 1024 * 1024
    assert Config.hls_max_sessions() == 2
    assert Config.effective_rate_limit_max_keys() == 10000


@pytest.mark.skipif(not (HAS_FFMPEG and HAS_LIBX265), reason="ffmpeg + libx265 required")
def test_4k_hevc_10bit_hls_plan_and_segment(tmp_path, isolated_cache, monkeypatch):
    p1 = tmp_path / "uhd_part1.mkv"
    cmd = [
        "ffmpeg", "-y", "-v", "error",
        "-f", "lavfi", "-i", "color=c=navy:s=3840x2160:r=5:d=2",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=2",
        "-c:v", "libx265", "-preset", "ultrafast", "-pix_fmt", "yuv420p10le",
        "-x265-params", "log-level=error:keyint=5:min-keyint=5:scenecut=0",
        "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "64k",
        str(p1),
    ]
    res = _run_cmd(cmd, timeout=90)
    assert res.returncode == 0, res.stderr.decode("utf-8", "ignore")

    m1 = FakeMessage(401, CHAT_ID, "UHD_10bit_Demo.mkv", local_path=p1)
    spy = _SpyTG([m1])
    mgr = _make_mgr(spy, monkeypatch)
    _wire_mgr(mgr, monkeypatch)
    monkeypatch.setattr(Config, "API_KEY", "")
    _reset_hls_state()

    app = FastAPI()
    app.include_router(streaming.router)
    app.include_router(hls.router)
    server, thread, port = _start_ephemeral_server(app, monkeypatch)
    try:
        async def _run():
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=60.0) as ac:
                ri = await ac.get(f"/stream/hls/{CHAT_ID}/401/info.json")
                assert ri.status_code == 200
                info = ri.json()
                assert info["hls_supported"] is True
                assert info["vcodec"] == "hevc"
                assert info["codecs"].startswith("hvc1.2.4."), f"Expected 10-bit HEVC tag, got {info['codecs']}"

                rseg = await ac.get(f"/stream/hls/{CHAT_ID}/401/seg/0/0.ts")
                assert rseg.status_code == 200
                pinfo = _ffprobe_bytes(rseg.content, tmp_path, name="uhd_seg0.ts")
                v = next(s for s in pinfo["streams"] if s["codec_type"] == "video")
                assert v["codec_name"] == "hevc"
                assert v["width"] == 3840 and v["height"] == 2160
                assert "10" in (v.get("pix_fmt") or "")
                print(f"FFPROBE 4k_hevc_10bit: codecs={info['codecs']} {v['width']}x{v['height']} pix_fmt={v.get('pix_fmt')} bytes={len(rseg.content)}")

        async def _run_and_close():
            try:
                await _run()
            finally:
                await hls.close_all_sessions()

        asyncio.run(_run_and_close())
    finally:
        _stop_server(server, thread)


def test_single_segment_over_64mb_not_killed_by_backpressure(tmp_path, monkeypatch):
    """A single awaited target segment >64 MB must complete even in MEMORY_MODE=low (48 MB disk cap)."""
    monkeypatch.setattr(Config, "MEMORY_MODE", "low")
    _reset_hls_state()

    class _FakeProc:
        def __init__(self):
            self.returncode = None
            self.killed = False

        def kill(self):
            self.killed = True
            self.returncode = -9

        async def wait(self):
            if self.returncode is None:
                self.returncode = 0
            return self.returncode

    plan = {
        "chat_id": str(CHAT_ID),
        "msg_ids": "499",
        "parts": [{"msg_id": 499, "filename": "4k.mkv", "segments": [(0.0, 10.0), (10.0, 20.0)], "start_time": 0.0, "fmt_start": 0.0}],
    }
    sess = hls._PartSession(("k",), plan, 0, 0, "http://127.0.0.1:1")
    fake_proc = _FakeProc()
    sess.proc = fake_proc
    # Simulate a 70 MB in-progress segment 0 temp file (target_idx == 0, unconsumed_after == 0)
    tmp_seg = Path(sess.temp_dir) / "seg_00000.ts.tmp"
    with open(tmp_seg, "wb") as f:
        f.seek(70 * 1024 * 1024 - 1)
        f.write(b"\x00")

    async def _run():
        async def _finish_target():
            await asyncio.sleep(0.25)
            # Atomic rename as ffmpeg -f hls does when segment 0 finishes
            os.replace(tmp_seg, sess.seg_path(0))
            fake_proc.returncode = 0

        finisher = asyncio.create_task(_finish_target())
        data = await sess.read_segment(0, timeout=5.0)
        await finisher
        assert fake_proc.killed is False, "Backpressure wrongly killed ffmpeg while generating target seg 0!"
        assert len(data) == 70 * 1024 * 1024

        # Now verify unconsumed_after > 0 + disk >= limit DOES trigger backpressure kill
        sess2 = hls._PartSession(("k2",), plan, 0, 0, "http://127.0.0.1:1")
        fake_proc2 = _FakeProc()
        sess2.proc = fake_proc2
        ahead_seg = Path(sess2.temp_dir) / "seg_00001.ts"
        with open(ahead_seg, "wb") as f:
            f.seek(50 * 1024 * 1024 - 1)
            f.write(b"\x00")
        with pytest.raises(Exception):
            await sess2.read_segment(0, timeout=2.0)
        assert fake_proc2.killed is True
        await sess2.close()

    async def _run_and_close():
        try:
            await _run()
        finally:
            await sess.close()

    asyncio.run(_run_and_close())


# ---------------------------------------------------------------------------
# 4. AV1 / VP9 rejection + catalog ordering & Multi-Audio EAC3/Opus/AAC
# ---------------------------------------------------------------------------

@pytest.mark.skipif(not (HAS_FFMPEG and HAS_VP9), reason="ffmpeg + libvpx-vp9 required")
@pytest.mark.parametrize("codec_name,enc,extra,id1,id2", [
    ("vp9", "libvpx-vp9", ["-deadline", "realtime", "-cpu-used", "8", "-b:v", "200k"], 501, 502),
] + ([("av1", AV1_ENCODER, ["-preset", "12"] if AV1_ENCODER == "libsvtav1" else ["-cpu-used", "8", "-b:v", "200k", "-strict", "experimental"], 511, 512)] if HAS_AV1 else []))
def test_vp9_and_av1_rejected_on_playlist_and_direct_first_in_catalog(tmp_path, isolated_cache, monkeypatch, codec_name, enc, extra, id1, id2):
    p1 = tmp_path / f"{codec_name}_p1.mkv"
    p2 = tmp_path / f"{codec_name}_p2.mkv"
    for p in (p1, p2):
        cmd = [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", "color=c=teal:s=320x180:r=10:d=2",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=2",
            "-c:v", enc, *extra, "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "64k",
            str(p),
        ]
        res = _run_cmd(cmd, timeout=90)
        assert res.returncode == 0, f"{codec_name} synth failed: {res.stderr.decode('utf-8', 'ignore')}"

    m1 = FakeMessage(id1, CHAT_ID, f"{codec_name.upper()}_Demo.part1.mkv", local_path=p1)
    m2 = FakeMessage(id2, CHAT_ID, f"{codec_name.upper()}_Demo.part2.mkv", local_path=p2)
    spy = _SpyTG([m1, m2])
    mgr = _make_mgr(spy, monkeypatch)
    _wire_mgr(mgr, monkeypatch)
    monkeypatch.setattr(Config, "API_KEY", "")
    _reset_hls_state()

    app = FastAPI()
    app.include_router(streaming.router)
    app.include_router(hls.router)
    server, thread, port = _start_ephemeral_server(app, monkeypatch)
    try:
        async def _run():
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=60.0) as ac:
                ri = await ac.get(f"/stream/hls/{CHAT_ID}/{id1},{id2}/info.json")
                assert ri.status_code == 200
                info = ri.json()
                assert info["hls_supported"] is False
                assert info["vcodec"] == codec_name
                assert info["warning"] and codec_name.upper() in info["warning"].upper()

                rp = await ac.get(f"/stream/hls/{CHAT_ID}/{id1},{id2}/playlist.m3u8")
                assert rp.status_code == 422
                rm = await ac.get(f"/stream/hls/{CHAT_ID}/{id1},{id2}/master.m3u8")
                assert rm.status_code == 422
                print(f"FFPROBE {codec_name}: info_status=200 hls_supported={info['hls_supported']} playlist_status={rp.status_code} master_status={rm.status_code} warning={info['warning']!r}")

            # Catalog must show warning badge and place Direct Part streams ahead of HLS
            streams = await catalog.build_streams_for_split(
                CHAT_ID, [m1, m2], f"{codec_name.upper()}_Demo.mkv", "movie", "", "1080p", []
            )
            assert len(streams) >= 3
            assert "Part 1/2" in streams[0]["name"]
            assert "Part 2/2" in streams[1]["name"]
            assert "HLS" in streams[2]["name"]
            assert "⚠" in streams[2]["name"]
            assert "⚠" in streams[2]["title"]
            assert "Direct" in streams[0]["title"] or "Recommended" in streams[0]["title"]

        async def _run_and_close():
            try:
                await _run()
            finally:
                await hls.close_all_sessions()

        asyncio.run(_run_and_close())
    finally:
        _stop_server(server, thread)


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg/ffprobe required")
def test_multiaudio_eac3_opus_aac_master_and_audio_only_segments(tmp_path, isolated_cache, monkeypatch):
    out = tmp_path / "multiaudio.mkv"
    cmd = [
        "ffmpeg", "-y", "-v", "error",
        "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25:duration=6",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=6",
        "-f", "lavfi", "-i", "sine=frequency=660:sample_rate=48000:duration=6",
        "-f", "lavfi", "-i", "sine=frequency=880:sample_rate=48000:duration=6",
        "-map", "0:v:0", "-map", "1:a:0", "-map", "2:a:0", "-map", "3:a:0",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-g", "25", "-keyint_min", "25",
        "-c:a:0", "eac3", "-ar:a:0", "48000", "-ac:a:0", "2", "-b:a:0", "128k",
        "-c:a:1", "libopus", "-ar:a:1", "48000", "-ac:a:1", "2", "-b:a:1", "64k",
        "-c:a:2", "aac", "-ar:a:2", "48000", "-ac:a:2", "2", "-b:a:2", "64k",
        "-metadata:s:a:0", "language=eng", "-metadata:s:a:0", "title=EAC3 Default",
        "-metadata:s:a:1", "language=spa", "-metadata:s:a:1", "title=Opus Alt",
        "-metadata:s:a:2", "language=fra", "-metadata:s:a:2", "title=AAC Alt",
        str(out),
    ]
    res = _run_cmd(cmd, timeout=60)
    assert res.returncode == 0, res.stderr.decode("utf-8", "ignore")

    m1 = FakeMessage(601, CHAT_ID, "Multi_Audio_Demo.mkv", local_path=out)
    spy = _SpyTG([m1])
    mgr = _make_mgr(spy, monkeypatch)
    _wire_mgr(mgr, monkeypatch)
    monkeypatch.setattr(Config, "API_KEY", "")
    _reset_hls_state()

    app = FastAPI()
    app.include_router(streaming.router)
    app.include_router(hls.router)
    server, thread, port = _start_ephemeral_server(app, monkeypatch)
    try:
        async def _run():
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=60.0) as ac:
                rm = await ac.get(f"/stream/hls/{CHAT_ID}/601/master.m3u8")
                assert rm.status_code == 200
                txt = rm.text
                assert 'CODECS="' in txt
                assert "avc1." in txt and "ec-3" in txt

                media_lines = [ln for ln in txt.splitlines() if ln.startswith("#EXT-X-MEDIA:TYPE=AUDIO")]
                assert len(media_lines) == 3
                def_line = next(ln for ln in media_lines if "DEFAULT=YES" in ln)
                alt1_line = next(ln for ln in media_lines if 'NAME="Opus Alt"' in ln)
                alt2_line = next(ln for ln in media_lines if 'NAME="AAC Alt"' in ln)
                assert "URI=" not in def_line, f"Default track must omit URI= to avoid double-download: {def_line}"
                assert 'URI="audio/1.m3u8' in alt1_line
                assert 'URI="audio/2.m3u8' in alt2_line

                ra = await ac.get(f"/stream/hls/{CHAT_ID}/601/audio/1.m3u8")
                assert ra.status_code == 200
                assert "1/0/0.ts" in ra.text

                rseg = await ac.get(f"/stream/hls/{CHAT_ID}/601/audio/1/0/0.ts")
                assert rseg.status_code == 200
                info = _ffprobe_bytes(rseg.content, tmp_path, name="audio_only_opus.ts")
                v_streams = [s for s in info["streams"] if s["codec_type"] == "video"]
                a_streams = [s for s in info["streams"] if s["codec_type"] == "audio"]
                assert len(v_streams) == 0, f"Expected audio-only -vn segment, got video: {v_streams}"
                assert len(a_streams) == 1
                assert a_streams[0]["codec_name"] == "aac", "Opus should transcode uniformly to AAC for MPEG-TS"
                print(f"FFPROBE multiaudio_audio_only: v={len(v_streams)} a={len(a_streams)} acodec={a_streams[0]['codec_name']} bytes={len(rseg.content)} codecs_line={next(ln for ln in txt.splitlines() if ln.startswith('#EXT-X-STREAM-INF'))}")

        async def _run_and_close():
            try:
                await _run()
            finally:
                await hls.close_all_sessions()

        asyncio.run(_run_and_close())
    finally:
        _stop_server(server, thread)


# ---------------------------------------------------------------------------
# 5. Long video (>130s, 13+ segs): mid-file seek, concurrency, non-reset subs, reaper
# ---------------------------------------------------------------------------

@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg/ffprobe required")
def test_long_video_seek_pts_concurrency_nonreset_subs_and_reaper(tmp_path, isolated_cache, monkeypatch):
    # Part 1 = 92s (10 segs), Part 2 = 52s (6 segs) => 144s total (16 segs)
    # Non-reset Part 2 keeps container PTS starting at 92.0s + embedded SRT cues at container PTS
    p1 = _synth_simple_video(
        tmp_path / "long_p1.mkv", dur_s=92.0, fps=10, gop=20, freq=440, size="160x90",
        srt_lines=["1", "00:00:05,000 --> 00:00:07,000", "Alpha Cue", ""],
    )
    p2 = _synth_simple_video(
        tmp_path / "long_p2.mkv", dur_s=52.0, fps=10, gop=20, freq=660, size="160x90",
        start_offset=92.0,
        srt_lines=["1", "00:00:03,000 --> 00:00:05,000", "Beta Cue", ""],
    )
    # Second video for concurrent player test
    p_other = _synth_simple_video(tmp_path / "other.mkv", dur_s=14.0, fps=10, gop=20, freq=520, size="160x90")

    m1 = FakeMessage(701, CHAT_ID, "Long_Demo.part1.mkv", local_path=p1)
    m2 = FakeMessage(702, CHAT_ID, "Long_Demo.part2.mkv", local_path=p2)
    m_other = FakeMessage(703, CHAT_ID, "Other_Demo.mkv", local_path=p_other)
    spy = _SpyTG([m1, m2, m_other])
    mgr = _make_mgr(spy, monkeypatch)
    _wire_mgr(mgr, monkeypatch)
    monkeypatch.setattr(Config, "API_KEY", "")
    monkeypatch.setattr(hls, "_WATCHDOG_INTERVAL_S", 0.2)
    _reset_hls_state()

    app = FastAPI()
    app.include_router(streaming.router)
    app.include_router(hls.router)
    server, thread, port = _start_ephemeral_server(app, monkeypatch)
    pts_report = {}
    try:
        async def _run():
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=90.0) as ac:
                rp = await ac.get(f"/stream/hls/{CHAT_ID}/701,702/playlist.m3u8")
                assert rp.status_code == 200
                segs = _parse_playlist_segments(rp.text)
                assert len(segs) >= 13, f"Expected >=13 segments for >130s video, got {len(segs)}"

                plan = cache.cache_get("hls_plan", f"{CHAT_ID}:701,702")
                assert plan is not None
                assert plan["total_duration"] >= 140.0

                # Mid-file seek directly to seg/0/8 (~80s)
                expected_p0_s8 = plan["parts"][0]["segments"][8][0] - plan["parts"][0]["start_time"]
                r_s08 = await ac.get(f"/stream/hls/{CHAT_ID}/701,702/seg/0/8.ts")
                assert r_s08.status_code == 200
                actual_p0_s8 = _ffprobe_first_video_pts(r_s08.content, tmp_path, name="seek_0_8.ts")
                pts_report["seg_0_8"] = (expected_p0_s8, actual_p0_s8)
                assert abs(actual_p0_s8 - expected_p0_s8) <= 2.5, (
                    f"seg/0/8 PTS mismatch: expected={expected_p0_s8:.2f}s actual={actual_p0_s8:.2f}s"
                )

                # Mid-file seek directly to seg/1/4 (~40s on non-reset part 2)
                expected_p1_s4 = plan["parts"][1]["segments"][4][0] - plan["parts"][1]["start_time"]
                r_s14 = await ac.get(f"/stream/hls/{CHAT_ID}/701,702/seg/1/4.ts")
                assert r_s14.status_code == 200
                actual_p1_s4 = _ffprobe_first_video_pts(r_s14.content, tmp_path, name="seek_1_4.ts")
                pts_report["seg_1_4"] = (expected_p1_s4, actual_p1_s4)
                assert abs(actual_p1_s4 - expected_p1_s4) <= 2.5, (
                    f"seg/1/4 PTS mismatch: expected={expected_p1_s4:.2f}s actual={actual_p1_s4:.2f}s"
                )

                # Non-reset split MKV subtitle offset alignment (must NOT double 92s offset -> 187s)
                rvtt = await ac.get(f"/stream/hls/{CHAT_ID}/701,702/subs/0.vtt")
                assert rvtt.status_code == 200
                vtt_txt = rvtt.text
                assert "Alpha Cue" in vtt_txt and "Beta Cue" in vtt_txt
                m_beta = re.search(r"(\d{2}):(\d{2}):(\d{2})\.(\d{3})\s*-->.*?\nBeta Cue", vtt_txt)
                assert m_beta is not None, f"Missing Beta Cue in:\n{vtt_txt}"
                beta_sec = int(m_beta.group(1)) * 3600 + int(m_beta.group(2)) * 60 + int(m_beta.group(3)) + int(m_beta.group(4)) / 1000
                pts_report["beta_sub_sec"] = beta_sec
                assert 90.0 <= beta_sec <= 102.0, f"Doubled/shifted subtitle offset! Beta Cue at {beta_sec:.3f}s:\n{vtt_txt}"
                print(
                    f"FFPROBE long_video: total_dur={plan['total_duration']:.3f}s segs={len(segs)} "
                    f"p2_start={plan['parts'][1]['start_time']:.3f}s "
                    f"seg0_8_exp={expected_p0_s8:.3f}s seg0_8_act={actual_p0_s8:.3f}s "
                    f"seg1_4_exp={expected_p1_s4:.3f}s seg1_4_act={actual_p1_s4:.3f}s "
                    f"beta_sub={beta_sec:.3f}s"
                )

                # Two concurrent players must both succeed without CancelledError crash
                r1, r2 = await asyncio.gather(
                    ac.get(f"/stream/hls/{CHAT_ID}/701,702/seg/0/0.ts"),
                    ac.get(f"/stream/hls/{CHAT_ID}/703/seg/0/0.ts"),
                )
                assert r1.status_code == 200 and r2.status_code == 200
                assert len(r1.content) > 1000 and len(r2.content) > 1000

                # Watchdog reaper cleans up idle ffmpeg sessions within TTL (real 15s low-memory TTL)
                monkeypatch.setattr(Config, "MEMORY_MODE", "low")
                assert hls._sessions, "Expected at least one active session to reap"
                for sess in list(hls._sessions.values()):
                    sess.last_access = time.monotonic() - 20.0
                hls._ensure_reaper()
                await asyncio.sleep(0.8)
                assert len(hls._sessions) == 0, f"Reaper did not clean up idle sessions: {hls._sessions}"

        async def _run_and_close():
            try:
                await _run()
            finally:
                await hls.close_all_sessions()

        asyncio.run(_run_and_close())
    finally:
        _stop_server(server, thread)


# ---------------------------------------------------------------------------
# 6. Fixed critical/high bugs & new features regression matrix
# ---------------------------------------------------------------------------

def test_path_routes_zip_subdirectories_and_filenames_with_slash(isolated_cache, monkeypatch):
    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w") as zf:
        zf.writestr("sub/dir/Clip 01.mp4", b"ZIPDATA_" * 64, compress_type=zipfile.ZIP_STORED)
    zbytes = zbuf.getvalue()
    m_zip = FakeMessage(801, CHAT_ID, "Archive.zip", raw_bytes=zbytes)
    m_split1 = FakeMessage(802, CHAT_ID, "Pack.zip.001", raw_bytes=zbytes[:len(zbytes) // 2])
    m_split2 = FakeMessage(803, CHAT_ID, "Pack.zip.002", raw_bytes=zbytes[len(zbytes) // 2:])
    m_vid = FakeMessage(804, CHAT_ID, "A/B Test.mp4", raw_bytes=b"\x00\x00\x00\x18ftypmp42" + b"X" * 128, mime_type="video/mp4")

    spy = _SpyTG([m_zip, m_split1, m_split2, m_vid])
    mgr = _make_mgr(spy, monkeypatch)
    _wire_mgr(mgr, monkeypatch)
    monkeypatch.setattr(Config, "API_KEY", "")
    monkeypatch.setattr(Config, "RATE_LIMIT_ENABLED", False)
    _patch_no_meta(monkeypatch)
    cache.message_cache_set_many([m_zip, m_split1, m_split2, m_vid])
    streaming._block_cache.clear()

    async def _run():
        transport = httpx.ASGITransport(app=addon.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            for prefix, ids in [("tgfile_zip", "801"), ("tgfile_splitzip", "802,803")]:
                mid = f"{prefix}_{CHAT_ID}_{ids}//sub/dir/Clip 01.mp4"
                rm = await ac.get(f"/meta/movie/{quote(mid, safe='/:_,')}.json")
                assert rm.status_code == 200 and rm.json()["meta"]["name"] == "sub/dir/Clip 01.mp4"
                rs = await ac.get(f"/stream/movie/{quote(mid, safe='/:_,')}.json")
                assert rs.status_code == 200 and rs.json()["streams"]

            rf = await ac.get(f"/stream/file/{CHAT_ID}/804/A/B%20Test.mp4")
            assert rf.status_code == 200 and rf.content.startswith(b"\x00\x00\x00\x18ftypmp42")

            rz = await ac.get(f"/stream/zip/{CHAT_ID}/801/sub/dir/Clip%2001.mp4")
            assert rz.status_code == 200 and rz.content == b"ZIPDATA_" * 64

    asyncio.run(_run())


def test_cinemeta_url_format_and_non_english_tmdb_genres(isolated_cache, monkeypatch):
    seen_urls = []

    class _FakeResp:
        def __init__(self, status, data):
            self.status_code = status
            self._data = data
            self.headers = {}

        def json(self):
            return self._data

    class _FakeClient:
        async def get(self, url, params=None):
            seen_urls.append((url, params))
            if "cinemeta" in url:
                return _FakeResp(200, {"metas": [{"id": "tt1234567", "name": "Harbor Film", "releaseInfo": "2024", "genres": ["Drama"]}]})
            return _FakeResp(200, {"results": [{"id": 99, "title": "Harbor Film", "release_date": "2024-01-01", "genre_ids": [28, 878]}]})

    async def _fake_client():
        return _FakeClient()

    monkeypatch.setattr(metadata, "_get_client", _fake_client)
    metadata._l1_cache.clear()
    metadata._provider_cooldown_until.update({"tmdb": 0.0, "cinemeta": 0.0})

    async def _run():
        monkeypatch.setattr(Config, "TMDB_API_KEY", "")
        res_c, state_c = await metadata._enrich_cinemeta_search("Harbor Film", "movie", 2024)
        assert state_c == "ok" and res_c["imdb_id"] == "tt1234567"
        assert any("/catalog/movie/top/search=Harbor%20Film.json" in u for u, _ in seen_urls)

        monkeypatch.setattr(Config, "TMDB_API_KEY", "dummy_tmdb_key")
        monkeypatch.setattr(Config, "TMDB_LANGUAGE", "hi-IN")
        res_t, state_t = await metadata._enrich_tmdb("Harbor Film", "movie", 2024, "hi-IN")
        assert state_t == "ok"
        assert res_t["genres"] == ["Action", "Sci-Fi"], f"Expected English mapped genres, got {res_t['genres']}"

    asyncio.run(_run())


def test_non_video_filtering_and_username_channel_catalog_mixed_types(isolated_cache, monkeypatch):
    z_novid = io.BytesIO()
    with zipfile.ZipFile(z_novid, "w") as zf:
        zf.writestr("notes.txt", b"hello")

    msgs = [
        FakeMessage(901, CHAT_ID, "readme.nfo", raw_bytes=b"nfo", mime_type="text/plain"),
        FakeMessage(902, CHAT_ID, "cover.jpg", raw_bytes=b"jpg", mime_type="image/jpeg"),
        FakeMessage(903, CHAT_ID, "guide.pdf", raw_bytes=b"pdf", mime_type="application/pdf"),
        FakeMessage(904, CHAT_ID, "archive.rar", raw_bytes=b"rar", mime_type="application/x-rar-compressed"),
        FakeMessage(905, CHAT_ID, "bundle.7z", raw_bytes=b"7z", mime_type="application/x-7z-compressed"),
        FakeMessage(906, CHAT_ID, "docs_only.zip", raw_bytes=z_novid.getvalue(), mime_type="application/zip"),
        FakeMessage(907, CHAT_ID, "Valid_Movie_2025.mkv", raw_bytes=b"\x1a\x45\xdf\xa3" + b"0" * 64),
        FakeMessage(908, CHAT_ID, "Valid_Show_S01E01.mkv", raw_bytes=b"\x1a\x45\xdf\xa3" + b"0" * 64),
    ]
    # Also ensure non-video files matching S01E01 are hidden in series!
    msgs.append(FakeMessage(909, CHAT_ID, "Valid_Show_S01E01.nfo", raw_bytes=b"nfo", mime_type="text/plain"))
    msgs.append(FakeMessage(910, CHAT_ID, "Valid_Show_S01E01.jpg", raw_bytes=b"jpg", mime_type="image/jpeg"))

    cache.channel_upsert_messages(msgs)
    spy = _SpyTG(msgs)
    mgr = _make_mgr(spy, monkeypatch, channel_ids=["@demo_channel", CHAT_ID_2], ENABLE_CHANNEL_CATALOGS=True)
    mgr._record_resolved_channel("@demo_channel", CHAT_ID, username="demo_channel")
    _wire_mgr(mgr, monkeypatch)
    monkeypatch.setattr(Config, "API_KEY", "")
    monkeypatch.setattr(Config, "RATE_LIMIT_ENABLED", False)
    _patch_no_meta(monkeypatch)
    addon._alias_chat_cache.clear()

    async def _run():
        transport = httpx.ASGITransport(app=addon.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            for url in (
                "/catalog/movie/tg-movies.json",
                "/catalog/movie/tg-recent.json",
                "/catalog/movie/tg-ch-1.json",
                "/catalog/series/tg-series.json",
            ):
                r = await ac.get(url)
                assert r.status_code == 200
                body_ids = [m["id"] for m in r.json()["metas"]]
                for bad in ("901", "902", "903", "904", "905", "906", "909", "910"):
                    assert not any(f"_{bad}" in i for i in body_ids), f"{url} leaked non-video msg {bad}: {body_ids}"

            r_ch1 = await ac.get("/catalog/movie/tg-ch-1.json")
            ch1_metas = r_ch1.json()["metas"]
            ch1_types = {m["type"] for m in ch1_metas}
            assert ch1_types == {"movie", "series"}, f"Expected both movie and series in tg-ch-1, got {ch1_metas}"

    asyncio.run(_run())


def test_double_unquote_and_sequel_separation_and_episode_parsing():
    for raw, expected in [
        ("search=Fast%20%26%20Furious", "Fast & Furious"),
        ("search=What%20If%3F", "What If?"),
        ("search=C%2B%2B", "C++"),
    ]:
        assert catalog.parse_catalog_extra(raw)["search"] == expected

    assert utils.parse_split_info("Part.1.2020.mkv") == (None, None)
    assert utils.parse_split_info("Part.2.2022.mkv") == (None, None)
    assert utils.parse_split_info("Demo.Part.2.2024.1080p.mkv") == (None, None)
    assert utils.parse_split_info("Movie.mp4.2024") == (None, None)
    assert utils.parse_season_episode("Show - 01.mkv") == (1, 1)


def test_continue_watching_eof_probe_and_80_finished_rows(isolated_cache):
    total = 100 * 1024 * 1024
    # EOF probe (99% pos, tiny bytes_sent) must NOT mark finished!
    ev = cache.record_watch(
        "file:eof_probe", f"tgfile_{CHAT_ID}_1", "Probe_Clip.mkv",
        total_bytes=total, position=int(total * 0.99), bytes_sent=256 * 1024,
    )
    assert ev.get("probe") is True
    with cache._db_lock:
        cache.conn.execute("UPDATE watch_sessions SET last_seen = last_seen - 9999 WHERE file_key='file:eof_probe'")
        cache.conn.commit()
    fin = {r["file_key"]: r for r in cache.finalize_stale_sessions()}
    assert fin["file:eof_probe"]["finished"] is False

    # Active item at 40% followed by 80 newer finished (99%) rows must still appear!
    now = time.time()
    with cache._db_lock:
        cache.conn.execute(
            "INSERT OR REPLACE INTO watch_sessions (file_key, meta_id, display_name, kind, total_bytes, max_pos, last_pos, play_count, started_at, last_seen, completed, seek_count, bytes_sent) "
            "VALUES (?, ?, ?, 'movie', ?, ?, ?, 1, ?, ?, 0, 1, ?)",
            ("file:active_40", f"tgfile_{CHAT_ID}_999", "Active_Movie.mkv", total, int(total * 0.4), int(total * 0.4), now - 500, now - 500, total // 2),
        )
        for i in range(80):
            cache.conn.execute(
                "INSERT OR REPLACE INTO watch_sessions (file_key, meta_id, display_name, kind, total_bytes, max_pos, last_pos, play_count, started_at, last_seen, completed, seek_count, bytes_sent) "
                "VALUES (?, ?, ?, 'movie', ?, ?, ?, 1, ?, ?, 1, 2, ?)",
                (f"file:done_{i}", f"tgfile_{CHAT_ID}_{1000+i}", f"Done_{i}.mkv", total, int(total * 0.99), int(total * 0.99), now - i, now - i, total),
            )
        cache.conn.commit()

    cw = cache.get_continue_watching("movie", limit=20)
    assert any(it["meta_id"] == f"tgfile_{CHAT_ID}_999" for it in cw), f"Active item hidden by finished rows: {cw}"


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg/ffprobe required")
def test_single_file_multiaudio_hls_records_tgfile_not_split(tmp_path, isolated_cache, monkeypatch):
    out = _synth_simple_video(tmp_path / "single_ma.mkv", dur_s=4.0)
    m1 = FakeMessage(951, CHAT_ID, "Single_MA.mkv", local_path=out)
    spy = _SpyTG([m1])
    mgr = _make_mgr(spy, monkeypatch)
    _wire_mgr(mgr, monkeypatch)
    monkeypatch.setattr(Config, "API_KEY", "")
    _reset_hls_state()

    app = FastAPI()
    app.include_router(streaming.router)
    app.include_router(hls.router)
    server, thread, port = _start_ephemeral_server(app, monkeypatch)
    try:
        async def _run():
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=60.0) as ac:
                r = await ac.get(f"/stream/hls/{CHAT_ID}/951/seg/0/0.ts")
                assert r.status_code == 200
            with cache._db_lock:
                row = cache.conn.execute(
                    "SELECT meta_id FROM watch_sessions WHERE file_key=?", (f"hls:{CHAT_ID}:951",)
                ).fetchone()
            assert row is not None
            assert row[0] == f"tgfile_{CHAT_ID}_951", f"Expected tgfile_ meta_id for single-file HLS, got {row[0]!r}"

        async def _run_and_close():
            try:
                await _run()
            finally:
                await hls.close_all_sessions()

        asyncio.run(_run_and_close())
    finally:
        _stop_server(server, thread)


def test_clear_cache_clears_fts_cursors_pending_albums_and_txn_healthy(tmp_path, isolated_cache, monkeypatch):
    data_dir = tmp_path / "wiz_clear"
    monkeypatch.setattr(config_store, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(config_store, "CONFIG_FILE", str(data_dir / "config.json"))
    monkeypatch.setattr(Config, "DISABLE_WIZARD", False)
    monkeypatch.setattr(Config, "ALBUM_DEBOUNCE_S", 5.0)
    wizard._sessions.clear()

    spy = _SpyTG()
    mgr = _make_mgr(spy, monkeypatch)
    _wire_mgr(mgr, monkeypatch)

    app = FastAPI()
    app.include_router(wizard.router)

    async def _run():
        cache.channel_upsert_messages([FakeMessage(10, CHAT_ID, "Indexed.mkv", raw_bytes=b"0" * 64)])
        cache.channel_cursor_update(CHAT_ID, last_msg_id=10, last_event_at=time.time())
        am = FakeMessage(11, CHAT_ID, "Album_Pending.mkv", raw_bytes=b"0" * 64)
        am.media_group_id = "alb_1"
        await mgr._on_channel_post(spy, am)
        assert mgr._pending_albums

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            st = config_store.get_or_create_setup_token()
            rc = await ac.post("/configure/claim", json={"password": "password123!", "setup_token": st})
            tok = rc.json()["token"]
            r = await ac.post("/configure/clear-cache", headers={"x-wizard-token": tok}, json={})
            assert r.status_code == 200 and r.json()["ok"] is True

        assert cache.channel_count() == 0
        assert cache.channel_cursors_get() == []
        assert not mgr._pending_albums
        with cache._db_lock:
            assert cache.conn.in_transaction is False
            if cache._fts_enabled:
                assert cache.conn.execute("SELECT COUNT(*) FROM channel_messages_fts").fetchone()[0] == 0
        # DB remains writable immediately after clear-cache
        cache.cache_set("test", "after_clear", {"ok": True}, ttl=60)
        assert cache.cache_get("test", "after_clear") == {"ok": True}

    asyncio.run(_run())


def test_gap_sync_fetches_missed_messages_even_after_ceiling_indexed(isolated_cache, monkeypatch):
    m100 = FakeMessage(100, CHAT_ID, "Clip_100.mkv", raw_bytes=b"0" * 64)
    m101 = FakeMessage(101, CHAT_ID, "Clip_101_Missed.mkv", raw_bytes=b"0" * 64)
    m102 = FakeMessage(102, CHAT_ID, "Clip_102_Missed.mkv", raw_bytes=b"0" * 64)
    m103 = FakeMessage(103, CHAT_ID, "Clip_103.mkv", raw_bytes=b"0" * 64)
    spy = _SpyTG([m100, m101, m102, m103])
    mgr = _make_mgr(
        spy, monkeypatch,
        USER_SESSION_STRING="dummy_session",
        ENABLE_GAP_SYNC=True,
        TG_SYNC_COOLDOWN=30,
        ALBUM_DEBOUNCE_S=0.0,
    )

    async def _run():
        await mgr._on_channel_post(spy, m100)
        mgr._last_sync_at = time.time() - 120
        await mgr._on_channel_post(spy, m103)
        if mgr._gap_sync_task is not None:
            await asyncio.wait_for(mgr._gap_sync_task, timeout=5.0)
        ids = {r["msg_id"] for r in cache.channel_recent_messages(limit=20)}
        assert {100, 101, 102, 103}.issubset(ids), f"Gap sync missed messages: {ids}"

    asyncio.run(_run())


def test_reconfigure_rollback_and_error_propagation(tmp_path, isolated_cache, monkeypatch):
    data_dir = tmp_path / "wiz_reconf"
    monkeypatch.setattr(config_store, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(config_store, "CONFIG_FILE", str(data_dir / "config.json"))
    monkeypatch.setattr(Config, "DISABLE_WIZARD", False)
    monkeypatch.setattr(Config, "API_ID", 11111)
    monkeypatch.setattr(Config, "API_HASH", "old_hash")
    monkeypatch.setattr(Config, "BOT_TOKEN", "111:OLD_TOKEN")
    monkeypatch.setattr(Config, "TELEGRAM_CHANNEL_ID", str(CHAT_ID))
    wizard._sessions.clear()
    wizard._last_reconfigure_at = 0.0

    spy = _SpyTG()
    mgr = _make_mgr(spy, monkeypatch)
    _wire_mgr(mgr, monkeypatch)

    class _FailClient:
        is_connected = False
        def add_handler(self, *a, **kw): pass
        async def start(self): raise RuntimeError("connect boom")
        async def stop(self): pass

    monkeypatch.setattr(mgr, "_build_client", lambda: _FailClient())

    async def _run():
        with pytest.raises(RuntimeError, match="connect boom"):
            await mgr.reconfigure()
        assert mgr.is_running is False

    asyncio.run(_run())


def test_wizard_smart_skip_restart_infinity_400_pw_whitespace_dups_backup(tmp_path, isolated_cache, monkeypatch):
    data_dir = tmp_path / "wiz_full"
    monkeypatch.setattr(config_store, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(config_store, "CONFIG_FILE", str(data_dir / "config.json"))
    monkeypatch.setattr(Config, "DISABLE_WIZARD", False)
    monkeypatch.setattr(Config, "API_ID", 12345)
    monkeypatch.setattr(Config, "API_HASH", "abc123hash")
    monkeypatch.setattr(Config, "BOT_TOKEN", "123:VALID_TOKEN")
    monkeypatch.setattr(Config, "TELEGRAM_CHANNEL_ID", str(CHAT_ID))
    monkeypatch.setattr(Config, "CONFIG_PASSWORD", "")
    wizard._sessions.clear()
    wizard._last_reconfigure_at = 0.0

    spy = _SpyTG()
    mgr = _make_mgr(spy, monkeypatch)
    reconf_calls = []

    async def _fake_reconf():
        reconf_calls.append(1)

    monkeypatch.setattr(mgr, "reconfigure", _fake_reconf)
    _wire_mgr(mgr, monkeypatch)

    app = FastAPI()
    app.include_router(wizard.router)

    async def _run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            st = config_store.get_or_create_setup_token()
            pw_ws = "  spacedpass!  "
            rc = await ac.post("/configure/claim", json={"password": pw_ws, "setup_token": st})
            assert rc.status_code == 200
            tok = rc.json()["token"]
            hdr = {"x-wizard-token": tok}

            # Password whitespace preserved on login (stripped password must FAIL!)
            assert (await ac.post("/configure/login", json={"password": pw_ws.strip()})).status_code == 403
            r_ok_login = await ac.post("/configure/login", json={"password": pw_ws})
            assert r_ok_login.status_code == 200
            hdr = {"x-wizard-token": r_ok_login.json()["token"]}

            # Non-TG setting skips reconfigure()
            rs = await ac.post("/configure/save", headers=hdr, json={"FAST_SEARCH_BUDGET_S": 2.25})
            assert rs.status_code == 200
            assert reconf_calls == [], f"Expected skip-restart for non-TG key, got {reconf_calls}"
            assert "not needed" in rs.json()["note"].lower()

            # Checked numeric key Infinity JSON rejected with HTTP 400
            r_inf1 = await ac.post(
                "/configure/save",
                headers={**hdr, "content-type": "application/json"},
                content=b'{"FAST_SEARCH_BUDGET_S": Infinity}',
            )
            assert r_inf1.status_code == 400

            # /configure/duplicates: 0 TG RPCs, zero raw private chat IDs
            d1 = FakeMessage(1, CHAT_ID, "Dup_Clip.mkv", raw_bytes=b"Z" * 1024, file_unique_id="dup_uid_1")
            d2 = FakeMessage(2, CHAT_ID, "Dup_Clip_Copy.mkv", raw_bytes=b"Z" * 1024, file_unique_id="dup_uid_1")
            cache.channel_upsert_messages([d1, d2])
            rpcs_before = spy.total_rpcs
            rdup = await ac.get("/configure/duplicates", headers=hdr)
            assert rdup.status_code == 200
            assert rdup.json()["duplicate_count"] >= 1
            assert str(CHAT_ID) not in rdup.text
            assert spy.total_rpcs == rpcs_before

            # /configure/backup & /configure/restore (secret-free)
            cache.override_set("sample raw", title="Sample Fixed", imdb_id="tt7654321", year=2025, media_type="movie")
            rb = await ac.get("/configure/backup", headers=hdr)
            assert rb.status_code == 200
            for secret in ("abc123hash", "VALID_TOKEN", pw_ws.strip()):
                assert secret not in rb.text
            bdata = rb.json()
            cache.override_delete("sample raw")
            assert cache.override_get("sample raw") is None
            rr = await ac.post("/configure/restore", headers=hdr, json=bdata)
            assert rr.status_code == 200 and rr.json()["ok"] is True
            assert cache.override_get("sample raw")["title"] == "Sample Fixed"

            # Arbitrary/unknown key Infinity JSON must also be rejected with HTTP 400 (RFC 8259)
            r_inf2 = await ac.post(
                "/configure/save",
                headers={**hdr, "content-type": "application/json"},
                content=b'{"NON_WIZARD_KEY": Infinity}',
            )
            assert r_inf2.status_code == 400, f"Expected 400 on Infinity JSON token, got {r_inf2.status_code}: {r_inf2.text}"

    asyncio.run(_run())


def test_preview_player_auth_headers_and_html_escaping(isolated_cache, monkeypatch):
    evil = '<script>alert("xss")</script>.mp4'
    m = FakeMessage(981, CHAT_ID, evil, raw_bytes=b"\x00\x00\x00\x18ftypmp42" + b"0" * 64, mime_type="video/mp4")
    spy = _SpyTG([m])
    mgr = _make_mgr(spy, monkeypatch)
    _wire_mgr(mgr, monkeypatch)
    monkeypatch.setattr(Config, "API_KEY", "preview_secret")
    monkeypatch.setattr(Config, "RATE_LIMIT_ENABLED", False)
    cache.message_cache_set(m)

    async def _run():
        transport = httpx.ASGITransport(app=addon.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            assert (await ac.get(f"/preview/{CHAT_ID}/981")).status_code == 403
            r = await ac.get(f"/preview/{CHAT_ID}/981?api_key=preview_secret")
            assert r.status_code == 200
            assert r.headers.get("x-content-type-options") == "nosniff"
            assert r.headers.get("referrer-policy") == "no-referrer"
            assert "no-store" in r.headers.get("cache-control", "").lower()
            assert "noindex" in r.headers.get("x-robots-tag", "").lower()
            assert '<script>alert("xss")</script>' not in r.text
            assert "&lt;script&gt;" in r.text

    asyncio.run(_run())


def test_docs_and_player_template_neutrality_and_no_agent_names():
    from tests.test_new_features import _RESTRICTED_REPO_PATTERNS
    from tests.test_realtime_upload_and_docs import _FORBIDDEN_DOC_PATTERNS

    hits = []
    for rel in ("README.md", "templates/landing.html", "templates/player.html"):
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        for pat in _FORBIDDEN_DOC_PATTERNS + _RESTRICTED_REPO_PATTERNS:
            m = re.search(pat, text, flags=re.IGNORECASE)
            if m:
                ln = text[:m.start()].count("\n") + 1
                hits.append(f"{rel}:L{ln} matched /{pat}/: {text.splitlines()[ln - 1].strip()[:120]}")
    assert not hits, "Forbidden terms found:\n" + "\n".join(hits)
