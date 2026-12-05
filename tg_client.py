import time
import random
import logging
import asyncio
import datetime
import functools
import inspect
import re
from hashlib import sha256
from typing import Callable, Optional, AsyncGenerator, Union

import pyrogram
from pyrogram import Client, filters, raw, utils
from pyrogram.handlers import DeletedMessagesHandler, EditedMessageHandler, MessageHandler
from pyrogram.types import Message
from pyrogram.session.auth import Auth
from pyrogram.session import Session
from pyrogram.file_id import FileId, FileType, ThumbnailSource
from pyrogram.errors import (
    VolumeLocNotFound,
    CDNFileHashMismatch,
    FloodWait,
    FileReferenceExpired,
    FileIdInvalid,
)
from pyrogram.crypto import aes

from config import Config
from utils import parse_split_info, get_message_filename
import cache

logger = logging.getLogger("tg_client")

_original_auth_create = Auth.create
_auth_key_cache = {}


async def _patched_auth_create(self):
    api_id = getattr(getattr(self, "client", None), "api_id", None)
    cache_key = (api_id, self.dc_id, getattr(self, "test_mode", False))
    if cache_key in _auth_key_cache:
        return _auth_key_cache[cache_key]

    logger.info(f"Generating new auth key for DC{self.dc_id}...")
    key = await _original_auth_create(self)
    _auth_key_cache[cache_key] = key
    return key


Auth.create = _patched_auth_create


