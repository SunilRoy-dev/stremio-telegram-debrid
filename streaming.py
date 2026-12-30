import re
import hmac
import math
import time
import asyncio
import logging
import zipfile
import urllib.parse
from collections import OrderedDict
from typing import List, Optional, Tuple

from fastapi import APIRouter, Request, HTTPException, Response
from fastapi.responses import JSONResponse, StreamingResponse
from pyrogram.errors import FileReferenceExpired, FloodWait

import cache
from config import Config
from tg_client import tg_client_manager
import utils as _utils
from utils import infer_video_mime, get_message_filename
from zip_helper import (
    list_zip_files,
    TelegramSeekableReader,
    get_zip_entry_data_offset,
    zip_compressed_generator,
)

logger = logging.getLogger("streaming")

router = APIRouter()

BLOCK_SIZE = 1024 * 1024
_DEFAULT_BLOCK_CACHE_BYTES = 32 * 1024 * 1024
_MAX_CACHED_BLOCKS = 32
_MAX_SUBTITLE_BYTES = 20 * 1024 * 1024
_DEFAULT_SUB_CACHE_BYTES = 8 * 1024 * 1024
_MAX_SUB_CACHE_ITEMS = 16
_TEXT_SUB_EXTS = (".srt", ".vtt", ".ass", ".ssa", ".sub")
_VOBSUB_PACK_MAGIC = b"\x00\x00\x01\xba"
_MAX_SPLIT_PARTS = 32
_PROBE_FAIL_BACKOFF_S = 60.0
_block_cache: OrderedDict = OrderedDict()
_sub_cache: OrderedDict = OrderedDict()
_sub_enc_cache: OrderedDict = OrderedDict()
_probe_fail_until: dict = {}
_background_tasks = set()


def _to_int_chat(chat_id):
    fn = getattr(_utils, "to_int_chat", None)
    if callable(fn):
        return fn(chat_id)
    try:
        return int(chat_id)
    except (ValueError, TypeError):
        return chat_id


def _block_cache_max_bytes() -> int:
    fn = getattr(Config, "block_cache_max_bytes", None)
    if callable(fn):
        try:
            return max(BLOCK_SIZE, int(fn()))
        except (TypeError, ValueError):
            pass
    return _DEFAULT_BLOCK_CACHE_BYTES


def _sub_cache_max_bytes() -> int:
    fn = getattr(Config, "sub_cache_max_bytes", None)
    if callable(fn):
        try:
            return max(0, int(fn()))
        except (TypeError, ValueError):
            pass
    return _DEFAULT_SUB_CACHE_BYTES


def _block_cache_get(key: tuple) -> Optional[bytes]:
    if key in _block_cache:
        _block_cache.move_to_end(key)
        return _block_cache[key]
    return None


def _block_cache_put(key: tuple, data: bytes):
    max_bytes = _block_cache_max_bytes()
    if not data or len(data) > BLOCK_SIZE or len(data) > max_bytes:
        return
    if key in _block_cache:
        _block_cache.pop(key, None)
    _block_cache[key] = data
    _block_cache.move_to_end(key)
    total = sum(len(v) for v in _block_cache.values())
    while total > max_bytes and _block_cache:
        _, evicted = _block_cache.popitem(last=False)
        total -= len(evicted)


def _sub_cache_get(key: tuple) -> Optional[bytes]:
    if key in _sub_cache:
        _sub_cache.move_to_end(key)
        if key in _sub_enc_cache:
            _sub_enc_cache.move_to_end(key)
        return _sub_cache[key]
    return None


def _sub_cache_get_encoding(key: tuple) -> str:
    enc = _sub_enc_cache.get(key)
    if enc:
        _sub_enc_cache.move_to_end(key)
        return enc
    return "utf-8"


def _sub_cache_put(key: tuple, data: bytes, encoding: Optional[str] = None):
    max_bytes = _sub_cache_max_bytes()
    if not data or max_bytes <= 0 or len(data) > max_bytes:
        return
    if key in _sub_cache:
        _sub_cache.pop(key, None)
    _sub_cache[key] = data
    _sub_cache.move_to_end(key)
    if encoding:
        _sub_enc_cache.pop(key, None)
        _sub_enc_cache[key] = str(encoding)
        _sub_enc_cache.move_to_end(key)
    total = sum(len(v) for v in _sub_cache.values())
    while (len(_sub_cache) > _MAX_SUB_CACHE_ITEMS or total > max_bytes) and _sub_cache:
        evicted_key, evicted = _sub_cache.popitem(last=False)
        _sub_enc_cache.pop(evicted_key, None)
        total -= len(evicted)
    while len(_sub_enc_cache) > _MAX_SUB_CACHE_ITEMS:
        _sub_enc_cache.popitem(last=False)


def decode_subtitle_to_utf8(raw: bytes) -> Tuple[bytes, str]:
    """Decode subtitle bytes into clean UTF-8 without BOM and return (utf8_bytes, source_encoding)."""
    if not raw:
        return b"", "utf-8"

    if raw.startswith(b"\xef\xbb\xbf"):
        try:
            text = raw.decode("utf-8-sig", errors="strict")
            return text.encode("utf-8"), "utf-8-sig"
        except UnicodeDecodeError:
            pass

    if len(raw) >= 4 and raw.startswith(b"\xff\xfe\x00\x00"):
        try:
            text = raw[4:].decode("utf-32-le", errors="strict")
            return text.encode("utf-8"), "utf-32-le"
        except UnicodeDecodeError:
            pass

    if len(raw) >= 4 and raw.startswith(b"\x00\x00\xfe\xff"):
        try:
            text = raw[4:].decode("utf-32-be", errors="strict")
            return text.encode("utf-8"), "utf-32-be"
        except UnicodeDecodeError:
            pass

    if len(raw) >= 2 and raw.startswith(b"\xff\xfe") and not raw.startswith(b"\xff\xfe\x00\x00"):
        try:
            text = raw[2:].decode("utf-16-le", errors="strict")
            return text.encode("utf-8"), "utf-16-le"
        except UnicodeDecodeError:
            pass

    if len(raw) >= 2 and raw.startswith(b"\xfe\xff"):
        try:
            text = raw[2:].decode("utf-16-be", errors="strict")
            return text.encode("utf-8"), "utf-16-be"
        except UnicodeDecodeError:
            pass

    # Detect BOM-less UTF-16 before strict UTF-8 because NUL bytes are valid UTF-8.
    sample = raw[:4096]
    if len(sample) >= 4 and len(raw) % 2 == 0 and b"\x00" in sample:
        even = sample[0::2]
        odd = sample[1::2]
        even_null_ratio = even.count(0) / len(even)
        odd_null_ratio = odd.count(0) / len(odd)
        candidate = None
        if odd_null_ratio >= 0.2 and odd_null_ratio > even_null_ratio * 2:
            candidate = "utf-16-le"
        elif even_null_ratio >= 0.2 and even_null_ratio > odd_null_ratio * 2:
            candidate = "utf-16-be"
        if candidate is not None:
            try:
                text = raw.decode(candidate, errors="strict")
                if text.startswith("\ufeff"):
                    text = text[1:]
                return text.encode("utf-8"), candidate
            except UnicodeDecodeError:
                pass

    try:
        text = raw.decode("utf-8", errors="strict")
        return text.encode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        pass

    try:
        text = raw.decode("cp1252", errors="strict")
        return text.encode("utf-8"), "cp1252"
    except UnicodeDecodeError:
        pass

    text = raw.decode("iso-8859-1", errors="strict")
    return text.encode("utf-8"), "iso-8859-1"


