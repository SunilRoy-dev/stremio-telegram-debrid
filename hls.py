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
import utils as _utils
from utils import get_message_filename
from zip_helper import TelegramSeekableReader

logger = logging.getLogger("hls")

router = APIRouter()

TARGET_SEG_SEC = 10.0
_PLAN_VERSION = 4
_MAX_HLS_PARTS = 32
_MAX_SEG_CACHE_BYTES = 32 * 1024 * 1024
_MAX_SEG_CACHE_ITEMS = 4
_MAX_SUB_CACHE_BYTES = 8 * 1024 * 1024
_MAX_SUB_CACHE_ITEMS = 16
_MAX_SINGLE_SUB_BYTES = 2 * 1024 * 1024
_MAX_SUB_EXTRACT_FILE_BYTES = 512 * 1024 * 1024
_SUB_EXTRACT_TIMEOUT_S = 60.0
_MAX_SESSIONS = 2
_MAX_SESSION_AHEAD_SEGS = 4
_MAX_SESSION_DISK_BYTES = 128 * 1024 * 1024
_SESSION_IDLE_TTL_S = 25.0
_WATCHDOG_INTERVAL_S = 2.0
_UNINDEXED_SCAN_MAX_BYTES = 64 * 1024 * 1024
_MAX_CHAPTERS_SEEK_BYTES = 512 * 1024
_MAX_MP4_SAMPLES = 5_000_000
_MKV_HEAD_READ_BYTES = 2 * 1024 * 1024
_MKV_TAIL_SCAN_BYTES = 2 * 1024 * 1024
_TS_COPY_AUDIO_CODECS = {"aac", "ac3", "eac3", "mp3", "mp2"}
_SUPPORTED_TS_VIDEO_CODECS = {"h264", "hevc", "mpeg2video", "mpeg1video", "mpeg4"}
_SUPPORTED_FMP4_VIDEO_CODECS = _SUPPORTED_TS_VIDEO_CODECS | {"av1", "vp9"}
_UNSUPPORTED_TS_VIDEO_CODECS = {"av1", "vp9"}
_TEXT_SUB_CODECS = {"subrip", "srt", "webvtt", "ass", "ssa", "mov_text"}
_TARGET_AAC_AR = 48000
_TARGET_AAC_AC = 2
_TARGET_AAC_BITRATE = "192k"

_seg_cache: OrderedDict = OrderedDict()
_seg_cache_bytes = 0
_sub_cache: OrderedDict = OrderedDict()
_sub_cache_bytes = 0
_inflight: dict = {}
_sub_inflight: dict = {}
_plan_inflight: dict = {}
_ffmpeg_sem: Optional[asyncio.Semaphore] = None
_sub_sem: Optional[asyncio.Semaphore] = None
_prefetch_tasks: dict = {}
_cleanup_tasks = set()
_sessions: OrderedDict = OrderedDict()
_sessions_lock: Optional[asyncio.Lock] = None
_reaper_task: Optional[asyncio.Task] = None
_temp_dirs_created = set()
_active_procs = set()
_fmp4_warned = False


def _cfg_int(method_name: str, default: int, min_val: int = 1) -> int:
    fn = getattr(Config, method_name, None)
    if callable(fn):
        try:
            return max(min_val, int(fn()))
        except (TypeError, ValueError):
            pass
    return max(min_val, int(default))


def _cfg_float(method_name: str, default: float, min_val: float = 1.0) -> float:
    fn = getattr(Config, method_name, None)
    if callable(fn):
        try:
            return max(min_val, float(fn()))
        except (TypeError, ValueError):
            pass
    return max(min_val, float(default))


def _seg_cache_limit_bytes() -> int:
    return _cfg_int("seg_cache_max_bytes", _MAX_SEG_CACHE_BYTES, min_val=1024 * 1024)


def _sub_cache_limit_bytes() -> int:
    return _cfg_int("sub_cache_max_bytes", _MAX_SUB_CACHE_BYTES, min_val=0)


def _session_disk_limit_bytes() -> int:
    return _cfg_int("hls_session_disk_bytes", _MAX_SESSION_DISK_BYTES, min_val=16 * 1024 * 1024)


def _session_idle_ttl_s() -> float:
    return _cfg_float("hls_idle_ttl_s", _SESSION_IDLE_TTL_S, min_val=5.0)


def _max_sessions() -> int:
    return _cfg_int("hls_max_sessions", _MAX_SESSIONS, min_val=1)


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


def _get_sub_sem() -> asyncio.Semaphore:
    global _sub_sem
    loop = asyncio.get_running_loop()
    if _sub_sem is None or getattr(_sub_sem, "_hls_loop", None) is not loop:
        _sub_sem = asyncio.Semaphore(1)
        _sub_sem._hls_loop = loop
    return _sub_sem


def is_available() -> bool:
    return bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def get_stats() -> dict:
    """Return safe aggregate HLS playback/cache metrics (no secrets, paths, or filenames)."""
    active_sessions = sum(1 for sess in list(_sessions.values()) if not getattr(sess, "closed", True))
    temp_disk_bytes = 0
    for tdir in list(_temp_dirs_created):
        try:
            with os.scandir(tdir) as it:
                for entry in it:
                    try:
                        if entry.is_file(follow_symlinks=False):
                            temp_disk_bytes += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        pass
        except OSError:
            pass
    return {
        "ffmpeg_available": bool(is_available()),
        "active_hls_sessions": int(active_sessions),
        "seg_cache_items": int(len(_seg_cache)),
        "seg_cache_bytes": max(0, int(_seg_cache_bytes)),
        "sub_cache_items": int(len(_sub_cache)),
        "sub_cache_bytes": max(0, int(_sub_cache_bytes)),
        "temp_disk_bytes": int(temp_disk_bytes),
    }


def _to_int_chat(chat_id):
    fn = getattr(_utils, "to_int_chat", None)
    if callable(fn):
        return fn(chat_id)
    try:
        return int(chat_id)
    except (ValueError, TypeError):
        return chat_id


def _check_api_key(request: Request, api_key: str = "") -> str:
    if getattr(request.state, "cf_proxy_authed", False):
        return ""
    actual_key = api_key or request.query_params.get("api_key", "")
    if Config.API_KEY and not hmac.compare_digest(actual_key.encode("utf-8"), Config.API_KEY.encode("utf-8")):
        raise HTTPException(status_code=403, detail="Unauthorized")
    return actual_key


def _tg_cooldown_remaining() -> float:
    if hasattr(tg_client_manager, "cooldown_remaining"):
        try:
            return max(0.0, float(tg_client_manager.cooldown_remaining() or 0.0))
        except Exception:
            pass
    until = float(getattr(tg_client_manager, "_flood_wait_until", 0.0) or 0.0)
    return max(0.0, until - time.time())


def _check_tg_cooldown() -> None:
    cd = _tg_cooldown_remaining()
    if cd > 0.0:
        wait_s = max(1, int(math.ceil(cd)))
        raise HTTPException(
            status_code=503,
            detail="Telegram cooldown active; please retry shortly.",
            headers={"Retry-After": str(wait_s)},
        )


def _m3u8_quote(value: str) -> str:
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", str(value or ""))
    return cleaned.replace('"', "'").replace("\\", "/").strip()


def _hls_headers(extra: Optional[dict] = None) -> dict:
    headers = {
        "Access-Control-Allow-Origin": "*",
        "Cache-Control": "no-cache",
        "X-Content-Type-Options": "nosniff",
    }
    if extra:
        headers.update(extra)
    return headers


def _query_suffix(actual_key: str, request: Request, audio_idx: Optional[int] = None) -> str:
    qs_parts = []
    if audio_idx is not None:
        qs_parts.append(f"a={audio_idx}")
    if actual_key:
        qs_parts.append(f"api_key={urllib.parse.quote(actual_key, safe='')}")
    kind = request.query_params.get("type", "")
    if kind in ("movie", "series"):
        qs_parts.append(f"type={kind}")
    profile = str(request.query_params.get("profile", "") or getattr(request.state, "profile", "") or "").strip()[:64]
    if profile:
        qs_parts.append(f"profile={urllib.parse.quote(profile, safe='')}")
    return ("?" + "&".join(qs_parts)) if qs_parts else ""


def _parse_audio_idx_param(request: Request, plan: Optional[dict] = None) -> int:
    raw = request.query_params.get("a", "")
    if raw is None or str(raw).strip() == "":
        return 0
    try:
        audio_idx = int(str(raw).strip())
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="Invalid audio track index")
    if audio_idx < 0:
        raise HTTPException(status_code=400, detail="Invalid audio track index")
    if plan is not None:
        atracks = plan.get("audio_tracks") or []
        if audio_idx > 0 and audio_idx >= len(atracks):
            raise HTTPException(status_code=404, detail="Audio track not found")
    return audio_idx


def _consume_future_exception(fut: asyncio.Future):
    """Prevent 'Future exception was never retrieved' warnings on unawaited shared futures."""
    if not fut.cancelled():
        try:
            fut.exception()
        except Exception:
            pass


class _SharedInflight:
    """Ref-counted shared task so cancelling one waiter does not cancel other waiters."""

    def __init__(self, registry: dict, key, coro):
        self.registry = registry
        self.key = key
        self.waiters = 0
        self.task = asyncio.create_task(coro)
        self.task.add_done_callback(self._on_done)

    def _on_done(self, task: asyncio.Task):
        if self.registry.get(self.key) is self:
            self.registry.pop(self.key, None)
        _consume_future_exception(task)

    async def wait(self):
        self.waiters += 1
        try:
            return await asyncio.shield(self.task)
        finally:
            self.waiters -= 1
            if self.waiters <= 0 and not self.task.done():
                self.task.cancel()
                if self.registry.get(self.key) is self:
                    self.registry.pop(self.key, None)


def _effective_hls_segment_type() -> str:
    global _fmp4_warned
    raw = str(getattr(Config, "HLS_SEGMENT_TYPE", "ts") or "ts").strip().lower()
    if raw == "fmp4":
        if not _fmp4_warned:
            _fmp4_warned = True
            logger.warning(
                "HLS_SEGMENT_TYPE=fmp4 is not yet supported for playlist generation "
                "(missing init.mp4 / #EXT-X-MAP); falling back to MPEG-TS ('ts')."
            )
        return "ts"
    return "ts"


def _raise_tg_error(exc: Exception):
    from streaming import _raise_if_tg_unavailable
    _raise_if_tg_unavailable(exc)


async def _drain_stream_lines(stream, target: deque) -> None:
    if stream is None:
        return
    try:
        while True:
            line = await stream.readline()
            if not line:
                break
            text = line.decode("utf-8", errors="ignore").strip()
            if text:
                target.append(text[:300])
    except asyncio.CancelledError:
        pass
    except Exception:
        pass


def _spawn_tracked_close(sess) -> None:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        # Best-effort synchronous cleanup when invoked outside an active event loop.
        sess.closed = True
        proc = getattr(sess, "proc", None)
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
            except Exception:
                pass
            _active_procs.discard(proc)
        tdir = getattr(sess, "temp_dir", None)
        if tdir:
            shutil.rmtree(tdir, ignore_errors=True)
            _temp_dirs_created.discard(tdir)
        return

    task = loop.create_task(sess.close())
    _cleanup_tasks.add(task)
    task.add_done_callback(_cleanup_tasks.discard)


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
                                if cnt > _MAX_MP4_SAMPLES:
                                    return []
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
                                if cnt > _MAX_MP4_SAMPLES:
                                    return []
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
                                if cnt > _MAX_MP4_SAMPLES:
                                    return []
                                off = ss + 8
                                stss_set = set()
                                for _ in range(cnt):
                                    if off + 4 > se:
                                        break
                                    stss_set.add(struct.unpack(">I", moov[off:off + 4])[0])
                                    off += 4

        if handler == b"vide" and timescale and stts_entries:
            total_samples = sum(sc for sc, _ in stts_entries)
            if total_samples <= 0 or total_samples > _MAX_MP4_SAMPLES:
                return []
            if not stss_set:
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
                        # ffprobe vstream.start_time already reflects elst empty-edit delay; avoid double-adding it
                        base_off = edit_delay_sec if start_time == 0.0 else start_time
                        t_sec = pts / timescale + base_off
                        if t_sec >= start_time - 0.5:
                            kfs.append(round(max(start_time, t_sec), 6))
                    dts += sd
                    sample_idx += 1
            return sorted(set(kfs))
    return []


