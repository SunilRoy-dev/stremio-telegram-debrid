import asyncio
import json
import math
import os
import shutil
import struct
import logging
import urllib.parse
from collections import OrderedDict
from typing import List, Optional, Tuple

from fastapi import APIRouter, HTTPException, Request, Response

import cache
from config import Config
from tg_client import tg_client_manager
from utils import get_message_filename
from zip_helper import TelegramSeekableReader

logger = logging.getLogger("hls")

router = APIRouter()

TARGET_SEG_SEC = 10.0
_MAX_SEG_CACHE_BYTES = 32 * 1024 * 1024
_MAX_SEG_CACHE_ITEMS = 4
_TS_COPY_AUDIO_CODECS = {"aac", "ac3", "eac3", "mp3", "mp2"}

_seg_cache: OrderedDict = OrderedDict()
_seg_cache_bytes = 0
_inflight: dict = {}
_plan_inflight: dict = {}
_ffmpeg_sem = asyncio.Semaphore(1)
_prefetch_tasks = set()


def is_available() -> bool:
    return bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def _to_int_chat(chat_id):
    try:
        return int(chat_id)
    except (ValueError, TypeError):
        return chat_id


def _check_api_key(request: Request, api_key: str = "") -> str:
    actual_key = api_key or request.query_params.get("api_key", "")
    if Config.API_KEY and actual_key != Config.API_KEY:
        raise HTTPException(status_code=403, detail="Unauthorized")
    return actual_key


# ---------------------------------------------------------------------------
# Pure-Python MP4 / MKV keyframe indexers (read only moov / Cues, never mdat)
# ---------------------------------------------------------------------------

def _iter_mp4_boxes(buf: bytes, start: int = 0, end: int = None):
    if end is None:
        end = len(buf)
    pos = start
    while pos + 8 <= end:
        size, btype = struct.unpack(">I4s", buf[pos:pos + 8])
        hdr = 8
        if size == 1:
            if pos + 16 > end:
                break
            size = struct.unpack(">Q", buf[pos + 8:pos + 16])[0]
            hdr = 16
        elif size == 0:
            size = end - pos
        if size < hdr or pos + size > end:
            break
        yield btype, pos + hdr, pos + size
        pos += size