def _get_bandwidth_cap_gb() -> float:
    raw = getattr(Config, "MONTHLY_BANDWIDTH_CAP_GB", 0)
    if isinstance(raw, bool) or raw is None:
        return 0.0
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(val) or val <= 0.0:
        return 0.0
    return val


def check_bandwidth_cap() -> Tuple[bool, dict]:
    """Return (allowed, info). Blocks only when MONTHLY_BANDWIDTH_CAP_GB > 0 and status == 'cap_exceeded'."""
    cap_gb = _get_bandwidth_cap_gb()
    fn = getattr(cache, "get_monthly_bandwidth", None)
    info: dict = {}
    if callable(fn):
        try:
            res = fn()
            if isinstance(res, dict):
                info = res
        except Exception as e:
            logger.debug(f"get_monthly_bandwidth failed: {e}")
            return True, {}
    if cap_gb > 0.0 and info.get("status") == "cap_exceeded":
        return False, info
    return True, info


def _bandwidth_exceeded_response(info: Optional[dict] = None) -> JSONResponse:
    payload = {
        "detail": (
            "Monthly outbound bandwidth cap reached. "
            "Raise MONTHLY_BANDWIDTH_CAP_GB in /configure or wait until next month."
        ),
        "action": "Check the bandwidth card in /configure.",
        "bandwidth": info if isinstance(info, dict) else {},
    }
    headers = {
        "Retry-After": "3600",
        "Access-Control-Allow-Origin": "*",
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
    }
    return JSONResponse(status_code=503, content=payload, headers=headers)


def _record_bandwidth_bytes(num_bytes: int) -> None:
    try:
        n = int(num_bytes or 0)
    except (TypeError, ValueError):
        return
    if n <= 0:
        return
    fn = getattr(cache, "add_bandwidth_bytes", None)
    if not callable(fn):
        return
    try:
        fn(n)
    except Exception as e:
        logger.debug(f"add_bandwidth_bytes failed: {e}")


async def _count_stream_bytes(gen, is_internal: bool = False):
    try:
        async for chunk in gen:
            if chunk and not is_internal:
                _record_bandwidth_bytes(len(chunk))
            yield chunk
    finally:
        if hasattr(gen, "aclose"):
            try:
                await gen.aclose()
            except Exception:
                pass


def get_stats() -> dict:
    """Return safe aggregate block-cache metrics (no paths, IDs, or filenames)."""
    return {
        "block_cache_items": int(len(_block_cache)),
        "block_cache_bytes": int(sum(len(v) for v in _block_cache.values())),
    }


def _is_valid_internal_token_request(request: Request) -> bool:
    """True only for direct proxy-free loopback requests carrying the ephemeral in-process token."""
    if getattr(getattr(request, "state", None), "cf_proxy_authed", False):
        return False
    is_loopback = request.client is not None and request.client.host in ("127.0.0.1", "::1")
    if not is_loopback:
        return False
    tok = request.query_params.get("internal_token", "")
    if not tok:
        return False
    if any(request.headers.get(h) for h in _PROXY_DISQUALIFYING_HEADERS):
        return False
    from config import get_internal_request_token
    return hmac.compare_digest(tok.encode("utf-8"), get_internal_request_token().encode("utf-8"))


def _check_api_key(request: Request, api_key: str = "") -> str:
    if getattr(request.state, "cf_proxy_authed", False):
        return ""
    if _is_valid_internal_token_request(request):
        return ""
    actual_key = api_key or request.query_params.get("api_key", "")
    if Config.API_KEY and not hmac.compare_digest(actual_key.encode("utf-8"), Config.API_KEY.encode("utf-8")):
        raise HTTPException(status_code=403, detail="Unauthorized")
    return actual_key


def _parse_msg_ids(message_ids: str, reject_invalid: bool = False, max_parts: Optional[int] = None) -> List[int]:
    out = []
    seen = set()
    for raw in (message_ids or "").split(","):
        token = raw.strip()
        if not token:
            if reject_invalid:
                raise HTTPException(status_code=400, detail="Invalid message IDs")
            continue
        if not (token.isascii() and token.isdigit()):
            if reject_invalid:
                raise HTTPException(status_code=400, detail="Invalid message IDs")
            continue
        try:
            mid = int(token)
        except ValueError:
            if reject_invalid:
                raise HTTPException(status_code=400, detail="Invalid message IDs")
            continue
        if mid <= 0:
            if reject_invalid:
                raise HTTPException(status_code=400, detail="Invalid message IDs")
            continue
        if mid not in seen:
            seen.add(mid)
            out.append(mid)
    if not out:
        raise HTTPException(status_code=400, detail="Invalid message IDs")
    if max_parts is not None and len(out) > max_parts:
        raise HTTPException(status_code=400, detail=f"Too many parts (max {max_parts})")
    return out


def _media_size(media) -> int:
    return max(0, int(getattr(media, "file_size", 0) or 0))


def _is_file_ref_expired(exc: BaseException) -> bool:
    cls_name = type(exc).__name__.upper()
    return (
        isinstance(exc, FileReferenceExpired)
        or "FILEREFERENCEEXPIRED" in cls_name
        or "FILE_REFERENCE" in str(exc).upper()
    )


def _is_tg_backoff_or_fatal(exc: BaseException) -> bool:
    return type(exc).__name__ in ("TelegramCooldownError", "TelegramFatalAuthError")


def _raise_if_tg_unavailable(exc: Exception) -> None:
    """Convert Telegram FloodWait/cooldown/fatal-auth errors into clean HTTP 503 responses."""
    cls_name = type(exc).__name__
    if isinstance(exc, FloodWait):
        wait_s = max(1, int(getattr(exc, "value", 30) or 30) + 2)
        raise HTTPException(
            status_code=503,
            detail="Telegram rate limit active; please retry shortly.",
            headers={"Retry-After": str(wait_s)},
        )
    if cls_name == "TelegramCooldownError":
        wait_s = max(1, int(math.ceil(float(getattr(exc, "retry_after", 30) or 30))))
        raise HTTPException(
            status_code=503,
            detail="Telegram cooldown active; please retry shortly.",
            headers={"Retry-After": str(wait_s)},
        )
    if cls_name == "TelegramFatalAuthError":
        raise HTTPException(
            status_code=503,
            detail="Telegram session unavailable; check addon configuration.",
        )


