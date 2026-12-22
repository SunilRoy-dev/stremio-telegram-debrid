import io
import asyncio
import threading
import zipfile
import logging
from collections import OrderedDict
from dataclasses import dataclass
from typing import List, Optional, Union

import anyio
from pyrogram.errors import FloodWait
from pyrogram.types import Message

import cache
from utils import VIDEO_EXTENSIONS, is_video_file

logger = logging.getLogger("zip_helper")

_background_tasks = set()
_MAX_CACHED_BLOCKS = 24
_MAX_SYNC_READ_BYTES = 16 * 1024 * 1024
_SYNC_READ_TIMEOUT = 30.0
_NEG_ZIP_TTL = 300


def _is_fatal_or_cooldown(exc: Exception) -> bool:
    if isinstance(exc, FloodWait):
        return True
    name = type(exc).__name__
    return name in ("TelegramCooldownError", "TelegramFatalAuthError")


@dataclass
class ZipEntryInfo:
    filename: str
    file_size: int
    compress_type: int
    header_offset: int


class TelegramSeekableReader:
    def __init__(self, client, messages: Union[Message, List[Message]], block_size: int = 1024 * 1024):
        self.client = client
        self.messages = messages if isinstance(messages, list) else [messages]
        self.block_size = max(1, int(block_size))

        self.parts = []
        self.total_size = 0
        for msg in self.messages:
            media = getattr(msg, "video", None) or getattr(msg, "document", None) or getattr(msg, "audio", None)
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

        self.pos = 0
        self.block_cache: OrderedDict = OrderedDict()

    async def fetch_block(self, part_index: int, block_index: int) -> bytes:
        if part_index < 0 or part_index >= len(self.parts) or block_index < 0:
            return b""
        cache_key = (part_index, block_index)
        if cache_key in self.block_cache:
            self.block_cache.move_to_end(cache_key)
            return self.block_cache[cache_key]

        part = self.parts[part_index]
        msg = part["message"]

        block = b""
        stream_gen = None
        try:
            # Pass Message (not Document/Video) to match Pyrogram's stream_media contract.
            stream_gen = self.client.stream_media(msg, offset=block_index, limit=1)
            async for chunk in stream_gen:
                block = chunk
                break
        except asyncio.CancelledError:
            raise
        except Exception as e:
            if _is_fatal_or_cooldown(e):
                raise
            logger.error(f"Error fetching block {block_index} for part {part_index}: {e}")
        finally:
            if stream_gen is not None and hasattr(stream_gen, "aclose"):
                try:
                    await stream_gen.aclose()
                except Exception:
                    pass

        is_eof_block = (block_index + 1) * self.block_size >= part["size"]
        if block and (len(block) == self.block_size or is_eof_block):
            self.block_cache[cache_key] = block
            self.block_cache.move_to_end(cache_key)
            while len(self.block_cache) > _MAX_CACHED_BLOCKS:
                self.block_cache.popitem(last=False)
        return block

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

    def read(self, size=-1):
        if self.stop_event is not None and self.stop_event.is_set():
            return b""
        if size == -1 or size is None:
            size = min(_MAX_SYNC_READ_BYTES, self.reader.total_size - self.pos)
        if size <= 0 or self.pos >= self.reader.total_size:
            return b""
        size = min(size, _MAX_SYNC_READ_BYTES)

        fut = asyncio.run_coroutine_threadsafe(
            self.reader.read_range(self.pos, self.pos + size - 1),
            self.loop,
        )
        try:
            data = fut.result(timeout=self.timeout)
        except Exception:
            fut.cancel()
            raise
        self.pos += len(data)
        return data


def _list_zip_files_sync(reader: TelegramSeekableReader, loop: asyncio.AbstractEventLoop) -> list:
    sync_file = SyncTelegramFile(reader, loop)
    try:
        with zipfile.ZipFile(sync_file) as zf:
            return [
                ZipEntryInfo(
                    filename=info.filename,
                    file_size=info.file_size,
                    compress_type=info.compress_type,
                    header_offset=info.header_offset,
                )
                for info in zf.infolist()
                if not info.is_dir()
            ]
    except Exception as e:
        if _is_fatal_or_cooldown(e):
            raise
        logger.error(f"Failed to list ZIP files: {e}")
        return []