def _parse_mp4_chpl(moov: bytes) -> list:
    """Parse Nero/MP4 chpl chapters from moov -> udta -> chpl (zero extra reads)."""
    chapters = []
    for btype, s, e in _iter_mp4_boxes(moov):
        if btype != b"udta":
            continue
        for utype, us, ue in _iter_mp4_boxes(moov, s, e):
            if utype != b"chpl" or ue - us < 5:
                continue
            ver = moov[us]
            if ver == 1:
                if ue - us < 9:
                    continue
                count = moov[us + 8]
                off = us + 9
            elif ver == 0:
                count = moov[us + 4]
                off = us + 5
            else:
                continue
            entries = []
            for _ in range(count):
                if off + 9 > ue:
                    break
                start_100ns = struct.unpack(">Q", moov[off:off + 8])[0]
                tlen = moov[off + 8]
                off += 9
                if off + tlen > ue:
                    break
                title = moov[off:off + tlen].decode("utf-8", errors="ignore").strip()
                off += tlen
                entries.append((start_100ns / 10_000_000.0, title))
            entries.sort(key=lambda x: x[0])
            for idx, (st, title) in enumerate(entries):
                nxt_start = entries[idx + 1][0] if idx + 1 < len(entries) else None
                chapters.append({"title": title, "start": round(max(0.0, st), 6), "end": round(nxt_start, 6) if nxt_start is not None else None})
            if chapters:
                return chapters
    return chapters


async def _extract_mp4_info(reader: TelegramSeekableReader, start_time: float = 0.0) -> Tuple[list, list]:
    """Return (keyframes, chapters) reading only the moov atom."""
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
                return [], []
            moov = await reader.read_range(pos + hdr_len, pos + size - 1)
            kfs = await asyncio.to_thread(_parse_moov_keyframes, moov, start_time)
            chapters = _parse_mp4_chpl(moov)
            return kfs, chapters

        pos += size
    return [], []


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


def _parse_mkv_chapters_bytes(ch_bytes: bytes) -> list:
    """Parse MKV EBML Chapters (0x1043A770) -> EditionEntry (0x45B9) -> ChapterAtom (0xB6)."""
    if not ch_bytes:
        return []

    def _walk_atom(buf: bytes, start: int, end: int, out: list):
        ap = start
        c_start = None
        c_end = None
        c_title = ""
        hidden = False
        nested_spans = []
        while ap < end:
            aeid, ap = _read_ebml_id(buf, ap)
            aesize, ap = _read_ebml_size(buf, ap)
            if aeid is None or aesize is None or ap + aesize > end:
                break
            if aeid == 0x91 and 0 < aesize <= 8:
                c_start = int.from_bytes(buf[ap:ap + aesize], "big") / 1_000_000_000.0
            elif aeid == 0x92 and 0 < aesize <= 8:
                c_end = int.from_bytes(buf[ap:ap + aesize], "big") / 1_000_000_000.0
            elif aeid == 0x98 and 0 < aesize <= 8:
                hidden = int.from_bytes(buf[ap:ap + aesize], "big") == 1
            elif aeid == 0x80 and not c_title:
                dp = ap
                dend = ap + aesize
                while dp < dend:
                    deid, dp = _read_ebml_id(buf, dp)
                    desize, dp = _read_ebml_size(buf, dp)
                    if deid is None or desize is None or dp + desize > dend:
                        break
                    if deid == 0x85:
                        c_title = buf[dp:dp + desize].decode("utf-8", errors="ignore").strip()
                    dp += desize
            elif aeid == 0xB6:
                nested_spans.append((ap, ap + aesize))
            ap += aesize
        if not hidden and c_start is not None:
            out.append({
                "title": c_title,
                "start": round(max(0.0, c_start), 6),
                "end": round(c_end, 6) if (c_end is not None and c_end > c_start) else None,
            })
        for ns, ne in nested_spans:
            _walk_atom(buf, ns, ne, out)

    editions = []
    ep = 0
    while ep < len(ch_bytes):
        eid, ep = _read_ebml_id(ch_bytes, ep)
        esize, ep = _read_ebml_size(ch_bytes, ep)
        if eid is None or esize is None or ep + esize > len(ch_bytes):
            break
        if eid == 0x45B9:
            is_default = False
            atoms = []
            p = ep
            eend = ep + esize
            while p < eend:
                ceid, p = _read_ebml_id(ch_bytes, p)
                cesize, p = _read_ebml_size(ch_bytes, p)
                if ceid is None or cesize is None or p + cesize > eend:
                    break
                if ceid == 0x45DB and 0 < cesize <= 8:
                    is_default = int.from_bytes(ch_bytes[p:p + cesize], "big") == 1
                elif ceid == 0xB6:
                    _walk_atom(ch_bytes, p, p + cesize, atoms)
                p += cesize
            if atoms:
                editions.append((is_default, atoms))
        ep += esize

    if not editions:
        return []
    chosen = next((atoms for is_def, atoms in editions if is_def), editions[0][1])
    chosen.sort(key=lambda c: c["start"])
    return chosen


async def _extract_mkv_metadata(
    reader: TelegramSeekableReader,
    allow_chapters_seek: bool = True,
) -> Tuple[list, int, list]:
    """Return (video_keyframe_times, timecode_scale_ns, chapters) reading only MKV headers and Cues."""
    total = reader.total_size
    if total <= 0:
        return [], 1_000_000, []
    head = await reader.read_range(0, min(_MKV_HEAD_READ_BYTES - 1, total - 1))
    if not head.startswith(b"\x1a\x45\xdf\xa3"):
        return [], 1_000_000, []

    eid, pos = _read_ebml_id(head, 0)
    esize, pos = _read_ebml_size(head, pos)
    if eid != 0x1A45DFA3 or esize is None:
        return [], 1_000_000, []
    pos += esize

    seid, pos = _read_ebml_id(head, pos)
    _, pos = _read_ebml_size(head, pos)
    if seid != 0x18538067:
        return [], 1_000_000, []
    seg_data_start = pos

    timecode_scale = 1_000_000
    info_parsed = False
    video_track = None
    seek_targets = {}
    cues_bytes = None
    chapters_bytes = None

    def parse_info(buf: bytes):
        nonlocal timecode_scale, info_parsed
        info_parsed = True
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
                if sid_bytes is not None and spos is not None and sid_bytes not in seek_targets:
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
        elif ceid == 0x1043A770:
            chapters_bytes = head[p:p + cesize]
        p += cesize

    if not info_parsed and 0x1549A966 in seek_targets:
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

    if chapters_bytes is None and allow_chapters_seek and 0x1043A770 in seek_targets:
        off = seg_data_start + seek_targets[0x1043A770]
        hdr = await reader.read_range(off, min(off + 15, total - 1))
        ceid, cp = _read_ebml_id(hdr, 0)
        cesize, cp = _read_ebml_size(hdr, cp)
        if ceid == 0x1043A770 and cesize and cesize <= _MAX_CHAPTERS_SEEK_BYTES:
            chapters_bytes = await reader.read_range(off + cp, min(off + cp + cesize - 1, total - 1))

    if cues_bytes is None and 0x1C53BB6B in seek_targets:
        off = seg_data_start + seek_targets[0x1C53BB6B]
        hdr = await reader.read_range(off, min(off + 15, total - 1))
        ceid, cp = _read_ebml_id(hdr, 0)
        cesize, cp = _read_ebml_size(hdr, cp)
        if ceid == 0x1C53BB6B and cesize and cesize <= 16 * 1024 * 1024:
            cues_bytes = await reader.read_range(off + cp, min(off + cp + cesize - 1, total - 1))

    if cues_bytes is None:
        # Fallback: scan last 2 MB for a tail SeekHead or validated Cues element (starts with CuePoint 0xBB)
        tail_start = max(0, total - _MKV_TAIL_SCAN_BYTES)
        tail = await reader.read_range(tail_start, total - 1)
        sh_from = 0
        while True:
            s_idx = tail.find(b"\x11\x4d\x9b\x74", sh_from)
            if s_idx == -1:
                break
            sh_from = s_idx + 4
            seid_t, sp_t = _read_ebml_id(tail, s_idx)
            ssize_t, sp_t = _read_ebml_size(tail, sp_t)
            if seid_t == 0x114D9B74 and ssize_t and 4 <= ssize_t <= 65536 and sp_t + ssize_t <= len(tail):
                parse_seekhead(tail[sp_t:sp_t + ssize_t])
        if 0x1C53BB6B in seek_targets:
            off = seg_data_start + seek_targets[0x1C53BB6B]
            hdr = await reader.read_range(off, min(off + 15, total - 1))
            ceid, cp = _read_ebml_id(hdr, 0)
            cesize, cp = _read_ebml_size(hdr, cp)
            if ceid == 0x1C53BB6B and cesize and 4 <= cesize <= 16 * 1024 * 1024:
                cues_bytes = await reader.read_range(off + cp, min(off + cp + cesize - 1, total - 1))
        if cues_bytes is None:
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

    chapters = _parse_mkv_chapters_bytes(chapters_bytes) if chapters_bytes else []
    kfs = _parse_mkv_cues_bytes(cues_bytes, timecode_scale, video_track) if cues_bytes else []
    return kfs, timecode_scale, chapters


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
    except FileNotFoundError:
        logger.warning(f"Executable not found for probe command: {args[0] if args else ''}")
        return {}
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
        "-show_chapters",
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


def _local_part_url(local_base: str, chat_id, msg_id: int, fn: str) -> str:
    from config import get_internal_request_token
    tok = urllib.parse.quote(get_internal_request_token(), safe="")
    # Use ephemeral in-process loopback token instead of putting Config.API_KEY in subprocess argv
    params = ["internal=1", f"internal_token={tok}"]
    safe_chat = urllib.parse.quote(str(chat_id), safe="")
    return f"{local_base}/stream/file/{safe_chat}/{msg_id}/{urllib.parse.quote(fn, safe='')}?{'&'.join(params)}"


def _parse_hls_msg_ids(msg_ids_str: str) -> List[int]:
    out = []
    seen = set()
    for raw in (msg_ids_str or "").split(","):
        token = raw.strip()
        if not token or not (token.isascii() and token.isdigit()):
            raise HTTPException(status_code=400, detail="Invalid message IDs")
        mid = int(token)
        if mid <= 0:
            raise HTTPException(status_code=400, detail="Invalid message IDs")
        if mid not in seen:
            seen.add(mid)
            out.append(mid)
    if not out:
        raise HTTPException(status_code=400, detail="Invalid message IDs")
    if len(out) > _MAX_HLS_PARTS:
        raise HTTPException(status_code=400, detail=f"Too many parts for HLS stitching (max {_MAX_HLS_PARTS})")
    return out


def _canonical_msg_ids(msg_ids_str: str) -> str:
    ids = _parse_hls_msg_ids(msg_ids_str)
    return ",".join(str(x) for x in ids)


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