def _notify_flood_wait(exc_or_wait) -> None:
    """Record a FloodWait in tg_client_manager so parallel tasks back off too."""
    if isinstance(exc_or_wait, BaseException) and hasattr(tg_client_manager, "record_rpc_error"):
        try:
            tg_client_manager.record_rpc_error(exc_or_wait)
            return
        except Exception:
            pass
    if isinstance(exc_or_wait, BaseException):
        wait_s = int(getattr(exc_or_wait, "value", 30) or 30)
    else:
        wait_s = int(exc_or_wait or 30)
    safe_until = time.time() + max(1, wait_s) + 2
    if hasattr(tg_client_manager, "_flood_wait_until"):
        current = getattr(tg_client_manager, "_flood_wait_until", 0.0) or 0.0
        if safe_until > current:
            tg_client_manager._flood_wait_until = safe_until


def parse_http_range(range_header: Optional[str], total_size: int) -> Tuple[int, int, bool]:
    """
    Parse an HTTP Range header (RFC 7233).
    Supports 'bytes=start-end', 'bytes=start-', and suffix 'bytes=-N'.
    Returns (start, end, is_partial).
    """
    range_re = r"^\s*bytes\s*=\s*([0-9]{0,20})\s*-\s*([0-9]{0,20})\s*$"
    if total_size <= 0:
        if range_header:
            m0 = re.match(range_re, range_header, re.IGNORECASE | re.ASCII)
            if (m0 and (m0.group(1) or m0.group(2))) or (
                not m0
                and re.match(r"^\s*bytes\s*=\s*[0-9]*\s*-\s*[0-9]*\s*$", range_header, re.IGNORECASE | re.ASCII)
            ):
                raise HTTPException(
                    status_code=416,
                    detail="Range Not Satisfiable",
                    headers={"Content-Range": "bytes */0"},
                )
        return 0, -1, False
    if not range_header:
        return 0, total_size - 1, False

    m = re.match(range_re, range_header, re.IGNORECASE | re.ASCII)
    if not m:
        if re.match(r"^\s*bytes\s*=\s*[0-9]*\s*-\s*[0-9]*\s*$", range_header, re.IGNORECASE | re.ASCII):
            raise HTTPException(
                status_code=416,
                detail="Range Not Satisfiable",
                headers={"Content-Range": f"bytes */{total_size}"},
            )
        return 0, total_size - 1, False

    start_s, end_s = m.group(1), m.group(2)
    if not start_s and not end_s:
        return 0, total_size - 1, False

    if not start_s:
        # Suffix byte range: last N bytes
        try:
            suffix_len = int(end_s)
        except ValueError:
            raise HTTPException(
                status_code=416,
                detail="Range Not Satisfiable",
                headers={"Content-Range": f"bytes */{total_size}"},
            )
        if suffix_len <= 0:
            raise HTTPException(
                status_code=416,
                detail="Range Not Satisfiable",
                headers={"Content-Range": f"bytes */{total_size}"},
            )
        start = max(0, total_size - suffix_len)
        end = total_size - 1
    else:
        start = int(start_s)
        end = int(end_s) if end_s else total_size - 1
        end = min(end, total_size - 1)

    if start >= total_size or start > end:
        raise HTTPException(
            status_code=416,
            detail="Range Not Satisfiable",
            headers={"Content-Range": f"bytes */{total_size}"},
        )

    return start, end, True


def content_disposition(filename: str) -> str:
    """Build an ASCII-safe + RFC 5987 UTF-8 Content-Disposition header."""
    clean_name = re.sub(r"[\r\n\x00]+", "", str(filename or ""))
    ascii_name = (
        clean_name.encode("ascii", "ignore")
        .decode("ascii")
        .replace("\\", "\\\\")
        .replace('"', "'")
        .strip()
    )
    if not ascii_name:
        ascii_name = "media"
    utf8_name = urllib.parse.quote(clean_name, safe="")
    return f'inline; filename="{ascii_name}"; filename*=UTF-8\'\'{utf8_name}'


def build_stream_headers(filename: str, start: int, end: int, total_size: int, is_partial: bool) -> dict:
    content_length = max(0, end - start + 1)
    headers = {
        "Accept-Ranges": "bytes",
        "Content-Length": str(content_length),
        "Content-Disposition": content_disposition(filename),
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Expose-Headers": "Content-Range, Content-Length, Accept-Ranges",
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",
    }
    if is_partial:
        headers["Content-Range"] = f"bytes {start}-{end}/{total_size}"
    return headers


def _looks_like_container_header(head: bytes, filename: str = "") -> bool:
    """
    True when the bytes start a standalone muxed container (MP4/MKV/AVI/FLV/Ogg/WMV/RMVB/MXF)
    that cannot be raw-concatenated after another file. MPEG-TS (.ts) is safe to concat.
    """
    if not head or len(head) < 12:
        return False
    if filename.lower().endswith(".ts"):
        return False

    # Matroska / WebM EBML header
    if head.startswith(b"\x1a\x45\xdf\xa3"):
        return True
    # ISO BMFF / MP4 / MOV box header (allow 64-bit extended size==1 and large atoms / mdat-first)
    box_size = int.from_bytes(head[0:4], "big")
    btype = head[4:8]
    if btype == b"ftyp" and (box_size == 1 or 8 <= box_size < 10_000):
        return True
    if btype in (b"moov", b"free", b"wide") and (box_size == 1 or 8 <= box_size < 100_000_000):
        return True
    if btype == b"mdat" and (box_size == 0 or box_size == 1 or 8 <= box_size < 500_000_000_000):
        return True
    # AVI / RIFF
    if head[:4] == b"RIFF" and head[8:12] == b"AVI ":
        return True
    # FLV
    if head[:4] == b"FLV\x01":
        return True
    # Ogg
    if head[:4] == b"OggS":
        return True
    # WMV / ASF
    if head.startswith(b"\x30\x26\xb2\x75\x8e\x66\xcf\x11"):
        return True
    # RMVB / RealMedia
    if head.startswith(b".RMF"):
        return True
    # MXF Header Partition Pack SMPTE UL prefix
    if head.startswith(b"\x06\x0e\x2b\x34\x02\x05\x01\x01\x0d\x01\x02"):
        return True
    return False


def _media_sig(msg) -> str:
    media = getattr(msg, "video", None) or getattr(msg, "document", None) or getattr(msg, "audio", None)
    if not media:
        return ""
    uid = getattr(media, "file_unique_id", None) or ""
    if uid:
        return uid
    return f"{_media_size(media)}:{getattr(media, 'file_name', '') or ''}"


def _block_cache_key(chat_val, msg, blk_idx: int) -> tuple:
    return (str(chat_val), msg.id, _media_sig(msg), blk_idx)