def _parse_moov_keyframes(moov: bytes, start_time: float = 0.0) -> list:
    for btype, s, e in _iter_mp4_boxes(moov):
        if btype != b"trak":
            continue
        handler = None
        timescale = None
        stts_entries = []
        stss_set = None

        for ttype, ts, te in _iter_mp4_boxes(moov, s, e):
            if ttype != b"mdia":
                continue
            for mtype, ms, me in _iter_mp4_boxes(moov, ts, te):
                if mtype == b"hdlr" and me - ms >= 12:
                    handler = moov[ms + 8:ms + 12]
                elif mtype == b"mdhd" and me - ms >= 20:
                    ver = moov[ms]
                    if ver == 0:
                        timescale = struct.unpack(">I", moov[ms + 12:ms + 16])[0]
                    elif ver == 1 and me - ms >= 24:
                        timescale = struct.unpack(">I", moov[ms + 20:ms + 24])[0]
                elif mtype == b"minf":
                    for ntype, ns, ne in _iter_mp4_boxes(moov, ms, me):
                        if ntype != b"stbl":
                            continue
                        for stype, ss, se in _iter_mp4_boxes(moov, ns, ne):
                            if stype == b"stts" and se - ss >= 8:
                                cnt = struct.unpack(">I", moov[ss + 4:ss + 8])[0]
                                off = ss + 8
                                for _ in range(cnt):
                                    if off + 8 > se:
                                        break
                                    sc, sd = struct.unpack(">II", moov[off:off + 8])
                                    stts_entries.append((sc, sd))
                                    off += 8
                            elif stype == b"stss" and se - ss >= 8:
                                cnt = struct.unpack(">I", moov[ss + 4:ss + 8])[0]
                                off = ss + 8
                                stss_set = set()
                                for _ in range(cnt):
                                    if off + 4 > se:
                                        break
                                    stss_set.add(struct.unpack(">I", moov[off:off + 4])[0])
                                    off += 4

        if handler == b"vide" and timescale and stts_entries:
            if not stss_set:
                total_samples = sum(sc for sc, _ in stts_entries)
                step = max(1, total_samples // 200)
                stss_set = set(range(1, total_samples + 1, step))

            kfs = []
            sample_idx = 1
            dts = 0
            for sc, sd in stts_entries:
                if dts >= 0:
                    for _ in range(sc):
                        if sample_idx in stss_set:
                            kfs.append(round(dts / timescale + start_time, 6))
                        dts += sd
                        sample_idx += 1
            return kfs
    return []


async def _extract_mp4_keyframes(reader: TelegramSeekableReader, start_time: float = 0.0) -> list:
    pos = 0
    total = reader.total_size
    while pos + 8 <= total:
        hdr_bytes = await reader.read_range(pos, min(pos + 15, total - 1))
        if len(hdr_bytes) < 8:
            break
        size, btype = struct.unpack(">I4s", hdr_bytes[:8])
        hdr_len = 8
        if size == 1:
            if len(hdr_bytes) < 16:
                break
            size = struct.unpack(">Q", hdr_bytes[8:16])[0]
            hdr_len = 16
        elif size == 0:
            size = total - pos

        if size < hdr_len:
            break

        if btype == b"moov":
            if size > 64 * 1024 * 1024:
                return []
            moov = await reader.read_range(pos + hdr_len, pos + size - 1)
            return _parse_moov_keyframes(moov, start_time=start_time)

        pos += size
    return []


def _read_ebml_id(buf: bytes, pos: int):
    if pos >= len(buf):
        return None, pos
    b0 = buf[pos]
    length = 1
    mask = 0x80
    while length <= 4 and not (b0 & mask):
        length += 1
        mask >>= 1
    if length > 4 or pos + length > len(buf):
        return None, pos
    return int.from_bytes(buf[pos:pos + length], "big"), pos + length


def _read_ebml_size(buf: bytes, pos: int):
    if pos >= len(buf):
        return None, pos
    b0 = buf[pos]
    length = 1
    mask = 0x80
    while length <= 8 and not (b0 & mask):
        length += 1
        mask >>= 1
    if length > 8 or pos + length > len(buf):
        return None, pos
    first = b0 & (mask - 1)
    if length == 1:
        val = first
    else:
        val = (first << (8 * (length - 1))) | int.from_bytes(buf[pos + 1:pos + length], "big")
    if val == (1 << (7 * length)) - 1:
        return None, pos + length
    return val, pos + length


def _parse_mkv_cues_bytes(cues_bytes: bytes, timecode_scale: int, video_track: Optional[int]) -> list:
    kfs = []
    cp = 0
    while cp < len(cues_bytes):
        eid, cp = _read_ebml_id(cues_bytes, cp)
        esize, cp = _read_ebml_size(cues_bytes, cp)
        if eid is None or esize is None or cp + esize > len(cues_bytes):
            break
        if eid == 0xBB:
            cue_time = None
            tracks = []
            qp = cp
            qend = cp + esize
            while qp < qend:
                qeid, qp = _read_ebml_id(cues_bytes, qp)
                qesize, qp = _read_ebml_size(cues_bytes, qp)
                if qeid is None or qesize is None or qp + qesize > qend:
                    break
                if qeid == 0xB3:
                    cue_time = int.from_bytes(cues_bytes[qp:qp + qesize], "big")
                elif qeid == 0xB7:
                    tp = qp
                    tend = qp + qesize
                    while tp < tend:
                        teid, tp = _read_ebml_id(cues_bytes, tp)
                        tesize, tp = _read_ebml_size(cues_bytes, tp)
                        if teid is None or tesize is None or tp + tesize > tend:
                            break
                        if teid == 0xF7:
                            tracks.append(int.from_bytes(cues_bytes[tp:tp + tesize], "big"))
                        tp += tesize
                qp += qesize
            if cue_time is not None and (video_track is None or not tracks or video_track in tracks):
                kfs.append(round(cue_time * timecode_scale / 1_000_000_000.0, 6))
        cp += esize
    return kfs


async def _extract_mkv_keyframes(reader: TelegramSeekableReader) -> list:
    total = reader.total_size
    head = await reader.read_range(0, min(262143, total - 1))
    if not head.startswith(b"\x1a\x45\xdf\xa3"):
        return []

    eid, pos = _read_ebml_id(head, 0)
    esize, pos = _read_ebml_size(head, pos)
    if eid != 0x1A45DFA3 or esize is None:
        return []
    pos += esize

    seid, pos = _read_ebml_id(head, pos)
    _, pos = _read_ebml_size(head, pos)
    if seid != 0x18538067:
        return []
    seg_data_start = pos

    timecode_scale = 1_000_000
    video_track = None
    seek_targets = {}
    cues_bytes = None

    def parse_info(buf: bytes):
        nonlocal timecode_scale
        p = 0
        while p < len(buf):
            ieid, p = _read_ebml_id(buf, p)
            iesize, p = _read_ebml_size(buf, p)
            if ieid is None or iesize is None or p + iesize > len(buf):
                break
            if ieid == 0x2AD7B1:
                timecode_scale = int.from_bytes(buf[p:p + iesize], "big")
            p += iesize

    def parse_tracks(buf: bytes):
        nonlocal video_track
        p = 0
        while p < len(buf):
            teid, p = _read_ebml_id(buf, p)
            tesize, p = _read_ebml_size(buf, p)
            if teid is None or tesize is None or p + tesize > len(buf):
                break
            if teid == 0xAE:
                tnum, ttype = None, None
                tp = p
                tend = p + tesize
                while tp < tend:
                    feid, tp = _read_ebml_id(buf, tp)
                    fesize, tp = _read_ebml_size(buf, tp)
                    if feid is None or fesize is None or tp + fesize > tend:
                        break
                    if feid == 0xD7:
                        tnum = int.from_bytes(buf[tp:tp + fesize], "big")
                    elif feid == 0x83:
                        ttype = int.from_bytes(buf[tp:tp + fesize], "big")
                    tp += fesize
                if ttype == 1 and tnum is not None and video_track is None:
                    video_track = tnum
            p += tesize

    def parse_seekhead(buf: bytes):
        p = 0
        while p < len(buf):
            se_id, p = _read_ebml_id(buf, p)
            se_size, p = _read_ebml_size(buf, p)
            if se_id is None or se_size is None or p + se_size > len(buf):
                break
            if se_id == 0x4DBB:
                sid_bytes, spos = None, None
                sp = p
                send = p + se_size
                while sp < send:
                    feid, sp = _read_ebml_id(buf, sp)
                    fesize, sp = _read_ebml_size(buf, sp)
                    if feid is None or fesize is None or sp + fesize > send:
                        break
                    if feid == 0x53AB:
                        sid_bytes = int.from_bytes(buf[sp:sp + fesize], "big")
                    elif feid == 0x53AC:
                        spos = int.from_bytes(buf[sp:sp + fesize], "big")
                    sp += fesize
                if sid_bytes is not None and spos is not None:
                    seek_targets[sid_bytes] = spos
            p += se_size

    p = pos
    while p < len(head):
        ceid, p = _read_ebml_id(head, p)
        cesize, p = _read_ebml_size(head, p)
        if ceid is None or cesize is None or p + cesize > len(head):
            break
        if ceid == 0x114D9B74:
            parse_seekhead(head[p:p + cesize])
        elif ceid == 0x1549A966:
            parse_info(head[p:p + cesize])
        elif ceid == 0x1654AE6B:
            parse_tracks(head[p:p + cesize])
        elif ceid == 0x1C53BB6B:
            cues_bytes = head[p:p + cesize]
        elif ceid == 0x1F43B675:  # Cluster reached
            break
        p += cesize

    if 0x1549A966 in seek_targets and timecode_scale == 1_000_000:
        off = seg_data_start + seek_targets[0x1549A966]
        raw = await reader.read_range(off, min(off + 8191, total - 1))
        ieid, ip = _read_ebml_id(raw, 0)
        iesize, ip = _read_ebml_size(raw, ip)
        if ieid == 0x1549A966 and iesize:
            parse_info(raw[ip:ip + iesize])

    if 0x1654AE6B in seek_targets and video_track is None:
        off = seg_data_start + seek_targets[0x1654AE6B]
        raw = await reader.read_range(off, min(off + 65535, total - 1))
        teid, tp = _read_ebml_id(raw, 0)
        tesize, tp = _read_ebml_size(raw, tp)
        if teid == 0x1654AE6B and tesize:
            parse_tracks(raw[tp:tp + tesize])

    if cues_bytes is None and 0x1C53BB6B in seek_targets:
        off = seg_data_start + seek_targets[0x1C53BB6B]
        hdr = await reader.read_range(off, min(off + 15, total - 1))
        ceid, cp = _read_ebml_id(hdr, 0)
        cesize, cp = _read_ebml_size(hdr, cp)
        if ceid == 0x1C53BB6B and cesize and cesize <= 16 * 1024 * 1024:
            cues_bytes = await reader.read_range(off + cp, min(off + cp + cesize - 1, total - 1))

    if cues_bytes is None:
        # Fallback: scan last 1 MB of the file for Cues element
        tail_start = max(0, total - 1024 * 1024)
        tail = await reader.read_range(tail_start, total - 1)
        idx = tail.find(b"\x1c\x53\xbb\x6b")
        if idx != -1:
            ceid, cp = _read_ebml_id(tail, idx)
            cesize, cp = _read_ebml_size(tail, cp)
            if ceid == 0x1C53BB6B and cesize and cesize <= 16 * 1024 * 1024:
                abs_start = tail_start + cp
                cues_bytes = await reader.read_range(abs_start, min(abs_start + cesize - 1, total - 1))

    if not cues_bytes:
        return []
    return _parse_mkv_cues_bytes(cues_bytes, timecode_scale, video_track)


# ---------------------------------------------------------------------------
# Probe & HLS VOD segment planning
# ---------------------------------------------------------------------------

def _subprocess_env() -> dict:
    env = dict(os.environ)
    env["no_proxy"] = "127.0.0.1,localhost"
    env["NO_PROXY"] = "127.0.0.1,localhost"
    return env


async def _ffprobe_url(url: str) -> dict:
    proc = await asyncio.create_subprocess_exec(
        "ffprobe",
        "-v", "quiet",
        "-print_format", "json",
        "-show_format",
        "-show_streams",
        url,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=_subprocess_env(),
    )
    stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=45)
    if proc.returncode != 0 or not stdout:
        return {}
    return json.loads(stdout.decode("utf-8", errors="ignore"))