def _like_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _invalidate_hls_entries(
    chat_id,
    target_msg_id: Optional[str] = None,
    exact_msg_ids: Optional[str] = None,
) -> None:
    global _seg_cache_bytes, _sub_cache_bytes
    chat_val = _to_int_chat(chat_id)
    chat_keys = {str(chat_id), str(chat_val)}

    def _matches(ids_val: str) -> bool:
        if exact_msg_ids is not None:
            return ids_val == exact_msg_ids
        if target_msg_id is not None:
            return target_msg_id in [x.strip() for x in ids_val.split(",")]
        return False

    for k in list(_seg_cache.keys()):
        if len(k) >= 2 and k[0] in chat_keys and _matches(k[1]):
            _seg_cache_bytes -= len(_seg_cache.pop(k))
    _seg_cache_bytes = max(0, _seg_cache_bytes)

    for k in list(_sub_cache.keys()):
        if len(k) >= 2 and k[0] in chat_keys and _matches(k[1]):
            _sub_cache_bytes -= len(_sub_cache.pop(k))
    _sub_cache_bytes = max(0, _sub_cache_bytes)

    for pkey in list(_prefetch_tasks.keys()):
        if len(pkey) >= 2 and pkey[0] in chat_keys and _matches(pkey[1]):
            task = _prefetch_tasks.pop(pkey, None)
            if task is not None and not task.done():
                task.cancel()

    for skey in list(_sessions.keys()):
        if len(skey) >= 2 and skey[0] in chat_keys and _matches(skey[1]):
            sess = _sessions.pop(skey, None)
            if sess is not None and not sess.closed:
                _spawn_tracked_close(sess)

    if exact_msg_ids is not None and hasattr(cache, "cache_delete"):
        try:
            cache.cache_delete("hls_plan", f"{chat_val}:{exact_msg_ids}")
        except Exception:
            pass

    conn = getattr(cache, "conn", None)
    db_lock = getattr(cache, "_db_lock", None)
    if conn is not None and db_lock is not None:
        try:
            with db_lock:
                try:
                    if exact_msg_ids is not None:
                        sub_prefix = f"{_like_escape(f'{chat_val}:{exact_msg_ids}:')}%"
                        conn.execute(
                            "DELETE FROM kv_cache WHERE ns='hls_sub' AND key LIKE ? ESCAPE '\\'",
                            (sub_prefix,),
                        )
                        conn.commit()
                    else:
                        to_delete_plan = []
                        to_delete_sub = []
                        for ck in chat_keys:
                            prefix = f"{_like_escape(ck)}:%"
                            for (key,) in conn.execute(
                                "SELECT key FROM kv_cache WHERE ns='hls_plan' AND key LIKE ? ESCAPE '\\'",
                                (prefix,),
                            ).fetchall():
                                if ":" in key and _matches(key.split(":", 1)[1]):
                                    to_delete_plan.append((key,))
                            for (key,) in conn.execute(
                                "SELECT key FROM kv_cache WHERE ns='hls_sub' AND key LIKE ? ESCAPE '\\'",
                                (prefix,),
                            ).fetchall():
                                parts = key.split(":", 2)
                                if len(parts) >= 2 and _matches(parts[1]):
                                    to_delete_sub.append((key,))
                        if to_delete_plan:
                            conn.executemany(
                                "DELETE FROM kv_cache WHERE ns='hls_plan' AND key=?",
                                to_delete_plan,
                            )
                        if to_delete_sub:
                            conn.executemany(
                                "DELETE FROM kv_cache WHERE ns='hls_sub' AND key=?",
                                to_delete_sub,
                            )
                        if to_delete_plan or to_delete_sub:
                            conn.commit()
                except Exception:
                    if callable(getattr(cache, "_safe_rollback_locked", None)):
                        cache._safe_rollback_locked()
                    raise
        except Exception as e:
            logger.debug(f"Failed deleting stale hls_plan/hls_sub entries for {chat_val}: {e}")


def _drop_plan_caches(chat_id, msg_ids_str: str) -> None:
    _invalidate_hls_entries(chat_id, exact_msg_ids=msg_ids_str)


def invalidate_message_caches(chat_id, msg_id: int) -> None:
    """Drop cached HLS plans, subtitles, segments, and active sessions referencing an edited/deleted message."""
    _invalidate_hls_entries(chat_id, target_msg_id=str(msg_id))


def _video_rfc6381(vstream: Optional[dict]) -> str:
    if not vstream:
        return ""
    codec = (vstream.get("codec_name") or "").strip().lower()
    profile = (vstream.get("profile") or "").strip().lower()
    level = _safe_int(vstream.get("level"), 0)
    if codec == "h264":
        if "baseline" in profile:
            prof_hex = "42e0"
        elif "main" in profile:
            prof_hex = "4d40"
        else:
            prof_hex = "6400"
        lvl_hex = f"{level:02x}" if 10 <= level <= 62 else "28"
        return f"avc1.{prof_hex}{lvl_hex}"
    if codec in ("hevc", "h265"):
        if "10" in profile:
            return f"hvc1.2.4.L{level if level > 0 else 93}.B0"
        return f"hvc1.1.6.L{level if level > 0 else 93}.B0"
    if codec == "av1":
        return "av01.0.08M.08"
    if codec == "vp9":
        return "vp09.00.41.08"
    return ""


def _audio_rfc6381(acodec: Optional[str], profile: str = "", audio_copy: bool = True) -> str:
    if not acodec:
        return ""
    if not audio_copy:
        return "mp4a.40.2"
    c = acodec.strip().lower()
    p = (profile or "").strip().lower()
    if c == "aac":
        if "he-aacv2" in p or "ps" in p:
            return "mp4a.40.29"
        if "he-aac" in p or "sbr" in p:
            return "mp4a.40.5"
        return "mp4a.40.2"
    if c == "ac3":
        return "ac-3"
    if c == "eac3":
        return "ec-3"
    if c == "mp3":
        return "mp4a.40.34"
    if c == "mp2":
        return "mp4a.40.33"
    return ""


def _detect_hdr(vstream: Optional[dict]) -> Optional[str]:
    if not vstream:
        return None
    for sd in vstream.get("side_data_list") or []:
        sdt = str(sd.get("side_data_type") or "").lower()
        if "dovi" in sdt or "dolby vision" in sdt:
            return "Dolby Vision"
        if "hdr10+" in sdt or "dynamic hdr" in sdt:
            return "HDR10+"
    ct = (vstream.get("color_transfer") or "").strip().lower()
    if ct == "smpte2084":
        return "HDR10"
    if ct == "arib-std-b67":
        return "HLG"
    return None


def _safe_int(val, default: int = 0) -> int:
    try:
        return int(val or 0)
    except (TypeError, ValueError):
        return default


def _parse_ffprobe_chapters(probe: dict) -> list:
    out = []
    for ch in probe.get("chapters") or []:
        if not isinstance(ch, dict):
            continue
        try:
            st = float(ch.get("start_time"))
        except (TypeError, ValueError):
            continue
        end_val = None
        if ch.get("end_time") is not None:
            try:
                ev = float(ch.get("end_time"))
                if ev > st:
                    end_val = round(ev, 6)
            except (TypeError, ValueError):
                end_val = None
        title = ((ch.get("tags") or {}).get("title") or "").strip()
        out.append({"title": title, "start": round(max(0.0, st), 6), "end": end_val})
    out.sort(key=lambda c: c["start"])
    return out


def _normalize_part_chapters(
    raw_chapters: list,
    offset_time: float,
    ref_start: float,
    part_duration: float,
) -> list:
    if not raw_chapters or part_duration <= 0:
        return []
    # For non-reset splits (ref_start > 1s), shift chapters aligned to container PTS back to 0.
    shift = 0.0
    if ref_start > 1.0:
        in_window = any(
            (c["start"] >= ref_start - 0.5 and c["start"] <= ref_start + part_duration + 0.5)
            or (c.get("end") is not None and c["end"] > ref_start + 0.1)
            for c in raw_chapters
        )
        if in_window:
            shift = ref_start

    out = []
    for c in raw_chapters:
        local_st = c["start"] - shift
        raw_end = c.get("end")
        local_en = (raw_end - shift) if raw_end is not None else None
        if local_st >= part_duration - 0.05:
            continue
        if local_en is not None and local_en <= 0.05:
            continue
        local_st = max(0.0, local_st)
        if local_en is not None:
            local_en = min(part_duration, max(local_st, local_en))
        out.append({
            "title": (c.get("title") or "").strip(),
            "start": round(offset_time + local_st, 3),
            "end": round(offset_time + local_en, 3) if local_en is not None else None,
        })
    return out


def _merge_chapters(all_chapters: list, total_duration: float) -> list:
    if not all_chapters:
        return []
    ordered = sorted(all_chapters, key=lambda c: (c["start"], (c.get("title") or "").lower()))
    deduped = []
    for ch in ordered:
        title = (ch.get("title") or "").strip()
        start = max(0.0, float(ch["start"]))
        end = ch.get("end")
        if end is not None:
            end = min(total_duration, max(start, float(end))) if total_duration > 0 else max(start, float(end))
        norm_title = re.sub(r"\s+", " ", title).lower()
        if deduped:
            prev = deduped[-1]
            prev_norm = re.sub(r"\s+", " ", prev["title"]).lower()
            if abs(start - prev["start"]) < 0.5 and (norm_title == prev_norm or not norm_title or not prev_norm):
                if not prev["title"] and title:
                    prev["title"] = title
                if end is not None and (prev["end"] is None or end > prev["end"]):
                    prev["end"] = end
                continue
        deduped.append({"title": title, "start": round(start, 3), "end": round(end, 3) if end is not None else None})

    final = []
    for idx, ch in enumerate(deduped):
        start = ch["start"]
        end = ch["end"]
        if end is None or end <= start:
            if idx + 1 < len(deduped) and deduped[idx + 1]["start"] > start:
                end = deduped[idx + 1]["start"]
            elif total_duration > start:
                end = total_duration
            else:
                end = start
        title = ch["title"] or f"Chapter {idx + 1}"
        final.append({
            "title": title,
            "start": round(start, 3),
            "end": round(max(start, end), 3),
        })
    return final


def _build_canonical_audio_tracks(part0_astreams: list) -> list:
    tracks = []
    default_assigned = False
    for idx, s in enumerate(part0_astreams):
        tags = s.get("tags") or {}
        lang = ((tags.get("language") or "und").strip().lower()) or "und"
        title = (tags.get("title") or "").strip()
        codec = (s.get("codec_name") or "").strip().lower()
        is_def = bool((s.get("disposition") or {}).get("default"))
        if is_def and not default_assigned:
            default_assigned = True
        else:
            is_def = False
        tracks.append({
            "index": idx,
            "stream_index": _safe_int(s.get("index"), idx),
            "language": lang,
            "title": title,
            "codec": codec,
            "channels": _safe_int(s.get("channels"), 0),
            "sample_rate": _safe_int(s.get("sample_rate"), 0),
            "default": is_def,
        })
    if tracks and not default_assigned:
        tracks[0]["default"] = True
    return tracks


def _match_audio_stream_for_track(track: dict, p_astreams: list, used: set) -> Tuple[Optional[dict], Optional[int]]:
    if not p_astreams:
        return None, None
    t_lang = (track.get("language") or "und").lower()
    t_title = (track.get("title") or "").strip().lower()
    t_idx = int(track.get("index", 0))

    if t_lang != "und" and t_title:
        for i, s in enumerate(p_astreams):
            if i in used:
                continue
            tags = s.get("tags") or {}
            sl = ((tags.get("language") or "und").strip().lower()) or "und"
            st = (tags.get("title") or "").strip().lower()
            if sl == t_lang and st == t_title:
                return s, i
    if t_lang != "und":
        for i, s in enumerate(p_astreams):
            if i in used:
                continue
            tags = s.get("tags") or {}
            sl = ((tags.get("language") or "und").strip().lower()) or "und"
            if sl == t_lang:
                return s, i
    if 0 <= t_idx < len(p_astreams) and t_idx not in used:
        return p_astreams[t_idx], t_idx
    for i, s in enumerate(p_astreams):
        if i not in used:
            return s, i
    return p_astreams[0], 0


def _part_audio_cfg(part: dict, audio_idx: int = 0) -> dict:
    tmap = part.get("audio_tracks_map")
    if isinstance(tmap, dict):
        cfg = tmap.get(str(audio_idx))
        if isinstance(cfg, dict):
            return cfg
        if audio_idx == 0:
            cfg0 = tmap.get("0")
            if isinstance(cfg0, dict):
                return cfg0
    return {
        "audio_map_idx": part.get("audio_map_idx"),
        "acodec": part.get("acodec"),
        "sample_rate": part.get("sample_rate"),
        "channels": part.get("channels"),
        "audio_copy": part.get("audio_copy", True),
        "target_ac": part.get("target_ac"),
        "target_ar": part.get("target_ar"),
    }


async def get_hls_plan(chat_id, msg_ids_str: str, local_base: str) -> dict:
    chat_val = _to_int_chat(chat_id)
    canonical_ids = _canonical_msg_ids(msg_ids_str) or msg_ids_str
    cache_key = f"{chat_val}:{canonical_ids}"
    eff_seg_type = _effective_hls_segment_type()
    cached = cache.cache_get("hls_plan", cache_key)
    if cached and cached.get("version") == _PLAN_VERSION:
        cached_seg_type = str(cached.get("hls_segment_type") or "ts").strip().lower()
        if cached_seg_type == eff_seg_type and _plan_matches_live_cache(chat_val, cached):
            return cached
        _drop_plan_caches(chat_id, canonical_ids)

    entry = _plan_inflight.get(cache_key)
    if entry is not None:
        return await entry.wait()

    entry = _SharedInflight(
        _plan_inflight,
        cache_key,
        _build_hls_plan(chat_id, chat_val, canonical_ids, cache_key, local_base),
    )
    _plan_inflight[cache_key] = entry
    return await entry.wait()


