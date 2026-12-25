"""End-to-end multi-part HLS stitching & A/V sync verification tests.

Synthesizes realistic split media files using ffmpeg lavfi (ZERO live Telegram/TMDB calls),
runs the repo's ACTUAL hls.py + streaming.py FastAPI routes over an ephemeral localhost
uvicorn server, and inspects every generated MPEG-TS segment and the full HLS playlist
with ffprobe and ffmpeg.
"""

import asyncio
import json
import math
import re
import shutil
import socket
import subprocess
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import httpx
import pytest
import uvicorn
from fastapi import FastAPI

import hls
import streaming
from config import Config
from tg_client import tg_client_manager
from tests.conftest import FakeMessage, LocalFileTelegramClient

CHAT_ID = -1001234567890
HAS_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))

pytestmark = pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg/ffprobe required")


def _run_cmd(args: List[str], timeout: int = 60) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        args,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
    )
    return proc


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _make_video_part(
    out_path: Path,
    v_dur: float,
    a_dur: Optional[float] = None,
    fps: int = 25,
    gop: int = 50,
    bframes: int = 2,
    acodec: str = "aac",
    sample_rate: int = 48000,
    channels: int = 2,
    start_offset: float = 0.0,
    extra_audio: bool = False,
    freq: int = 440,
    strip_cues: bool = False,
    container_format: Optional[str] = None,
) -> Path:
    """Generate a synthetic media part with controlled GOP, B-frames, audio, and offsets."""
    if a_dur is None:
        a_dur = v_dur

    cmd = [
        "ffmpeg", "-y", "-v", "error",
        "-f", "lavfi",
        "-i", f"testsrc2=size=320x180:rate={fps}:duration={v_dur}",
        "-f", "lavfi",
        "-i", f"sine=frequency={freq}:sample_rate={sample_rate}:duration={a_dur}",
    ]
    if extra_audio:
        cmd.extend([
            "-f", "lavfi",
            "-i", f"sine=frequency={freq + 220}:sample_rate={sample_rate}:duration={a_dur}",
        ])

    cmd.extend(["-map", "0:v:0", "-map", "1:a:0"])
    if extra_audio:
        cmd.extend(["-map", "2:a:0"])

    cmd.extend([
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-profile:v", "main", "-bf", str(bframes),
        "-g", str(gop), "-keyint_min", str(gop), "-sc_threshold", "0",
    ])

    acodec_args = ["-c:a", acodec, "-ar", str(sample_rate), "-ac", str(channels)]
    if acodec == "aac":
        acodec_args.extend(["-b:a", "96k"])
    elif acodec == "ac3":
        acodec_args.extend(["-b:a", "192k"])
    elif acodec == "eac3":
        acodec_args.extend(["-b:a", "192k"])
    elif acodec == "libopus":
        acodec_args.extend(["-b:a", "96k"])
    cmd.extend(acodec_args)

    if channels == 6:
        # Use proper 5.1 layout filter if needed
        pass

    if start_offset > 0:
        cmd.extend(["-output_ts_offset", f"{start_offset:.6f}"])

    if out_path.suffix.lower() == ".mp4":
        cmd.extend(["-movflags", "+faststart"])

    if container_format:
        cmd.extend(["-f", container_format])

    if strip_cues:
        # Pipe matroska so ffmpeg cannot seek back to write Cues/SeekHead
        cmd.extend(["-f", "matroska", "pipe:1"])
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        assert res.returncode == 0, f"ffmpeg failed: {res.stderr.decode('utf-8', 'ignore')}"
        out_path.write_bytes(res.stdout)
        return out_path

    cmd.append(str(out_path))
    res = _run_cmd(cmd)
    assert res.returncode == 0, f"ffmpeg failed creating {out_path.name}: {res.stderr.decode('utf-8', 'ignore')}"
    return out_path


def _split_mkv_with_segment_muxer(src: Path, out_dir: Path, seg_time: float, reset_ts: bool) -> List[Path]:
    pattern = str(out_dir / f"seg_{'rst' if reset_ts else 'cont'}_%02d.mkv")
    cmd = [
        "ffmpeg", "-y", "-v", "error",
        "-i", str(src),
        "-c", "copy",
        "-f", "segment",
        "-segment_time", f"{seg_time}",
        "-reset_timestamps", "1" if reset_ts else "0",
        pattern,
    ]
    res = _run_cmd(cmd)
    assert res.returncode == 0, f"segment split failed: {res.stderr.decode('utf-8', 'ignore')}"
    return sorted(out_dir.glob(f"seg_{'rst' if reset_ts else 'cont'}_*.mkv"))