async def _fetch_block_with_msg(msg, block_idx: int, client=None, chat_id=None) -> Tuple[bytes, object]:
    """Fetch one 1 MB block using the shared LRU cache, retrying FileReferenceExpired once if file_id changes."""
    if block_idx < 0 or msg is None:
        return b"", msg
    if chat_id is None:
        chat_id = getattr(getattr(msg, "chat", None), "id", "")
    chat_val = _to_int_chat(chat_id)
    key = _block_cache_key(chat_val, msg, block_idx)
    cached = _block_cache_get(key)
    if cached is not None:
        return cached, msg

    active_client = client if client is not None else tg_client_manager.client
    cur_msg = msg
    refresh_count = 0

    while True:
        media = getattr(cur_msg, "video", None) or getattr(cur_msg, "document", None) or getattr(cur_msg, "audio", None)
        part_size = _media_size(media) if media else 0
        block = b""
        stream_gen = None
        try:
            stream_gen = active_client.stream_media(cur_msg, offset=block_idx, limit=1)
            async for chunk in stream_gen:
                block = chunk
                break
        except asyncio.CancelledError:
            raise
        except FloodWait as fw:
            _notify_flood_wait(fw)
            raise
        except Exception as e:
            if _is_tg_backoff_or_fatal(e):
                raise
            if _is_file_ref_expired(e) and refresh_count < 1:
                refresh_count += 1
                logger.warning(f"File reference expired for msg {getattr(cur_msg, 'id', '?')}, refreshing once")
                try:
                    refreshed = await tg_client_manager.get_fresh_message(
                        cur_msg.id, chat_id=chat_val, force_refresh=True
                    )
                except Exception as refresh_err:
                    if isinstance(refresh_err, FloodWait):
                        _notify_flood_wait(refresh_err)
                        raise
                    if _is_tg_backoff_or_fatal(refresh_err):
                        raise
                    logger.error(f"Failed refreshing msg {cur_msg.id}: {refresh_err}")
                    return b"", cur_msg
                if refreshed:
                    old_m = getattr(cur_msg, "video", None) or getattr(cur_msg, "document", None) or getattr(cur_msg, "audio", None)
                    new_m = getattr(refreshed, "video", None) or getattr(refreshed, "document", None) or getattr(refreshed, "audio", None)
                    old_fid = getattr(old_m, "file_id", None)
                    new_fid = getattr(new_m, "file_id", None)
                    cur_msg = refreshed
                    if new_fid and new_fid != old_fid:
                        continue
                    logger.warning(f"Refreshed msg {cur_msg.id} returned identical file_id; aborting retry")
                return b"", cur_msg
            logger.error(f"Error fetching block {block_idx} for msg {getattr(cur_msg, 'id', '?')}: {e}")
            return b"", cur_msg
        finally:
            if stream_gen is not None and hasattr(stream_gen, "aclose"):
                try:
                    await stream_gen.aclose()
                except Exception:
                    pass

        is_eof_block = part_size > 0 and (block_idx + 1) * BLOCK_SIZE >= part_size
        if block and (len(block) == BLOCK_SIZE or is_eof_block):
            _block_cache_put(_block_cache_key(chat_val, cur_msg, block_idx), block)
        return block, cur_msg


async def get_shared_block(msg, block_idx: int, client=None) -> bytes:
    """Single-source EOF-safe 1 MB block cache keyed by (chat_id, msg_id, media_sig, block_idx)."""
    data, _ = await _fetch_block_with_msg(msg, block_idx, client=client)
    return data


def invalidate_message_caches(chat_id, msg_id: int) -> None:
    """Drop in-memory blocks, subtitles, probe backoff, and split_probe cache for an edited/deleted message."""
    chat_val = _to_int_chat(chat_id)
    chat_str = str(chat_val)
    for k in list(_block_cache.keys()):
        if len(k) >= 2 and k[0] == chat_str and k[1] == msg_id:
            _block_cache.pop(k, None)
    for k in list(_sub_cache.keys()):
        if len(k) >= 2 and k[0] == chat_str and k[1] == msg_id:
            _sub_cache.pop(k, None)
    for k in list(_sub_enc_cache.keys()):
        if len(k) >= 2 and k[0] == chat_str and k[1] == msg_id:
            _sub_enc_cache.pop(k, None)
    prefix = f"{chat_val}:{msg_id}"
    for k in list(_probe_fail_until.keys()):
        if k == prefix or k.startswith(prefix + ":"):
            _probe_fail_until.pop(k, None)
    if hasattr(cache, "cache_delete"):
        try:
            cache.cache_delete("split_probe", prefix)
        except Exception:
            pass


def _record_probe_failure(fail_key: str) -> None:
    _probe_fail_until[fail_key] = time.monotonic() + _PROBE_FAIL_BACKOFF_S
    if len(_probe_fail_until) > 512:
        cutoff = time.monotonic()
        live = {k: v for k, v in _probe_fail_until.items() if v > cutoff}
        _probe_fail_until.clear()
        _probe_fail_until.update(live)


async def is_standalone_container_parts(chat_id, parts: list) -> bool:
    """
    Check whether the 2nd part of a split group is its own muxed video file
    rather than a raw binary continuation chunk. Cached in SQLite.
    """
    if len(parts) < 2:
        return False

    part2 = parts[1]
    chat_val = _to_int_chat(chat_id)
    cache_key = f"{chat_val}:{part2.id}"
    cur_media = getattr(part2, "video", None) or getattr(part2, "document", None) or getattr(part2, "audio", None)
    cur_size = _media_size(cur_media) if cur_media else 0
    cur_uid = (getattr(cur_media, "file_unique_id", None) or "") if cur_media else ""

    cached = cache.cache_get("split_probe", cache_key)
    if cached is not None:
        if isinstance(cached, dict) and "is_container" in cached:
            same_size = int(cached.get("size", -1)) == cur_size
            same_uid = not (cached.get("uid") and cur_uid and cached["uid"] != cur_uid)
            if same_size and same_uid:
                return bool(cached["is_container"])
        elif isinstance(cached, bool) and cur_size == 0 and not cur_uid:
            return cached

    fail_key = f"{cache_key}:{cur_uid or cur_size}"
    now = time.monotonic()
    if _probe_fail_until.get(fail_key, 0.0) > now:
        return False

    fn = get_message_filename(part2)
    # Numbered raw split extensions (.001, .002) are always raw binary splits
    if re.search(r"\.\d{3,4}$", fn):
        cache.cache_set("split_probe", cache_key, {"is_container": False, "size": cur_size, "uid": cur_uid}, ttl=7 * 86400)
        return False

    try:
        if not cur_media or not hasattr(cur_media, "file_id"):
            part2 = await tg_client_manager.get_fresh_message(part2.id, chat_id=chat_val)
        if not part2:
            _record_probe_failure(fail_key)
            return False

        media = getattr(part2, "video", None) or getattr(part2, "document", None) or getattr(part2, "audio", None)
        part_size = _media_size(media)
        part_uid = (getattr(media, "file_unique_id", None) or "") if media else ""
        fn = get_message_filename(part2)
        if re.search(r"\.\d{3,4}$", fn):
            cache.cache_set("split_probe", cache_key, {"is_container": False, "size": part_size, "uid": part_uid}, ttl=7 * 86400)
            _probe_fail_until.pop(fail_key, None)
            return False

        first_block, part2 = await _fetch_block_with_msg(
            part2, 0, client=tg_client_manager.client, chat_id=chat_val
        )
        if not first_block:
            _record_probe_failure(fail_key)
            return False
        media = getattr(part2, "video", None) or getattr(part2, "document", None) or getattr(part2, "audio", None)
        part_size = _media_size(media)
        part_uid = (getattr(media, "file_unique_id", None) or "") if media else ""
        is_container = _looks_like_container_header(first_block[:32], fn)
        cache.cache_set("split_probe", cache_key, {"is_container": is_container, "size": part_size, "uid": part_uid}, ttl=7 * 86400)
        _probe_fail_until.pop(fail_key, None)
        return is_container
    except asyncio.CancelledError:
        raise
    except FloodWait as fw:
        _notify_flood_wait(fw)
        _record_probe_failure(fail_key)
        logger.debug(f"Split container probe hit FloodWait for {cache_key}: {fw}")
        return False
    except Exception as e:
        if _is_tg_backoff_or_fatal(e):
            raise
        _record_probe_failure(fail_key)
        logger.debug(f"Split container probe failed for {cache_key}: {e}")
        return False