async def _build_hls_plan(chat_id, chat_val, msg_ids_str: str, cache_key: str, local_base: str) -> dict:
    msg_id_list = _parse_hls_msg_ids(msg_ids_str)

    try:
        fetched = await tg_client_manager.get_fresh_messages(msg_id_list, chat_id=chat_val)
    except HTTPException:
        raise
    except Exception as e:
        _raise_tg_error(e)
        raise

    by_id = {m.id: m for m in fetched}
    ordered_msgs = []
    for mid in msg_id_list:
        msg = by_id.get(mid)
        if not msg:
            raise HTTPException(status_code=404, detail=f"Message {mid} not found")
        media = msg.video or msg.document or msg.audio
        if not media:
            raise HTTPException(status_code=400, detail=f"No media in message {mid}")
        ordered_msgs.append(msg)

    # Reject raw binary split parts (.001/.002) hit directly on /stream/hls/ instead of caching a broken plan.
    if len(ordered_msgs) > 1:
        fn2 = get_message_filename(ordered_msgs[1])
        if re.search(r"\.\d{3,4}$", fn2):
            raise HTTPException(
                status_code=422,
                detail="Raw binary split parts (.001/.002) are not standalone containers; use Direct Split playback.",
            )
        if not fn2.lower().endswith((".ts", ".m2ts")):
            from streaming import get_shared_block, is_standalone_container_parts
            try:
                standalone = await is_standalone_container_parts(chat_val, ordered_msgs)
            except Exception as e:
                _raise_tg_error(e)
                raise
            if not standalone:
                try:
                    head2 = await get_shared_block(ordered_msgs[1], 0, client=tg_client_manager.client)
                except Exception as e:
                    _raise_tg_error(e)
                    raise
                if not head2:
                    _check_tg_cooldown()
                    raise HTTPException(status_code=502, detail="Unable to probe split part header")
                is_ts_bytes = len(head2) > 188 and head2[0] == 0x47 and head2[188] == 0x47
                if not is_ts_bytes:
                    raise HTTPException(
                        status_code=422,
                        detail="Raw binary split parts are not standalone containers; use Direct Split playback.",
                    )

    parts_plan = []
    part_astreams_all = []
    part_raw_chapters_all = []
    part_vstreams_all = []
    canonical_subs = []
    total_duration = 0.0
    total_size = 0

    for msg in ordered_msgs:
        mid = msg.id
        media = msg.video or msg.document or msg.audio
        file_size = max(0, int(getattr(media, "file_size", 0) or 0))
        fn = get_message_filename(msg)
        url = _local_part_url(local_base, chat_id, mid, fn)
        async with _get_ffmpeg_sem():
            probe = await _ffprobe_url(url)
        if not probe:
            _check_tg_cooldown()
        fmt = probe.get("format") or {}
        streams = probe.get("streams") or []
        probe_chapters = _parse_ffprobe_chapters(probe)

        # Skip embedded cover art (attached_pic=1) so MJPEG/PNG thumbnails aren't treated as the main video stream
        vstream = next(
            (
                s for s in streams
                if s.get("codec_type") == "video"
                and not (s.get("disposition") or {}).get("attached_pic")
                and (s.get("codec_name") or "").strip().lower() not in ("mjpeg", "png", "bmp", "webp")
            ),
            None,
        ) or next(
            (s for s in streams if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic")),
            None,
        )
        astreams = [s for s in streams if s.get("codec_type") == "audio"]
        text_subs = [
            s for s in streams
            if s.get("codec_type") == "subtitle"
            and (s.get("codec_name") or "").strip().lower() in _TEXT_SUB_CODECS
        ]
        part_vstreams_all.append(vstream)

        part_sub_map = {}
        used_sub_canon = set()
        for sub_pos, ss in enumerate(text_subs):
            stags = ss.get("tags") or {}
            slang = ((stags.get("language") or "und").strip().lower()) or "und"
            stitle = (stags.get("title") or "").strip()
            scodec = (ss.get("codec_name") or "").strip().lower()
            s_idx_abs = _safe_int(ss.get("index"), sub_pos)

            matched_idx = None
            if slang != "und" and stitle:
                for c in canonical_subs:
                    if c["index"] in used_sub_canon:
                        continue
                    if c["language"] == slang and c["title"].lower() == stitle.lower():
                        matched_idx = c["index"]
                        break
            if matched_idx is None and slang != "und":
                for c in canonical_subs:
                    if c["index"] in used_sub_canon:
                        continue
                    if c["language"] == slang:
                        matched_idx = c["index"]
                        break
            if matched_idx is None and sub_pos < len(canonical_subs):
                cand = canonical_subs[sub_pos]
                if cand["index"] not in used_sub_canon and (
                    cand["language"] == "und" or slang == "und" or cand["language"] == slang
                ):
                    matched_idx = cand["index"]

            if matched_idx is None:
                matched_idx = len(canonical_subs)
                canonical_subs.append({
                    "index": matched_idx,
                    "stream_index": s_idx_abs,
                    "language": slang,
                    "title": stitle,
                    "codec": scodec,
                })
            used_sub_canon.add(matched_idx)
            part_sub_map[str(matched_idx)] = {
                "stream_index": s_idx_abs,
                "codec": scodec,
            }

        try:
            initial_start = float((vstream or fmt).get("start_time") or 0.0)
        except (TypeError, ValueError):
            initial_start = 0.0

        reader = TelegramSeekableReader(tg_client_manager.client, msg)
        head = await reader.read_range(0, 15)
        kfs = []
        native_chapters = []
        timecode_scale = 1_000_000
        is_mkv = head.startswith(b"\x1a\x45\xdf\xa3")
        is_mp4 = len(head) >= 8 and head[4:8] in (b"ftyp", b"moov", b"free", b"wide", b"mdat")
        is_ts = fn.lower().endswith((".ts", ".m2ts")) or (len(head) >= 1 and head[0] == 0x47)

        if is_mkv:
            kfs, timecode_scale, native_chapters = await _extract_mkv_metadata(
                reader,
                allow_chapters_seek=not bool(probe_chapters),
            )
        elif is_mp4:
            kfs, native_chapters = await _extract_mp4_info(reader, start_time=initial_start)

        scan_end_t = 0.0
        tail_dur = 0.0
        if not kfs and 0 < file_size <= _UNINDEXED_SCAN_MAX_BYTES:
            async with _get_ffmpeg_sem():
                scan_kfs, scan_end_t = await _ffprobe_keyframes_url(url)
            if scan_kfs:
                kfs = scan_kfs

        first_astream = astreams[0] if astreams else None
        fmt_start, ref_start, duration = _resolve_part_timing(
            fmt, vstream, first_astream, kfs, file_size, scan_end_t=scan_end_t, tail_dur=0.0, is_mkv=is_mkv
        )
        # Always probe MKV tail for unindexed/large non-reset splits so fmt.duration isn't doubled.
        if is_mkv and (duration <= 0 or ref_start > 1.0):
            tail_dur = await _probe_mkv_tail_duration(reader, timecode_scale, ref_start)
            fmt_start, ref_start, duration = _resolve_part_timing(
                fmt, vstream, first_astream, kfs, file_size, scan_end_t=scan_end_t, tail_dur=tail_dur, is_mkv=is_mkv
            )

        segments = _build_segments_from_keyframes(kfs, duration, start_time=ref_start)
        vcodec = ((vstream or {}).get("codec_name") or "").strip().lower() or None
        offset_time = round(total_duration, 6)

        part_astreams_all.append(astreams)
        part_raw_chapters_all.append((native_chapters or probe_chapters, offset_time, ref_start, duration))

        parts_plan.append({
            "msg_id": mid,
            "filename": fn,
            "size": file_size,
            "file_uid": getattr(media, "file_unique_id", None) or "",
            "duration": duration,
            "offset_time": offset_time,
            "start_time": ref_start,
            "fmt_start": fmt_start,
            "vcodec": vcodec,
            "acodec": None,
            "sample_rate": None,
            "channels": None,
            "audio_map_idx": None,
            "audio_copy": True,
            "audio_tracks_map": {},
            "subtitle_tracks_map": part_sub_map,
            "is_ts": is_ts,
            "indexed": bool(kfs),
            "segments": segments,
        })
        total_duration += duration
        total_size += file_size

    # Require ALL parts to probe cleanly before persisting a 7-day plan.
    if (
        total_duration <= 0
        or not parts_plan
        or not all(p["duration"] > 0 and p["segments"] for p in parts_plan)
    ):
        _check_tg_cooldown()
        raise HTTPException(status_code=502, detail="Unable to probe all video parts for HLS stitching")

    # Skip silent Part 0 when picking canonical audio tracks.
    canonical_astreams = next((a for a in part_astreams_all if a), [])
    audio_tracks = _build_canonical_audio_tracks(canonical_astreams)
    used_per_part = [set() for _ in parts_plan]

    for track in audio_tracks:
        t_idx = track["index"]
        t_key = str(t_idx)
        sigs = []
        matched = []
        for p_idx, p_astreams in enumerate(part_astreams_all):
            astream, a_map_idx = _match_audio_stream_for_track(track, p_astreams, used_per_part[p_idx])
            if a_map_idx is not None:
                used_per_part[p_idx].add(a_map_idx)
            acodec = ((astream or {}).get("codec_name") or "").strip().lower() or None
            aprofile = ((astream or {}).get("profile") or "").strip().lower()
            alayout = ((astream or {}).get("channel_layout") or "").strip().lower()
            sr = _safe_int((astream or {}).get("sample_rate"), 0) or None
            ch = _safe_int((astream or {}).get("channels"), 0) or None
            sigs.append((acodec, sr, ch, aprofile, alayout) if astream else None)
            matched.append((a_map_idx, acodec, sr, ch, aprofile))

        non_null_sigs = [s for s in sigs if s is not None]
        if not non_null_sigs:
            track_copy = True
        elif len(non_null_sigs) != len(sigs):
            track_copy = False
        else:
            first_sig = non_null_sigs[0]
            aac_profile_ok = (first_sig[0] != "aac") or (first_sig[3] in ("", "lc", "aac lc"))
            track_copy = (
                first_sig[0] in _TS_COPY_AUDIO_CODECS
                and aac_profile_ok
                and all(s == first_sig for s in non_null_sigs)
            )

        for p_idx, (a_map_idx, acodec, sr, ch, aprofile) in enumerate(matched):
            parts_plan[p_idx]["audio_tracks_map"][t_key] = {
                "audio_map_idx": a_map_idx,
                "acodec": acodec,
                "aprofile": aprofile,
                "sample_rate": sr,
                "channels": ch,
                "audio_copy": track_copy,
                "target_ac": None if track_copy else _TARGET_AAC_AC,
                "target_ar": None if track_copy else _TARGET_AAC_AR,
            }

    default_audio_idx = 0
    for tr in audio_tracks:
        if bool(tr.get("default")):
            default_audio_idx = int(tr["index"])
            break

    for p in parts_plan:
        cfg_def = _part_audio_cfg(p, default_audio_idx)
        p["audio_map_idx"] = cfg_def.get("audio_map_idx")
        p["acodec"] = cfg_def.get("acodec")
        p["sample_rate"] = cfg_def.get("sample_rate")
        p["channels"] = cfg_def.get("channels")
        p["audio_copy"] = cfg_def.get("audio_copy", True)
        p["target_ac"] = cfg_def.get("target_ac")
        p["target_ar"] = cfg_def.get("target_ar")

    primary_vstream = next((v for v in part_vstreams_all if v), None)
    vcodecs = {p["vcodec"] for p in parts_plan if p.get("vcodec")}
    seg_type = _effective_hls_segment_type()
    use_fmp4 = seg_type == "fmp4"
    allowed_v = _SUPPORTED_FMP4_VIDEO_CODECS if use_fmp4 else _SUPPORTED_TS_VIDEO_CODECS
    unsupported_v = sorted(vc for vc in vcodecs if vc not in allowed_v)
    hls_supported = True
    warning = None
    if not primary_vstream:
        hls_supported = False
        warning = "No video stream found for HLS; use Direct Part playback"
    elif unsupported_v:
        hls_supported = False
        if use_fmp4:
            warning = f"Video codec ({', '.join(unsupported_v)}) is not supported in HLS; use Direct Part playback"
        else:
            warning = "AV1/VP9 or non-MPEG-TS video codec is not supported in MPEG-TS HLS; use Direct Part playback"

    cfg_def0 = _part_audio_cfg(parts_plan[0], default_audio_idx)
    codec_parts = []
    v_rfc = _video_rfc6381(primary_vstream)
    if v_rfc:
        codec_parts.append(v_rfc)
    a_rfc = _audio_rfc6381(cfg_def0.get("acodec"), cfg_def0.get("aprofile") or "", bool(cfg_def0.get("audio_copy", True)))
    if a_rfc:
        codec_parts.append(a_rfc)
    codecs_str = ",".join(codec_parts)
    hdr_label = _detect_hdr(primary_vstream)

    unified_audio_copy = parts_plan[0]["audio_copy"] if parts_plan else True

    raw_merged_chapters = []
    for raw_ch, offset_time, ref_start, dur in part_raw_chapters_all:
        raw_merged_chapters.extend(_normalize_part_chapters(raw_ch, offset_time, ref_start, dur))
    chapters = _merge_chapters(raw_merged_chapters, round(total_duration, 6))

    plan = {
        "version": _PLAN_VERSION,
        "chat_id": str(chat_id),
        "msg_ids": msg_ids_str,
        "parts": parts_plan,
        "audio_tracks": audio_tracks,
        "default_audio_idx": default_audio_idx,
        "subtitle_tracks": canonical_subs,
        "chapters": chapters,
        "total_duration": round(total_duration, 6),
        "total_size": total_size,
        "audio_copy": unified_audio_copy,
        "hls_supported": hls_supported,
        "hls_segment_type": "fmp4" if use_fmp4 else "ts",
        "warning": warning,
        "codecs": codecs_str,
        "hdr": hdr_label,
    }
    logger.info(
        f"Built HLS plan v{_PLAN_VERSION} for {cache_key}: {len(parts_plan)} parts, "
        f"total={total_duration:.1f}s, supported={hls_supported}, codecs={codecs_str or '-'}, "
        f"audio_tracks={len(audio_tracks)}, sub_tracks={len(canonical_subs)}, "
        f"chapters={len(chapters)}, audio_copy={unified_audio_copy}, "
        f"segs={sum(len(p['segments']) for p in parts_plan)}"
    )
    cache.cache_set("hls_plan", cache_key, plan, ttl=7 * 86400)
    return plan


# ---------------------------------------------------------------------------
# Rolling -f hls PartSession + bounded LRU segment cache + smart prefetch
# ---------------------------------------------------------------------------

def _cache_put_segment(key: tuple, data: bytes):
    global _seg_cache_bytes
    max_bytes = _seg_cache_limit_bytes()
    if not data or len(data) > max_bytes:
        return
    if key in _seg_cache:
        _seg_cache_bytes -= len(_seg_cache.pop(key))
    _seg_cache[key] = data
    _seg_cache_bytes += len(data)
    while len(_seg_cache) > _MAX_SEG_CACHE_ITEMS or _seg_cache_bytes > max_bytes:
        _, old = _seg_cache.popitem(last=False)
        _seg_cache_bytes -= len(old)
    _seg_cache_bytes = max(0, _seg_cache_bytes)


def _prune_old_segments(temp_dir: str, min_keep_idx: int) -> None:
    try:
        with os.scandir(temp_dir) as it:
            for entry in it:
                if entry.name.startswith("seg_") and entry.name.endswith(".ts"):
                    try:
                        idx = int(entry.name[4:-3])
                        if idx < min_keep_idx:
                            os.unlink(entry.path)
                    except (ValueError, OSError):
                        pass
    except OSError:
        pass


def _dir_size_and_unconsumed(temp_dir: str, target_idx: int) -> Tuple[int, int]:
    total = 0
    unconsumed_after = 0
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
                        if idx > target_idx:
                            unconsumed_after += 1
                    except ValueError:
                        pass
    except OSError:
        pass
    return total, unconsumed_after


class _PartSession:
    """One rolling ffmpeg process producing clean, gap-free MPEG-TS (or audio-only) segments."""

    def __init__(
        self,
        key: tuple,
        plan: dict,
        p_idx: int,
        base_s_idx: int,
        local_base: str,
        audio_idx: int = 0,
        audio_only: bool = False,
    ):
        self.key = key
        self.plan = plan
        self.p_idx = p_idx
        self.audio_idx = audio_idx
        self.audio_only = bool(audio_only)
        self.use_segment_muxer = bool(audio_only)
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

    def _is_seg_ready(self, s_idx: int) -> bool:
        path = self.seg_path(s_idx)
        if not os.path.exists(path):
            return False
        if not self.use_segment_muxer:
            # -f hls uses atomic temp_file rename so existence guarantees completion.
            return True
        # -f segment writes in place: treat as complete once next segment exists or ffmpeg exited.
        if os.path.exists(self.seg_path(s_idx + 1)):
            return True
        if self.proc is not None and self.proc.returncode is not None:
            return True
        return False

    def can_serve(self, s_idx: int) -> bool:
        if self.closed or s_idx < self.base_s_idx:
            return False
        if self._is_seg_ready(s_idx):
            return True
        if s_idx <= self.last_served_idx:
            return False
        if self.proc is not None and self.proc.returncode is None:
            return s_idx <= max(self.last_served_idx, self.max_emitted_idx) + 3
        return False

    async def start(self):
        part = self.part
        audio_cfg = _part_audio_cfg(part, self.audio_idx)
        t_start, t_end = part["segments"][self.base_s_idx]
        part_ref_start = float(part.get("start_time") or 0.0)
        fmt_start = float(part.get("fmt_start") or 0.0)
        part_url = _local_part_url(self.local_base, self.plan["chat_id"], part["msg_id"], part["filename"])

        cmd = ["ffmpeg", "-y", "-v", "error", "-nostdin", "-rw_timeout", "15000000", "-threads", "1"]
        is_mid_seek = self.base_s_idx > 0
        if is_mid_seek:
            rel_start = max(0.0, t_start - fmt_start)
            if rel_start > 0.05:
                if self.audio_only:
                    cmd.extend(["-ss", f"{rel_start:.6f}"])
                else:
                    # Nudge past B-frame DTS reorder offset so -noaccurate_seek hits target keyframe.
                    nudge = min(0.16, max(0.05, (t_end - t_start) * 0.02))
                    cmd.extend(["-ss", f"{rel_start + nudge:.6f}", "-noaccurate_seek"])
        cmd.extend(["-i", part_url])

        audio_map_idx = audio_cfg.get("audio_map_idx")
        if self.audio_only:
            if audio_map_idx is None:
                raise HTTPException(status_code=404, detail="Audio track not found")
            cmd.extend(["-vn", "-map", f"0:a:{audio_map_idx}"])
        else:
            cmd.extend(["-map", "0:V:0"])
            if audio_map_idx is not None:
                cmd.extend(["-map", f"0:a:{audio_map_idx}?"])
            cmd.extend(["-c:v", "copy"])

        if audio_map_idx is not None:
            if audio_cfg.get("audio_copy", True):
                cmd.extend(["-c:a", "copy"])
            else:
                ac = int(audio_cfg.get("target_ac") or _TARGET_AAC_AC)
                ar = int(audio_cfg.get("target_ar") or _TARGET_AAC_AR)
                cmd.extend([
                    "-c:a", "aac",
                    "-ac", str(ac),
                    "-ar", str(ar),
                    "-b:a", _TARGET_AAC_BITRATE,
                    "-af", "aresample=async=1",
                ])

        if is_mid_seek:
            # Preserve container timestamps shifted relative to part_ref_start so PTS matches playlist timeline.
            cmd.append("-copyts")
            if part_ref_start > 0.0:
                cmd.extend(["-output_ts_offset", f"{-part_ref_start:.6f}"])

        seg_pattern = os.path.join(self.temp_dir, "seg_%05d.ts")
        # Force MPEG-TS output because fMP4 playlists/init.mp4 are not yet emitted.
        use_fmp4 = False
        self.use_segment_muxer = self.audio_only or (is_mid_seek and not use_fmp4)
        if self.use_segment_muxer:
            # Use exact planned segment boundary cuts on mid-seek (video & audio-only) so
            # segment indices and durations never drift from playlist.m3u8 / audio/{idx}.m3u8.
            ref_origin = part_ref_start if part_ref_start > 0.0 else fmt_start
            cuts = [f"{max(0.001, seg_end - ref_origin):.6f}" for _, seg_end in part["segments"][self.base_s_idx:-1]]
            cmd.extend(["-muxdelay", "0", "-muxpreload", "0", "-f", "segment", "-segment_format", "mpegts"])
            if cuts:
                cmd.extend(["-segment_times", ",".join(cuts)])
            else:
                cmd.extend(["-segment_time", f"{max(1.0, t_end - t_start):.6f}"])
            cmd.extend([
                "-segment_start_number", str(self.base_s_idx),
                seg_pattern,
            ])
        else:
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
            ])
            if use_fmp4:
                cmd.extend(["-hls_segment_type", "fmp4"])
            cmd.append(pl_path)

        try:
            self.proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
                env=_subprocess_env(),
            )
        except FileNotFoundError:
            raise HTTPException(status_code=501, detail="ffmpeg is not available for HLS stitching")
        _active_procs.add(self.proc)
        self.stderr_task = asyncio.create_task(_drain_stream_lines(self.proc.stderr, self.stderr_lines))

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
        disk_limit = _session_disk_limit_bytes()
        missing_retries = 0
        while True:
            self.last_access = time.monotonic()
            # Resume POSIX-paused ffmpeg if idle reaper backpressure had stopped it
            if getattr(self, "_sigstopped", False) and self.proc is not None and self.proc.returncode is None:
                import signal
                sigcont = getattr(signal, "SIGCONT", None)
                pid = getattr(self.proc, "pid", None)
                if sigcont is not None and isinstance(pid, int) and pid > 0:
                    try:
                        os.kill(pid, sigcont)
                    except OSError:
                        pass
                self._sigstopped = False
            if self._is_seg_ready(s_idx):
                def _read_and_unlink(p=path):
                    with open(p, "rb") as f:
                        buf = f.read()
                    try:
                        os.unlink(p)
                    except OSError:
                        pass
                    return buf
                try:
                    data = await asyncio.to_thread(_read_and_unlink)
                except FileNotFoundError:
                    if self.closed:
                        raise asyncio.CancelledError("HLS session closed")
                    missing_retries += 1
                    if (
                        missing_retries < 3
                        and self.proc is not None
                        and self.proc.returncode is None
                        and time.monotonic() < deadline
                    ):
                        await asyncio.sleep(0.05)
                        continue
                    if _sessions.get(self.key) is self:
                        _sessions.pop(self.key, None)
                    await self.close()
                    raise HTTPException(status_code=500, detail="HLS segment missing before read")
                self.last_served_idx = max(self.last_served_idx, s_idx)
                _prune_old_segments(self.temp_dir, max(0, s_idx - 1))
                self._scan_max_emitted()
                if self.proc is not None and self.proc.returncode is not None:
                    _, remaining_unconsumed = _dir_size_and_unconsumed(self.temp_dir, self.last_served_idx)
                    if remaining_unconsumed == 0:
                        if _sessions.get(self.key) is self:
                            _sessions.pop(self.key, None)
                        await self.close()
                if data:
                    return data
                if _sessions.get(self.key) is self:
                    _sessions.pop(self.key, None)
                await self.close()
                raise HTTPException(status_code=500, detail="Empty HLS segment generated")

            if self.closed:
                raise asyncio.CancelledError("HLS session closed")

            # Allow the 1 active awaited target segment to complete (e.g. >64 MB 4K segment);
            # apply backpressure only once ffmpeg has moved ahead of target_idx.
            _prune_old_segments(self.temp_dir, max(0, s_idx - 1))
            if self.proc is not None and self.proc.returncode is None:
                disk_bytes, unconsumed_after = _dir_size_and_unconsumed(self.temp_dir, s_idx)
                if unconsumed_after > 0 and (unconsumed_after >= _MAX_SESSION_AHEAD_SEGS or disk_bytes >= disk_limit):
                    # Active reader is waiting for s_idx while ffmpeg already emitted ahead segments;
                    # SIGSTOP would deadlock this loop, so kill and reap the session.
                    logger.debug(
                        f"Backpressure stopping session {self.key}: unconsumed={unconsumed_after}, disk={disk_bytes}"
                    )
                    await _kill_and_reap(self.proc)

            if self.proc is not None and self.proc.returncode is not None:
                if self._is_seg_ready(s_idx):
                    continue
                err = " | ".join(self.stderr_lines)
                logger.error(f"ffmpeg session {self.key} exited rc={self.proc.returncode} before seg {s_idx}: {err}")
                if _sessions.get(self.key) is self:
                    _sessions.pop(self.key, None)
                await self.close()
                _check_tg_cooldown()
                raise HTTPException(status_code=500, detail="Failed generating HLS segment")

            if time.monotonic() >= deadline:
                logger.error(f"Timed out waiting for HLS segment {self.key}/{s_idx}")
                if _sessions.get(self.key) is self:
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
                await asyncio.wait_for(self.stderr_task, timeout=2.0)
            except Exception:
                pass
        await _kill_and_reap(self.proc)
        try:
            shutil.rmtree(self.temp_dir, ignore_errors=True)
        except Exception:
            pass
        _temp_dirs_created.discard(self.temp_dir)