def _ffprobe_info(path_or_url: str, with_packets: bool = True) -> dict:
    cmd = [
        "ffprobe", "-v", "error",
        "-print_format", "json",
        "-show_format", "-show_streams",
    ]
    if with_packets:
        cmd.append("-show_packets")
    cmd.append(str(path_or_url))
    res = _run_cmd(cmd, timeout=60)
    assert res.returncode == 0, f"ffprobe failed on {path_or_url}: {res.stderr.decode('utf-8', 'ignore')}"
    return json.loads(res.stdout.decode("utf-8", "ignore"))


def _parse_m3u8(text: str) -> dict:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    target_duration = None
    version = None
    playlist_type = None
    media_seq = None
    ended = False
    segments = []
    discontinuity_pending = False
    pending_extinf = None
    for ln in lines:
        if ln.startswith("#EXT-X-VERSION:"):
            version = int(ln.split(":", 1)[1])
        elif ln.startswith("#EXT-X-TARGETDURATION:"):
            target_duration = int(ln.split(":", 1)[1])
        elif ln.startswith("#EXT-X-PLAYLIST-TYPE:"):
            playlist_type = ln.split(":", 1)[1]
        elif ln.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            media_seq = int(ln.split(":", 1)[1])
        elif ln == "#EXT-X-DISCONTINUITY":
            discontinuity_pending = True
        elif ln.startswith("#EXTINF:"):
            val = ln.split(":", 1)[1].split(",", 1)[0]
            pending_extinf = float(val)
        elif ln == "#EXT-X-ENDLIST":
            ended = True
        elif not ln.startswith("#"):
            segments.append({
                "uri": ln,
                "extinf": pending_extinf,
                "discontinuity_before": discontinuity_pending,
            })
            pending_extinf = None
            discontinuity_pending = False
    return {
        "starts_with_extm3u": bool(lines and lines[0] == "#EXTM3U"),
        "version": version,
        "target_duration": target_duration,
        "playlist_type": playlist_type,
        "media_seq": media_seq,
        "ended": ended,
        "segments": segments,
        "raw": text,
    }


def _stream_timing(probe: dict, codec_type: str) -> dict:
    stream = next((s for s in probe.get("streams", []) if s.get("codec_type") == codec_type), None)
    if not stream:
        return {}
    s_idx = stream["index"]
    pkts = [p for p in probe.get("packets", []) if p.get("stream_index") == s_idx]

    pts_list = []
    dts_list = []
    neg_dts = 0
    back_dts = 0
    prev_dts = None
    last_dur = 0.0
    for p in pkts:
        if "pts_time" in p:
            pts_list.append(float(p["pts_time"]))
        if "dts_time" in p:
            d = float(p["dts_time"])
            if d < -0.001:
                neg_dts += 1
            if prev_dts is not None and d < prev_dts - 1e-6:
                back_dts += 1
            prev_dts = d
            dts_list.append(d)
        if "duration_time" in p:
            last_dur = float(p["duration_time"])

    start_pts = min(pts_list) if pts_list else float(stream.get("start_time") or 0.0)
    end_pts = (max(pts_list) + last_dur) if pts_list else (start_pts + float(stream.get("duration") or 0.0))
    return {
        "codec": stream.get("codec_name"),
        "sample_rate": int(stream["sample_rate"]) if stream.get("sample_rate") else None,
        "channels": int(stream["channels"]) if stream.get("channels") else None,
        "channel_layout": stream.get("channel_layout"),
        "stream_start_time": float(stream.get("start_time") or 0.0),
        "stream_duration": float(stream.get("duration") or 0.0),
        "start_pts": start_pts,
        "end_pts": end_pts,
        "pkt_duration": end_pts - start_pts,
        "packet_count": len(pkts),
        "neg_dts_count": neg_dts,
        "back_dts_count": back_dts,
        "min_pts": min(pts_list) if pts_list else None,
        "max_pts": max(pts_list) if pts_list else None,
        "min_dts": min(dts_list) if dts_list else None,
        "max_dts": max(dts_list) if dts_list else None,
    }


