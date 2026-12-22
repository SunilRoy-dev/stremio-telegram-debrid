import asyncio
import atexit
import hmac
import json
import logging
import math
import os
import re
import shutil
import struct
import tempfile
import time
import urllib.parse
from collections import OrderedDict, deque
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
_PLAN_VERSION = 2
_MAX_SEG_CACHE_BYTES = 32 * 1024 * 1024
_MAX_SEG_CACHE_ITEMS = 4
_MAX_SESSIONS = 2
_MAX_SESSION_AHEAD_SEGS = 4
_MAX_SESSION_DISK_BYTES = 64 * 1024 * 1024
_SESSION_IDLE_TTL_S = 30.0
_UNINDEXED_SCAN_MAX_BYTES = 64 * 1024 * 1024
_TS_COPY_AUDIO_CODECS = {"aac", "ac3", "eac3", "mp3", "mp2"}
_TARGET_AAC_AR = 48000
_TARGET_AAC_AC = 2
_TARGET_AAC_BITRATE = "192k"

_seg_cache: OrderedDict = OrderedDict()
_seg_cache_bytes = 0
_inflight: dict = {}
_plan_inflight: dict = {}
_ffmpeg_sem = asyncio.Semaphore(1)
_prefetch_tasks = set()
_active_prefetch_task: Optional[asyncio.Task] = None
_sessions: OrderedDict = OrderedDict()
_sessions_lock: Optional[asyncio.Lock] = None
_reaper_task: Optional[asyncio.Task] = None
_temp_dirs_created = set()
_active_procs = set()


def _cleanup_on_exit():
    for proc in list(_active_procs):
        try:
            if proc.returncode is None:
                proc.kill()
        except Exception:
            pass
    for tdir in list(_temp_dirs_created):
        try:
            shutil.rmtree(tdir, ignore_errors=True)
        except Exception:
            pass


atexit.register(_cleanup_on_exit)


def _get_sessions_lock() -> asyncio.Lock:
    global _sessions_lock
    # Recreate safely if event loop changed across tests/restarts
    loop = asyncio.get_running_loop()
    if _sessions_lock is None or getattr(_sessions_lock, "_hls_loop", None) is not loop:
        _sessions_lock = asyncio.Lock()
        _sessions_lock._hls_loop = loop
    return _sessions_lock


def _get_ffmpeg_sem() -> asyncio.Semaphore:
    global _ffmpeg_sem
    loop = asyncio.get_running_loop()
    if _ffmpeg_sem is None or getattr(_ffmpeg_sem, "_hls_loop", None) is not loop:
        _ffmpeg_sem = asyncio.Semaphore(1)
        _ffmpeg_sem._hls_loop = loop
    return _ffmpeg_sem


def is_available() -> bool:
    return bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def _to_int_chat(chat_id):
    try:
        return int(chat_id)
    except (ValueError, TypeError):
        return chat_id


def _check_api_key(request: Request, api_key: str = "") -> str:
    actual_key = api_key or request.query_params.get("api_key", "")
    if Config.API_KEY and not hmac.compare_digest(actual_key.encode("utf-8"), Config.API_KEY.encode("utf-8")):
        raise HTTPException(status_code=403, detail="Unauthorized")
    return actual_key


def _consume_future_exception(fut: asyncio.Future):
    """Prevent 'Future exception was never retrieved' warnings on unawaited shared futures."""
    if not fut.cancelled():
        try:
            fut.exception()
        except Exception:
            pass


def _raise_tg_error(exc: Exception):
    from streaming import _raise_if_tg_unavailable
    _raise_if_tg_unavailable(exc)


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


def _parse_mp4_mvhd_timescale(moov: bytes) -> Optional[int]:
    for btype, s, e in _iter_mp4_boxes(moov):
        if btype == b"mvhd" and e - s >= 20:
            ver = moov[s]
            if ver == 0:
                ts = struct.unpack(">I", moov[s + 12:s + 16])[0]
                return ts or None
            if ver == 1 and e - s >= 24:
                ts = struct.unpack(">I", moov[s + 20:s + 24])[0]
                return ts or None
    return None


def _parse_moov_keyframes(moov: bytes, start_time: float = 0.0) -> list:
    movie_timescale = _parse_mp4_mvhd_timescale(moov)

    for btype, s, e in _iter_mp4_boxes(moov):
        if btype != b"trak":
            continue
        handler = None
        timescale = None
        stts_entries = []
        ctts_entries = []
        ctts_version = 0
        stss_set = None
        edit_entries = []

        for ttype, ts, te in _iter_mp4_boxes(moov, s, e):
            if ttype == b"edts":
                for etype, es, ee in _iter_mp4_boxes(moov, ts, te):
                    if etype == b"elst" and ee - es >= 8:
                        ver = moov[es]
                        cnt = struct.unpack(">I", moov[es + 4:es + 8])[0]
                        off = es + 8
                        for _ in range(cnt):
                            if ver == 0 and off + 12 <= ee:
                                seg_dur, med_time = struct.unpack(">Ii", moov[off:off + 8])
                                edit_entries.append((seg_dur, med_time))
                                off += 12
                            elif ver == 1 and off + 20 <= ee:
                                seg_dur, med_time = struct.unpack(">Qq", moov[off:off + 16])
                                edit_entries.append((seg_dur, med_time))
                                off += 20
                            else:
                                break
            elif ttype != b"mdia":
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
                            elif stype == b"ctts" and se - ss >= 8:
                                ctts_version = moov[ss]
                                cnt = struct.unpack(">I", moov[ss + 4:ss + 8])[0]
                                off = ss + 8
                                fmt_str = ">Ii" if ctts_version == 1 else ">II"
                                for _ in range(cnt):
                                    if off + 8 > se:
                                        break
                                    cc, co = struct.unpack(fmt_str, moov[off:off + 8])
                                    ctts_entries.append((cc, co))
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

            # Apply edit-list delay and media_time offset so keyframes are true PTS.
            edit_delay_sec = 0.0
            edit_media_time = 0
            for seg_dur, med_time in edit_entries:
                if med_time == -1:
                    if movie_timescale:
                        edit_delay_sec += seg_dur / movie_timescale
                else:
                    edit_media_time = med_time
                    break

            ctts_idx = 0
            ctts_rem = ctts_entries[0][0] if ctts_entries else 0
            ctts_off = ctts_entries[0][1] if ctts_entries else 0

            kfs = []
            sample_idx = 1
            dts = 0
            for sc, sd in stts_entries:
                for _ in range(sc):
                    if ctts_entries:
                        if ctts_rem == 0:
                            ctts_idx += 1
                            if ctts_idx < len(ctts_entries):
                                ctts_rem, ctts_off = ctts_entries[ctts_idx]
                            else:
                                ctts_off = 0
                        cur_cto = ctts_off
                        if ctts_rem > 0:
                            ctts_rem -= 1
                    else:
                        cur_cto = 0

                    if sample_idx in stss_set:
                        pts = dts + cur_cto - edit_media_time
                        t_sec = pts / timescale + edit_delay_sec + start_time
                        if t_sec >= start_time - 0.5:
                            kfs.append(round(max(start_time, t_sec), 6))
                    dts += sd
                    sample_idx += 1
            return sorted(set(kfs))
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
    return sorted(set(kfs))