async def close_all_sessions():
    global _reaper_task
    if _reaper_task is not None and not _reaper_task.done():
        _reaper_task.cancel()
        try:
            await asyncio.wait_for(_reaper_task, timeout=2.0)
        except Exception:
            pass
    _reaper_task = None

    for pkey, task in list(_prefetch_tasks.items()):
        _prefetch_tasks.pop(pkey, None)
        if task is not None and not task.done():
            task.cancel()

    async with _get_sessions_lock():
        sessions = list(_sessions.values())
        _sessions.clear()
    for sess in sessions:
        await sess.close()
    for proc in list(_active_procs):
        await _kill_and_reap(proc)
    if _cleanup_tasks:
        await asyncio.gather(*list(_cleanup_tasks), return_exceptions=True)


async def _session_reaper():
    try:
        while True:
            await asyncio.sleep(_WATCHDOG_INTERVAL_S)
            now = time.monotonic()
            idle_ttl = _session_idle_ttl_s()
            disk_limit = _session_disk_limit_bytes()
            to_close = []
            async with _get_sessions_lock():
                for skey, sess in list(_sessions.items()):
                    if sess.closed or (now - sess.last_access) > idle_ttl:
                        if _sessions.get(skey) is sess:
                            _sessions.pop(skey, None)
                        to_close.append(sess)
                    elif sess.proc is not None and sess.proc.returncode is None:
                        # Apply backpressure even while paused so ffmpeg cannot fill tmpfs while idle
                        disk_bytes, unconsumed_after = _dir_size_and_unconsumed(sess.temp_dir, sess.last_served_idx)
                        if unconsumed_after > 0 and (unconsumed_after >= _MAX_SESSION_AHEAD_SEGS or disk_bytes >= disk_limit):
                            import signal
                            sigstop = getattr(signal, "SIGSTOP", None)
                            pid = getattr(sess.proc, "pid", None)
                            if sigstop is not None and isinstance(pid, int) and pid > 0 and not getattr(sess, "_sigstopped", False):
                                try:
                                    os.kill(pid, sigstop)
                                    sess._sigstopped = True
                                except OSError:
                                    _sessions.pop(skey, None)
                                    to_close.append(sess)
                            elif sigstop is None or not (isinstance(pid, int) and pid > 0):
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