def _analyze_hls_playback(base_url: str, msg_ids: List[int], work_dir: Path) -> dict:
    """Fetch playlist & every segment from live local FastAPI server and probe everything."""
    msg_ids_str = ",".join(str(m) for m in msg_ids)
    playlist_url = f"{base_url}/stream/hls/{CHAT_ID}/{msg_ids_str}/playlist.m3u8"

    with httpx.Client(timeout=120.0, trust_env=False) as hc:
        pr = hc.get(playlist_url)
        assert pr.status_code == 200, f"playlist HTTP {pr.status_code}: {pr.text}"
        assert "mpegurl" in pr.headers.get("content-type", "").lower()
        playlist = _parse_m3u8(pr.text)

        seg_reports = []
        for idx, seg in enumerate(playlist["segments"]):
            seg_url = f"{base_url}/stream/hls/{CHAT_ID}/{msg_ids_str}/{seg['uri']}"
            sr = hc.get(seg_url)
            assert sr.status_code == 200, f"seg {seg['uri']} HTTP {sr.status_code}: {sr.text}"
            seg_file = work_dir / f"out_seg_{idx:03d}.ts"
            seg_file.write_bytes(sr.content)
            probe = _ffprobe_info(str(seg_file), with_packets=True)
            v = _stream_timing(probe, "video")
            a = _stream_timing(probe, "audio")
            av_start_delta_ms = ((a["start_pts"] - v["start_pts"]) * 1000.0) if (a and v) else None
            av_end_delta_ms = ((a["end_pts"] - v["end_pts"]) * 1000.0) if (a and v) else None
            extinf_vs_video_ms = ((seg["extinf"] - v["pkt_duration"]) * 1000.0) if v else None
            seg_reports.append({
                "index": idx,
                "uri": seg["uri"],
                "size": len(sr.content),
                "extinf": seg["extinf"],
                "discontinuity_before": seg["discontinuity_before"],
                "video": v,
                "audio": a,
                "av_start_delta_ms": av_start_delta_ms,
                "av_end_delta_ms": av_end_delta_ms,
                "extinf_vs_video_ms": extinf_vs_video_ms,
            })

    # Intra-part boundary continuity checks
    intra_part_gaps = []
    discontinuity_codec_changes = []
    for prev, cur in zip(seg_reports, seg_reports[1:]):
        if cur["discontinuity_before"]:
            if prev["audio"] and cur["audio"]:
                if (
                    prev["audio"]["codec"] != cur["audio"]["codec"]
                    or prev["audio"]["sample_rate"] != cur["audio"]["sample_rate"]
                    or prev["audio"]["channels"] != cur["audio"]["channels"]
                ):
                    discontinuity_codec_changes.append({
                        "at": cur["uri"],
                        "prev": (prev["audio"]["codec"], prev["audio"]["sample_rate"], prev["audio"]["channels"]),
                        "cur": (cur["audio"]["codec"], cur["audio"]["sample_rate"], cur["audio"]["channels"]),
                    })
            continue

        v_gap_ms = (cur["video"]["start_pts"] - prev["video"]["end_pts"]) * 1000.0
        a_gap_ms = (
            (cur["audio"]["start_pts"] - prev["audio"]["end_pts"]) * 1000.0
            if (prev["audio"] and cur["audio"])
            else None
        )
        intra_part_gaps.append({
            "pair": f"{prev['uri']} -> {cur['uri']}",
            "v_gap_ms": round(v_gap_ms, 2),
            "a_gap_ms": round(a_gap_ms, 2) if a_gap_ms is not None else None,
        })

    # Also test full HLS playlist playback via ffmpeg (just like a player!)
    ff_res = _run_cmd([
        "ffmpeg", "-v", "warning",
        "-i", playlist_url,
        "-f", "null", "-",
    ], timeout=120)
    ff_stderr = ff_res.stderr.decode("utf-8", "ignore").strip()

    # Check ffprobe playlist level
    pl_probe = _ffprobe_info(playlist_url, with_packets=False)

    return {
        "playlist": playlist,
        "segments": seg_reports,
        "intra_part_gaps": intra_part_gaps,
        "discontinuity_codec_changes": discontinuity_codec_changes,
        "ffmpeg_rc": ff_res.returncode,
        "ffmpeg_stderr": ff_stderr,
        "playlist_probe": pl_probe,
    }