async def _extract_mkv_info(reader: TelegramSeekableReader) -> Tuple[list, int]:
    """Return (video_keyframe_times, timecode_scale_ns) reading only MKV headers and Cues."""
    total = reader.total_size
    head = await reader.read_range(0, min(262143, total - 1))
    if not head.startswith(b"\x1a\x45\xdf\xa3"):
        return [], 1_000_000

    eid, pos = _read_ebml_id(head, 0)
    esize, pos = _read_ebml_size(head, pos)
    if eid != 0x1A45DFA3 or esize is None:
        return [], 1_000_000
    pos += esize

    seid, pos = _read_ebml_id(head, pos)
    _, pos = _read_ebml_size(head, pos)
    if seid != 0x18538067:
        return [], 1_000_000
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
            if ieid == 0x2AD7B1 and 0 < iesize <= 8:
                val = int.from_bytes(buf[p:p + iesize], "big")
                if val > 0:
                    timecode_scale = val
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
        if ceid is None or p >= len(head):
            break
        if ceid == 0x1F43B675:  # Cluster reached
            break
        if cesize is None or p + cesize > len(head):
            break
        if ceid == 0x114D9B74:
            parse_seekhead(head[p:p + cesize])
        elif ceid == 0x1549A966:
            parse_info(head[p:p + cesize])
        elif ceid == 0x1654AE6B:
            parse_tracks(head[p:p + cesize])
        elif ceid == 0x1C53BB6B:
            cues_bytes = head[p:p + cesize]
        p += cesize

    if 0x1549A966 in seek_targets and timecode_scale == 1_000_000:
        off = seg_data_start + seek_targets[0x1549A966]
        raw = await reader.read_range(off, min(off + 131071, total - 1))
        ieid, ip = _read_ebml_id(raw, 0)
        iesize, ip = _read_ebml_size(raw, ip)
        if ieid == 0x1549A966:
            end_ip = min(len(raw), ip + iesize) if iesize else len(raw)
            parse_info(raw[ip:end_ip])

    if 0x1654AE6B in seek_targets and video_track is None:
        off = seg_data_start + seek_targets[0x1654AE6B]
        raw = await reader.read_range(off, min(off + 524287, total - 1))
        teid, tp = _read_ebml_id(raw, 0)
        tesize, tp = _read_ebml_size(raw, tp)
        if teid == 0x1654AE6B:
            end_tp = min(len(raw), tp + tesize) if tesize else len(raw)
            parse_tracks(raw[tp:end_tp])

    if cues_bytes is None and 0x1C53BB6B in seek_targets:
        off = seg_data_start + seek_targets[0x1C53BB6B]
        hdr = await reader.read_range(off, min(off + 15, total - 1))
        ceid, cp = _read_ebml_id(hdr, 0)
        cesize, cp = _read_ebml_size(hdr, cp)
        if ceid == 0x1C53BB6B and cesize and cesize <= 16 * 1024 * 1024:
            cues_bytes = await reader.read_range(off + cp, min(off + cp + cesize - 1, total - 1))

    if cues_bytes is None:
        # Fallback: scan last 1 MB for a validated Cues element (must start with CuePoint 0xBB)
        tail_start = max(0, total - 1024 * 1024)
        tail = await reader.read_range(tail_start, total - 1)
        search_from = 0
        while True:
            idx = tail.find(b"\x1c\x53\xbb\x6b", search_from)
            if idx == -1:
                break
            search_from = idx + 4
            ceid, cp = _read_ebml_id(tail, idx)
            cesize, cp = _read_ebml_size(tail, cp)
            if ceid == 0x1C53BB6B and cesize and 4 <= cesize <= 16 * 1024 * 1024:
                abs_start = tail_start + cp
                if abs_start + cesize <= total:
                    candidate = await reader.read_range(abs_start, abs_start + cesize - 1)
                    if candidate and candidate[0] == 0xBB:
                        cues_bytes = candidate
                        break

    if not cues_bytes:
        return [], timecode_scale
    return _parse_mkv_cues_bytes(cues_bytes, timecode_scale, video_track), timecode_scale


async def _extract_mkv_keyframes(reader: TelegramSeekableReader) -> list:
    kfs, _ = await _extract_mkv_info(reader)
    return kfs