def _cached_poster_for(filename: str):
    try:
        import metadata as meta_enricher
        title, year = meta_enricher.derive_title_year(filename)
        if title and len(title) >= 2:
            for mtype in ("movie", "series"):
                key = meta_enricher.cache_key_for(title, mtype, year, Config.TMDB_LANGUAGE)
                info = cache.cache_get("meta", key) or {}
                if info.get("poster"):
                    return info["poster"]
    except Exception:
        pass
    return None


def record_play(
    request: Request,
    file_key: str,
    meta_id: str,
    display_name: str,
    total_size: int,
    position: int,
    chat_id=None,
    msg_id=None,
    profile: str = "",
):
    if request.method != "GET" or is_internal_request(request):
        return
    kind = request.query_params.get("type", "movie")
    if kind not in ("movie", "series"):
        kind = "movie"
    eff_profile = str(profile or request.query_params.get("profile", "") or "").strip()[:64]
    try:
        event = cache.record_watch(
            file_key=file_key,
            meta_id=meta_id,
            display_name=display_name,
            total_bytes=total_size,
            position=position,
            kind=kind,
            chat_id=chat_id,
            msg_id=msg_id,
            poster=_cached_poster_for(display_name),
            profile=eff_profile,
        )
    except Exception as e:
        logger.debug(f"record_watch failed: {e}")
        return

    etype = event.get("type")
    if etype in ("start", "seek"):
        pct = (position / total_size * 100) if total_size else 0
        try:
            task = asyncio.create_task(
                tg_client_manager.send_watch_log(
                    etype,
                    display_name,
                    chat_id,
                    msg_id,
                    event.get("play_count", 1),
                    progress=f"{pct:.0f}%" if total_size else "",
                )
            )
            _background_tasks.add(task)
            task.add_done_callback(_background_tasks.discard)
        except Exception:
            pass


async def stream_telegram_parts(chat_id_val, chunks: List[dict], start: int, end: int):
    """
    Yield bytes in [start, end] across one or more ordered Telegram message parts,
    refreshing expired file references automatically when crossing long part boundaries.
    """
    if start > end:
        return

    total_needed = end - start + 1
    bytes_sent = 0

    for chunk in chunks:
        c_start = chunk["start_byte"]
        c_end = chunk["end_byte"]

        if c_end < start or c_start > end:
            continue

        read_start = max(c_start, start)
        read_end = min(c_end, end)
        chunk_read_len = read_end - read_start + 1
        chunk_size = max(0, int(chunk.get("size") or (c_end - c_start + 1)))

        chunk_bytes_sent = 0
        refresh_count = 0
        flood_retries = 0
        msg = chunk["msg"]

        while chunk_bytes_sent < chunk_read_len:
            local_offset = (read_start - c_start) + chunk_bytes_sent
            offset_blocks = local_offset // BLOCK_SIZE
            bytes_to_skip = local_offset % BLOCK_SIZE
            remaining = chunk_read_len - chunk_bytes_sent

            # Serve any already-cached 1 MB blocks directly from RAM first
            served_from_cache = False
            while chunk_bytes_sent < chunk_read_len:
                cur_offset = (read_start - c_start) + chunk_bytes_sent
                blk_idx = cur_offset // BLOCK_SIZE
                blk_key = _block_cache_key(chat_id_val, msg, blk_idx)
                cached_blk = _block_cache_get(blk_key)
                if cached_blk is None:
                    break
                in_blk_off = cur_offset % BLOCK_SIZE
                avail = len(cached_blk) - in_blk_off
                if avail <= 0:
                    _block_cache.pop(blk_key, None)
                    break
                served_from_cache = True
                take = min(chunk_read_len - chunk_bytes_sent, avail)
                yield cached_blk[in_blk_off:in_blk_off + take]
                chunk_bytes_sent += take
                bytes_sent += take

            if chunk_bytes_sent >= chunk_read_len:
                break
            if served_from_cache:
                continue

            needed_blocks = math.ceil((bytes_to_skip + remaining) / BLOCK_SIZE)
            cur_blk_idx = offset_blocks
            stream_gen = None

            try:
                stream_gen = tg_client_manager.client.stream_media(
                    msg, offset=offset_blocks, limit=needed_blocks
                )
                async for block in stream_gen:
                    is_eof_block = chunk_size > 0 and (cur_blk_idx + 1) * BLOCK_SIZE >= chunk_size
                    if block and (len(block) == BLOCK_SIZE or is_eof_block):
                        _block_cache_put(_block_cache_key(chat_id_val, msg, cur_blk_idx), block)
                    cur_blk_idx += 1

                    if bytes_to_skip > 0:
                        if bytes_to_skip < len(block):
                            block = block[bytes_to_skip:]
                            bytes_to_skip = 0
                        else:
                            bytes_to_skip -= len(block)
                            continue

                    if chunk_bytes_sent + len(block) > chunk_read_len:
                        block = block[:chunk_read_len - chunk_bytes_sent]

                    if not block:
                        continue

                    yield block
                    chunk_bytes_sent += len(block)
                    bytes_sent += len(block)

                    if chunk_bytes_sent >= chunk_read_len:
                        break

                if chunk_bytes_sent < chunk_read_len:
                    logger.warning(
                        f"Short read from Telegram on msg {msg.id} "
                        f"({chunk_bytes_sent}/{chunk_read_len} bytes); aborting stream"
                    )
                    return
                break
            except asyncio.CancelledError:
                logger.info(f"Streaming cancelled by client (msg {msg.id})")
                return
            except FloodWait as fw:
                wait_s = max(1, int(getattr(fw, "value", 5) or 5))
                _notify_flood_wait(fw)
                cd = 0.0
                if hasattr(tg_client_manager, "cooldown_remaining"):
                    try:
                        cd = float(tg_client_manager.cooldown_remaining() or 0.0)
                    except Exception:
                        cd = 0.0
                effective_wait = max(wait_s + 2.0, cd)
                if effective_wait <= 15.0 and flood_retries < 1:
                    flood_retries += 1
                    logger.warning(f"FloodWait {wait_s}s while streaming msg {msg.id}, waiting {effective_wait:.1f}s...")
                    await asyncio.sleep(effective_wait)
                    continue
                logger.error(f"FloodWait {wait_s}s (cooldown {effective_wait:.1f}s) too long on msg {msg.id}")
                return
            except Exception as e:
                if _is_tg_backoff_or_fatal(e):
                    logger.warning(f"Stopping stream on msg {msg.id}: {type(e).__name__}")
                    return
                if _is_file_ref_expired(e) and refresh_count < 1:
                    refresh_count += 1
                    logger.warning(f"File reference expired for msg {msg.id}, refreshing once")
                    try:
                        refreshed = await tg_client_manager.get_fresh_message(
                            msg.id, chat_id=chat_id_val, force_refresh=True
                        )
                        if refreshed:
                            old_media = getattr(msg, "video", None) or getattr(msg, "document", None) or getattr(msg, "audio", None)
                            new_media = getattr(refreshed, "video", None) or getattr(refreshed, "document", None) or getattr(refreshed, "audio", None)
                            old_fid = getattr(old_media, "file_id", None)
                            new_fid = getattr(new_media, "file_id", None)
                            msg = refreshed
                            chunk["msg"] = refreshed
                            if new_fid and new_fid != old_fid:
                                continue
                            logger.warning(f"Refreshed msg {msg.id} returned identical file_id; aborting retry")
                    except Exception as refresh_err:
                        logger.error(f"Failed refreshing msg {msg.id}: {refresh_err}")
                else:
                    logger.error(f"Streaming error on msg {msg.id}: {e}")
                return
            finally:
                if stream_gen is not None and hasattr(stream_gen, "aclose"):
                    try:
                        await stream_gen.aclose()
                    except Exception:
                        pass

        if bytes_sent >= total_needed:
            break