async def _patched_get_file(
    self: Client,
    file_id: FileId,
    file_size: int = 0,
    limit: int = 0,
    offset: int = 0,
    progress: Callable = None,
    progress_args: tuple = (),
) -> Optional[AsyncGenerator[bytes, None]]:
    async with self.get_file_semaphore:
        file_type = file_id.file_type

        if file_type == FileType.CHAT_PHOTO:
            if file_id.chat_id > 0:
                peer = raw.types.InputPeerUser(
                    user_id=file_id.chat_id,
                    access_hash=file_id.chat_access_hash,
                )
            elif file_id.chat_access_hash == 0:
                peer = raw.types.InputPeerChat(chat_id=-file_id.chat_id)
            else:
                peer = raw.types.InputPeerChannel(
                    channel_id=utils.get_channel_id(file_id.chat_id),
                    access_hash=file_id.chat_access_hash,
                )

            location = raw.types.InputPeerPhotoFileLocation(
                peer=peer,
                photo_id=file_id.media_id,
                big=file_id.thumbnail_source == ThumbnailSource.CHAT_PHOTO_BIG,
            )
        elif file_type == FileType.PHOTO:
            location = raw.types.InputPhotoFileLocation(
                id=file_id.media_id,
                access_hash=file_id.access_hash,
                file_reference=file_id.file_reference,
                thumb_size=file_id.thumbnail_size,
            )
        else:
            location = raw.types.InputDocumentFileLocation(
                id=file_id.media_id,
                access_hash=file_id.access_hash,
                file_reference=file_id.file_reference,
                thumb_size=file_id.thumbnail_size,
            )

        current = 0
        total = abs(limit) or (1 << 31) - 1
        chunk_size = 1024 * 1024
        offset_bytes = abs(offset) * chunk_size
        dc_id = file_id.dc_id

        async with self.media_sessions_lock:
            session = self.media_sessions.get(dc_id)
            if session is None:
                logger.info(f"Creating media session for DC{dc_id}")
                session = Session(
                    self,
                    dc_id,
                    await Auth(self, dc_id, await self.storage.test_mode()).create()
                    if dc_id != await self.storage.dc_id()
                    else await self.storage.auth_key(),
                    await self.storage.test_mode(),
                    is_media=True,
                )
                await session.start()

                if dc_id != await self.storage.dc_id():
                    exported_auth = await self.invoke(
                        raw.functions.auth.ExportAuthorization(dc_id=dc_id)
                    )
                    await session.invoke(
                        raw.functions.auth.ImportAuthorization(
                            id=exported_auth.id,
                            bytes=exported_auth.bytes,
                        )
                    )
                self.media_sessions[dc_id] = session

        try:
            r = await session.invoke(
                raw.functions.upload.GetFile(
                    location=location,
                    offset=offset_bytes,
                    limit=chunk_size,
                ),
                sleep_threshold=30,
            )

            if isinstance(r, raw.types.upload.File):
                while True:
                    chunk = r.bytes
                    yield chunk

                    current += 1
                    offset_bytes += chunk_size

                    if progress:
                        func = functools.partial(
                            progress,
                            min(offset_bytes, file_size) if file_size != 0 else offset_bytes,
                            file_size,
                            *progress_args,
                        )
                        if inspect.iscoroutinefunction(progress):
                            await func()
                        else:
                            await self.loop.run_in_executor(self.executor, func)

                    if len(chunk) < chunk_size or current >= total:
                        break

                    r = await session.invoke(
                        raw.functions.upload.GetFile(
                            location=location,
                            offset=offset_bytes,
                            limit=chunk_size,
                        ),
                        sleep_threshold=30,
                    )

            elif isinstance(r, raw.types.upload.FileCdnRedirect):
                cdn_session = Session(
                    self,
                    r.dc_id,
                    await Auth(self, r.dc_id, await self.storage.test_mode()).create(),
                    await self.storage.test_mode(),
                    is_media=True,
                    is_cdn=True,
                )
                try:
                    await cdn_session.start()
                    while True:
                        r2 = await cdn_session.invoke(
                            raw.functions.upload.GetCdnFile(
                                file_token=r.file_token,
                                offset=offset_bytes,
                                limit=chunk_size,
                            )
                        )
                        if isinstance(r2, raw.types.upload.CdnFileReuploadNeeded):
                            try:
                                await session.invoke(
                                    raw.functions.upload.ReuploadCdnFile(
                                        file_token=r.file_token,
                                        request_token=r2.request_token,
                                    )
                                )
                            except VolumeLocNotFound:
                                break
                            else:
                                continue

                        chunk = r2.bytes
                        decrypted_chunk = aes.ctr256_decrypt(
                            chunk,
                            r.encryption_key,
                            bytearray(
                                r.encryption_iv[:-4] + (offset_bytes // 16).to_bytes(4, "big")
                            ),
                        )

                        hashes = await session.invoke(
                            raw.functions.upload.GetCdnFileHashes(
                                file_token=r.file_token,
                                offset=offset_bytes,
                            )
                        )
                        for i, h in enumerate(hashes):
                            cdn_chunk = decrypted_chunk[h.limit * i:h.limit * (i + 1)]
                            CDNFileHashMismatch.check(
                                h.hash == sha256(cdn_chunk).digest(),
                                "h.hash == sha256(cdn_chunk).digest()",
                            )

                        yield decrypted_chunk

                        current += 1
                        offset_bytes += chunk_size

                        if progress:
                            func = functools.partial(
                                progress,
                                min(offset_bytes, file_size) if file_size != 0 else offset_bytes,
                                file_size,
                                *progress_args,
                            )
                            if inspect.iscoroutinefunction(progress):
                                await func()
                            else:
                                await self.loop.run_in_executor(self.executor, func)

                        if len(chunk) < chunk_size or current >= total:
                            break
                finally:
                    await cdn_session.stop()
        except Exception as e:
            per_file_errors = (
                pyrogram.StopTransmission,
                asyncio.CancelledError,
                FileReferenceExpired,
                FileIdInvalid,
                FloodWait,
                VolumeLocNotFound,
            )
            if not isinstance(e, per_file_errors):
                logger.warning(f"Media session error on DC{dc_id}, dropping cached session: {e}")
                async with self.media_sessions_lock:
                    if self.media_sessions.get(dc_id) is session:
                        self.media_sessions.pop(dc_id, None)
                try:
                    await session.stop()
                except Exception:
                    pass
            raise


Client.get_file = _patched_get_file


_LIVE_MSG_TTL = 1200  # 20 min (Telegram file references last ~1-2h)
_SYNC_COOLDOWN = 120  # min seconds between incremental history head checks


class TelegramClientManager:
    def __init__(self):
        self.client = None
        self.is_running = False
        self._search_cache = {}
        self._message_cache = {}
        self._live_msg_cache = {}
        self._log_cache = {}
        self._resolved_chat_ids = set()
        self._tg_semaphore = asyncio.Semaphore(1)
        self._tg_spacing_lock = asyncio.Lock()
        self._sync_lock = asyncio.Lock()
        self._log_lock = asyncio.Lock()
        self._last_tg_call = 0.0
        self._last_log_call = 0.0
        self._last_sync_at = 0.0
        self._flood_wait_until = 0.0
        self._bg_tasks = set()

    def initialize(self):
        Config.validate()

        # Keep no_updates=False so Telegram pushes new/edited/deleted channel
        # uploads passively over the socket without polling RPCs.
        if Config.USER_SESSION_STRING:
            logger.info("Initializing User Client...")
            self.client = Client(
                name="tg_stremio_user",
                api_id=Config.API_ID,
                api_hash=Config.API_HASH,
                session_string=Config.USER_SESSION_STRING,
                in_memory=True,
                no_updates=False,
                workers=2,
                sleep_threshold=30,
            )
        elif Config.BOT_TOKEN:
            logger.info("Initializing Bot Client...")
            self.client = Client(
                name="tg_stremio_bot",
                api_id=Config.API_ID,
                api_hash=Config.API_HASH,
                bot_token=Config.BOT_TOKEN,
                in_memory=True,
                no_updates=False,
                workers=2,
                sleep_threshold=30,
            )
        else:
            raise ValueError("Neither USER_SESSION_STRING nor BOT_TOKEN is configured!")

        self.client.add_handler(MessageHandler(self._on_channel_post, filters.channel))
        self.client.add_handler(EditedMessageHandler(self._on_channel_post, filters.channel))
        self.client.add_handler(DeletedMessagesHandler(self._on_channel_delete))

    async def _on_channel_post(self, client, msg: Message):
        try:
            if not msg or not msg.chat:
                return
            chat_id = msg.chat.id
            if chat_id not in self._resolved_chat_ids:
                return

            if self._has_media(msg):
                cache.channel_upsert_messages([msg])
                now = time.time()
                self._live_msg_cache[f"{chat_id}:{msg.id}"] = (now, msg)
                self._message_cache[f"{chat_id}:{msg.id}"] = (now, msg)
                self._search_cache.clear()
                logger.info(f"Indexed channel update: chat={chat_id} msg={msg.id} ({get_message_filename(msg)})")
            else:
                cache.channel_delete_messages(chat_id, [msg.id])
                self._search_cache.clear()
        except Exception as e:
            logger.debug(f"Channel update handler error: {e}")

    async def _on_channel_delete(self, client, messages: list):
        try:
            by_chat = {}
            for msg in messages or []:
                chat = getattr(msg, "chat", None)
                cid = getattr(chat, "id", None) if chat else None
                if cid in self._resolved_chat_ids and getattr(msg, "id", None):
                    by_chat.setdefault(cid, []).append(msg.id)
            for cid, mids in by_chat.items():
                cache.channel_delete_messages(cid, mids)
                for mid in mids:
                    self._live_msg_cache.pop(f"{cid}:{mid}", None)
                    self._message_cache.pop(f"{cid}:{mid}", None)
                logger.info(f"Removed {len(mids)} deleted message(s) from index in {cid}")
            if by_chat:
                self._search_cache.clear()
        except Exception as e:
            logger.debug(f"Channel delete handler error: {e}")

    async def start(self):
        if not self.client:
            self.initialize()

        if not self.is_running:
            logger.info("Starting Pyrogram client...")
            await self.client.start()
            self.is_running = True

            self._resolved_chat_ids.clear()
            unresolved = []
            for raw_id in self.get_channel_ids():
                try:
                    chat = await self.client.get_chat(raw_id)
                    self._resolved_chat_ids.add(chat.id)
                    logger.info(f"Resolved channel: {getattr(chat, 'title', raw_id)} ({chat.id})")
                except Exception:
                    unresolved.append(raw_id)

            if unresolved and Config.USER_SESSION_STRING:
                try:
                    async for dialog in self.client.get_dialogs(limit=250):
                        if dialog.chat.id in unresolved:
                            self._resolved_chat_ids.add(dialog.chat.id)
                            unresolved.remove(dialog.chat.id)
                            logger.info(f"Resolved channel via dialogs: {dialog.chat.title} ({dialog.chat.id})")
                            if not unresolved:
                                break
                except Exception as e:
                    logger.warning(f"Dialog scan for unresolved channels failed: {e}")

            for raw_id in unresolved:
                if isinstance(raw_id, int):
                    self._resolved_chat_ids.add(raw_id)
                logger.warning(f"Channel {raw_id} could not be pre-resolved")

            if Config.LOG_CHANNEL_ID:
                try:
                    await self.client.get_chat(Config.LOG_CHANNEL_ID)
                except Exception as e:
                    logger.warning(f"Failed to cache log channel {Config.LOG_CHANNEL_ID}: {e}")

            task = asyncio.create_task(self.sync_channels(force=False))
            self._bg_tasks.add(task)
            task.add_done_callback(self._bg_tasks.discard)

    async def stop(self):
        if self.is_running and self.client:
            logger.info("Stopping Pyrogram client...")
            try:
                await asyncio.wait_for(self.client.stop(), timeout=3.0)
            except asyncio.TimeoutError:
                logger.warning("Pyrogram client stop timed out, skipping...")
            except Exception as e:
                logger.warning(f"Error stopping Pyrogram client: {e}")
            self.is_running = False

    async def reconfigure(self):
        await self.stop()
        self.client = None
        self.is_running = False
        self._search_cache.clear()
        self._message_cache.clear()
        self._live_msg_cache.clear()
        self._log_cache.clear()
        self._resolved_chat_ids.clear()
        self._last_sync_at = 0.0
        _auth_key_cache.clear()
        await self.start()

    def get_channel_ids(self) -> list:
        val = Config.TELEGRAM_CHANNEL_ID
        if not val:
            return []
        if isinstance(val, int):
            return [val]
        parts = [p.strip() for p in str(val).split(",") if p.strip()]
        ids = []
        for p in parts:
            if p.startswith("-") or p.isdigit():
                try:
                    ids.append(int(p))
                except ValueError:
                    ids.append(p)
            else:
                ids.append(p)
        return ids

    async def _throttle(self, min_gap: float = 1.0):
        async with self._tg_spacing_lock:
            now = time.time()
            jitter = random.uniform(0.0, 0.25)
            wait = self._last_tg_call + min_gap + jitter - now
            if wait > 0:
                await asyncio.sleep(wait)
            self._last_tg_call = time.time()

    async def _respect_flood_wait(self) -> bool:
        remaining = self._flood_wait_until - time.time()
        if remaining > 0:
            logger.warning(f"FloodWait backoff active ({remaining:.1f}s left), skipping Telegram RPC")
            return False
        return True

    def _local_now(self):
        tz_str = getattr(Config, "TIMEZONE", "UTC") or "UTC"
        try:
            from zoneinfo import ZoneInfo
            return datetime.datetime.now(ZoneInfo(tz_str))
        except Exception:
            pass

        try:
            tz_clean = tz_str.upper().replace("UTC", "").replace("GMT", "").strip()
            if tz_clean and tz_clean[0] in ("+", "-"):
                sign = 1 if tz_clean[0] == "+" else -1
                time_parts = tz_clean[1:].split(":")
                hours = int(time_parts[0])
                minutes = int(time_parts[1]) if len(time_parts) > 1 else 0
                td = datetime.timedelta(hours=hours, minutes=minutes)
                return datetime.datetime.now(datetime.timezone(sign * td))
        except Exception:
            pass

        return datetime.datetime.now(datetime.timezone.utc)

    async def send_watch_log(
        self,
        event_type: str,
        filename: str,
        chat_id=None,
        message_id=None,
        play_count: int = 1,
        progress: str = "",
        extra: str = "",
    ):
        if not Config.LOG_CHANNEL_ID:
            return
        if event_type in ("start", "seek", "stop", "finish") and not Config.WATCH_LOG_EVENTS:
            return
        if not await self._respect_flood_wait():
            return

        key = (event_type, str(chat_id), str(message_id))
        now = time.time()
        if key in self._log_cache and now - self._log_cache[key] < 900:
            return
        self._log_cache[key] = now

        if len(self._log_cache) > 2048:
            cutoff = now - 1800
            self._log_cache = {k: v for k, v in self._log_cache.items() if v > cutoff}

        async with self._log_lock:
            gap = self._last_log_call + 5.0 - time.time()
            if gap > 0:
                await asyncio.sleep(gap)
            self._last_log_call = time.time()

            try:
                local_dt = self._local_now()
                time_str = local_dt.strftime("%Y-%m-%d %H:%M:%S")
                year_str = local_dt.strftime("%Y")
                tz_str = getattr(Config, "TIMEZONE", "UTC") or "UTC"

                icons = {"play": "▶️", "start": "🟢", "seek": "⏩", "stop": "🔴", "finish": "🏁"}
                titles = {
                    "play": "Media Stream Log",
                    "start": "Playback Started",
                    "seek": "Seek Event",
                    "stop": "Playback Stopped",
                    "finish": "Watched to End",
                }
                lines = [
                    f"{icons.get(event_type, '🎬')} **{titles.get(event_type, 'Watch Event')}**",
                    "",
                    f"📁 **File:** `{filename}`",
                    f"📅 **Date & Time:** `{time_str}` ({tz_str})",
                    f"📆 **Year:** `{year_str}`",
                    f"🔁 **Play Count:** `{play_count}`",
                ]
                if progress:
                    lines.append(f"📊 **Progress:** `{progress}`")
                if chat_id is not None:
                    lines.append(f"💬 **Source Channel:** `{chat_id}`")
                if message_id is not None:
                    lines.append(f"🆔 **Message ID:** `{message_id}`")
                if extra:
                    lines.append(f"ℹ️ {extra}")

                await self.client.send_message(chat_id=Config.LOG_CHANNEL_ID, text="\n".join(lines))
            except FloodWait as fw:
                self._flood_wait_until = time.time() + int(getattr(fw, "value", 30) or 30) + 2
                logger.warning(f"FloodWait {fw.value}s while sending watch log")
            except Exception as e:
                logger.error(f"Failed to send log to log channel: {e}")

    async def send_play_log(self, filename: str, chat_id: Union[str, int], message_id: int):
        await self.send_watch_log("play", filename, chat_id, message_id, 1)

    async def sync_channels(self, force: bool = False):
        """
        Incrementally sync recent messages per channel into SQLite.
        Stops as soon as it reaches already-indexed message IDs so wakes/restarts
        consume at most 1 lightweight RPC per channel.
        """
        if not Config.USER_SESSION_STRING:
            # Bot tokens cannot call get_chat_history; they rely on live MessageHandler updates.
            return

        async with self._sync_lock:
            now = time.time()
            if not force and (now - self._last_sync_at) < _SYNC_COOLDOWN:
                return
            if not await self._respect_flood_wait():
                return

            chat_ids = list(self._resolved_chat_ids) or self.get_channel_ids()
            if not chat_ids:
                return

            new_total = 0
            for chat_id in chat_ids:
                max_id = cache.channel_get_max_id(chat_id)
                fetch_limit = 200 if max_id == 0 else 40
                batch = []
                try:
                    await self._throttle(min_gap=1.0)
                    async for msg in self.client.get_chat_history(chat_id=chat_id, limit=fetch_limit):
                        if max_id > 0 and msg.id <= max_id:
                            break
                        if self._has_media(msg):
                            batch.append(msg)
                    if batch:
                        new_total += cache.channel_upsert_messages(batch)
                except FloodWait as fw:
                    wait_s = int(getattr(fw, "value", 30) or 30)
                    self._flood_wait_until = time.time() + wait_s + 2
                    logger.warning(f"FloodWait {wait_s}s during channel sync - backing off")
                    break
                except Exception as e:
                    logger.warning(f"Channel sync failed for {chat_id}: {e}")

            self._last_sync_at = time.time()
            if new_total > 0:
                self._search_cache.clear()
                logger.info(f"Synced {new_total} new channel media item(s) into local index")

    async def search_messages(self, query: str = "", limit: int = 50):
        if not self.is_running:
            await self.start()

        query_str = str(query).strip() if query else ""
        chat_ids = list(self._resolved_chat_ids) or self.get_channel_ids()
        if not chat_ids:
            return []

        # Cold start or stale catalog: run lightweight incremental head sync
        if cache.channel_count() == 0:
            await self.sync_channels(force=True)
        elif not query_str and (time.time() - self._last_sync_at) >= _SYNC_COOLDOWN:
            await self.sync_channels(force=False)

        local_hits = cache.channel_query_messages(chat_ids, query_str, limit=limit)
        if local_hits or not query_str:
            return local_hits

        # Fallback to Telegram search only for deep archives (>180 messages) when local index misses
        deep_archive = any(cache.channel_count(cid) >= 180 for cid in chat_ids)
        if not deep_archive:
            return []

        cache_key = f"{query_str}:{limit}"
        now = time.time()
        if cache_key in self._search_cache:
            cached_time, cached_results = self._search_cache[cache_key]
            if now - cached_time < Config.CACHE_TTL:
                return cached_results

        persisted = cache.search_cache_get(cache_key)
        if persisted is not None:
            restored = [cache.dict_to_msg(d) for d in persisted]
            self._search_cache[cache_key] = (now, restored)
            return restored

        async with self._tg_semaphore:
            results = await self._search_telegram(query_str, limit, cache_key)

        if results is None:
            return []

        if results:
            cache.channel_upsert_messages(results)
            self._search_cache[cache_key] = (now, results)
            if len(self._search_cache) > 256:
                cutoff = now - Config.CACHE_TTL
                self._search_cache = {k: v for k, v in self._search_cache.items() if v[0] > cutoff}
        return results

    def _split_search_queries(self, base: str) -> list:
        stripped = re.sub(r"[^\w\s]", " ", base, flags=re.UNICODE)
        words = [
            w for w in stripped.split()
            if w.lower() not in ("mkv", "mp4", "avi", "mov", "wmv", "flv", "webm", "ts", "m4v", "zip", "rar")
        ]
        queries = []
        if words:
            queries.append(" ".join(words[:5]))
        if "_" in base:
            u_words = [w for w in re.sub(r"[^\w]", " ", base.replace("_", "\x00")).split() if w]
            u_query = " ".join(u_words[:4]).replace("\x00", "_")
            if u_query and u_query not in queries:
                queries.append(u_query)
        return queries

    async def _fetch_split_siblings(self, results: list) -> list:
        neighbor_windows = {}
        search_targets = set()

        for msg in results:
            if not self._has_media(msg):
                continue
            fn = get_message_filename(msg)
            base, part = parse_split_info(fn)
            if not base or part is None:
                continue

            win = neighbor_windows.setdefault(msg.chat.id, set())
            for mid in range(max(1, msg.id - 10), msg.id + 11):
                win.add(mid)
            for q in self._split_search_queries(base):
                search_targets.add((msg.chat.id, q))

        if not neighbor_windows:
            return []

        extra = []
        for chat_id, id_set in neighbor_windows.items():
            sorted_ids = sorted(id_set)
            for i in range(0, len(sorted_ids), 150):
                batch = sorted_ids[i:i + 150]
                if not await self._respect_flood_wait():
                    return extra
                try:
                    await self._throttle(min_gap=1.0)
                    fetched = await self.client.get_messages(chat_id=chat_id, message_ids=batch)
                    if not isinstance(fetched, list):
                        fetched = [fetched] if fetched else []
                    for m in fetched:
                        if m and not getattr(m, "empty", False) and self._has_media(m):
                            extra.append(m)
                except FloodWait as fw:
                    self._flood_wait_until = time.time() + int(getattr(fw, "value", 30) or 30) + 2
                    logger.warning(f"FloodWait {fw.value}s during split neighbor scan")
                    return extra
                except Exception as e:
                    logger.debug(f"Split neighbor scan failed in {chat_id}: {e}")

        for chat_id, q in search_targets:
            if not await self._respect_flood_wait():
                break
            try:
                await self._throttle(min_gap=1.0)
                async for msg in self.client.search_messages(chat_id=chat_id, query=q, limit=100):
                    if self._has_media(msg):
                        extra.append(msg)
            except FloodWait as fw:
                self._flood_wait_until = time.time() + int(getattr(fw, "value", 30) or 30) + 2
                logger.warning(f"FloodWait {fw.value}s during split search")
                break
            except Exception as e:
                logger.debug(f"Split search failed for '{q}' in {chat_id}: {e}")

        return extra

    async def _search_telegram(self, query_str: str, limit: int, cache_key: str):
        chat_ids = list(self._resolved_chat_ids) or self.get_channel_ids()
        results = []
        per_channel_limit = max(80, limit)

        if not await self._respect_flood_wait():
            return None

        for chat_id in chat_ids:
            try:
                await self._throttle(min_gap=1.0)
                try:
                    async for msg in self.client.search_messages(
                        chat_id=chat_id, query=query_str, limit=per_channel_limit
                    ):
                        if self._has_media(msg):
                            results.append(msg)
                except FloodWait as fw:
                    self._flood_wait_until = time.time() + int(getattr(fw, "value", 30) or 30) + 2
                    logger.warning(f"FloodWait {fw.value}s hit during search - backing off")
                    return None
            except Exception as e:
                logger.warning(f"Telegram query failed for {chat_id}: {e}")

        additional_messages = await self._fetch_split_siblings(results)

        deduped = {(msg.chat.id, msg.id): msg for msg in results}
        for msg in additional_messages:
            deduped[(msg.chat.id, msg.id)] = msg

        all_msgs = list(deduped.values())
        try:
            all_msgs.sort(key=lambda m: m.date, reverse=True)
        except TypeError:
            pass

        final_results = all_msgs[:limit]
        kept_keys = {(m.chat.id, m.id) for m in final_results}
        active_split_bases = set()
        for m in final_results:
            base, part = parse_split_info(get_message_filename(m))
            if base and part is not None:
                active_split_bases.add((m.chat.id, base.lower()))

        if active_split_bases:
            for m in all_msgs[limit:]:
                if (m.chat.id, m.id) in kept_keys:
                    continue
                base, part = parse_split_info(get_message_filename(m))
                if base and part is not None and (m.chat.id, base.lower()) in active_split_bases:
                    final_results.append(m)
                    kept_keys.add((m.chat.id, m.id))

        if final_results:
            try:
                cache.search_cache_set(cache_key, [cache.msg_to_dict(m) for m in final_results], ttl=Config.CACHE_TTL)
            except Exception as e:
                logger.debug(f"Failed persisting search cache: {e}")

        return final_results

    async def get_message(self, message_id: int, chat_id: int = None) -> Message:
        if not self.is_running:
            await self.start()

        target_chat = chat_id if chat_id is not None else self.get_channel_ids()[0]
        cache_key = f"{target_chat}:{message_id}"
        now = time.time()

        if cache_key in self._message_cache:
            cached_time, cached_msg = self._message_cache[cache_key]
            if now - cached_time < Config.CACHE_TTL:
                return cached_msg

        persisted = cache.message_cache_get(target_chat, message_id)
        if persisted is not None:
            self._message_cache[cache_key] = (now, persisted)
            return persisted

        return await self.get_fresh_message(message_id, chat_id=target_chat)

    async def get_fresh_message(
        self, message_id: int, chat_id: int = None, force_refresh: bool = False
    ) -> Optional[Message]:
        msgs = await self.get_fresh_messages([message_id], chat_id=chat_id, force_refresh=force_refresh)
        return msgs[0] if msgs else None

    async def get_fresh_messages(
        self, message_ids: list, chat_id: int = None, force_refresh: bool = False
    ) -> list:
        """
        Return live Pyrogram Message objects with valid file_ids.
        Reuses a 20-minute RAM cache unless force_refresh=True (on FileReferenceExpired)
        to avoid hitting messages.GetMessages on every HTTP Range request.
        """
        if not self.is_running:
            await self.start()
        if not message_ids:
            return []

        target_chat = chat_id if chat_id is not None else self.get_channel_ids()[0]
        now = time.time()

        by_id = {}
        missing = []
        for mid in message_ids:
            ck = f"{target_chat}:{mid}"
            if not force_refresh and ck in self._live_msg_cache:
                ts, cached = self._live_msg_cache[ck]
                if now - ts < _LIVE_MSG_TTL:
                    by_id[mid] = cached
                    continue
            missing.append(mid)

        if missing:
            ids_arg = missing[0] if len(missing) == 1 else missing
            raw_res = await self.client.get_messages(chat_id=target_chat, message_ids=ids_arg)
            msg_list = raw_res if isinstance(raw_res, list) else ([raw_res] if raw_res else [])
            for msg in msg_list:
                if not msg or getattr(msg, "empty", False):
                    continue
                ck = f"{target_chat}:{msg.id}"
                by_id[msg.id] = msg
                self._live_msg_cache[ck] = (now, msg)
                self._message_cache[ck] = (now, msg)
                try:
                    cache.message_cache_set(msg)
                except Exception:
                    pass

            if len(self._live_msg_cache) > 512:
                cutoff = now - _LIVE_MSG_TTL
                self._live_msg_cache = {k: v for k, v in self._live_msg_cache.items() if v[0] > cutoff}

        return [by_id[mid] for mid in message_ids if mid in by_id]

    def _has_media(self, msg) -> bool:
        return bool(getattr(msg, "video", None) or getattr(msg, "document", None) or getattr(msg, "audio", None))


tg_client_manager = TelegramClientManager()