def _build_segments_from_keyframes(keyframes: list, duration: float, start_time: float = 0.0) -> List[Tuple[float, float]]:
    if duration <= 0:
        return []
    kfs_sorted = sorted(keyframes)
    # Handle MKV splits where fmt.duration is end-PTS rather than segment length
    if kfs_sorted and start_time > 0 and duration > (kfs_sorted[-1] - start_time) + 60:
        end_t = duration
    else:
        end_t = start_time + duration
    kfs = [k for k in kfs_sorted if start_time <= k < end_t - 0.1]
    if not kfs:
        # Unindexed fallback: 10s chunks
        segs = []
        t = start_time
        while t < end_t - 0.05:
            nxt = min(t + TARGET_SEG_SEC, end_t)
            segs.append((round(t, 6), round(nxt, 6)))
            t = nxt
        return segs

    segs = []
    seg_start = kfs[0]
    for kf in kfs[1:]:
        if kf - seg_start >= TARGET_SEG_SEC:
            segs.append((round(seg_start, 6), round(kf, 6)))
            seg_start = kf
    if end_t - seg_start > 0.05:
        segs.append((round(seg_start, 6), round(end_t, 6)))
    return segs


def _local_part_url(local_base: str, chat_id, msg_id: int, fn: str) -> str:
    params = ["internal=1"]
    if Config.API_KEY:
        params.append(f"api_key={urllib.parse.quote(Config.API_KEY)}")
    return f"{local_base}/stream/file/{chat_id}/{msg_id}/{urllib.parse.quote(fn)}?{'&'.join(params)}"