async def _get_or_create_session(
    plan: dict,
    p_idx: int,
    s_idx: int,
    local_base: str,
    audio_idx: int = 0,
    audio_only: bool = False,
) -> _PartSession:
    skey = (plan["chat_id"], plan["msg_ids"], audio_idx, p_idx, bool(audio_only))
    to_close = []
    max_sess = _max_sessions()
    if max_sess == 1 and audio_only:
        # Avoid thrashing video + alternate-audio sessions on every segment in low-memory mode
        max_sess = 2
    elif max_sess == 1 and any(k[4] for k in _sessions if k[0] == plan["chat_id"] and k[1] == plan["msg_ids"]):
        max_sess = 2

    async with _get_sessions_lock():
        existing = _sessions.get(skey)
        if existing and existing.can_serve(s_idx):
            _sessions.move_to_end(skey)
            existing.last_access = time.monotonic()
            return existing

        if existing:
            if _sessions.get(skey) is existing:
                _sessions.pop(skey, None)
            to_close.append(existing)

        while len(_sessions) >= max_sess:
            _, evicted = _sessions.popitem(last=False)
            to_close.append(evicted)

        start_s_idx = 0 if s_idx <= 2 else s_idx
        sess = _PartSession(
            skey,
            plan,
            p_idx,
            start_s_idx,
            local_base,
            audio_idx=audio_idx,
            audio_only=audio_only,
        )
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


def _prefetch_scope(plan: dict, audio_idx: int, audio_only: bool) -> tuple:
    return (plan["chat_id"], plan["msg_ids"], audio_idx, bool(audio_only))


def _cancel_stale_prefetch(scope_key: tuple, keep_seg_key: Optional[tuple] = None):
    task = _prefetch_tasks.get(scope_key)
    if task and not task.done():
        if getattr(task, "_hls_key", None) != keep_seg_key:
            task.cancel()
            _prefetch_tasks.pop(scope_key, None)


def _seg_cache_key(plan: dict, audio_idx: int, p_idx: int, s_idx: int, audio_only: bool) -> tuple:
    if audio_only:
        return (plan["chat_id"], plan["msg_ids"], audio_idx, p_idx, s_idx, "a")
    return (plan["chat_id"], plan["msg_ids"], audio_idx, p_idx, s_idx)


async def _produce_segment(
    plan: dict,
    p_idx: int,
    s_idx: int,
    local_base: str,
    audio_idx: int = 0,
    audio_only: bool = False,
) -> bytes:
    key = _seg_cache_key(plan, audio_idx, p_idx, s_idx, audio_only)
    if key in _seg_cache:
        _seg_cache.move_to_end(key)
        return _seg_cache[key]

    entry = _inflight.get(key)
    if entry is not None:
        return await entry.wait()

    async def _run_segment() -> bytes:
        async with _get_ffmpeg_sem():
            if key in _seg_cache:
                data = _seg_cache[key]
                _seg_cache.move_to_end(key)
                return data
            sess = await _get_or_create_session(
                plan, p_idx, s_idx, local_base, audio_idx=audio_idx, audio_only=audio_only
            )
            for mid_idx in range(sess.base_s_idx, s_idx):
                mid_key = _seg_cache_key(plan, audio_idx, p_idx, mid_idx, audio_only)
                if mid_idx > sess.last_served_idx and sess._is_seg_ready(mid_idx):
                    mid_data = await sess.read_segment(mid_idx)
                    _cache_put_segment(mid_key, mid_data)
            data = await sess.read_segment(s_idx)
            _cache_put_segment(key, data)
            return data

    entry = _SharedInflight(_inflight, key, _run_segment())
    _inflight[key] = entry
    return await entry.wait()


def _schedule_prefetch(
    plan: dict,
    p_idx: int,
    s_idx: int,
    local_base: str,
    audio_idx: int = 0,
    audio_only: bool = False,
):
    nxt_p, nxt_s = p_idx, s_idx + 1
    if nxt_s >= len(plan["parts"][p_idx]["segments"]):
        nxt_p = p_idx + 1
        nxt_s = 0
    if nxt_p >= len(plan["parts"]):
        return
    key = _seg_cache_key(plan, audio_idx, nxt_p, nxt_s, audio_only)
    if key in _seg_cache or key in _inflight:
        return

    scope_key = _prefetch_scope(plan, audio_idx, audio_only)
    _cancel_stale_prefetch(scope_key, keep_seg_key=key)

    async def _run():
        try:
            await _produce_segment(plan, nxt_p, nxt_s, local_base, audio_idx=audio_idx, audio_only=audio_only)
        except (asyncio.CancelledError, Exception):
            pass

    task = asyncio.create_task(_run())
    task._hls_key = key
    _prefetch_tasks[scope_key] = task

    def _done(t):
        if _prefetch_tasks.get(scope_key) is t:
            _prefetch_tasks.pop(scope_key, None)

    task.add_done_callback(_done)


# ---------------------------------------------------------------------------
# Embedded text subtitle extraction & offset-aligned WebVTT merging
# ---------------------------------------------------------------------------

_VTT_TS_RE = re.compile(r"^(?:(\d+):)?(\d{2}):(\d{2})[.,](\d{3})$")
_VTT_CUE_RE = re.compile(
    r"^\s*((?:\d+:)?\d{2}:\d{2}[.,]\d{3})\s*-->\s*((?:\d+:)?\d{2}:\d{2}[.,]\d{3})(.*)$"
)


def _sub_cache_put(key: tuple, data: bytes) -> None:
    global _sub_cache_bytes
    max_bytes = _sub_cache_limit_bytes()
    if not data or max_bytes <= 0 or len(data) > _MAX_SINGLE_SUB_BYTES or len(data) > max_bytes:
        return
    if key in _sub_cache:
        _sub_cache_bytes -= len(_sub_cache.pop(key))
    _sub_cache[key] = data
    _sub_cache.move_to_end(key)
    _sub_cache_bytes += len(data)
    while len(_sub_cache) > _MAX_SUB_CACHE_ITEMS or _sub_cache_bytes > max_bytes:
        _, old = _sub_cache.popitem(last=False)
        _sub_cache_bytes -= len(old)
    _sub_cache_bytes = max(0, _sub_cache_bytes)


def _parse_vtt_ts(raw: str) -> Optional[float]:
    m = _VTT_TS_RE.match(raw.strip())
    if not m:
        return None
    hrs = int(m.group(1) or 0)
    mins = int(m.group(2))
    secs = int(m.group(3))
    ms = int(m.group(4))
    return hrs * 3600.0 + mins * 60.0 + secs + ms / 1000.0


def _format_vtt_ts(seconds: float) -> str:
    total_ms = max(0, int(round(seconds * 1000.0)))
    hrs, rem = divmod(total_ms, 3_600_000)
    mins, rem = divmod(rem, 60_000)
    secs, ms = divmod(rem, 1000)
    return f"{hrs:02d}:{mins:02d}:{secs:02d}.{ms:03d}"


def _effective_vtt_offset(raw_vtt: str, offset_time: float, ref_start: float) -> float:
    """Subtract ref_start for non-reset split parts whose cues retain container PTS."""
    if ref_start <= 1.0 or not raw_vtt:
        return offset_time
    first_cue = None
    for line in raw_vtt.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        m = _VTT_CUE_RE.match(line)
        if m:
            first_cue = _parse_vtt_ts(m.group(1))
            if first_cue is not None:
                break
    if first_cue is not None and first_cue < max(0.0, ref_start - 1.5):
        return offset_time
    return offset_time - ref_start


def _shift_and_merge_vtt(part_vtts: List[Tuple[str, float]]) -> str:
    """Shift each part's WebVTT cues by its offset_time and merge in chronological order."""
    cues = []
    for raw_text, offset_sec in part_vtts:
        if not raw_text:
            continue
        normalized = raw_text.replace("\r\n", "\n").replace("\r", "\n")
        if normalized.startswith("\ufeff"):
            normalized = normalized[1:]
        blocks = re.split(r"\n{2,}", normalized.strip())
        for block in blocks:
            lines = [ln for ln in block.split("\n")]
            if not lines:
                continue
            head = lines[0].strip()
            if head.startswith(("WEBVTT", "NOTE", "STYLE", "REGION")):
                continue
            timing_idx = None
            m = _VTT_CUE_RE.match(lines[0])
            if m:
                timing_idx = 0
            elif len(lines) >= 2:
                m = _VTT_CUE_RE.match(lines[1])
                if m:
                    timing_idx = 1
            if timing_idx is None or m is None:
                continue
            st = _parse_vtt_ts(m.group(1))
            en = _parse_vtt_ts(m.group(2))
            if st is None or en is None:
                continue
            st_shifted = max(0.0, st + offset_sec)
            en_shifted = max(0.0, en + offset_sec)
            if en_shifted <= st_shifted:
                continue
            settings = m.group(3).rstrip()
            payload = "\n".join(lines[timing_idx + 1:]).strip("\n")
            if not payload.strip():
                continue
            cues.append((st_shifted, en_shifted, settings, payload))

    cues.sort(key=lambda c: (c[0], c[1]))
    out = ["WEBVTT\nX-TIMESTAMP-MAP=MPEGTS:0,LOCAL:00:00:00.000"]
    for st, en, settings, payload in cues:
        out.append(f"{_format_vtt_ts(st)} --> {_format_vtt_ts(en)}{settings}\n{payload}")
    return "\n\n".join(out) + "\n"