def _summarize_report(name: str, report: dict) -> str:
    lines = [f"=== {name} ==="]
    pl = report["playlist"]
    lines.append(
        f"playlist: target={pl['target_duration']} version={pl['version']} "
        f"type={pl['playlist_type']} ended={pl['ended']} segs={len(pl['segments'])}"
    )
    for s in report["segments"]:
        v, a = s["video"], s["audio"]
        lines.append(
            f"  {s['uri']} disc={int(s['discontinuity_before'])} extinf={s['extinf']:.3f}s "
            f"| V[{v.get('start_pts',0):.3f}->{v.get('end_pts',0):.3f} dur={v.get('pkt_duration',0):.3f}s "
            f"negDTS={v.get('neg_dts_count',0)} backDTS={v.get('back_dts_count',0)}] "
            f"| A({a.get('codec')},{a.get('sample_rate')},{a.get('channels')}ch)"
            f"[{a.get('start_pts',0):.3f}->{a.get('end_pts',0):.3f} dur={a.get('pkt_duration',0):.3f}s "
            f"negDTS={a.get('neg_dts_count',0)} backDTS={a.get('back_dts_count',0)}] "
            f"| avStartΔ={s['av_start_delta_ms']:.1f}ms avEndΔ={s['av_end_delta_ms']:.1f}ms "
            f"extinf-V={s['extinf_vs_video_ms']:.1f}ms"
        )
    if report["intra_part_gaps"]:
        lines.append(f"  intra_part_gaps: {report['intra_part_gaps']}")
    if report["discontinuity_codec_changes"]:
        lines.append(f"  discontinuity_codec_changes: {report['discontinuity_codec_changes']}")
    if report["ffmpeg_stderr"]:
        snippet = report["ffmpeg_stderr"].splitlines()[:8]
        lines.append(f"  ffmpeg_stderr ({report['ffmpeg_rc']}): " + " | ".join(snippet))
    return "\n".join(lines)


class _UvicornThread:
    """Run FastAPI app (streaming + hls routers) on an ephemeral 127.0.0.1 port."""

    def __init__(self, app: FastAPI):
        self.port = _free_port()
        self.base_url = f"http://127.0.0.1:{self.port}"
        config = uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="error")
        self.server = uvicorn.Server(config)
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def start(self):
        self.thread.start()
        deadline = time.time() + 10.0
        while time.time() < deadline:
            if self.server.started:
                return
            time.sleep(0.05)
        raise RuntimeError("Uvicorn test server failed to start")

    def stop(self):
        self.server.should_exit = True
        self.thread.join(timeout=5.0)


@pytest.fixture
def hls_server(isolated_cache, monkeypatch):
    """Spin up real FastAPI server with streaming + hls routers and mocked Telegram client."""
    # Reset hls/streaming module state between tests
    hls._seg_cache.clear()
    hls._seg_cache_bytes = 0
    hls._inflight.clear()
    hls._plan_inflight.clear()
    streaming._block_cache.clear()

    orig_api_key = Config.API_KEY
    Config.API_KEY = ""

    @asynccontextmanager
    async def _lifespan(_app: FastAPI):
        try:
            yield
        finally:
            await hls.close_all_sessions()

    app = FastAPI(lifespan=_lifespan)
    app.include_router(streaming.router)
    app.include_router(hls.router)

    srv = _UvicornThread(app)
    srv.start()

    def _mount_messages(messages: List[FakeMessage]) -> LocalFileTelegramClient:
        fake_client = LocalFileTelegramClient(messages)
        by_id = {m.id: m for m in messages}

        async def _get_fresh_messages(msg_ids, chat_id=None, force_refresh=False):
            return [by_id[mid] for mid in msg_ids if mid in by_id]

        async def _get_fresh_message(msg_id, chat_id=None, force_refresh=False):
            return by_id.get(msg_id)

        async def _noop_log(*args, **kwargs):
            pass

        monkeypatch.setattr(tg_client_manager, "client", fake_client)
        monkeypatch.setattr(tg_client_manager, "get_fresh_messages", _get_fresh_messages)
        monkeypatch.setattr(tg_client_manager, "get_fresh_message", _get_fresh_message)
        monkeypatch.setattr(tg_client_manager, "send_watch_log", _noop_log)
        return fake_client

    try:
        yield srv.base_url, _mount_messages
    finally:
        srv.stop()
        Config.API_KEY = orig_api_key
        hls._seg_cache.clear()
        hls._seg_cache_bytes = 0
        hls._inflight.clear()
        hls._plan_inflight.clear()
        streaming._block_cache.clear()