async def get_hls_plan(chat_id, msg_ids_str: str, local_base: str) -> dict:
    chat_val = _to_int_chat(chat_id)
    cache_key = f"{chat_val}:{msg_ids_str}"
    cached = cache.cache_get("hls_plan", cache_key)
    if cached:
        return cached

    if cache_key in _plan_inflight:
        return await _plan_inflight[cache_key]

    loop = asyncio.get_running_loop()
    fut = loop.create_future()
    _plan_inflight[cache_key] = fut
    try:
        plan = await _build_hls_plan(chat_id, chat_val, msg_ids_str, cache_key, local_base)
        if not fut.done():
            fut.set_result(plan)
        return plan
    except Exception as e:
        if not fut.done():
            fut.set_exception(e)
        raise
    finally:
        _plan_inflight.pop(cache_key, None)


async def _build_hls_plan(chat_id, chat_val, msg_ids_str: str, cache_key: str, local_base: str) -> dict:

    msg_id_list = [int(x) for x in msg_ids_str.split(",") if x.strip().isdigit()]
    if not msg_id_list:
        raise HTTPException(status_code=400, detail="Invalid message IDs")

    fetched = await tg_client_manager.get_fresh_messages(msg_id_list, chat_id=chat_val)
    by_id = {m.id: m for m in fetched}

    parts_plan = []
    total_duration = 0.0
    total_size = 0

    for mid in msg_id_list:
        msg = by_id.get(mid)
        if not msg:
            raise HTTPException(status_code=404, detail=f"Message {mid} not found")
        media = msg.video or msg.document or msg.audio
        if not media:
            raise HTTPException(status_code=400, detail=f"No media in message {mid}")

        fn = get_message_filename(msg)
        url = _local_part_url(local_base, chat_id, mid, fn)
        probe = await _ffprobe_url(url)
        fmt = probe.get("format") or {}
        streams = probe.get("streams") or []

        duration = float(fmt.get("duration") or 0)
        vstream = next((s for s in streams if s.get("codec_type") == "video"), None)
        astream = next((s for s in streams if s.get("codec_type") == "audio"), None)
        start_time = float((vstream or fmt).get("start_time") or 0)
        vcodec = (vstream or {}).get("codec_name")
        acodec = (astream or {}).get("codec_name")

        reader = TelegramSeekableReader(tg_client_manager.client, msg)
        head = await reader.read_range(0, 15)
        kfs = []
        if head.startswith(b"\x1a\x45\xdf\xa3"):
            kfs = await _extract_mkv_keyframes(reader)
        elif len(head) >= 8 and head[4:8] in (b"ftyp", b"moov", b"free", b"wide"):
            kfs = await _extract_mp4_keyframes(reader, start_time=start_time)

        segments = _build_segments_from_keyframes(kfs, duration, start_time=start_time)
        audio_copy = (acodec in _TS_COPY_AUDIO_CODECS) or (acodec is None)

        parts_plan.append({
            "msg_id": mid,
            "filename": fn,
            "size": media.file_size,
            "duration": duration,
            "offset_time": total_duration,
            "vcodec": vcodec,
            "acodec": acodec,
            "audio_copy": audio_copy,
            "indexed": bool(kfs),
            "segments": segments,
        })
        total_duration += duration
        total_size += media.file_size

    if total_duration <= 0 or not any(p["segments"] for p in parts_plan):
        raise HTTPException(status_code=502, detail="Unable to probe video duration for HLS stitching")

    plan = {
        "chat_id": str(chat_id),
        "msg_ids": msg_ids_str,
        "parts": parts_plan,
        "total_duration": round(total_duration, 6),
        "total_size": total_size,
    }
    logger.info(
        f"Built HLS plan for {cache_key}: {len(parts_plan)} parts, "
        f"total={total_duration:.1f}s, segs={sum(len(p['segments']) for p in parts_plan)}"
    )
    cache.cache_set("hls_plan", cache_key, plan, ttl=7 * 86400)
    return plan