async def _probe_mkv_tail_duration(reader: TelegramSeekableReader, timecode_scale: int, start_time: float) -> float:
    """Estimate duration of an unindexed/piped MKV by reading only the last 512 KB for Cluster Timecodes."""
    total = reader.total_size
    if total <= 0:
        return 0.0
    tail_start = max(0, total - 512 * 1024)
    tail = await reader.read_range(tail_start, total - 1)
    if not tail:
        return 0.0

    cluster_ts = []
    pos = 0
    max_ts_sec = 86400.0 * 7
    while True:
        idx = tail.find(b"\x1f\x43\xb6\x75", pos)
        if idx == -1:
            break
        pos = idx + 4
        cid, p = _read_ebml_id(tail, idx)
        csize, p = _read_ebml_size(tail, p)
        if cid != 0x1F43B675 or p >= len(tail):
            continue
        if csize is not None and (csize < 4 or csize > total):
            continue
        eid, p2 = _read_ebml_id(tail, p)
        esize, p2 = _read_ebml_size(tail, p2)
        if eid == 0xE7 and esize is not None and 1 <= esize <= 8 and p2 + esize <= len(tail):
            val_sec = int.from_bytes(tail[p2:p2 + esize], "big") * timecode_scale / 1_000_000_000.0
            if start_time <= val_sec <= start_time + max_ts_sec:
                cluster_ts.append(val_sec)

    if not cluster_ts:
        return 0.0
    cluster_ts = sorted(set(cluster_ts))
    tail_gap = 2.0
    if len(cluster_ts) >= 2:
        diffs = [b - a for a, b in zip(cluster_ts, cluster_ts[1:]) if 0.2 <= (b - a) <= 30.0]
        if diffs:
            tail_gap = diffs[-1]
    return max(0.0, (cluster_ts[-1] + tail_gap) - start_time)


# ---------------------------------------------------------------------------
# Probe & HLS VOD segment planning
# ---------------------------------------------------------------------------

def _subprocess_env() -> dict:
    env = dict(os.environ)
    env["no_proxy"] = "127.0.0.1,localhost"
    env["NO_PROXY"] = "127.0.0.1,localhost"
    return env


async def _kill_and_reap(proc: Optional[asyncio.subprocess.Process]):
    if proc is None:
        return
    try:
        if proc.returncode is None:
            proc.kill()
    except ProcessLookupError:
        pass
    except Exception:
        pass
    try:
        await asyncio.wait_for(proc.wait(), timeout=5.0)
    except Exception:
        pass
    _active_procs.discard(proc)


async def _run_ffprobe_json(args: list, timeout: float = 45.0) -> dict:
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=_subprocess_env(),
        )
        _active_procs.add(proc)
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        if proc.returncode != 0 or not stdout:
            err = (stderr or b"").decode("utf-8", errors="ignore").strip()[:300]
            if err:
                logger.warning(f"ffprobe failed (rc={proc.returncode}): {err}")
            return {}
        return json.loads(stdout.decode("utf-8", errors="ignore"))
    except (asyncio.TimeoutError, asyncio.CancelledError):
        await _kill_and_reap(proc)
        raise
    except Exception as e:
        await _kill_and_reap(proc)
        logger.warning(f"ffprobe error: {e}")
        return {}
    finally:
        if proc is not None:
            _active_procs.discard(proc)


async def _ffprobe_url(url: str) -> dict:
    return await _run_ffprobe_json([
        "ffprobe",
        "-v", "error",
        "-rw_timeout", "15000000",
        "-print_format", "json",
        "-show_format",
        "-show_streams",
        url,
    ], timeout=45.0)


async def _ffprobe_keyframes_url(url: str) -> Tuple[list, float]:
    """Scan keyframe PTS timestamps for small unindexed files (<= 64 MB)."""
    data = await _run_ffprobe_json([
        "ffprobe",
        "-v", "error",
        "-rw_timeout", "15000000",
        "-print_format", "json",
        "-select_streams", "v:0",
        "-show_entries", "packet=pts_time,dts_time,duration_time,flags",
        url,
    ], timeout=45.0)
    kfs = []
    max_end = 0.0
    for pkt in data.get("packets") or []:
        t_raw = pkt.get("pts_time") if pkt.get("pts_time") is not None else pkt.get("dts_time")
        if t_raw is None:
            continue
        try:
            t = float(t_raw)
            dur = float(pkt.get("duration_time") or 0.0)
        except (TypeError, ValueError):
            continue
        if t + dur > max_end:
            max_end = t + dur
        if "K" in (pkt.get("flags") or ""):
            kfs.append(round(t, 6))
    return sorted(set(kfs)), max_end


def _parse_duration_tag(tags: dict) -> float:
    if not isinstance(tags, dict):
        return 0.0
    for key, val in tags.items():
        if key.upper() == "DURATION" or key.upper().startswith("DURATION-"):
            m = re.match(r"^\s*(\d+):(\d+):(\d+(?:\.\d+)?)\s*$", str(val))
            if m:
                h, mi, s = int(m.group(1)), int(m.group(2)), float(m.group(3))
                return h * 3600.0 + mi * 60.0 + s
    return 0.0