async def _extract_part_vtt(url: str, stream_index: int) -> str:
    """Extract one embedded text subtitle stream as WebVTT with strict size cap, timeout, and reaping."""
    cmd = [
        "ffmpeg", "-y", "-v", "error", "-nostdin",
        "-rw_timeout", "15000000",
        "-threads", "1",
        "-copyts",
        "-i", url,
        "-map", f"0:{stream_index}",
        "-c:s", "webvtt",
        "-f", "webvtt",
        "pipe:1",
    ]
    proc = None
    stderr_lines: deque = deque(maxlen=20)
    stderr_task: Optional[asyncio.Task] = None

    async def _read_bounded_stdout() -> bytes:
        buf = bytearray()
        while proc is not None and proc.stdout is not None:
            chunk = await proc.stdout.read(65536)
            if not chunk:
                break
            if len(buf) + len(chunk) > _MAX_SINGLE_SUB_BYTES:
                raise HTTPException(status_code=413, detail="Extracted subtitle exceeds maximum allowed size")
            buf.extend(chunk)
        await proc.wait()
        return bytes(buf)

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=_subprocess_env(),
        )
        _active_procs.add(proc)
        stderr_task = asyncio.create_task(_drain_stream_lines(proc.stderr, stderr_lines))
        stdout = await asyncio.wait_for(_read_bounded_stdout(), timeout=_SUB_EXTRACT_TIMEOUT_S)
        if stderr_task and not stderr_task.done():
            try:
                await asyncio.wait_for(stderr_task, timeout=2.0)
            except Exception:
                pass
        if proc.returncode != 0:
            _check_tg_cooldown()
            err = " | ".join(stderr_lines)
            if err:
                logger.warning(f"Subtitle extraction failed (rc={proc.returncode}): {err}")
            raise HTTPException(status_code=502, detail="Failed extracting embedded subtitle track")
        return stdout.decode("utf-8", errors="ignore")
    except FileNotFoundError:
        raise HTTPException(status_code=501, detail="ffmpeg is not available")
    except asyncio.TimeoutError:
        await _kill_and_reap(proc)
        _check_tg_cooldown()
        raise HTTPException(status_code=504, detail="Timed out extracting embedded subtitle track")
    except asyncio.CancelledError:
        await _kill_and_reap(proc)
        raise
    except HTTPException:
        await _kill_and_reap(proc)
        raise
    except Exception as e:
        await _kill_and_reap(proc)
        _check_tg_cooldown()
        logger.warning(f"Subtitle extraction error: {e}")
        raise HTTPException(status_code=502, detail="Failed extracting embedded subtitle track")
    finally:
        if stderr_task and not stderr_task.done():
            stderr_task.cancel()
            try:
                await asyncio.wait_for(stderr_task, timeout=2.0)
            except Exception:
                pass
        if proc is not None:
            _active_procs.discard(proc)


async def _get_subtitle_vtt(plan: dict, sub_idx: int, local_base: str) -> bytes:
    chat_val = _to_int_chat(plan["chat_id"])
    msg_ids = plan["msg_ids"]
    mem_key = (plan["chat_id"], msg_ids, sub_idx)
    if mem_key in _sub_cache:
        _sub_cache.move_to_end(mem_key)
        return _sub_cache[mem_key]

    db_key = f"{chat_val}:{msg_ids}:{sub_idx}"
    cached = cache.cache_get("hls_sub", db_key)
    if isinstance(cached, dict) and cached.get("version") == _PLAN_VERSION and isinstance(cached.get("vtt"), str):
        data = cached["vtt"].encode("utf-8")
        if len(data) <= _MAX_SINGLE_SUB_BYTES:
            _sub_cache_put(mem_key, data)
            return data

    # Reject multi-GB or unknown-size linear downloads upfront so subtitle requests never starve Telegram bandwidth.
    for part in plan["parts"]:
        if (part.get("subtitle_tracks_map") or {}).get(str(sub_idx)):
            psize = int(part.get("size") or 0)
            if psize <= 0 or psize > _MAX_SUB_EXTRACT_FILE_BYTES:
                raise HTTPException(
                    status_code=422,
                    detail=(
                        "Embedded subtitle extraction disabled for very large or unknown-size files to avoid "
                        "excess Telegram downloads; upload a companion .srt/.vtt file instead"
                    ),
                )

    entry = _sub_inflight.get(mem_key)
    if entry is not None:
        return await entry.wait()

    _check_tg_cooldown()

    async def _run_sub() -> bytes:
        async with _get_sub_sem():
            if mem_key in _sub_cache:
                data = _sub_cache[mem_key]
                _sub_cache.move_to_end(mem_key)
                return data
            part_vtts = []
            for part in plan["parts"]:
                sub_entry = (part.get("subtitle_tracks_map") or {}).get(str(sub_idx))
                if not sub_entry:
                    continue
                _check_tg_cooldown()
                part_url = _local_part_url(local_base, plan["chat_id"], part["msg_id"], part["filename"])
                raw_vtt = await _extract_part_vtt(part_url, int(sub_entry["stream_index"]))
                eff_offset = _effective_vtt_offset(
                    raw_vtt,
                    float(part.get("offset_time") or 0.0),
                    float(part.get("start_time") or 0.0),
                )
                part_vtts.append((raw_vtt, eff_offset))
            merged_vtt = _shift_and_merge_vtt(part_vtts)
            data = merged_vtt.encode("utf-8")
            if len(data) > _MAX_SINGLE_SUB_BYTES:
                raise HTTPException(status_code=413, detail="Merged subtitle exceeds maximum allowed size")
            _sub_cache_put(mem_key, data)
            cache.cache_set("hls_sub", db_key, {"version": _PLAN_VERSION, "vtt": merged_vtt}, ttl=7 * 86400)
            return data

    entry = _SharedInflight(_sub_inflight, mem_key, _run_sub())
    _sub_inflight[mem_key] = entry
    return await entry.wait()


def _local_base_from_request(request: Request) -> str:
    server = request.scope.get("server")
    host = server[0] if server and len(server) > 0 and isinstance(server[0], str) else ""
    port = server[1] if server and len(server) > 1 and isinstance(server[1], int) and server[1] > 0 else Config.PORT
    if host in ("::1", "::", "[::1]"):
        return f"http://[::1]:{port}"
    return f"http://127.0.0.1:{port}"


def _ensure_hls_supported(plan: dict) -> None:
    if not plan.get("hls_supported", True):
        raise HTTPException(
            status_code=422,
            detail=plan.get("warning") or "Unsupported codec for MPEG-TS HLS; use Direct Part playback",
        )


def _audio_display_name(track: dict) -> str:
    title = (track.get("title") or "").strip()
    if title:
        return _m3u8_quote(title)
    lang = (track.get("language") or "und").strip().lower()
    idx = int(track.get("index", 0))
    label = lang.upper() if lang and lang != "und" else f"Track {idx + 1}"
    codec = (track.get("codec") or "").upper()
    ch = int(track.get("channels") or 0)
    details = []
    if codec:
        details.append(codec)
    if ch > 0:
        details.append(f"{ch}ch")
    return _m3u8_quote(f"{label} ({' '.join(details)})" if details else label)


def _sub_display_name(track: dict) -> str:
    title = (track.get("title") or "").strip()
    if title:
        return _m3u8_quote(title)
    lang = (track.get("language") or "und").strip().lower()
    idx = int(track.get("index", 0))
    return _m3u8_quote(lang.upper() if lang and lang != "und" else f"Subtitle {idx + 1}")


@router.get("/stream/hls/{chat_id}/{message_ids}/info.json")
async def hls_info(chat_id: str, message_ids: str, request: Request, api_key: str = ""):
    _check_api_key(request, api_key)
    if not is_available():
        raise HTTPException(status_code=501, detail="ffmpeg is not available for HLS stitching")
    if await request.is_disconnected():
        return Response(status_code=499)

    local_base = _local_base_from_request(request)
    plan = await get_hls_plan(chat_id, message_ids, local_base)
    parts = plan.get("parts") or []
    p0 = parts[0] if parts else {}
    payload = {
        "hls_supported": bool(plan.get("hls_supported", True)),
        "warning": plan.get("warning"),
        "codecs": plan.get("codecs") or "",
        "vcodec": p0.get("vcodec"),
        "acodec": p0.get("acodec"),
        "hdr": plan.get("hdr"),
        "total_duration": float(plan.get("total_duration") or 0.0),
        "parts_count": len(parts),
        "audio_tracks": plan.get("audio_tracks") or [],
        "subtitle_tracks": plan.get("subtitle_tracks") or [],
        "chapters": plan.get("chapters") or [],
    }
    body = json.dumps(payload).encode("utf-8")
    return Response(
        content=body,
        media_type="application/json",
        headers=_hls_headers({"Content-Length": str(len(body))}),
    )


@router.api_route("/stream/hls/{chat_id}/{message_ids}/master.m3u8", methods=["GET", "HEAD"])
async def hls_master(chat_id: str, message_ids: str, request: Request, api_key: str = ""):
    actual_key = _check_api_key(request, api_key)
    if not is_available():
        raise HTTPException(status_code=501, detail="ffmpeg is not available for HLS stitching")
    if await request.is_disconnected():
        return Response(status_code=499)

    local_base = _local_base_from_request(request)
    plan = await get_hls_plan(chat_id, message_ids, local_base)
    _ensure_hls_supported(plan)
    audio_tracks = plan.get("audio_tracks") or []
    subtitle_tracks = plan.get("subtitle_tracks") or []

    is_fmp4 = plan.get("hls_segment_type") == "fmp4"
    lines = [
        "#EXTM3U",
        f"#EXT-X-VERSION:{7 if is_fmp4 else 4}",
    ]
    if is_fmp4:
        lines.append("#EXT-X-INDEPENDENT-SEGMENTS")

    default_audio_idx = int(plan.get("default_audio_idx") or 0)
    if audio_tracks and not any(int(tr["index"]) == default_audio_idx for tr in audio_tracks):
        default_audio_idx = int(audio_tracks[0]["index"])

    for tr in audio_tracks:
        t_idx = int(tr["index"])
        is_def = (t_idx == default_audio_idx)
        attrs = [
            "TYPE=AUDIO",
            'GROUP-ID="audio"',
            f'NAME="{_audio_display_name(tr)}"',
            f'LANGUAGE="{_m3u8_quote(tr.get("language") or "und")}"',
            f"DEFAULT={'YES' if is_def else 'NO'}",
            "AUTOSELECT=YES",
        ]
        ch = int(tr.get("channels") or 0)
        if ch > 0:
            attrs.append(f'CHANNELS="{ch}"')
        # Omit URI on the default muxed track so players never double-download video segments;
        # alternate tracks point to genuine audio-only (-vn) MPEG-TS playlists.
        if not is_def:
            uri = f"audio/{t_idx}.m3u8{_query_suffix(actual_key, request)}"
            attrs.append(f'URI="{uri}"')
        lines.append(f"#EXT-X-MEDIA:{','.join(attrs)}")

    for sub in subtitle_tracks:
        s_idx = int(sub["index"])
        uri = f"subs/{s_idx}.m3u8{_query_suffix(actual_key, request)}"
        attrs = [
            "TYPE=SUBTITLES",
            'GROUP-ID="subs"',
            f'NAME="{_sub_display_name(sub)}"',
            f'LANGUAGE="{_m3u8_quote(sub.get("language") or "und")}"',
            "DEFAULT=NO",
            "AUTOSELECT=YES",
            "FORCED=NO",
            f'URI="{uri}"',
        ]
        lines.append(f"#EXT-X-MEDIA:{','.join(attrs)}")

    total_dur = max(1.0, float(plan.get("total_duration") or 1.0))
    total_size = max(0, int(plan.get("total_size") or 0))
    avg_bandwidth = max(256000, int((total_size * 8.0) / total_dur))
    peak_bandwidth = max(avg_bandwidth, int(avg_bandwidth * 1.25))
    stream_attrs = [f"BANDWIDTH={peak_bandwidth}", f"AVERAGE-BANDWIDTH={avg_bandwidth}"]
    codecs_str = (plan.get("codecs") or "").strip()
    if codecs_str:
        stream_attrs.append(f'CODECS="{_m3u8_quote(codecs_str)}"')
    if audio_tracks:
        stream_attrs.append('AUDIO="audio"')
    if subtitle_tracks:
        stream_attrs.append('SUBTITLES="subs"')
    lines.append(f"#EXT-X-STREAM-INF:{','.join(stream_attrs)}")
    lines.append(f"playlist.m3u8{_query_suffix(actual_key, request, audio_idx=default_audio_idx)}")

    content_str = "\n".join(lines) + "\n"
    if request.method == "HEAD":
        return Response(status_code=200, media_type="application/vnd.apple.mpegurl", headers=_hls_headers())
    return Response(
        content=content_str,
        media_type="application/vnd.apple.mpegurl",
        headers=_hls_headers(),
    )