# ---------------------------------------------------------------------------
# Segment extraction + bounded LRU cache + next-segment prefetch
# ---------------------------------------------------------------------------

def _cache_put_segment(key: tuple, data: bytes):
    global _seg_cache_bytes
    if not data or len(data) > _MAX_SEG_CACHE_BYTES:
        return
    if key in _seg_cache:
        _seg_cache_bytes -= len(_seg_cache.pop(key))
    _seg_cache[key] = data
    _seg_cache_bytes += len(data)
    while len(_seg_cache) > _MAX_SEG_CACHE_ITEMS or _seg_cache_bytes > _MAX_SEG_CACHE_BYTES:
        _, old = _seg_cache.popitem(last=False)
        _seg_cache_bytes -= len(old)


async def _produce_segment(plan: dict, p_idx: int, s_idx: int, local_base: str) -> bytes:
    key = (plan["chat_id"], plan["msg_ids"], p_idx, s_idx)
    if key in _seg_cache:
        _seg_cache.move_to_end(key)
        return _seg_cache[key]

    if key in _inflight:
        return await _inflight[key]

    loop = asyncio.get_running_loop()
    fut = loop.create_future()
    _inflight[key] = fut

    try:
        part = plan["parts"][p_idx]
        t_start, t_end = part["segments"][s_idx]
        is_last = s_idx == len(part["segments"]) - 1
        part_url = _local_part_url(local_base, plan["chat_id"], part["msg_id"], part["filename"])

        cmd = ["ffmpeg", "-v", "error", "-threads", "1"]
        if s_idx > 0 or t_start > 0.25:
            cmd.extend(["-ss", f"{t_start:.6f}"])
        if not is_last:
            cmd.extend(["-to", f"{max(t_start + 0.1, t_end - 0.001):.6f}"])
        cmd.extend(["-i", part_url, "-map", "0:V:0", "-map", "0:a:0?", "-c:v", "copy"])
        if part.get("audio_copy", True):
            cmd.extend(["-c:a", "copy"])
        else:
            cmd.extend(["-c:a", "aac", "-ac", "2", "-b:a", "192k"])
        cmd.extend(["-copyts", "-avoid_negative_ts", "disabled", "-f", "mpegts", "pipe:1"])

        async with _ffmpeg_sem:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=_subprocess_env(),
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=120)

        if proc.returncode != 0 or not stdout:
            err_msg = stderr.decode("utf-8", errors="ignore").strip()
            logger.error(f"ffmpeg segment {p_idx}/{s_idx} failed: {err_msg}")
            raise HTTPException(status_code=500, detail="Failed generating HLS segment")

        _cache_put_segment(key, stdout)
        if not fut.done():
            fut.set_result(stdout)
        return stdout
    except Exception as e:
        if not fut.done():
            fut.set_exception(e)
        raise
    finally:
        _inflight.pop(key, None)


