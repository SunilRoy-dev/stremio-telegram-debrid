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
from fastapi.responses import StreamingResponse
from pyrogram.errors import FileReferenceExpired, FloodWait

import cache
from config import Config
from tg_client import tg_client_manager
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
_MAX_CACHED_BLOCKS = 32
_MAX_SUBTITLE_BYTES = 20 * 1024 * 1024
_PROBE_FAIL_BACKOFF_S = 60.0
_block_cache: OrderedDict = OrderedDict()
_probe_fail_until: dict = {}
_background_tasks = set()


def _block_cache_get(key: tuple) -> Optional[bytes]:
    if key in _block_cache:
        _block_cache.move_to_end(key)
        return _block_cache[key]
    return None


def _block_cache_put(key: tuple, data: bytes):
    if not data or len(data) > BLOCK_SIZE:
        return
    _block_cache[key] = data
    _block_cache.move_to_end(key)
    while len(_block_cache) > _MAX_CACHED_BLOCKS:
        _block_cache.popitem(last=False)


def get_stats() -> dict:
    """Return safe aggregate block-cache metrics (no paths, IDs, or filenames)."""
    return {
        "block_cache_items": int(len(_block_cache)),
        "block_cache_bytes": int(sum(len(v) for v in _block_cache.values())),
    }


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


def _media_size(media) -> int:
    return max(0, int(getattr(media, "file_size", 0) or 0))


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


def _notify_flood_wait(wait_s: int) -> None:
    """Record a FloodWait in tg_client_manager if supported so parallel tasks back off too."""
    safe_until = time.time() + max(1, int(wait_s)) + 2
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
    if total_size <= 0:
        return 0, -1, False
    if not range_header:
        return 0, total_size - 1, False

    m = re.match(r"^\s*bytes\s*=\s*(\d*)\s*-\s*(\d*)\s*$", range_header, re.IGNORECASE)
    if not m:
        return 0, total_size - 1, False

    start_s, end_s = m.group(1), m.group(2)
    if not start_s and not end_s:
        return 0, total_size - 1, False

    if not start_s:
        # Suffix byte range: last N bytes
        suffix_len = int(end_s)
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
    ascii_name = filename.encode("ascii", "ignore").decode("ascii").replace('"', "'").strip()
    if not ascii_name:
        ascii_name = "media"
    utf8_name = urllib.parse.quote(filename, safe="")
    return f'inline; filename="{ascii_name}"; filename*=UTF-8\'\'{utf8_name}'


def build_stream_headers(filename: str, start: int, end: int, total_size: int, is_partial: bool) -> dict:
    content_length = max(0, end - start + 1)
    headers = {
        "Accept-Ranges": "bytes",
        "Content-Length": str(content_length),
        "Content-Disposition": content_disposition(filename),
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Expose-Headers": "Content-Range, Content-Length, Accept-Ranges",
        "Connection": "keep-alive",
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",
    }
    if is_partial:
        headers["Content-Range"] = f"bytes {start}-{end}/{total_size}"
    return headers


def _looks_like_container_header(head: bytes, filename: str = "") -> bool:
    """
    True when the bytes start a standalone muxed container (MP4/MKV/AVI/FLV/Ogg)
    that cannot be raw-concatenated after another file. MPEG-TS (.ts) is safe to concat.
    """
    if not head or len(head) < 12:
        return False
    if filename.lower().endswith(".ts"):
        return False

    # Matroska / WebM EBML header
    if head.startswith(b"\x1a\x45\xdf\xa3"):
        return True
    # ISO BMFF / MP4 / MOV box header (allow 64-bit extended size==1 and large moov atoms)
    box_size = int.from_bytes(head[0:4], "big")
    btype = head[4:8]
    if btype == b"ftyp" and (box_size == 1 or 8 <= box_size < 10_000):
        return True
    if btype in (b"moov", b"free", b"wide") and (box_size == 1 or 8 <= box_size < 100_000_000):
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