def _render_vod_playlist(plan: dict, seg_uri_builder) -> str:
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
            lines.append(seg_uri_builder(p_idx, s_idx))
    lines.append("#EXT-X-ENDLIST")
    return "\n".join(lines) + "\n"


@router.api_route("/stream/hls/{chat_id}/{message_ids}/playlist.m3u8", methods=["GET", "HEAD"])
async def hls_playlist(chat_id: str, message_ids: str, request: Request, api_key: str = ""):
    actual_key = _check_api_key(request, api_key)
    if not is_available():
        raise HTTPException(status_code=501, detail="ffmpeg is not available for HLS stitching")
    if await request.is_disconnected():
        return Response(status_code=499)

    _parse_audio_idx_param(request)
    local_base = _local_base_from_request(request)
    plan = await get_hls_plan(chat_id, message_ids, local_base)
    _ensure_hls_supported(plan)
    audio_idx = _parse_audio_idx_param(request, plan)

    if request.method == "HEAD":
        return Response(status_code=200, media_type="application/vnd.apple.mpegurl", headers=_hls_headers())
    qs = _query_suffix(actual_key, request, audio_idx=audio_idx if audio_idx > 0 else None)
    body = _render_vod_playlist(plan, lambda p_idx, s_idx: f"seg/{p_idx}/{s_idx}.ts{qs}")

    return Response(
        content=body,
        media_type="application/vnd.apple.mpegurl",
        headers=_hls_headers(),
    )


@router.get("/stream/hls/{chat_id}/{message_ids}/audio/{audio_idx}.m3u8")
async def hls_audio_playlist(
    chat_id: str,
    message_ids: str,
    audio_idx: int,
    request: Request,
    api_key: str = "",
):
    actual_key = _check_api_key(request, api_key)
    if not is_available():
        raise HTTPException(status_code=501, detail="ffmpeg is not available")
    if audio_idx < 0:
        raise HTTPException(status_code=400, detail="Invalid audio track index")
    if await request.is_disconnected():
        return Response(status_code=499)

    local_base = _local_base_from_request(request)
    plan = await get_hls_plan(chat_id, message_ids, local_base)
    _ensure_hls_supported(plan)
    atracks = plan.get("audio_tracks") or []
    if audio_idx >= len(atracks):
        raise HTTPException(status_code=404, detail="Audio track not found")

    qs = _query_suffix(actual_key, request)
    body = _render_vod_playlist(plan, lambda p_idx, s_idx: f"{audio_idx}/{p_idx}/{s_idx}.ts{qs}")

    return Response(
        content=body,
        media_type="application/vnd.apple.mpegurl",
        headers=_hls_headers(),
    )


@router.get("/stream/hls/{chat_id}/{message_ids}/audio/{audio_idx}/{part_idx}/{seg_idx}.ts")
async def hls_audio_segment(
    chat_id: str,
    message_ids: str,
    audio_idx: int,
    part_idx: int,
    seg_idx: int,
    request: Request,
    api_key: str = "",
):
    _check_api_key(request, api_key)
    if audio_idx < 0:
        raise HTTPException(status_code=400, detail="Invalid audio track index")
    if await request.is_disconnected():
        return Response(status_code=499)

    from streaming import check_bandwidth_cap, _bandwidth_exceeded_response, _record_bandwidth_bytes
    allowed, bw_info = check_bandwidth_cap()
    if not allowed:
        return _bandwidth_exceeded_response(bw_info)
    if not is_available():
        raise HTTPException(status_code=501, detail="ffmpeg is not available")

    local_base = _local_base_from_request(request)
    plan = await get_hls_plan(chat_id, message_ids, local_base)
    _ensure_hls_supported(plan)
    atracks = plan.get("audio_tracks") or []
    if audio_idx >= len(atracks):
        raise HTTPException(status_code=404, detail="Audio track not found")

    if part_idx < 0 or part_idx >= len(plan["parts"]):
        raise HTTPException(status_code=404, detail="Invalid part index")
    part = plan["parts"][part_idx]
    if seg_idx < 0 or seg_idx >= len(part["segments"]):
        raise HTTPException(status_code=404, detail="Invalid segment index")

    if await request.is_disconnected():
        return Response(status_code=499)

    scope_key = _prefetch_scope(plan, audio_idx, audio_only=True)
    fg_key = _seg_cache_key(plan, audio_idx, part_idx, seg_idx, audio_only=True)
    _cancel_stale_prefetch(scope_key, keep_seg_key=fg_key)

    data = await _produce_segment(plan, part_idx, seg_idx, local_base, audio_idx=audio_idx, audio_only=True)
    if await request.is_disconnected():
        return Response(status_code=499)
    _schedule_prefetch(plan, part_idx, seg_idx, local_base, audio_idx=audio_idx, audio_only=True)
    _record_bandwidth_bytes(len(data))

    return Response(
        content=data,
        media_type="video/mp2t",
        headers=_hls_headers({"Content-Length": str(len(data))}),
    )


@router.api_route("/stream/hls/{chat_id}/{message_ids}/subs/{sub_idx}.m3u8", methods=["GET", "HEAD"])
async def hls_subtitle_playlist(
    chat_id: str,
    message_ids: str,
    sub_idx: int,
    request: Request,
    api_key: str = "",
):
    actual_key = _check_api_key(request, api_key)
    if not is_available():
        raise HTTPException(status_code=501, detail="ffmpeg is not available")
    if sub_idx < 0:
        raise HTTPException(status_code=400, detail="Invalid subtitle track index")
    if await request.is_disconnected():
        return Response(status_code=499)

    local_base = _local_base_from_request(request)
    plan = await get_hls_plan(chat_id, message_ids, local_base)
    subs = plan.get("subtitle_tracks") or []
    if sub_idx >= len(subs):
        raise HTTPException(status_code=404, detail="Subtitle track not found")

    total_dur = max(0.001, float(plan.get("total_duration") or 0.001))
    target_dur = max(1, math.ceil(total_dur))
    qs = _query_suffix(actual_key, request)

    lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:3",
        f"#EXT-X-TARGETDURATION:{target_dur}",
        "#EXT-X-MEDIA-SEQUENCE:0",
        "#EXT-X-PLAYLIST-TYPE:VOD",
        f"#EXTINF:{total_dur:.6f},",
        f"{sub_idx}.vtt{qs}",
        "#EXT-X-ENDLIST",
    ]
    content_str = "\n".join(lines) + "\n"
    if request.method == "HEAD":
        return Response(status_code=200, media_type="application/vnd.apple.mpegurl", headers=_hls_headers())
    return Response(
        content=content_str,
        media_type="application/vnd.apple.mpegurl",
        headers=_hls_headers(),
    )


@router.get("/stream/hls/{chat_id}/{message_ids}/subs/{sub_idx}.vtt")
async def hls_subtitle_vtt(
    chat_id: str,
    message_ids: str,
    sub_idx: int,
    request: Request,
    api_key: str = "",
):
    _check_api_key(request, api_key)
    if sub_idx < 0:
        raise HTTPException(status_code=400, detail="Invalid subtitle track index")
    if await request.is_disconnected():
        return Response(status_code=499)

    from streaming import check_bandwidth_cap, _bandwidth_exceeded_response, _record_bandwidth_bytes
    allowed, bw_info = check_bandwidth_cap()
    if not allowed:
        return _bandwidth_exceeded_response(bw_info)
    if not is_available():
        raise HTTPException(status_code=501, detail="ffmpeg is not available")

    local_base = _local_base_from_request(request)
    plan = await get_hls_plan(chat_id, message_ids, local_base)
    subs = plan.get("subtitle_tracks") or []
    if sub_idx >= len(subs):
        raise HTTPException(status_code=404, detail="Subtitle track not found")

    if await request.is_disconnected():
        return Response(status_code=499)

    data = await _get_subtitle_vtt(plan, sub_idx, local_base)
    if await request.is_disconnected():
        return Response(status_code=499)
    _record_bandwidth_bytes(len(data))
    return Response(
        content=data,
        media_type="text/vtt; charset=utf-8",
        headers=_hls_headers({"Content-Length": str(len(data))}),
    )


@router.get("/stream/hls/{chat_id}/{message_ids}/chapters.json")
async def hls_chapters(chat_id: str, message_ids: str, request: Request, api_key: str = ""):
    _check_api_key(request, api_key)
    if not is_available():
        raise HTTPException(status_code=501, detail="ffmpeg is not available")
    if await request.is_disconnected():
        return Response(status_code=499)

    local_base = _local_base_from_request(request)
    plan = await get_hls_plan(chat_id, message_ids, local_base)
    payload = {
        "chapters": plan.get("chapters") or [],
        "total_duration": float(plan.get("total_duration") or 0.0),
    }
    body = json.dumps(payload).encode("utf-8")
    return Response(
        content=body,
        media_type="application/json",
        headers=_hls_headers({"Content-Length": str(len(body))}),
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
    if await request.is_disconnected():
        return Response(status_code=499)

    from streaming import check_bandwidth_cap, _bandwidth_exceeded_response, _record_bandwidth_bytes, record_play
    allowed, bw_info = check_bandwidth_cap()
    if not allowed:
        return _bandwidth_exceeded_response(bw_info)
    if not is_available():
        raise HTTPException(status_code=501, detail="ffmpeg is not available")

    _parse_audio_idx_param(request)
    local_base = _local_base_from_request(request)
    plan = await get_hls_plan(chat_id, message_ids, local_base)
    _ensure_hls_supported(plan)
    audio_idx = _parse_audio_idx_param(request, plan)

    if part_idx < 0 or part_idx >= len(plan["parts"]):
        raise HTTPException(status_code=404, detail="Invalid part index")
    part = plan["parts"][part_idx]
    if seg_idx < 0 or seg_idx >= len(part["segments"]):
        raise HTTPException(status_code=404, detail="Invalid segment index")

    if await request.is_disconnected():
        return Response(status_code=499)

    scope_key = _prefetch_scope(plan, audio_idx, audio_only=False)
    fg_key = _seg_cache_key(plan, audio_idx, part_idx, seg_idx, audio_only=False)
    _cancel_stale_prefetch(scope_key, keep_seg_key=fg_key)

    data = await _produce_segment(plan, part_idx, seg_idx, local_base, audio_idx=audio_idx, audio_only=False)
    if await request.is_disconnected():
        return Response(status_code=499)
    _schedule_prefetch(plan, part_idx, seg_idx, local_base, audio_idx=audio_idx, audio_only=False)
    _record_bandwidth_bytes(len(data))

    t0, _ = part["segments"][seg_idx]
    elapsed = part["offset_time"] + max(0.0, t0 - float(part.get("start_time") or 0.0))
    total_dur = plan["total_duration"] or 1.0
    virtual_pos = int((elapsed / total_dur) * plan["total_size"])
    chat_val = _to_int_chat(chat_id)
    canon_ids = plan["msg_ids"]
    meta_id = f"tgfile_{chat_val}_{canon_ids}" if len(plan["parts"]) == 1 else f"tgfile_split_{chat_val}_{canon_ids}"
    record_play(
        request,
        f"hls:{chat_val}:{canon_ids}",
        meta_id,
        plan["parts"][0]["filename"],
        plan["total_size"],
        virtual_pos,
        chat_val,
        plan["parts"][0]["msg_id"],
        profile=str(request.query_params.get("profile", "") or getattr(request.state, "profile", "") or "").strip()[:64],
    )

    return Response(
        content=data,
        media_type="video/mp2t",
        headers=_hls_headers({"Content-Length": str(len(data))}),
    )