def _schedule_prefetch(plan: dict, p_idx: int, s_idx: int, local_base: str):
    nxt_p, nxt_s = p_idx, s_idx + 1
    if nxt_s >= len(plan["parts"][p_idx]["segments"]):
        nxt_p = p_idx + 1
        nxt_s = 0
    if nxt_p >= len(plan["parts"]):
        return
    key = (plan["chat_id"], plan["msg_ids"], nxt_p, nxt_s)
    if key in _seg_cache or key in _inflight:
        return

    async def _run():
        try:
            await _produce_segment(plan, nxt_p, nxt_s, local_base)
        except Exception:
            pass

    task = asyncio.create_task(_run())
    _prefetch_tasks.add(task)
    task.add_done_callback(_prefetch_tasks.discard)


def _local_base_from_request(request: Request) -> str:
    server = request.scope.get("server")
    port = server[1] if server and len(server) > 1 and server[1] else Config.PORT
    return f"http://127.0.0.1:{port}"


@router.get("/stream/hls/{chat_id}/{message_ids}/playlist.m3u8")
async def hls_playlist(chat_id: str, message_ids: str, request: Request, api_key: str = ""):
    actual_key = _check_api_key(request, api_key)
    if not is_available():
        raise HTTPException(status_code=501, detail="ffmpeg is not available for HLS stitching")

    local_base = _local_base_from_request(request)
    plan = await get_hls_plan(chat_id, message_ids, local_base)

    qs_parts = []
    if actual_key:
        qs_parts.append(f"api_key={urllib.parse.quote(actual_key)}")
    kind = request.query_params.get("type", "")
    if kind in ("movie", "series"):
        qs_parts.append(f"type={kind}")
    qs = ("?" + "&".join(qs_parts)) if qs_parts else ""

    max_dur = 10
    for p in plan["parts"]:
        for t0, t1 in p["segments"]:
            max_dur = max(max_dur, math.ceil(t1 - t0))

    lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:3",
        f"#EXT-X-TARGETDURATION:{max_dur}",
        "#EXT-X-MEDIA-SEQUENCE:0",
        "#EXT-X-PLAYLIST-TYPE:VOD",
    ]
    for p_idx, part in enumerate(plan["parts"]):
        if p_idx > 0:
            lines.append("#EXT-X-DISCONTINUITY")
        for s_idx, (t0, t1) in enumerate(part["segments"]):
            lines.append(f"#EXTINF:{max(0.001, t1 - t0):.6f},")
            lines.append(f"seg/{p_idx}/{s_idx}.ts{qs}")
    lines.append("#EXT-X-ENDLIST")

    return Response(
        content="\n".join(lines) + "\n",
        media_type="application/vnd.apple.mpegurl",
        headers={
            "Access-Control-Allow-Origin": "*",
            "Cache-Control": "no-cache",
        },
    )