def _resolve_part_timing(
    fmt: dict,
    vstream: Optional[dict],
    astream: Optional[dict],
    kfs: list,
    file_size: int,
    scan_end_t: float = 0.0,
    tail_dur: float = 0.0,
    is_mkv: bool = False,
) -> Tuple[float, float, float]:
    """
    Return (fmt_start, ref_start, true_part_duration).
    Handles Matroska splits where fmt.duration is end-PTS instead of segment length,
    and unindexed/piped files missing header Duration.
    """
    try:
        fmt_start = float(fmt.get("start_time") or 0.0)
    except (TypeError, ValueError):
        fmt_start = 0.0
    try:
        v_start = float((vstream or {}).get("start_time") or fmt_start)
    except (TypeError, ValueError):
        v_start = fmt_start
    ref_start = v_start if vstream and vstream.get("start_time") is not None else fmt_start

    raw_dur = 0.0
    # Prefer video stream duration so trailing audio overhang doesn't inflate video #EXTINF.
    for candidate in (
        (vstream or {}).get("duration"),
        fmt.get("duration"),
        (astream or {}).get("duration"),
    ):
        if candidate is not None:
            try:
                val = float(candidate)
                if val > 0:
                    raw_dur = val
                    break
            except (TypeError, ValueError):
                pass

    if raw_dur <= 0:
        for tsrc in ((vstream or {}).get("tags"), fmt.get("tags"), (astream or {}).get("tags")):
            val = _parse_duration_tag(tsrc or {})
            if val > 0:
                raw_dur = val
                break

    if scan_end_t > ref_start:
        return fmt_start, ref_start, round(scan_end_t - ref_start, 6)

    if raw_dur <= 0 and tail_dur > 0:
        return fmt_start, ref_start, round(tail_dur, 6)

    if raw_dur <= 0 and file_size > 0:
        try:
            br = float(fmt.get("bit_rate") or 0.0)
            if br > 0:
                raw_dur = (file_size * 8.0) / br
        except (TypeError, ValueError):
            pass

    if raw_dur <= 0:
        return fmt_start, ref_start, 0.0

    # Detect split MKVs where fmt.duration reports end-PTS rather than segment length.
    # Never apply to MPEG-TS, which naturally starts at ~1.4-1.5s while duration is relative.
    if is_mkv and ref_start > 1.0:
        if kfs:
            max_kf = max(kfs)
            if abs(raw_dur - max_kf) < abs((ref_start + raw_dur) - max_kf):
                return fmt_start, ref_start, round(max(0.0, raw_dur - ref_start), 6)
        elif tail_dur > 0 and raw_dur > tail_dur + ref_start * 0.5:
            return fmt_start, ref_start, round(max(0.0, raw_dur - ref_start), 6)

    return fmt_start, ref_start, round(raw_dur, 6)


def _build_segments_from_keyframes(
    keyframes: list,
    duration: float,
    start_time: float = 0.0,
) -> List[Tuple[float, float]]:
    """
    Mirror ffmpeg's '-f hls -hls_time TARGET_SEG_SEC' cumulative target splitting rule
    so playlist #EXTINF durations match produced segment boundaries closely.
    """
    if duration <= 0:
        return []
    end_t = start_time + duration
    kfs = sorted({k for k in keyframes if start_time - 0.5 <= k < end_t - 0.05})
    if not kfs:
        segs = []
        t = start_time
        while t < end_t - 0.05:
            nxt = min(t + TARGET_SEG_SEC, end_t)
            segs.append((round(t, 6), round(nxt, 6)))
            t = nxt
        return segs

    segs = []
    # Anchor segment 0 at the stream start_time so opening audio isn't clipped.
    seg_start = start_time
    for kf in kfs:
        if kf <= seg_start + 0.1:
            continue
        target = start_time + (len(segs) + 1) * TARGET_SEG_SEC
        if kf >= target - 0.001:
            segs.append((round(seg_start, 6), round(kf, 6)))
            seg_start = kf
    if end_t - seg_start > 0.05:
        segs.append((round(seg_start, 6), round(end_t, 6)))
    return segs


def _select_audio_stream(astreams: list, preferred_lang: Optional[str]) -> Tuple[Optional[dict], Optional[int]]:
    if not astreams:
        return None, None
    if preferred_lang:
        for idx, s in enumerate(astreams):
            lang = ((s.get("tags") or {}).get("language") or "").strip().lower()
            if lang == preferred_lang:
                return s, idx
    for idx, s in enumerate(astreams):
        if (s.get("disposition") or {}).get("default"):
            return s, idx
    return astreams[0], 0


def _local_part_url(local_base: str, chat_id, msg_id: int, fn: str) -> str:
    params = ["internal=1"]
    if Config.API_KEY:
        params.append(f"api_key={urllib.parse.quote(Config.API_KEY, safe='')}")
    return f"{local_base}/stream/file/{chat_id}/{msg_id}/{urllib.parse.quote(fn, safe='')}?{'&'.join(params)}"


def _canonical_msg_ids(msg_ids_str: str) -> str:
    return ",".join(str(int(x)) for x in msg_ids_str.split(",") if x.strip().isdigit())


def _plan_matches_live_cache(chat_val, plan: dict) -> bool:
    """Zero-RPC check: invalidate cached hls_plan if _live_msg_cache holds edited/replaced media."""
    live = getattr(tg_client_manager, "_live_msg_cache", None)
    if not isinstance(live, dict):
        return True
    for part in plan.get("parts") or []:
        mid = part.get("msg_id")
        entry = live.get(f"{chat_val}:{mid}")
        if not entry or not isinstance(entry, tuple) or len(entry) < 2:
            continue
        msg = entry[1]
        media = getattr(msg, "video", None) or getattr(msg, "document", None) or getattr(msg, "audio", None)
        if not media:
            continue
        cur_size = max(0, int(getattr(media, "file_size", 0) or 0))
        cur_uid = getattr(media, "file_unique_id", None) or ""
        if cur_size != int(part.get("size") or 0):
            return False
        cached_uid = part.get("file_uid") or ""
        if cached_uid and cur_uid and cached_uid != cur_uid:
            return False
    return True