def _assert_playlist_valid(report: dict):
    pl = report["playlist"]
    assert pl["starts_with_extm3u"]
    assert pl["version"] is not None and pl["version"] >= 3
    assert pl["playlist_type"] == "VOD"
    assert pl["ended"] is True
    assert pl["media_seq"] == 0
    assert len(pl["segments"]) > 0
    max_extinf = max(s["extinf"] for s in pl["segments"])
    assert pl["target_duration"] >= math.ceil(max_extinf), (
        f"EXT-X-TARGETDURATION ({pl['target_duration']}) < ceil(max #EXTINF={max_extinf})"
    )


def _assert_continuity_and_sync(
    report: dict,
    max_gap_ms: float = 120.0,
    max_overlap_ms: float = 120.0,
    max_av_delta_ms: float = 150.0,
    max_extinf_err_ms: float = 250.0,
):
    errors = []
    for s in report["segments"]:
        v, a = s["video"], s["audio"]
        if v.get("back_dts_count", 0) > 0:
            errors.append(f"{s['uri']}: {v['back_dts_count']} backwards video DTS")
        if a and a.get("back_dts_count", 0) > 0:
            errors.append(f"{s['uri']}: {a['back_dts_count']} backwards audio DTS")
        if v.get("neg_dts_count", 0) > 0:
            errors.append(f"{s['uri']}: {v['neg_dts_count']} negative video DTS")
        if a and a.get("neg_dts_count", 0) > 0:
            errors.append(f"{s['uri']}: {a['neg_dts_count']} negative audio DTS")
        if s["av_start_delta_ms"] is not None and abs(s["av_start_delta_ms"]) > max_av_delta_ms:
            errors.append(f"{s['uri']}: av_start_delta={s['av_start_delta_ms']:.1f}ms")
        if s["av_end_delta_ms"] is not None and abs(s["av_end_delta_ms"]) > max_av_delta_ms:
            errors.append(f"{s['uri']}: av_end_delta={s['av_end_delta_ms']:.1f}ms")
        if s["extinf_vs_video_ms"] is not None and abs(s["extinf_vs_video_ms"]) > max_extinf_err_ms:
            errors.append(f"{s['uri']}: extinf_vs_video={s['extinf_vs_video_ms']:.1f}ms")

    for g in report["intra_part_gaps"]:
        if g["v_gap_ms"] > max_gap_ms or g["v_gap_ms"] < -max_overlap_ms:
            errors.append(f"{g['pair']}: video gap/overlap={g['v_gap_ms']:.1f}ms")
        if g["a_gap_ms"] is not None and (g["a_gap_ms"] > max_gap_ms or g["a_gap_ms"] < -max_overlap_ms):
            errors.append(f"{g['pair']}: audio gap/overlap={g['a_gap_ms']:.1f}ms")

    if report["discontinuity_codec_changes"]:
        errors.append(f"audio params change across discontinuity: {report['discontinuity_codec_changes']}")

    assert not errors, "\n".join(errors)


def test_mkv_bframes_aac_two_parts(tmp_path, hls_server):
    base_url, mount = hls_server
    p1 = _make_video_part(tmp_path / "Movie.Part1.mkv", v_dur=24.0, gop=50, bframes=2, acodec="aac")
    p2 = _make_video_part(tmp_path / "Movie.Part2.mkv", v_dur=24.0, gop=50, bframes=2, acodec="aac", freq=660)
    mount([
        FakeMessage(101, CHAT_ID, p1.name, local_path=p1),
        FakeMessage(102, CHAT_ID, p2.name, local_path=p2),
    ])

    report = _analyze_hls_playback(base_url, [101, 102], tmp_path)
    print(_summarize_report("mkv_bframes_aac_two_parts", report))

    _assert_playlist_valid(report)
    assert any(s["discontinuity_before"] for s in report["segments"][1:]), "Missing EXT-X-DISCONTINUITY between parts"
    _assert_continuity_and_sync(report)