@router.get("/stream/hls/{chat_id}/{message_ids}/seg/{part_idx}/{seg_idx}.ts")
async def hls_segment(
    chat_id: str,
    message_ids: str,
    part_idx: int,
    seg_idx: int,
    request: Request,
    api_key: str = "",
):
    _check_api_key(request, api_key)
    if not is_available():
        raise HTTPException(status_code=501, detail="ffmpeg is not available")

    local_base = _local_base_from_request(request)
    plan = await get_hls_plan(chat_id, message_ids, local_base)

    if part_idx < 0 or part_idx >= len(plan["parts"]):
        raise HTTPException(status_code=404, detail="Invalid part index")
    part = plan["parts"][part_idx]
    if seg_idx < 0 or seg_idx >= len(part["segments"]):
        raise HTTPException(status_code=404, detail="Invalid segment index")

    from streaming import record_play
    t0, _ = part["segments"][seg_idx]
    elapsed = part["offset_time"] + t0
    total_dur = plan["total_duration"] or 1.0
    virtual_pos = int((elapsed / total_dur) * plan["total_size"])
    chat_val = _to_int_chat(chat_id)
    record_play(
        request,
        f"hls:{chat_val}:{message_ids}",
        f"tgfile_split_{chat_val}_{message_ids}",
        plan["parts"][0]["filename"],
        plan["total_size"],
        virtual_pos,
        chat_val,
        plan["parts"][0]["msg_id"],
    )

    data = await _produce_segment(plan, part_idx, seg_idx, local_base)
    _schedule_prefetch(plan, part_idx, seg_idx, local_base)

    return Response(
        content=data,
        media_type="video/mp2t",
        headers={
            "Content-Length": str(len(data)),
            "Access-Control-Allow-Origin": "*",
            "Cache-Control": "no-cache",
        },
    )