def _drop_plan_caches(chat_id, msg_ids_str: str) -> None:
    global _seg_cache_bytes
    chat_str = str(chat_id)
    for k in list(_seg_cache.keys()):
        if len(k) >= 2 and k[0] == chat_str and k[1] == msg_ids_str:
            _seg_cache_bytes -= len(_seg_cache.pop(k))
    for skey in list(_sessions.keys()):
        if len(skey) >= 2 and skey[0] == chat_str and skey[1] == msg_ids_str:
            sess = _sessions.pop(skey, None)
            if sess is not None and not sess.closed:
                try:
                    asyncio.get_running_loop().create_task(sess.close())
                except RuntimeError:
                    pass
    if hasattr(cache, "cache_delete"):
        try:
            cache.cache_delete("hls_plan", f"{_to_int_chat(chat_id)}:{msg_ids_str}")
        except Exception:
            pass


def _like_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def invalidate_message_caches(chat_id, msg_id: int) -> None:
    """Drop cached HLS plans, segments, and active sessions referencing an edited/deleted message."""
    global _seg_cache_bytes
    chat_val = _to_int_chat(chat_id)
    chat_keys = {str(chat_id), str(chat_val)}
    target = str(msg_id)

    for k in list(_seg_cache.keys()):
        if len(k) >= 2 and k[0] in chat_keys and target in k[1].split(","):
            _seg_cache_bytes -= len(_seg_cache.pop(k))
    for skey in list(_sessions.keys()):
        if len(skey) >= 2 and skey[0] in chat_keys and target in skey[1].split(","):
            sess = _sessions.pop(skey, None)
            if sess is not None and not sess.closed:
                try:
                    asyncio.get_running_loop().create_task(sess.close())
                except RuntimeError:
                    pass

    conn = getattr(cache, "conn", None)
    db_lock = getattr(cache, "_db_lock", None)
    if conn is not None and db_lock is not None:
        try:
            with db_lock:
                to_delete = []
                for ck in chat_keys:
                    prefix = f"{_like_escape(ck)}:%"
                    rows = conn.execute(
                        "SELECT key FROM kv_cache WHERE ns='hls_plan' AND key LIKE ? ESCAPE '\\'",
                        (prefix,),
                    ).fetchall()
                    for (key,) in rows:
                        if ":" not in key:
                            continue
                        ids_part = key.split(":", 1)[1]
                        if target in [x.strip() for x in ids_part.split(",")]:
                            to_delete.append((key,))
                if to_delete:
                    conn.executemany(
                        "DELETE FROM kv_cache WHERE ns='hls_plan' AND key=?",
                        to_delete,
                    )
                    conn.commit()
        except Exception as e:
            logger.debug(f"Failed deleting stale hls_plan entries for {chat_val}:{msg_id}: {e}")