def _msg_revs(msg_list: list) -> list:
    revs = []
    for m in msg_list:
        media = getattr(m, "video", None) or getattr(m, "document", None) or getattr(m, "audio", None)
        fsize = max(0, int(getattr(media, "file_size", 0) or 0)) if media else 0
        uid = getattr(media, "file_unique_id", None) or "" if media else ""
        revs.append({"s": fsize, "u": uid})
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


def invalidate_message_caches(chat_id, msg_id: int) -> None:
    """Clear ZIP positive/negative cache entries for a single edited/deleted message."""
    if not hasattr(cache, "cache_delete"):
        return
    key = f"{chat_id}:{msg_id}"
    try:
        cache.cache_delete("zip", key)
        cache.cache_delete("zip_neg", key)
    except Exception:
        pass


def _neg_zip_get(cache_key: str, current_revs: list) -> bool:
    cached = cache.cache_get("zip_neg", cache_key)
    if cached is not None:
        if isinstance(cached, dict) and "revs" in cached:
            return _revs_match(cached["revs"], current_revs)
        return bool(cached)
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
        if isinstance(cached, dict) and "entries" in cached:
            if _revs_match(cached.get("revs"), current_revs):
                return [ZipEntryInfo(**item) for item in cached["entries"]]
        elif isinstance(cached, list):
            return [ZipEntryInfo(**item) for item in cached]
    if _neg_zip_get(cache_key, current_revs):
        return []

    reader = TelegramSeekableReader(client, msg_list)
    if reader.total_size < 4:
        _neg_zip_set(cache_key, current_revs)
        return []

    first_block = await reader.fetch_block(0, 0)
    if not first_block:
        return []
    if not first_block.startswith((b"PK\x03\x04", b"PK\x05\x06")):
        _neg_zip_set(cache_key, current_revs)
        return []

    loop = asyncio.get_running_loop()
    entries = await anyio.to_thread.run_sync(_list_zip_files_sync, reader, loop)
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
    else:
        _neg_zip_set(cache_key, current_revs)
    return entries


async def get_zip_entry_data_offset(reader: TelegramSeekableReader, header_offset: int) -> int:
    header = await reader.read_range(header_offset, header_offset + 29)
    if len(header) < 30:
        raise ValueError("Invalid ZIP local header")
    filename_len = int.from_bytes(header[26:28], "little")
    extra_len = int.from_bytes(header[28:30], "little")
    return header_offset + 30 + filename_len + extra_len


async def zip_compressed_generator(reader: TelegramSeekableReader, entry_name: str, start: int, end: int):
    loop = asyncio.get_running_loop()
    send_stream, receive_stream = anyio.create_memory_object_stream(max_buffer_size=4)
    stop_event = threading.Event()

    def _send_chunk(data: bytes) -> bool:
        fut = asyncio.run_coroutine_threadsafe(send_stream.send(data), loop)
        while not stop_event.is_set():
            try:
                fut.result(timeout=0.5)
                return True
            except TimeoutError:
                continue
        fut.cancel()
        return False

    def thread_worker():
        try:
            sync_file = SyncTelegramFile(reader, loop, stop_event=stop_event)
            with zipfile.ZipFile(sync_file) as zf:
                with zf.open(entry_name) as f:
                    if start > 0:
                        remaining = start
                        while remaining > 0 and not stop_event.is_set():
                            data = f.read(min(remaining, 1024 * 1024))
                            if not data:
                                break
                            remaining -= len(data)

                    bytes_to_read = end - start + 1
                    while bytes_to_read > 0 and not stop_event.is_set():
                        data = f.read(min(bytes_to_read, 1024 * 1024))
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