async def _ensure_start_block_ready(chat_id_val, chunks: List[dict], start: int, end: int) -> None:
    """Verify the starting block is readable before sending HTTP 200/206 headers."""
    if start > end or not chunks:
        return
    for chunk in chunks:
        if chunk["start_byte"] <= start <= chunk["end_byte"]:
            local_off = start - chunk["start_byte"]
            blk_idx = local_off // BLOCK_SIZE
            try:
                block, refreshed_msg = await _fetch_block_with_msg(
                    chunk["msg"], blk_idx, client=tg_client_manager.client, chat_id=chat_id_val
                )
                chunk["msg"] = refreshed_msg
            except HTTPException:
                raise
            except Exception as e:
                _raise_if_tg_unavailable(e)
                logger.error(f"Failed preflight block read on msg {chunk['msg'].id}: {e}")
                raise HTTPException(status_code=502, detail="Failed retrieving media from Telegram")
            if not block:
                raise HTTPException(status_code=502, detail="Failed retrieving media from Telegram")
            return


async def _stream_subtitle_bytes(msg, chat_id_val) -> bytes:
    """Stream subtitle media with a hard 20 MB cap (even if file_size==0) and 1x FileReferenceExpired retry."""
    cur_msg = msg
    refresh_count = 0
    while True:
        buf = bytearray()
        stream_gen = None
        try:
            stream_gen = tg_client_manager.client.stream_media(cur_msg)
            async for chunk in stream_gen:
                if not chunk:
                    continue
                if len(buf) + len(chunk) > _MAX_SUBTITLE_BYTES:
                    raise HTTPException(status_code=413, detail="Subtitle file exceeds maximum allowed size")
                buf.extend(chunk)
            return bytes(buf)
        except asyncio.CancelledError:
            raise
        except HTTPException:
            raise
        except FloodWait as fw:
            _notify_flood_wait(fw)
            _raise_if_tg_unavailable(fw)
        except Exception as e:
            if _is_tg_backoff_or_fatal(e):
                _raise_if_tg_unavailable(e)
            if _is_file_ref_expired(e) and refresh_count < 1:
                refresh_count += 1
                logger.warning(f"File reference expired for subtitle msg {cur_msg.id}, refreshing once")
                try:
                    refreshed = await tg_client_manager.get_fresh_message(
                        cur_msg.id, chat_id=chat_id_val, force_refresh=True
                    )
                except Exception as refresh_err:
                    if isinstance(refresh_err, FloodWait):
                        _notify_flood_wait(refresh_err)
                    _raise_if_tg_unavailable(refresh_err)
                    raise HTTPException(status_code=502, detail="Failed to retrieve subtitle media")
                if refreshed:
                    old_m = cur_msg.document or cur_msg.audio or cur_msg.video
                    new_m = refreshed.document or refreshed.audio or refreshed.video
                    old_fid = getattr(old_m, "file_id", None)
                    new_fid = getattr(new_m, "file_id", None)
                    cur_msg = refreshed
                    if new_fid and new_fid != old_fid:
                        continue
            logger.error(f"Failed to stream subtitle file (msg {cur_msg.id}): {e}")
            raise HTTPException(status_code=500, detail="Failed to retrieve subtitle media")
        finally:
            if stream_gen is not None and hasattr(stream_gen, "aclose"):
                try:
                    await stream_gen.aclose()
                except Exception:
                    pass


_PROXY_DISQUALIFYING_HEADERS = (
    "x-forwarded-for",
    "x-real-ip",
    "cf-connecting-ip",
    "cf-ray",
    "true-client-ip",
    "forwarded",
    "x-forwarded-proto",
    "x-forwarded-host",
)


def is_internal_request(request: Request) -> bool:
    """Honor internal loopback requests via per-process token or direct proxy-free loopback."""
    state_val = getattr(getattr(request, "state", None), "is_internal", None)
    if isinstance(state_val, bool):
        return state_val
    if getattr(getattr(request, "state", None), "cf_proxy_authed", False):
        return False
    is_loopback = request.client is not None and request.client.host in ("127.0.0.1", "::1")
    if not is_loopback:
        return False
    if any(request.headers.get(h) for h in _PROXY_DISQUALIFYING_HEADERS):
        return False
    tok = request.query_params.get("internal_token", "")
    if tok:
        import hmac
        from config import get_internal_request_token
        return hmac.compare_digest(tok.encode("utf-8"), get_internal_request_token().encode("utf-8"))
    if request.query_params.get("internal") != "1":
        return False
    return True