async def get_hls_plan(chat_id, msg_ids_str: str, local_base: str) -> dict:
    chat_val = _to_int_chat(chat_id)
    canonical_ids = _canonical_msg_ids(msg_ids_str) or msg_ids_str
    cache_key = f"{chat_val}:{canonical_ids}"
    cached = cache.cache_get("hls_plan", cache_key)
    if cached and cached.get("version") == _PLAN_VERSION:
        if _plan_matches_live_cache(chat_val, cached):
            return cached
        _drop_plan_caches(chat_id, canonical_ids)

    if cache_key in _plan_inflight:
        return await _plan_inflight[cache_key]

    loop = asyncio.get_running_loop()
    fut = loop.create_future()
    fut.add_done_callback(_consume_future_exception)
    _plan_inflight[cache_key] = fut
    try:
        plan = await _build_hls_plan(chat_id, chat_val, canonical_ids, cache_key, local_base)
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

    try:
        fetched = await tg_client_manager.get_fresh_messages(msg_id_list, chat_id=chat_val)
    except HTTPException:
        raise
    except Exception as e:
        _raise_tg_error(e)
        raise

    by_id = {m.id: m for m in fetched}

    parts_plan = []
    audio_sigs = []
    preferred_lang = None
    total_duration = 0.0
    total_size = 0

    for mid in msg_id_list:
        msg = by_id.get(mid)
        if not msg:
            raise HTTPException(status_code=404, detail=f"Message {mid} not found")
        media = msg.video or msg.document or msg.audio
        if not media:
            raise HTTPException(status_code=400, detail=f"No media in message {mid}")

        file_size = max(0, int(getattr(media, "file_size", 0) or 0))
        fn = get_message_filename(msg)
        url = _local_part_url(local_base, chat_id, mid, fn)
        probe = await _ffprobe_url(url)
        fmt = probe.get("format") or {}
        streams = probe.get("streams") or []

        vstream = next((s for s in streams if s.get("codec_type") == "video"), None)
        astreams = [s for s in streams if s.get("codec_type") == "audio"]
        astream, audio_map_idx = _select_audio_stream(astreams, preferred_lang)
        if preferred_lang is None and astream is not None:
            lang = ((astream.get("tags") or {}).get("language") or "").strip().lower()
            if lang and lang != "und":
                preferred_lang = lang

        vcodec = (vstream or {}).get("codec_name")
        acodec = (astream or {}).get("codec_name")
        try:
            sample_rate = int((astream or {}).get("sample_rate") or 0) or None
        except (TypeError, ValueError):
            sample_rate = None
        try:
            channels = int((astream or {}).get("channels") or 0) or None
        except (TypeError, ValueError):
            channels = None

        try:
            initial_start = float((vstream or fmt).get("start_time") or 0.0)
        except (TypeError, ValueError):
            initial_start = 0.0

        reader = TelegramSeekableReader(tg_client_manager.client, msg)
        head = await reader.read_range(0, 15)
        kfs = []
        timecode_scale = 1_000_000
        is_mkv = head.startswith(b"\x1a\x45\xdf\xa3")
        is_mp4 = len(head) >= 8 and head[4:8] in (b"ftyp", b"moov", b"free", b"wide")
        is_ts = fn.lower().endswith(".ts") or (len(head) >= 1 and head[0] == 0x47)

        if is_mkv:
            kfs, timecode_scale = await _extract_mkv_info(reader)
        elif is_mp4:
            kfs = await _extract_mp4_keyframes(reader, start_time=initial_start)

        scan_end_t = 0.0
        tail_dur = 0.0
        if not kfs and 0 < file_size <= _UNINDEXED_SCAN_MAX_BYTES:
            scan_kfs, scan_end_t = await _ffprobe_keyframes_url(url)
            if scan_kfs:
                kfs = scan_kfs

        fmt_start, ref_start, duration = _resolve_part_timing(
            fmt, vstream, astream, kfs, file_size, scan_end_t=scan_end_t, tail_dur=0.0, is_mkv=is_mkv
        )
        if duration <= 0 and is_mkv:
            tail_dur = await _probe_mkv_tail_duration(reader, timecode_scale, ref_start)
            fmt_start, ref_start, duration = _resolve_part_timing(
                fmt, vstream, astream, kfs, file_size, scan_end_t=scan_end_t, tail_dur=tail_dur, is_mkv=is_mkv
            )

        segments = _build_segments_from_keyframes(kfs, duration, start_time=ref_start)
        audio_sigs.append((acodec, sample_rate, channels) if astream else None)

        parts_plan.append({
            "msg_id": mid,
            "filename": fn,
            "size": file_size,
            "file_uid": getattr(media, "file_unique_id", None) or "",
            "duration": duration,
            "offset_time": round(total_duration, 6),
            "start_time": ref_start,
            "fmt_start": fmt_start,
            "vcodec": vcodec,
            "acodec": acodec,
            "sample_rate": sample_rate,
            "channels": channels,
            "audio_map_idx": audio_map_idx,
            "audio_copy": True,  # finalized uniformly across all parts below
            "is_ts": is_ts,
            "indexed": bool(kfs),
            "segments": segments,
        })
        total_duration += duration
        total_size += file_size

    if total_duration <= 0 or not any(p["segments"] for p in parts_plan):
        raise HTTPException(status_code=502, detail="Unable to probe video duration for HLS stitching")

    # Unify audio policy across all parts so EXT-X-DISCONTINUITY never changes codec/rate/channels.
    non_null_sigs = [s for s in audio_sigs if s is not None]
    if not non_null_sigs:
        unified_audio_copy = True
    elif len(non_null_sigs) != len(audio_sigs):
        unified_audio_copy = False
    else:
        first_sig = non_null_sigs[0]
        unified_audio_copy = (
            first_sig[0] in _TS_COPY_AUDIO_CODECS
            and all(s == first_sig for s in non_null_sigs)
        )

    for p in parts_plan:
        p["audio_copy"] = unified_audio_copy
        p["target_ac"] = None if unified_audio_copy else _TARGET_AAC_AC
        p["target_ar"] = None if unified_audio_copy else _TARGET_AAC_AR

    plan = {
        "version": _PLAN_VERSION,
        "chat_id": str(chat_id),
        "msg_ids": msg_ids_str,
        "parts": parts_plan,
        "total_duration": round(total_duration, 6),
        "total_size": total_size,
        "audio_copy": unified_audio_copy,
    }
    logger.info(
        f"Built HLS plan v{_PLAN_VERSION} for {cache_key}: {len(parts_plan)} parts, "
        f"total={total_duration:.1f}s, audio_copy={unified_audio_copy}, "
        f"segs={sum(len(p['segments']) for p in parts_plan)}"
    )
    cache.cache_set("hls_plan", cache_key, plan, ttl=7 * 86400)
    return plan


# ---------------------------------------------------------------------------
# Rolling -f hls PartSession + bounded LRU segment cache + smart prefetch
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


def _dir_size_and_unconsumed(temp_dir: str, last_served_idx: int) -> Tuple[int, int]:
    total = 0
    unconsumed = 0
    try:
        with os.scandir(temp_dir) as it:
            for entry in it:
                if not entry.is_file():
                    continue
                try:
                    total += entry.stat().st_size
                except OSError:
                    continue
                if entry.name.startswith("seg_") and entry.name.endswith(".ts"):
                    try:
                        idx = int(entry.name[4:-3])
                        if idx > last_served_idx:
                            unconsumed += 1
                    except ValueError:
                        pass
    except OSError:
        pass
    return total, unconsumed