def invalidate_message_caches(chat_id, msg_id: int) -> None:
    """Drop in-memory blocks, probe backoff, and split_probe cache for an edited/deleted message."""
    chat_val = _to_int_chat(chat_id)
    chat_str = str(chat_val)
    for k in list(_block_cache.keys()):
        if len(k) >= 2 and k[0] == chat_str and k[1] == msg_id:
            _block_cache.pop(k, None)
    prefix = f"{chat_val}:{msg_id}"
    for k in list(_probe_fail_until.keys()):
        if k == prefix or k.startswith(prefix + ":"):
            _probe_fail_until.pop(k, None)
    if hasattr(cache, "cache_delete"):
        try:
            cache.cache_delete("split_probe", prefix)
        except Exception:
            pass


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
        else:
            return bool(cached)

    fail_key = f"{cache_key}:{cur_uid or cur_size}"
    now = time.monotonic()
    if _probe_fail_until.get(fail_key, 0.0) > now:
        return False

    fn = get_message_filename(part2)
    # Numbered raw split extensions (.001, .002) are always raw binary splits
    if re.search(r"\.\d{3,4}$", fn):
        cache.cache_set("split_probe", cache_key, {"is_container": False, "size": cur_size, "uid": cur_uid}, ttl=7 * 86400)
        return False

    stream_gen = None
    try:
        if not cur_media or not hasattr(cur_media, "file_id"):
            part2 = await tg_client_manager.get_fresh_message(part2.id, chat_id=chat_val)
        if not part2:
            _probe_fail_until[fail_key] = now + _PROBE_FAIL_BACKOFF_S
            return False

        media = getattr(part2, "video", None) or getattr(part2, "document", None) or getattr(part2, "audio", None)
        part_size = _media_size(media)
        part_uid = (getattr(media, "file_unique_id", None) or "") if media else ""
        fn = get_message_filename(part2)
        if re.search(r"\.\d{3,4}$", fn):
            cache.cache_set("split_probe", cache_key, {"is_container": False, "size": part_size, "uid": part_uid}, ttl=7 * 86400)
            _probe_fail_until.pop(fail_key, None)
            return False

        head = b""
        stream_gen = tg_client_manager.client.stream_media(part2, offset=0, limit=1)
        async for chunk in stream_gen:
            if chunk and (len(chunk) == BLOCK_SIZE or BLOCK_SIZE >= part_size):
                _block_cache_put(_block_cache_key(chat_val, part2, 0), chunk)
            head = chunk[:32]
            break
        is_container = _looks_like_container_header(head, fn)
        cache.cache_set("split_probe", cache_key, {"is_container": is_container, "size": part_size, "uid": part_uid}, ttl=7 * 86400)
        _probe_fail_until.pop(fail_key, None)
        return is_container
    except Exception as e:
        if isinstance(e, FloodWait):
            _notify_flood_wait(int(getattr(e, "value", 30) or 30))
        _probe_fail_until[fail_key] = time.monotonic() + _PROBE_FAIL_BACKOFF_S
        if len(_probe_fail_until) > 512:
            cutoff = time.monotonic()
            _probe_fail_until_live = {k: v for k, v in _probe_fail_until.items() if v > cutoff}
            _probe_fail_until.clear()
            _probe_fail_until.update(_probe_fail_until_live)
        logger.debug(f"Split container probe failed for {cache_key}: {e}")
        return False
    finally:
        if stream_gen is not None and hasattr(stream_gen, "aclose"):
            try:
                await stream_gen.aclose()
            except Exception:
                pass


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
    chat_id,
    msg_id,
):
    if request.method != "GET" or request.query_params.get("internal") == "1":
        return
    kind = request.query_params.get("type", "movie")
    if kind not in ("movie", "series"):
        kind = "movie"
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
                cached_blk = _block_cache_get(_block_cache_key(chat_id_val, msg, blk_idx))
                if cached_blk is None:
                    break
                served_from_cache = True
                in_blk_off = cur_offset % BLOCK_SIZE
                avail = len(cached_blk) - in_blk_off
                if avail <= 0:
                    break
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
                    is_eof_block = (cur_blk_idx + 1) * BLOCK_SIZE >= chunk_size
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

                # If Telegram yielded fewer bytes than expected without an error, stop cleanly
                break
            except asyncio.CancelledError:
                logger.info(f"Streaming cancelled by client (msg {msg.id})")
                return
            except FloodWait as fw:
                wait_s = max(1, int(getattr(fw, "value", 5) or 5))
                _notify_flood_wait(wait_s)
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
                cls_name = type(e).__name__
                if cls_name in ("TelegramCooldownError", "TelegramFatalAuthError"):
                    logger.warning(f"Stopping stream on msg {msg.id}: {cls_name}")
                    return
                err_str = str(e).upper()
                is_expired = (
                    isinstance(e, FileReferenceExpired)
                    or "FILEREFERENCEEXPIRED" in cls_name.upper()
                    or "FILE_REFERENCE" in err_str
                )
                if is_expired and refresh_count < 1:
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


@router.api_route("/stream/subtitle/{chat_id}/{message_id}/{filename}", methods=["GET", "HEAD"])
async def tg_subtitle_proxy(
    chat_id: str,
    message_id: int,
    filename: str,
    request: Request,
    api_key: str = "",
):
    _check_api_key(request, api_key)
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
    if lower.endswith(".srt"):
        content_type = "application/x-subrip; charset=utf-8"
    elif lower.endswith(".vtt"):
        content_type = "text/vtt; charset=utf-8"
    else:
        content_type = "text/plain; charset=utf-8"

    headers = {
        "Content-Disposition": content_disposition(filename),
        "Access-Control-Allow-Origin": "*",
        "Cache-Control": "no-cache",
        "Content-Length": str(sub_size),
    }

    if request.method == "HEAD":
        return Response(status_code=200, media_type=content_type, headers=headers)

    try:
        logger.info(f"Downloading subtitle '{filename}' (msg {message_id})")
        file_buffer = await tg_client_manager.client.download_media(msg, in_memory=True)
        if file_buffer is None:
            raise HTTPException(status_code=502, detail="Failed to retrieve subtitle media")
        content = file_buffer.getvalue()
        if len(content) > _MAX_SUBTITLE_BYTES:
            raise HTTPException(status_code=413, detail="Subtitle file exceeds maximum allowed size")
        headers["Content-Length"] = str(len(content))
    except HTTPException:
        raise
    except Exception as e:
        _raise_if_tg_unavailable(e)
        logger.error(f"Failed to download subtitle file: {e}")
        raise HTTPException(status_code=500, detail="Failed to retrieve subtitle media")

    return Response(content=content, media_type=content_type, headers=headers)