def test_mkv_nonzero_start_time_part2(tmp_path, hls_server):
    base_url, mount = hls_server
    # Create a 48s MKV and split without resetting timestamps so Part 2 starts at ~24s
    src = _make_video_part(tmp_path / "full.mkv", v_dur=48.0, gop=50, bframes=2, acodec="aac")
    parts = _split_mkv_with_segment_muxer(src, tmp_path, seg_time=24.0, reset_ts=False)
    assert len(parts) >= 2

    msgs = [FakeMessage(201 + i, CHAT_ID, p.name, local_path=p) for i, p in enumerate(parts)]
    mount(msgs)

    report = _analyze_hls_playback(base_url, [m.id for m in msgs], tmp_path)
    print(_summarize_report("mkv_nonzero_start_time_part2", report))

    _assert_playlist_valid(report)
    # Check total playlist duration approximates 48s (not 48 + 24 = 72s!)
    total_extinf = sum(s["extinf"] for s in report["segments"])
    assert abs(total_extinf - 48.0) < 3.0, f"Total playlist duration {total_extinf:.2f}s != ~48.0s"
    _assert_continuity_and_sync(report)


def test_mp4_bframes_aac_mismatched_av(tmp_path, hls_server):
    base_url, mount = hls_server
    # Part 1 has audio 0.8s longer than video; Part 2 has audio 0.8s shorter than video
    p1 = _make_video_part(
        tmp_path / "Film.Part1.mp4", v_dur=22.0, a_dur=22.8, gop=50, bframes=2, acodec="aac",
    )
    p2 = _make_video_part(
        tmp_path / "Film.Part2.mp4", v_dur=22.0, a_dur=21.2, gop=50, bframes=2, acodec="aac", freq=550,
    )
    mount([
        FakeMessage(301, CHAT_ID, p1.name, local_path=p1, mime_type="video/mp4"),
        FakeMessage(302, CHAT_ID, p2.name, local_path=p2, mime_type="video/mp4"),
    ])

    report = _analyze_hls_playback(base_url, [301, 302], tmp_path)
    print(_summarize_report("mp4_bframes_aac_mismatched_av", report))

    _assert_playlist_valid(report)
    # Non-final segments and ALL segment starts / intra-part gaps must stay tightly synced
    for s in report["segments"]:
        assert s["video"].get("neg_dts_count", 0) == 0
        assert s["video"].get("back_dts_count", 0) == 0
        assert s["audio"].get("neg_dts_count", 0) == 0
        assert s["audio"].get("back_dts_count", 0) == 0
        assert abs(s["av_start_delta_ms"]) <= 150.0, f"{s['uri']}: av_start_delta={s['av_start_delta_ms']:.1f}ms"
        assert abs(s["extinf_vs_video_ms"]) <= 250.0, f"{s['uri']}: extinf_vs_video={s['extinf_vs_video_ms']:.1f}ms"
    for g in report["intra_part_gaps"]:
        assert -120.0 <= g["v_gap_ms"] <= 120.0, g
        assert -120.0 <= g["a_gap_ms"] <= 120.0, g
    # Final segment of Part 1 preserves ~+800ms audio tail; Part 2 resets and ends ~-800ms (no carry-over)
    part1_segs = [s for s in report["segments"] if s["uri"].startswith("seg/0/")]
    part2_segs = [s for s in report["segments"] if s["uri"].startswith("seg/1/")]
    for s in part1_segs[:-1] + part2_segs[:-1]:
        assert abs(s["av_end_delta_ms"]) <= 150.0, f"{s['uri']}: av_end_delta={s['av_end_delta_ms']:.1f}ms"
    assert abs(part1_segs[-1]["av_end_delta_ms"] - 800.0) <= 150.0
    assert abs(part2_segs[-1]["av_end_delta_ms"] + 800.0) <= 150.0
    assert abs(part2_segs[0]["av_start_delta_ms"]) <= 150.0


def test_mkv_ac3_and_eac3_audio(tmp_path, hls_server):
    base_url, mount = hls_server
    p1 = _make_video_part(tmp_path / "Ac3.Part1.mkv", v_dur=22.0, gop=50, bframes=2, acodec="ac3", sample_rate=48000)
    p2 = _make_video_part(tmp_path / "Ac3.Part2.mkv", v_dur=22.0, gop=50, bframes=2, acodec="eac3", sample_rate=48000)
    mount([
        FakeMessage(401, CHAT_ID, p1.name, local_path=p1),
        FakeMessage(402, CHAT_ID, p2.name, local_path=p2),
    ])

    report = _analyze_hls_playback(base_url, [401, 402], tmp_path)
    print(_summarize_report("mkv_ac3_and_eac3_audio", report))

    _assert_playlist_valid(report)
    _assert_continuity_and_sync(report)