class _PartSession:
    """One rolling ffmpeg '-f hls' process producing clean, gap-free MPEG-TS segments for a part."""

    def __init__(
        self,
        key: tuple,
        plan: dict,
        p_idx: int,
        base_s_idx: int,
        local_base: str,
    ):
        self.key = key
        self.plan = plan
        self.p_idx = p_idx
        self.part = plan["parts"][p_idx]
        self.base_s_idx = base_s_idx
        self.last_served_idx = base_s_idx - 1
        self.last_access = time.monotonic()
        self.temp_dir = tempfile.mkdtemp(prefix="tg_hls_")
        _temp_dirs_created.add(self.temp_dir)
        self.local_base = local_base
        self.proc: Optional[asyncio.subprocess.Process] = None
        self.stderr_lines: deque = deque(maxlen=40)
        self.stderr_task: Optional[asyncio.Task] = None
        self.closed = False
        self.max_emitted_idx = base_s_idx - 1

    def seg_path(self, s_idx: int) -> str:
        return os.path.join(self.temp_dir, f"seg_{s_idx:05d}.ts")

    def can_serve(self, s_idx: int) -> bool:
        if self.closed or s_idx < self.base_s_idx:
            return False
        if os.path.exists(self.seg_path(s_idx)):
            return True
        if self.proc is not None and self.proc.returncode is None:
            return s_idx <= max(self.last_served_idx, self.max_emitted_idx) + 3
        return False

    async def start(self):
        part = self.part
        t_start, _ = part["segments"][self.base_s_idx]
        part_url = _local_part_url(self.local_base, self.plan["chat_id"], part["msg_id"], part["filename"])

        cmd = ["ffmpeg", "-y", "-v", "error", "-nostdin", "-rw_timeout", "15000000", "-threads", "1"]
        if self.base_s_idx > 0:
            fmt_start = float(part.get("fmt_start") or 0.0)
            rel_start = max(0.0, t_start - fmt_start)
            if rel_start > 0.05:
                cmd.extend(["-ss", f"{rel_start:.6f}", "-noaccurate_seek"])
        cmd.extend(["-i", part_url, "-map", "0:V:0"])

        audio_map_idx = part.get("audio_map_idx")
        if audio_map_idx is not None:
            cmd.extend(["-map", f"0:a:{audio_map_idx}?"])

        cmd.extend(["-c:v", "copy"])
        if audio_map_idx is not None:
            if part.get("audio_copy", True):
                cmd.extend(["-c:a", "copy"])
            else:
                ac = int(part.get("target_ac") or _TARGET_AAC_AC)
                ar = int(part.get("target_ar") or _TARGET_AAC_AR)
                # Omit first_pts=0 so seeked video and transcoded audio stay aligned.
                cmd.extend([
                    "-c:a", "aac",
                    "-ac", str(ac),
                    "-ar", str(ar),
                    "-b:a", _TARGET_AAC_BITRATE,
                    "-af", "aresample=async=1",
                ])

        seg_pattern = os.path.join(self.temp_dir, "seg_%05d.ts")
        pl_path = os.path.join(self.temp_dir, "part.m3u8")
        cmd.extend([
            "-muxdelay", "0",
            "-muxpreload", "0",
            "-f", "hls",
            "-hls_time", f"{TARGET_SEG_SEC:.0f}",
            "-hls_playlist_type", "event",
            "-hls_list_size", "0",
            "-hls_flags", "temp_file",
            "-start_number", str(self.base_s_idx),
            "-hls_segment_filename", seg_pattern,
            pl_path,
        ])

        self.proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            env=_subprocess_env(),
        )
        _active_procs.add(self.proc)
        self.stderr_task = asyncio.create_task(self._drain_stderr())

    async def _drain_stderr(self):
        if self.proc is None or self.proc.stderr is None:
            return
        try:
            while True:
                line = await self.proc.stderr.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="ignore").strip()
                if text:
                    self.stderr_lines.append(text[:300])
        except asyncio.CancelledError:
            pass
        except Exception:
            pass

    def _scan_max_emitted(self):
        try:
            with os.scandir(self.temp_dir) as it:
                for entry in it:
                    if entry.name.startswith("seg_") and entry.name.endswith(".ts"):
                        try:
                            idx = int(entry.name[4:-3])
                            if idx > self.max_emitted_idx:
                                self.max_emitted_idx = idx
                        except ValueError:
                            pass
        except OSError:
            pass

    async def read_segment(self, s_idx: int, timeout: float = 120.0) -> bytes:
        path = self.seg_path(s_idx)
        deadline = time.monotonic() + timeout
        while True:
            self.last_access = time.monotonic()
            if os.path.exists(path):
                with open(path, "rb") as f:
                    data = f.read()
                try:
                    os.unlink(path)
                except OSError:
                    pass
                self.last_served_idx = max(self.last_served_idx, s_idx)
                self._scan_max_emitted()
                if self.proc is not None and self.proc.returncode is not None:
                    _, remaining_unconsumed = _dir_size_and_unconsumed(self.temp_dir, self.last_served_idx)
                    if remaining_unconsumed == 0:
                        _sessions.pop(self.key, None)
                        await self.close()
                if data:
                    return data
                raise HTTPException(status_code=500, detail="Empty HLS segment generated")

            if self.closed:
                raise asyncio.CancelledError("HLS session closed")

            # Stop ffmpeg from pulling too far ahead if client pauses (prevents Telegram hammering/disk bloat)
            if self.proc is not None and self.proc.returncode is None:
                disk_bytes, unconsumed = _dir_size_and_unconsumed(self.temp_dir, max(self.last_served_idx, s_idx))
                if unconsumed >= _MAX_SESSION_AHEAD_SEGS or disk_bytes >= _MAX_SESSION_DISK_BYTES:
                    logger.debug(
                        f"Backpressure pausing session {self.key}: unconsumed={unconsumed}, disk={disk_bytes}"
                    )
                    await _kill_and_reap(self.proc)

            if self.proc is not None and self.proc.returncode is not None:
                # One final check in case atomic rename finished right before exit
                if os.path.exists(path):
                    continue
                err = " | ".join(self.stderr_lines)
                logger.error(f"ffmpeg session {self.key} exited rc={self.proc.returncode} before seg {s_idx}: {err}")
                _sessions.pop(self.key, None)
                await self.close()
                raise HTTPException(status_code=500, detail="Failed generating HLS segment")

            if time.monotonic() >= deadline:
                logger.error(f"Timed out waiting for HLS segment {self.key}/{s_idx}")
                _sessions.pop(self.key, None)
                await self.close()
                raise HTTPException(status_code=504, detail="Timed out generating HLS segment")

            await asyncio.sleep(0.05)

    async def close(self):
        if self.closed:
            return
        self.closed = True
        if self.stderr_task and not self.stderr_task.done():
            self.stderr_task.cancel()
            try:
                await self.stderr_task
            except Exception:
                pass
        await _kill_and_reap(self.proc)
        try:
            shutil.rmtree(self.temp_dir, ignore_errors=True)
        except Exception:
            pass
        _temp_dirs_created.discard(self.temp_dir)


async def close_all_sessions():
    async with _get_sessions_lock():
        sessions = list(_sessions.values())
        _sessions.clear()
    for sess in sessions:
        await sess.close()