@router.api_route("/stream/subtitle/{chat_id}/{message_id}/{filename:path}", methods=["GET", "HEAD"])
async def tg_subtitle_proxy(
    chat_id: str,
    message_id: int,
    filename: str,
    request: Request,
    api_key: str = "",
):
    _check_api_key(request, api_key)
    is_internal = is_internal_request(request)
    if not is_internal and request.method != "HEAD":
        allowed, bw_info = check_bandwidth_cap()
        if not allowed:
            return _bandwidth_exceeded_response(bw_info)
    chat_id_val = _to_int_chat(chat_id)

    try:
        msg = await tg_client_manager.get_fresh_message(message_id, chat_id=chat_id_val)
    except HTTPException:
        raise
    except Exception as e:
        _raise_if_tg_unavailable(e)
        logger.error(f"Proxy failed to fetch subtitle message {message_id}: {e}")
        raise HTTPException(status_code=404, detail="Subtitle file not found")

    if not msg:
        raise HTTPException(status_code=404, detail="Subtitle message not found")

    media = msg.document or msg.audio or msg.video
    if not media:
        raise HTTPException(status_code=404, detail="No media found in subtitle message")

    sub_size = _media_size(media)
    if sub_size > _MAX_SUBTITLE_BYTES:
        raise HTTPException(status_code=413, detail="Subtitle file exceeds maximum allowed size")

    lower = filename.lower()
    is_text_sub = lower.endswith(_TEXT_SUB_EXTS)
    if lower.endswith(".srt"):
        content_type = "application/x-subrip; charset=utf-8"
    elif lower.endswith(".vtt"):
        content_type = "text/vtt; charset=utf-8"
    elif lower.endswith((".ass", ".ssa")):
        content_type = "text/x-ssa; charset=utf-8"
    else:
        content_type = "text/plain; charset=utf-8"

    cache_key = (str(chat_id_val), message_id, _media_sig(msg), bool(is_text_sub))
    cached = _sub_cache_get(cache_key)
    headers = {
        "Content-Disposition": content_disposition(filename),
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Expose-Headers": "X-Subtitle-Encoding",
        "Cache-Control": "no-cache",
        "X-Content-Type-Options": "nosniff",
    }
    if cached is not None:
        headers["Content-Length"] = str(len(cached))
    elif not is_text_sub:
        headers["Content-Length"] = str(sub_size)

    if request.method == "HEAD":
        return Response(status_code=200, media_type=content_type, headers=headers)

    if cached is not None:
        if is_text_sub:
            if lower.endswith(".sub") and cached.startswith(_VOBSUB_PACK_MAGIC):
                content_type = "application/octet-stream"
                headers["X-Subtitle-Encoding"] = "binary"
            else:
                headers["X-Subtitle-Encoding"] = _sub_cache_get_encoding(cache_key)
        headers["Content-Length"] = str(len(cached))
        if not is_internal:
            _record_bandwidth_bytes(len(cached))
        return Response(content=cached, media_type=content_type, headers=headers)

    logger.info(f"Streaming subtitle '{filename}' (msg {message_id})")
    raw_content = await _stream_subtitle_bytes(msg, chat_id_val)
    if not raw_content and sub_size > 0:
        raise HTTPException(status_code=502, detail="Failed to retrieve subtitle media")

    if is_text_sub:
        if lower.endswith(".sub") and raw_content.startswith(_VOBSUB_PACK_MAGIC):
            content = raw_content
            detected_enc = "binary"
            content_type = "application/octet-stream"
        else:
            content, detected_enc = decode_subtitle_to_utf8(raw_content)
        headers["X-Subtitle-Encoding"] = detected_enc
        _sub_cache_put(cache_key, content, encoding=detected_enc)
    else:
        content = raw_content
        _sub_cache_put(cache_key, content)

    headers["Content-Length"] = str(len(content))
    if not is_internal:
        _record_bandwidth_bytes(len(content))
    return Response(content=content, media_type=content_type, headers=headers)


@router.api_route("/stream/file/{chat_id}/{message_id}/{filename:path}", methods=["GET", "HEAD"])
async def tg_stream_proxy(
    chat_id: str,
    message_id: int,
    filename: str,
    request: Request,
    api_key: str = "",
):
    _check_api_key(request, api_key)
    is_internal = is_internal_request(request)
    if not is_internal and request.method != "HEAD":
        allowed, bw_info = check_bandwidth_cap()
        if not allowed:
            return _bandwidth_exceeded_response(bw_info)
    chat_id_val = _to_int_chat(chat_id)

    try:
        msg = await tg_client_manager.get_fresh_message(message_id, chat_id=chat_id_val)
    except HTTPException:
        raise
    except Exception as e:
        _raise_if_tg_unavailable(e)
        logger.error(f"Proxy failed to fetch message {message_id}: {e}")
        raise HTTPException(status_code=404, detail="Media file not found")

    if not msg:
        raise HTTPException(status_code=404, detail="Media message not found")

    media = msg.video or msg.document or msg.audio
    if not media:
        raise HTTPException(status_code=404, detail="No playable media found in message")

    file_size = _media_size(media)
    mime_type = infer_video_mime(filename, getattr(media, "mime_type", None))
    start, end, is_partial = parse_http_range(request.headers.get("Range"), file_size)

    headers = build_stream_headers(filename, start, end, file_size, is_partial)
    status_code = 206 if is_partial else 200

    if request.method == "HEAD":
        return Response(status_code=status_code, media_type=mime_type, headers=headers)

    chunks = [{
        "msg": msg,
        "media": media,
        "size": file_size,
        "start_byte": 0,
        "end_byte": file_size - 1,
    }]

    await _ensure_start_block_ready(chat_id_val, chunks, start, end)
    profile = str(request.query_params.get("profile", "") or getattr(request.state, "profile", "") or "").strip()[:64]
    record_play(
        request,
        f"file:{chat_id_val}:{message_id}",
        f"tgfile_{chat_id_val}_{message_id}",
        filename,
        file_size,
        start,
        chat_id_val,
        message_id,
        profile=profile,
    )

    logger.info(f"Streaming '{filename}' (bytes {start}-{end}/{file_size}) [{status_code}]")
    return StreamingResponse(
        _count_stream_bytes(stream_telegram_parts(chat_id_val, chunks, start, end), is_internal=is_internal),
        status_code=status_code,
        media_type=mime_type,
        headers=headers,
    )