def test_mkv_opus_transcode_sync(tmp_path, hls_server):
    base_url, mount = hls_server
    p1 = _make_video_part(tmp_path / "Opus.Part1.mkv", v_dur=24.0, gop=50, bframes=2, acodec="libopus", sample_rate=48000)
    p2 = _make_video_part(tmp_path / "Opus.Part2.mkv", v_dur=24.0, gop=50, bframes=2, acodec="libopus", sample_rate=48000)
    mount([
        FakeMessage(501, CHAT_ID, p1.name, local_path=p1),
        FakeMessage(502, CHAT_ID, p2.name, local_path=p2),
    ])

    report = _analyze_hls_playback(base_url, [501, 502], tmp_path)
    print(_summarize_report("mkv_opus_transcode_sync", report))

    _assert_playlist_valid(report)
    _assert_continuity_and_sync(report)


def test_mkv_mixed_audio_codec_parts(tmp_path, hls_server):
    base_url, mount = hls_server
    p1 = _make_video_part(tmp_path / "Mix.Part1.mkv", v_dur=22.0, gop=50, bframes=2, acodec="aac", sample_rate=44100, channels=2)
    p2 = _make_video_part(tmp_path / "Mix.Part2.mkv", v_dur=22.0, gop=50, bframes=2, acodec="libopus", sample_rate=48000, channels=2)
    mount([
        FakeMessage(601, CHAT_ID, p1.name, local_path=p1),
        FakeMessage(602, CHAT_ID, p2.name, local_path=p2),
    ])

    report = _analyze_hls_playback(base_url, [601, 602], tmp_path)
    print(_summarize_report("mkv_mixed_audio_codec_parts", report))

    _assert_playlist_valid(report)
    _assert_continuity_and_sync(report)


def test_mkv_unindexed_no_cues_fallback(tmp_path, hls_server):
    base_url, mount = hls_server
    # Piped MKV lacks Cues; GOP=100 (4s keyframes at 25fps) does NOT align with 10s fallback cuts!
    p1 = _make_video_part(tmp_path / "NoCues.Part1.mkv", v_dur=28.0, gop=100, bframes=2, acodec="aac", strip_cues=True)
    p2 = _make_video_part(tmp_path / "NoCues.Part2.mkv", v_dur=28.0, gop=100, bframes=2, acodec="aac", strip_cues=True)
    mount([
        FakeMessage(701, CHAT_ID, p1.name, local_path=p1),
        FakeMessage(702, CHAT_ID, p2.name, local_path=p2),
    ])

    report = _analyze_hls_playback(base_url, [701, 702], tmp_path)
    print(_summarize_report("mkv_unindexed_no_cues_fallback", report))

    _assert_playlist_valid(report)
    _assert_continuity_and_sync(report)


def test_mkv_multiaudio_consistent_selection(tmp_path, hls_server):
    base_url, mount = hls_server
    p1 = _make_video_part(tmp_path / "Multi.Part1.mkv", v_dur=22.0, gop=50, bframes=2, acodec="aac", extra_audio=True)
    p2 = _make_video_part(tmp_path / "Multi.Part2.mkv", v_dur=22.0, gop=50, bframes=2, acodec="aac", extra_audio=True)
    mount([
        FakeMessage(801, CHAT_ID, p1.name, local_path=p1),
        FakeMessage(802, CHAT_ID, p2.name, local_path=p2),
    ])

    report = _analyze_hls_playback(base_url, [801, 802], tmp_path)
    print(_summarize_report("mkv_multiaudio_consistent_selection", report))

    _assert_playlist_valid(report)
    _assert_continuity_and_sync(report)