async def _session_reaper():
    try:
        while True:
            await asyncio.sleep(10.0)
            now = time.monotonic()
            to_close = []
            async with _get_sessions_lock():
                for skey, sess in list(_sessions.items()):
                    if sess.closed or (now - sess.last_access) > _SESSION_IDLE_TTL_S:
                        _sessions.pop(skey, None)
                        to_close.append(sess)
                if not _sessions:
                    for sess in to_close:
                        await sess.close()
                    return
            for sess in to_close:
                await sess.close()
    except asyncio.CancelledError:
        pass


def _ensure_reaper():
    global _reaper_task
    if _reaper_task is None or _reaper_task.done():
        _reaper_task = asyncio.create_task(_session_reaper())


async def _get_or_create_session(plan: dict, p_idx: int, s_idx: int, local_base: str) -> _PartSession:
    skey = (plan["chat_id"], plan["msg_ids"], p_idx)
    to_close = []

    async with _get_sessions_lock():
        existing = _sessions.get(skey)
        if existing and existing.can_serve(s_idx):
            _sessions.move_to_end(skey)
            existing.last_access = time.monotonic()
            return existing

        if existing:
            _sessions.pop(skey, None)
            to_close.append(existing)

        while len(_sessions) >= _MAX_SESSIONS:
            _, evicted = _sessions.popitem(last=False)
            to_close.append(evicted)

        # Start from segment 0 for early requests so opening cuts match playlist.m3u8 exactly
        start_s_idx = 0 if s_idx <= 2 else s_idx
        sess = _PartSession(skey, plan, p_idx, start_s_idx, local_base)
        _sessions[skey] = sess
        _ensure_reaper()

    for old in to_close:
        await old.close()

    try:
        await sess.start()
        return sess
    except Exception:
        async with _get_sessions_lock():
            if _sessions.get(skey) is sess:
                _sessions.pop(skey, None)
        await sess.close()
        raise


def _cancel_stale_prefetch(keep_key: Optional[tuple] = None):
    global _active_prefetch_task
    if _active_prefetch_task and not _active_prefetch_task.done():
        if getattr(_active_prefetch_task, "_hls_key", None) != keep_key:
            _active_prefetch_task.cancel()
            _active_prefetch_task = None


async def _produce_segment(plan: dict, p_idx: int, s_idx: int, local_base: str) -> bytes:
    key = (plan["chat_id"], plan["msg_ids"], p_idx, s_idx)
    if key in _seg_cache:
        _seg_cache.move_to_end(key)
        return _seg_cache[key]

    if key in _inflight:
        return await _inflight[key]

    loop = asyncio.get_running_loop()
    fut = loop.create_future()
    fut.add_done_callback(_consume_future_exception)
    _inflight[key] = fut

    try:
        async with _get_ffmpeg_sem():
            if key in _seg_cache:
                data = _seg_cache[key]
                _seg_cache.move_to_end(key)
            else:
                sess = await _get_or_create_session(plan, p_idx, s_idx, local_base)
                # Cache any intermediate segments generated while advancing from start_s_idx -> s_idx
                for mid_idx in range(sess.base_s_idx, s_idx):
                    mid_key = (plan["chat_id"], plan["msg_ids"], p_idx, mid_idx)
                    if mid_idx > sess.last_served_idx and os.path.exists(sess.seg_path(mid_idx)):
                        mid_data = await sess.read_segment(mid_idx)
                        _cache_put_segment(mid_key, mid_data)
                data = await sess.read_segment(s_idx)
                _cache_put_segment(key, data)

        if not fut.done():
            fut.set_result(data)
        return data
    except asyncio.CancelledError:
        if not fut.done():
            fut.cancel()
        raise
    except Exception as e:
        if not fut.done():
            fut.set_exception(e)
        raise
    finally:
        _inflight.pop(key, None)


def _schedule_prefetch(plan: dict, p_idx: int, s_idx: int, local_base: str):
    global _active_prefetch_task
    nxt_p, nxt_s = p_idx, s_idx + 1
    if nxt_s >= len(plan["parts"][p_idx]["segments"]):
        nxt_p = p_idx + 1
        nxt_s = 0
    if nxt_p >= len(plan["parts"]):
        return
    key = (plan["chat_id"], plan["msg_ids"], nxt_p, nxt_s)
    if key in _seg_cache or key in _inflight:
        return

    _cancel_stale_prefetch(keep_key=key)

    async def _run():
        try:
            await _produce_segment(plan, nxt_p, nxt_s, local_base)
        except (asyncio.CancelledError, Exception):
            pass

    task = asyncio.create_task(_run())
    task._hls_key = key
    _active_prefetch_task = task
    _prefetch_tasks.add(task)
    task.add_done_callback(_prefetch_tasks.discard)


def _local_base_from_request(request: Request) -> str:
    server = request.scope.get("server")
    port = server[1] if server and len(server) > 1 and isinstance(server[1], int) else Config.PORT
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
        qs_parts.append(f"api_key={urllib.parse.quote(actual_key, safe='')}")
    kind = request.query_params.get("type", "")
    if kind in ("movie", "series"):
        qs_parts.append(f"type={kind}")
    qs = ("?" + "&".join(qs_parts)) if qs_parts else ""

    max_dur = 1
    for p in plan["parts"]:
        for t0, t1 in p["segments"]:
            max_dur = max(max_dur, math.ceil(max(0.001, t1 - t0)))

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

    if await request.is_disconnected():
        return Response(status_code=499)

    # Cancel any stale background prefetch so foreground seeks run immediately
    fg_key = (plan["chat_id"], plan["msg_ids"], part_idx, seg_idx)
    _cancel_stale_prefetch(keep_key=fg_key)

    from streaming import record_play
    t0, _ = part["segments"][seg_idx]
    elapsed = part["offset_time"] + max(0.0, t0 - float(part.get("start_time") or 0.0))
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