@router.api_route("/stream/file/{chat_id}/{message_id}/{filename}", methods=["GET", "HEAD"])
async def tg_stream_proxy(
    chat_id: str,
    message_id: int,
    filename: str,
    request: Request,
    api_key: str = "",
):
    _check_api_key(request, api_key)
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

    record_play(
        request,
        f"file:{chat_id_val}:{message_id}",
        f"tgfile_{chat_id_val}_{message_id}",
        filename,
        file_size,
        start,
        chat_id_val,
        message_id,
    )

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

    logger.info(f"Streaming '{filename}' (bytes {start}-{end}/{file_size}) [{status_code}]")
    return StreamingResponse(
        stream_telegram_parts(chat_id_val, chunks, start, end),
        status_code=status_code,
        media_type=mime_type,
        headers=headers,
    )


@router.api_route("/stream/split/{chat_id}/{message_ids}/{filename}", methods=["GET", "HEAD"])
async def tg_split_stream_proxy(
    chat_id: str,
    message_ids: str,
    filename: str,
    request: Request,
    api_key: str = "",
):
    _check_api_key(request, api_key)

    msg_id_list = [int(x) for x in message_ids.split(",") if x.strip().isdigit()]
    if not msg_id_list:
        raise HTTPException(status_code=400, detail="Invalid message IDs")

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
    record_play(
        request,
        f"split:{chat_id_val}:{message_ids}",
        f"tgfile_split_{chat_id_val}_{message_ids}",
        filename,
        total_size,
        start,
        chat_id_val,
        msg_id_list[0],
    )

    mime_type = infer_video_mime(filename, getattr(chunks[0]["media"], "mime_type", None))
    headers = build_stream_headers(filename, start, end, total_size, is_partial)
    status_code = 206 if is_partial else 200

    if request.method == "HEAD":
        return Response(status_code=status_code, media_type=mime_type, headers=headers)

    logger.info(
        f"Streaming split '{filename}' ({len(chunks)} parts, bytes {start}-{end}/{total_size}) [{status_code}]"
    )
    return StreamingResponse(
        stream_telegram_parts(chat_id_val, chunks, start, end),
        status_code=status_code,
        media_type=mime_type,
        headers=headers,
    )


@router.api_route("/stream/zip/{chat_id}/{message_ids}/{filename}", methods=["GET", "HEAD"])
async def tg_zip_stream_proxy(
    chat_id: str,
    message_ids: str,
    filename: str,
    request: Request,
    api_key: str = "",
):
    _check_api_key(request, api_key)

    msg_id_list = [int(x) for x in message_ids.split(",") if x.strip().isdigit()]
    if not msg_id_list:
        raise HTTPException(status_code=400, detail="Invalid message IDs")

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

    file_size = max(0, int(target_entry.file_size or 0))
    mime_type = infer_video_mime(filename)
    start, end, is_partial = parse_http_range(request.headers.get("Range"), file_size)

    zip_prefix = "tgfile_splitzip_" if len(msg_id_list) > 1 else "tgfile_zip_"
    record_play(
        request,
        f"zip:{chat_id_val}:{message_ids}:{filename}",
        f"{zip_prefix}{chat_id_val}_{message_ids}//{filename}",
        filename,
        file_size,
        start,
        chat_id_val,
        msg_id_list[0],
    )

    headers = build_stream_headers(filename, start, end, file_size, is_partial)
    status_code = 206 if is_partial else 200

    if request.method == "HEAD":
        return Response(status_code=status_code, media_type=mime_type, headers=headers)

    reader = TelegramSeekableReader(tg_client_manager.client, messages)
    if target_entry.compress_type == zipfile.ZIP_STORED:
        try:
            data_start = await get_zip_entry_data_offset(reader, target_entry.header_offset)
        except Exception as e:
            _raise_if_tg_unavailable(e)
            logger.error(f"Failed locating stored ZIP entry '{filename}': {e}")
            raise HTTPException(status_code=500, detail="Failed reading ZIP entry header")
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
        logger.info(f"Streaming stored ZIP entry '{filename}' (raw {stream_start}-{stream_end}) [{status_code}]")
        return StreamingResponse(
            stream_telegram_parts(chat_id_val, chunks, stream_start, stream_end),
            status_code=status_code,
            media_type=mime_type,
            headers=headers,
        )

    logger.info(f"Streaming compressed ZIP entry '{filename}' (type {target_entry.compress_type})")
    return StreamingResponse(
        zip_compressed_generator(reader, filename, start, end),
        status_code=status_code,
        media_type=mime_type,
        headers=headers,
    )