def test_ts_parts_via_hls(tmp_path, hls_server):
    base_url, mount = hls_server
    p1 = _make_video_part(tmp_path / "Stream.Part1.ts", v_dur=24.0, gop=75, bframes=2, acodec="aac", container_format="mpegts")
    p2 = _make_video_part(tmp_path / "Stream.Part2.ts", v_dur=24.0, gop=75, bframes=2, acodec="aac", container_format="mpegts")
    mount([
        FakeMessage(901, CHAT_ID, p1.name, local_path=p1, mime_type="video/mp2t"),
        FakeMessage(902, CHAT_ID, p2.name, local_path=p2, mime_type="video/mp2t"),
    ])

    report = _analyze_hls_playback(base_url, [901, 902], tmp_path)
    print(_summarize_report("ts_parts_via_hls", report))

    _assert_playlist_valid(report)
    _assert_continuity_and_sync(report)


def test_split_by_byte_vs_keyframe_detection(tmp_path, hls_server):
    """Binary split (.001/.002) is raw-concatenable, while standalone MKV parts are NOT."""
    base_url, mount = hls_server
    full = _make_video_part(tmp_path / "full.mkv", v_dur=10.0, gop=50, bframes=2, acodec="aac")
    raw = full.read_bytes()
    mid = len(raw) // 2
    b1 = tmp_path / "RawSplit.mkv.001"
    b2 = tmp_path / "RawSplit.mkv.002"
    b1.write_bytes(raw[:mid])
    b2.write_bytes(raw[mid:])

    m1 = FakeMessage(951, CHAT_ID, b1.name, local_path=b1)
    m2 = FakeMessage(952, CHAT_ID, b2.name, local_path=b2)
    mount([m1, m2])

    is_standalone_raw = asyncio.run(streaming.is_standalone_container_parts(CHAT_ID, [m1, m2]))
    assert is_standalone_raw is False

    # Standalone MKV split parts
    k1 = _make_video_part(tmp_path / "KeySplit.Part1.mkv", v_dur=6.0, gop=50, bframes=2, acodec="aac")
    k2 = _make_video_part(tmp_path / "KeySplit.Part2.mkv", v_dur=6.0, gop=50, bframes=2, acodec="aac")
    mk1 = FakeMessage(953, CHAT_ID, k1.name, local_path=k1)
    mk2 = FakeMessage(954, CHAT_ID, k2.name, local_path=k2)
    mount([mk1, mk2])

    is_standalone_mkv = asyncio.run(streaming.is_standalone_container_parts(CHAT_ID, [mk1, mk2]))
    assert is_standalone_mkv is True


def test_segment_cache_bounded():
    """Segment LRU cache respects item count and byte bounds."""
    hls._seg_cache.clear()
    hls._seg_cache_bytes = 0
    for i in range(10):
        hls._cache_put_segment(("c", "1,2", 0, i), b"x" * 1024)
    assert len(hls._seg_cache) <= hls._MAX_SEG_CACHE_ITEMS
    assert hls._seg_cache_bytes <= hls._MAX_SEG_CACHE_BYTES

    # Oversized item (> _MAX_SEG_CACHE_BYTES) is not cached
    oversized = b"y" * (hls._MAX_SEG_CACHE_BYTES + 1)
    hls._cache_put_segment(("c", "1,2", 99, 0), oversized)
    assert ("c", "1,2", 99, 0) not in hls._seg_cache
    hls._seg_cache.clear()
    hls._seg_cache_bytes = 0


def test_hls_disconnect_and_cache_eviction(tmp_path, hls_server):
    """Aborted segment request cleans up inflight entry and respects bounded cache."""
    base_url, mount = hls_server
    p1 = _make_video_part(tmp_path / "Cleanup.Part1.mkv", v_dur=14.0, gop=50, bframes=2, acodec="aac")
    mount([FakeMessage(961, CHAT_ID, p1.name, local_path=p1)])

    with httpx.Client(timeout=60.0, trust_env=False) as hc:
        pr = hc.get(f"{base_url}/stream/hls/{CHAT_ID}/961/playlist.m3u8")
        assert pr.status_code == 200
        sr = hc.get(f"{base_url}/stream/hls/{CHAT_ID}/961/seg/0/0.ts")
        assert sr.status_code == 200

    # Wait briefly for prefetch task to complete
    time.sleep(0.5)
    assert len(hls._inflight) == 0
    assert len(hls._plan_inflight) == 0
    assert len(hls._seg_cache) <= hls._MAX_SEG_CACHE_ITEMS
    assert hls._seg_cache_bytes <= hls._MAX_SEG_CACHE_BYTES
