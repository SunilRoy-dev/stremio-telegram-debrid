import io
import time
import asyncio
import concurrent.futures
import threading
import zipfile
import logging
from dataclasses import dataclass
from typing import List, Optional, Tuple, Union

import anyio
from pyrogram.errors import FileReferenceExpired, FloodWait
from pyrogram.types import Message

import cache
import utils as _utils

logger = logging.getLogger("zip_helper")

_background_tasks = set()
_BLOCK_SIZE = 1024 * 1024
_MAX_SYNC_READ_BYTES = 64 * 1024 * 1024
_SYNC_READ_TIMEOUT = 30.0
_SYNC_POLL_S = 0.5
_NEG_ZIP_TTL = 300
_SUPPORTED_COMPRESS_TYPES = (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
_ENTRY_KEYS = frozenset({"filename", "file_size", "compress_type", "header_offset"})


def _to_int_chat(chat_id):
    fn = getattr(_utils, "to_int_chat", None)
    if callable(fn):
        return fn(chat_id)
    try:
        return int(chat_id)
    except (ValueError, TypeError):
        return chat_id


def _is_fatal_or_cooldown(exc: Exception) -> bool:
    if isinstance(exc, FloodWait):
        return True
    name = type(exc).__name__
    return name in ("TelegramCooldownError", "TelegramFatalAuthError")


def _is_file_ref_expired(exc: BaseException) -> bool:
    cls_name = type(exc).__name__.upper()
    return (
        isinstance(exc, FileReferenceExpired)
        or "FILEREFERENCEEXPIRED" in cls_name
        or "FILE_REFERENCE" in str(exc).upper()
    )


def _extract_media(msg):
    return (
        getattr(msg, "video", None)
        or getattr(msg, "document", None)
        or getattr(msg, "audio", None)
        or getattr(msg, "media", None)
    )


@dataclass
class ZipEntryInfo:
    filename: str
    file_size: int
    compress_type: int
    header_offset: int


class TelegramSeekableReader:
    def __init__(self, client, messages: Union[Message, List[Message]], block_size: int = _BLOCK_SIZE):
        self.client = client
        self.messages = messages if isinstance(messages, list) else [messages]
        self.block_size = max(1, int(block_size))
        self.had_read_error = False

        self.parts = []
        self.total_size = 0
        for msg in self.messages:
            media = _extract_media(msg)
            if not media:
                continue
            fsize = max(0, int(getattr(media, "file_size", 0) or 0))
            self.parts.append({
                "message": msg,
                "media": media,
                "size": fsize,
                "start": self.total_size,
                "end": self.total_size + fsize,
            })
            self.total_size += fsize

    async def fetch_block(self, part_index: int, block_index: int) -> bytes:
        if part_index < 0 or part_index >= len(self.parts) or block_index < 0:
            return b""

        part = self.parts[part_index]
        msg = part["message"]
        chat_id = getattr(getattr(msg, "chat", None), "id", "")

        if self.block_size == _BLOCK_SIZE:
            import streaming
            try:
                block, refreshed_msg = await streaming._fetch_block_with_msg(
                    msg, block_index, client=self.client, chat_id=chat_id
                )
                if refreshed_msg is not None and refreshed_msg is not msg:
                    part["message"] = refreshed_msg
                if not block and block_index * self.block_size < part["size"]:
                    self.had_read_error = True
                return block
            except asyncio.CancelledError:
                raise
            except Exception as e:
                if _is_fatal_or_cooldown(e):
                    raise
                self.had_read_error = True
                logger.error(f"Error fetching block {block_index} for part {part_index}: {e}")
                return b""

        # Non-default block_size path with 1x FileReferenceExpired retry
        cur_msg = msg
        refresh_count = 0
        while True:
            block = b""
            stream_gen = None
            try:
                stream_gen = self.client.stream_media(cur_msg, offset=block_index, limit=1)
                async for chunk in stream_gen:
                    block = chunk
                    break
                if not block and block_index * self.block_size < part["size"]:
                    self.had_read_error = True
                return block
            except asyncio.CancelledError:
                raise
            except Exception as e:
                if _is_fatal_or_cooldown(e):
                    raise
                if _is_file_ref_expired(e) and refresh_count < 1:
                    refresh_count += 1
                    try:
                        from tg_client import tg_client_manager
                        refreshed = await tg_client_manager.get_fresh_message(
                            cur_msg.id, chat_id=_to_int_chat(chat_id), force_refresh=True
                        )
                    except Exception as refresh_err:
                        if _is_fatal_or_cooldown(refresh_err):
                            raise
                        self.had_read_error = True
                        logger.error(f"Failed refreshing msg {cur_msg.id}: {refresh_err}")
                        return b""
                    if refreshed:
                        old_m = _extract_media(cur_msg)
                        new_m = _extract_media(refreshed)
                        old_fid = getattr(old_m, "file_id", None)
                        new_fid = getattr(new_m, "file_id", None)
                        cur_msg = refreshed
                        part["message"] = refreshed
                        if new_fid and new_fid != old_fid:
                            continue
                self.had_read_error = True
                logger.error(f"Error fetching block {block_index} for part {part_index}: {e}")
                return b""
            finally:
                if stream_gen is not None and hasattr(stream_gen, "aclose"):
                    try:
                        await stream_gen.aclose()
                    except Exception:
                        pass

    async def read_range(self, start: int, end: int) -> bytes:
        if start < 0:
            start = 0
        if start >= self.total_size or start > end:
            return b""
        end = min(end, self.total_size - 1)

        result = bytearray()
        needed_bytes = end - start + 1
        curr_pos = start

        while needed_bytes > 0:
            part_idx = -1
            local_offset = -1
            for idx, part in enumerate(self.parts):
                if part["start"] <= curr_pos < part["end"]:
                    part_idx = idx
                    local_offset = curr_pos - part["start"]
                    break

            if part_idx == -1:
                break

            block_idx = local_offset // self.block_size
            offset_in_block = local_offset % self.block_size

            block_data = await self.fetch_block(part_idx, block_idx)
            if not block_data:
                break

            chunk_avail = len(block_data) - offset_in_block
            if chunk_avail <= 0:
                break

            chunk_to_read = min(needed_bytes, chunk_avail)
            result.extend(block_data[offset_in_block:offset_in_block + chunk_to_read])

            curr_pos += chunk_to_read
            needed_bytes -= chunk_to_read

        return bytes(result)


class SyncTelegramFile(io.RawIOBase):
    def __init__(
        self,
        reader: TelegramSeekableReader,
        loop: asyncio.AbstractEventLoop,
        stop_event: Optional[threading.Event] = None,
        timeout: float = _SYNC_READ_TIMEOUT,
    ):
        self.reader = reader
        self.loop = loop
        self.stop_event = stop_event
        self.timeout = timeout
        self.pos = 0

    def readable(self):
        return True

    def seekable(self):
        return True

    def tell(self):
        return self.pos

    def seek(self, offset, whence=io.SEEK_SET):
        if whence == io.SEEK_SET:
            self.pos = offset
        elif whence == io.SEEK_CUR:
            self.pos += offset
        elif whence == io.SEEK_END:
            self.pos = self.reader.total_size + offset
        self.pos = max(0, min(self.pos, self.reader.total_size))
        return self.pos

    def _read_exact_slice(self, start: int, end: int) -> bytes:
        fut = asyncio.run_coroutine_threadsafe(
            self.reader.read_range(start, end),
            self.loop,
        )
        deadline = time.monotonic() + self.timeout
        try:
            while True:
                if self.stop_event is not None and self.stop_event.is_set():
                    fut.cancel()
                    return b""
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    fut.cancel()
                    self.reader.had_read_error = True
                    raise TimeoutError(f"Timed out reading ZIP data after {self.timeout:.1f}s")
                try:
                    return fut.result(timeout=min(_SYNC_POLL_S, remaining))
                except (TimeoutError, concurrent.futures.TimeoutError):
                    continue
        except Exception:
            fut.cancel()
            raise

    def read(self, size=-1):
        if self.stop_event is not None and self.stop_event.is_set():
            return b""
        remaining_total = self.reader.total_size - self.pos
        if remaining_total <= 0:
            return b""
        if size == -1 or size is None:
            size = min(_MAX_SYNC_READ_BYTES, remaining_total)
        else:
            size = min(int(size), _MAX_SYNC_READ_BYTES, remaining_total)
        if size <= 0:
            return b""

        buf = bytearray()
        while len(buf) < size:
            if self.stop_event is not None and self.stop_event.is_set():
                break
            chunk_len = min(self.reader.block_size * 4, size - len(buf))
            chunk = self._read_exact_slice(self.pos, self.pos + chunk_len - 1)
            if not chunk:
                break
            buf.extend(chunk)
            self.pos += len(chunk)
        return bytes(buf)

    def readinto(self, b):
        with memoryview(b).cast("B") as mv:
            data = self.read(len(mv))
            n = len(data)
            if n:
                mv[:n] = data
            return n


_zip_list_inflight: dict = {}


def _is_safe_zip_entry_name(name: str) -> bool:
    if not name or "\\" in name or name.startswith("/") or "\x00" in name:
        return False
    if len(name) >= 2 and name[1] == ":" and name[0].isalpha():
        return False
    return not any(seg == ".." for seg in name.split("/"))


def _list_zip_files_sync(
    reader: TelegramSeekableReader,
    loop: asyncio.AbstractEventLoop,
    stop_event: threading.Event = None,
) -> Tuple[list, bool]:
    sync_file = SyncTelegramFile(reader, loop, stop_event=stop_event)
    buffered = io.BufferedReader(sync_file, buffer_size=_BLOCK_SIZE)
    try:
        with zipfile.ZipFile(buffered) as zf:
            entries = []
            for info in zf.infolist():
                if info.is_dir():
                    continue
                if info.flag_bits & (0x1 | 0x40):
                    logger.warning(f"Skipping encrypted ZIP entry '{info.filename}'")
                    continue
                if getattr(info, "volume", 0) != 0:
                    logger.warning(f"Skipping multi-disk ZIP entry '{info.filename}'")
                    continue
                if not _is_safe_zip_entry_name(info.filename):
                    logger.warning(f"Skipping unsafe ZIP entry path '{info.filename}'")
                    continue
                if info.compress_type not in _SUPPORTED_COMPRESS_TYPES:
                    logger.warning(
                        f"Skipping ZIP entry '{info.filename}' with unsupported compression method {info.compress_type}"
                    )
                    continue
                entries.append(
                    ZipEntryInfo(
                        filename=info.filename,
                        file_size=info.file_size,
                        compress_type=info.compress_type,
                        header_offset=info.header_offset,
                    )
                )
            return entries, not reader.had_read_error
    except zipfile.BadZipFile as e:
        if reader.had_read_error:
            logger.warning(f"Transient read error while parsing ZIP archive: {e}")
            return [], False
        logger.error(f"Invalid ZIP archive: {e}")
        return [], True
    except (TimeoutError, OSError, ConnectionError) as e:
        reader.had_read_error = True
        logger.warning(f"Transient error listing ZIP files: {e}")
        return [], False
    except Exception as e:
        if _is_fatal_or_cooldown(e):
            raise
        reader.had_read_error = True
        logger.error(f"Failed to list ZIP files: {e}")
        return [], False


def _msg_revs(msg_list: list) -> list:
    revs = []
    for m in msg_list:
        media = _extract_media(m)
        fsize = max(0, int(getattr(media, "file_size", 0) or 0)) if media else 0
        uid = (
            getattr(media, "file_unique_id", None)
            or getattr(m, "file_unique_id", None)
            or ""
        ) if media else (getattr(m, "file_unique_id", None) or "")
        revs.append({"s": fsize, "u": str(uid)})
    return revs


def _revs_match(cached_revs: list, current_revs: list) -> bool:
    if not isinstance(cached_revs, list) or len(cached_revs) != len(current_revs):
        return False
    for old, cur in zip(cached_revs, current_revs):
        if not isinstance(old, dict):
            return False
        if int(old.get("s", -1)) != cur["s"]:
            return False
        if old.get("u") and cur["u"] and old["u"] != cur["u"]:
            return False
    return True


def _valid_entry_dicts(items) -> bool:
    return (
        isinstance(items, list)
        and all(isinstance(item, dict) and _ENTRY_KEYS.issubset(item.keys()) for item in items)
    )


def _like_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def invalidate_message_caches(chat_id, msg_id: int) -> None:
    """Clear ZIP positive/negative cache entries (including split ZIP keys) for an edited/deleted message."""
    chat_val = _to_int_chat(chat_id)
    tokens = {f"{chat_id}:{msg_id}", f"{chat_val}:{msg_id}"}

    if hasattr(cache, "cache_delete"):
        for tok in tokens:
            try:
                cache.cache_delete("zip", tok)
                cache.cache_delete("zip_neg", tok)
            except Exception:
                pass

    conn = getattr(cache, "conn", None)
    db_lock = getattr(cache, "_db_lock", None)
    if conn is not None and db_lock is not None:
        try:
            with db_lock:
                try:
                    to_delete = []
                    for tok in tokens:
                        like_pat = f"%{_like_escape(tok)}%"
                        rows = conn.execute(
                            "SELECT ns, key FROM kv_cache WHERE ns IN ('zip', 'zip_neg') AND key LIKE ? ESCAPE '\\'",
                            (like_pat,),
                        ).fetchall()
                        for ns, key in rows:
                            parts = [p.strip() for p in str(key).split(",")]
                            if tok in parts:
                                to_delete.append((ns, key))
                    if to_delete:
                        conn.executemany(
                            "DELETE FROM kv_cache WHERE ns=? AND key=?",
                            to_delete,
                        )
                        conn.commit()
                except Exception:
                    if callable(getattr(cache, "_safe_rollback_locked", None)):
                        cache._safe_rollback_locked()
                    raise
        except Exception as e:
            logger.debug(f"Failed deleting split ZIP cache entries for {chat_val}:{msg_id}: {e}")


def _neg_zip_get(cache_key: str, current_revs: list) -> bool:
    cached = cache.cache_get("zip_neg", cache_key)
    if cached is not None:
        if isinstance(cached, dict) and "revs" in cached:
            return _revs_match(cached["revs"], current_revs)
        return False
    if hasattr(cache, "negative_cache_get"):
        return bool(cache.negative_cache_get("zip_neg", cache_key))
    return False


def _neg_zip_set(cache_key: str, current_revs: list, ttl: int = _NEG_ZIP_TTL) -> None:
    cache.cache_set("zip_neg", cache_key, {"revs": current_revs}, ttl=ttl)


async def list_zip_files(client, messages: Union[Message, List[Message]]) -> list:
    msg_list = messages if isinstance(messages, list) else [messages]
    if not msg_list:
        return []

    cache_key = ",".join(
        f"{getattr(getattr(m, 'chat', None), 'id', '')}:{getattr(m, 'id', '')}"
        for m in msg_list
    )
    current_revs = _msg_revs(msg_list)
    cached = cache.cache_get("zip", cache_key)
    if cached is not None:
        if isinstance(cached, dict) and _valid_entry_dicts(cached.get("entries")):
            if _revs_match(cached.get("revs"), current_revs):
                return [ZipEntryInfo(**{k: item[k] for k in _ENTRY_KEYS}) for item in cached["entries"]]
        elif _valid_entry_dicts(cached) and all(r["s"] == 0 and not r["u"] for r in current_revs):
            return [ZipEntryInfo(**{k: item[k] for k in _ENTRY_KEYS}) for item in cached]
    if _neg_zip_get(cache_key, current_revs):
        return []

    entry = _zip_list_inflight.get(cache_key)
    if entry is not None:
        return await entry.wait()

    reader = TelegramSeekableReader(client, msg_list)
    if reader.total_size < 4:
        _neg_zip_set(cache_key, current_revs)
        return []

    stop_event = threading.Event()

    async def _scan_zip():
        first_block = await reader.fetch_block(0, 0)
        if not first_block:
            return []
        if first_block.startswith(b"PK\x07\x08"):
            logger.warning(f"Spanned ZIP archive (zip -s) is not supported for streaming: {cache_key}")
            _neg_zip_set(cache_key, current_revs)
            return []
        if not first_block.startswith((b"PK\x03\x04", b"PK\x05\x06")):
            _neg_zip_set(cache_key, current_revs)
            return []

        loop = asyncio.get_running_loop()
        entries, is_definitive = await anyio.to_thread.run_sync(
            _list_zip_files_sync, reader, loop, stop_event, abandon_on_cancel=True
        )
        if stop_event.is_set():
            return []
        if entries:
            cache.cache_set(
                "zip",
                cache_key,
                {
                    "revs": current_revs,
                    "entries": [
                        {
                            "filename": e.filename,
                            "file_size": e.file_size,
                            "compress_type": e.compress_type,
                            "header_offset": e.header_offset,
                        }
                        for e in entries
                    ],
                },
                ttl=86400,
            )
        elif is_definitive and not reader.had_read_error:
            _neg_zip_set(cache_key, current_revs)
        return entries

    class _ZipListWaiter:
        def __init__(self):
            self.waiters = 0
            self.task = asyncio.create_task(_scan_zip())
            self.task.add_done_callback(self._on_done)

        def _on_done(self, task: asyncio.Task):
            stop_event.set()
            if _zip_list_inflight.get(cache_key) is self:
                _zip_list_inflight.pop(cache_key, None)
            if not task.cancelled():
                try:
                    task.exception()
                except Exception:
                    pass

        async def wait(self) -> list:
            self.waiters += 1
            try:
                return await asyncio.shield(self.task)
            finally:
                self.waiters -= 1
                if self.waiters <= 0 and not self.task.done():
                    stop_event.set()
                    self.task.cancel()
                    if _zip_list_inflight.get(cache_key) is self:
                        _zip_list_inflight.pop(cache_key, None)

    waiter = _ZipListWaiter()
    _zip_list_inflight[cache_key] = waiter
    return await waiter.wait()


async def get_zip_entry_data_offset(reader: TelegramSeekableReader, header_offset: int) -> int:
    if header_offset < 0 or header_offset >= reader.total_size:
        raise ValueError("Invalid ZIP entry header offset")
    header = await reader.read_range(header_offset, header_offset + 29)
    if len(header) < 30 or header[:4] != b"PK\x03\x04":
        raise ValueError("Invalid ZIP local header")
    filename_len = int.from_bytes(header[26:28], "little")
    extra_len = int.from_bytes(header[28:30], "little")
    data_offset = header_offset + 30 + filename_len + extra_len
    if data_offset > reader.total_size:
        raise ValueError("ZIP entry data offset exceeds archive size")
    return data_offset


async def zip_compressed_generator(
    reader: TelegramSeekableReader,
    entry_name: str,
    start: int,
    end: int,
    header_offset: Optional[int] = None,
):
    loop = asyncio.get_running_loop()
    send_stream, receive_stream = anyio.create_memory_object_stream(max_buffer_size=4)
    stop_event = threading.Event()

    def _send_chunk(data: bytes) -> bool:
        fut = asyncio.run_coroutine_threadsafe(send_stream.send(data), loop)
        while not stop_event.is_set():
            try:
                fut.result(timeout=_SYNC_POLL_S)
                return True
            except (TimeoutError, concurrent.futures.TimeoutError):
                continue
        fut.cancel()
        return False

    def thread_worker():
        try:
            sync_file = SyncTelegramFile(reader, loop, stop_event=stop_event)
            buffered = io.BufferedReader(sync_file, buffer_size=_BLOCK_SIZE)
            with zipfile.ZipFile(buffered) as zf:
                target_info = None
                if header_offset is not None:
                    for info in zf.infolist():
                        if info.filename == entry_name and info.header_offset == header_offset:
                            target_info = info
                            break
                with zf.open(target_info if target_info is not None else entry_name) as f:
                    if start > 0:
                        remaining = start
                        while remaining > 0 and not stop_event.is_set():
                            data = f.read(min(remaining, _BLOCK_SIZE))
                            if not data:
                                break
                            remaining -= len(data)

                    bytes_to_read = end - start + 1
                    while bytes_to_read > 0 and not stop_event.is_set():
                        data = f.read(min(bytes_to_read, _BLOCK_SIZE))
                        if not data:
                            break
                        if not _send_chunk(data):
                            break
                        bytes_to_read -= len(data)
        except (anyio.ClosedResourceError, anyio.BrokenResourceError):
            pass
        except Exception as e:
            if not stop_event.is_set():
                logger.error(f"Error reading compressed ZIP entry {entry_name}: {e}")
        finally:
            try:
                asyncio.run_coroutine_threadsafe(send_stream.aclose(), loop).result(timeout=2.0)
            except Exception:
                pass

    task = asyncio.create_task(anyio.to_thread.run_sync(thread_worker))
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)

    try:
        async with receive_stream:
            async for chunk in receive_stream:
                yield chunk
    finally:
        stop_event.set()