@router.api_route("/stream/split/{chat_id}/{message_ids}/{filename:path}", methods=["GET", "HEAD"])
async def tg_split_stream_proxy(
    chat_id: str,
    message_ids: str,
    filename: str,
    request: Request,
    api_key: str = "",
):
    _check_api_key(request, api_key)
    is_internal = is_internal_request(request)
    if not is_internal and request.method != "HEAD":
        allowed, bw_info = check_bandwidth_cap()
        if not allowed:
            return _bandwidth_exceeded_response(bw_info)

    msg_id_list = _parse_msg_ids(message_ids, reject_invalid=False, max_parts=_MAX_SPLIT_PARTS)
    chat_id_val = _to_int_chat(chat_id)

    try:
        fetched = await tg_client_manager.get_fresh_messages(msg_id_list, chat_id=chat_id_val)
    except HTTPException:
        raise
    except Exception as e:
        _raise_if_tg_unavailable(e)
        logger.error(f"Error fetching split metadata for {msg_id_list}: {e}")
        raise HTTPException(status_code=500, detail="Failed resolving split file metadata")

    by_id = {m.id: m for m in fetched}
    chunks = []
    total_size = 0

    for mid in msg_id_list:
        msg = by_id.get(mid)
        if not msg:
            raise HTTPException(status_code=404, detail=f"Message {mid} not found")
        media = msg.video or msg.document or msg.audio
        if not media:
            raise HTTPException(status_code=400, detail=f"No media in message {mid}")
        fsize = _media_size(media)
        chunks.append({
            "msg": msg,
            "media": media,
            "size": fsize,
            "start_byte": total_size,
            "end_byte": total_size + fsize - 1,
        })
        total_size += fsize

    start, end, is_partial = parse_http_range(request.headers.get("Range"), total_size)
    mime_type = infer_video_mime(filename, getattr(chunks[0]["media"], "mime_type", None))
    headers = build_stream_headers(filename, start, end, total_size, is_partial)
    status_code = 206 if is_partial else 200

    if request.method == "HEAD":
        return Response(status_code=status_code, media_type=mime_type, headers=headers)

    await _ensure_start_block_ready(chat_id_val, chunks, start, end)
    profile = str(request.query_params.get("profile", "") or getattr(request.state, "profile", "") or "").strip()[:64]
    record_play(
        request,
        f"split:{chat_id_val}:{message_ids}",
        f"tgfile_split_{chat_id_val}_{message_ids}",
        filename,
        total_size,
        start,
        chat_id_val,
        msg_id_list[0],
        profile=profile,
    )

    logger.info(
        f"Streaming split '{filename}' ({len(chunks)} parts, bytes {start}-{end}/{total_size}) [{status_code}]"
    )
    return StreamingResponse(
        _count_stream_bytes(stream_telegram_parts(chat_id_val, chunks, start, end), is_internal=is_internal),
        status_code=status_code,
        media_type=mime_type,
        headers=headers,
    )


@router.api_route("/stream/zip/{chat_id}/{message_ids}/{filename:path}", methods=["GET", "HEAD"])
async def tg_zip_stream_proxy(
    chat_id: str,
    message_ids: str,
    filename: str,
    request: Request,
    api_key: str = "",
):
    _check_api_key(request, api_key)
    is_internal = is_internal_request(request)
    if not is_internal and request.method != "HEAD":
        allowed, bw_info = check_bandwidth_cap()
        if not allowed:
            return _bandwidth_exceeded_response(bw_info)

    msg_id_list = _parse_msg_ids(message_ids, reject_invalid=False, max_parts=_MAX_SPLIT_PARTS)
    chat_id_val = _to_int_chat(chat_id)
    try:
        fetched = await tg_client_manager.get_fresh_messages(msg_id_list, chat_id=chat_id_val)
    except HTTPException:
        raise
    except Exception as e:
        _raise_if_tg_unavailable(e)
        logger.error(f"Error fetching ZIP messages {msg_id_list}: {e}")
        raise HTTPException(status_code=500, detail="Failed resolving ZIP messages")

    by_id = {m.id: m for m in fetched}
    messages = [by_id[mid] for mid in msg_id_list if mid in by_id]
    if not messages:
        raise HTTPException(status_code=404, detail="Messages not found")

    try:
        zip_entries = await list_zip_files(tg_client_manager.client, messages)
    except HTTPException:
        raise
    except Exception as e:
        _raise_if_tg_unavailable(e)
        logger.error(f"Error listing ZIP archive {msg_id_list}: {e}")
        raise HTTPException(status_code=500, detail="Failed inspecting ZIP archive")

    target_entry = next((e for e in zip_entries if e.filename == filename), None)
    if not target_entry:
        raise HTTPException(status_code=404, detail=f"File '{filename}' not found in ZIP archive")
    if target_entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
        raise HTTPException(status_code=415, detail="Unsupported ZIP compression method")

    file_size = max(0, int(target_entry.file_size or 0))
    mime_type = infer_video_mime(filename)
    is_deflated = target_entry.compress_type == zipfile.ZIP_DEFLATED
    if is_deflated:
        # Compressed ZIP entries cannot seek efficiently; do not falsely advertise byte ranges
        start, end, is_partial = 0, file_size - 1, False
        headers = build_stream_headers(filename, start, end, file_size, False)
        headers["Accept-Ranges"] = "none"
        status_code = 200
    else:
        start, end, is_partial = parse_http_range(request.headers.get("Range"), file_size)
        headers = build_stream_headers(filename, start, end, file_size, is_partial)
        status_code = 206 if is_partial else 200

    if request.method == "HEAD":
        return Response(status_code=status_code, media_type=mime_type, headers=headers)

    reader = TelegramSeekableReader(tg_client_manager.client, messages)
    try:
        data_start = await get_zip_entry_data_offset(reader, target_entry.header_offset)
    except HTTPException:
        raise
    except Exception as e:
        _raise_if_tg_unavailable(e)
        logger.error(f"Failed locating ZIP entry '{filename}': {e}")
        raise HTTPException(status_code=500, detail="Failed reading ZIP entry header")

    zip_prefix = "tgfile_splitzip_" if len(msg_id_list) > 1 else "tgfile_zip_"
    profile = str(request.query_params.get("profile", "") or getattr(request.state, "profile", "") or "").strip()[:64]

    if target_entry.compress_type == zipfile.ZIP_STORED:
        stream_start = data_start + start
        stream_end = data_start + end

        chunks = [
            {
                "msg": part["message"],
                "media": part["media"],
                "size": part["size"],
                "start_byte": part["start"],
                "end_byte": part["end"] - 1,
            }
            for part in reader.parts
        ]
        await _ensure_start_block_ready(chat_id_val, chunks, stream_start, stream_end)
        record_play(
            request,
            f"zip:{chat_id_val}:{message_ids}:{filename}",
            f"{zip_prefix}{chat_id_val}_{message_ids}//{filename}",
            filename,
            file_size,
            start,
            chat_id_val,
            msg_id_list[0],
            profile=profile,
        )
        logger.info(f"Streaming stored ZIP entry '{filename}' (raw {stream_start}-{stream_end}) [{status_code}]")
        return StreamingResponse(
            _count_stream_bytes(stream_telegram_parts(chat_id_val, chunks, stream_start, stream_end), is_internal=is_internal),
            status_code=status_code,
            media_type=mime_type,
            headers=headers,
        )

    record_play(
        request,
        f"zip:{chat_id_val}:{message_ids}:{filename}",
        f"{zip_prefix}{chat_id_val}_{message_ids}//{filename}",
        filename,
        file_size,
        start,
        chat_id_val,
        msg_id_list[0],
        profile=profile,
    )
    logger.info(f"Streaming compressed ZIP entry '{filename}' (type {target_entry.compress_type})")
    return StreamingResponse(
        _count_stream_bytes(
            zip_compressed_generator(reader, filename, start, end, header_offset=target_entry.header_offset),
            is_internal=is_internal,
        ),
        status_code=status_code,
        media_type=mime_type,
        headers=headers,
    )

