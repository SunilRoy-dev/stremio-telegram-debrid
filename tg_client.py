import asyncio
import datetime
import functools
import hashlib
import inspect
import logging
import math
import random
import re
import time
import weakref
from collections import OrderedDict
from hashlib import sha256
from typing import AsyncGenerator, Callable, Optional, Union

import pyrogram
from pyrogram import Client, filters, raw, utils
from pyrogram.crypto import aes
from pyrogram.errors import (
    CDNFileHashMismatch,
    FileIdInvalid,
    FileReferenceExpired,
    FloodWait,
    VolumeLocNotFound,
)
from pyrogram.file_id import FileId, FileType, ThumbnailSource
from pyrogram.handlers import DeletedMessagesHandler, EditedMessageHandler, MessageHandler
from pyrogram.session import Session
from pyrogram.session.auth import Auth
from pyrogram.types import Message

import cache
from config import Config
from utils import get_message_filename, parse_split_info

logger = logging.getLogger("tg_client")

# Optional Pyrogram error classes (matched by both type and class name for version/mock safety)
def _optional_error(*names):
    found = []
    errors_mod = getattr(pyrogram, "errors", None)
    for name in names:
        cls = getattr(errors_mod, name, None)
        if isinstance(cls, type) and issubclass(cls, BaseException):
            found.append(cls)
    return tuple(found)


_FATAL_ERROR_NAMES = frozenset({
    "AuthKeyUnregistered",
    "AuthKeyDuplicated",
    "AuthKeyInvalid",
    "UserDeactivated",
    "UserDeactivatedBan",
    "SessionRevoked",
    "SessionExpired",
})
_FATAL_ERROR_TYPES = _optional_error(*_FATAL_ERROR_NAMES)

_SLOWMODE_ERROR_TYPES = _optional_error("SlowmodeWait")
_TRANSIENT_ERROR_NAMES = frozenset({
    "RpcMcgetFail",
    "InternalServerError",
    "ServiceUnavailable",
    "Timeout",
})
_TRANSIENT_ERROR_TYPES = _optional_error(*_TRANSIENT_ERROR_NAMES)


class TelegramCooldownError(RuntimeError):
    """Raised when the global FloodWait / backoff circuit breaker blocks a Telegram RPC."""

    def __init__(self, retry_after: float, reason: str = "flood_wait"):
        self.retry_after = max(1, int(math.ceil(retry_after)))
        self.reason = reason
        super().__init__(f"Telegram cooldown active ({reason}); retry after {self.retry_after}s")


class TelegramFatalAuthError(RuntimeError):
    """Raised after a fatal Telegram auth/session/ban error halts further RPCs."""

    def __init__(self, error_type: str, message: str = ""):
        self.error_type = error_type
        detail = f": {message}" if message else ""
        super().__init__(f"Telegram fatal auth error ({error_type}){detail}")


def _is_fatal_auth_error(exc: BaseException) -> Optional[str]:
    name = type(exc).__name__
    if name in _FATAL_ERROR_NAMES:
        return name
    if _FATAL_ERROR_TYPES and isinstance(exc, _FATAL_ERROR_TYPES):
        return name
    return None


def _is_flood_or_slowmode(exc: BaseException) -> Optional[tuple]:
    name = type(exc).__name__
    if isinstance(exc, FloodWait) or name == "FloodWait":
        return ("flood_wait", _extract_wait_seconds(exc, 30))
    if name == "SlowmodeWait" or (_SLOWMODE_ERROR_TYPES and isinstance(exc, _SLOWMODE_ERROR_TYPES)):
        return ("slowmode_wait", _extract_wait_seconds(exc, 15))
    return None


def _is_transient_error(exc: BaseException) -> bool:
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError, ConnectionError)):
        return True
    name = type(exc).__name__
    if name in _TRANSIENT_ERROR_NAMES:
        return True
    if _TRANSIENT_ERROR_TYPES and isinstance(exc, _TRANSIENT_ERROR_TYPES):
        return True
    return False


def _extract_wait_seconds(exc: BaseException, default: int = 30) -> int:
    val = getattr(exc, "value", None)
    if val is not None:
        try:
            return max(1, int(val))
        except (TypeError, ValueError):
            pass
    m = re.search(r"(\d+)\s*(?:second|sec|s\b)", str(exc), re.IGNORECASE)
    if m:
        try:
            return max(1, int(m.group(1)))
        except ValueError:
            pass
    return max(1, int(default))


def _bounded_set(store: dict, key, value, max_size: int):
    if isinstance(store, OrderedDict):
        if key in store:
            store.move_to_end(key)
        store[key] = value
        while len(store) > max_size:
            store.popitem(last=False)
        return
    store[key] = value
    if len(store) > max_size:
        overflow = len(store) - max_size
        for old_key in list(store.keys())[:overflow]:
            store.pop(old_key, None)


def _msg_date_epoch(msg) -> float:
    date = getattr(msg, "date", None)
    if isinstance(date, datetime.datetime):
        if date.tzinfo is None:
            return date.replace(tzinfo=datetime.timezone.utc).timestamp()
        return date.timestamp()
    if isinstance(date, (int, float)):
        return float(date)
    return 0.0


def _media_signature(msg) -> tuple:
    media = getattr(msg, "video", None) or getattr(msg, "document", None) or getattr(msg, "audio", None)
    kind = (
        "video" if getattr(msg, "video", None)
        else ("document" if getattr(msg, "document", None)
              else ("audio" if getattr(msg, "audio", None) else None))
    )
    return (
        kind,
        getattr(media, "file_name", None) if media else None,
        int(getattr(media, "file_size", 0) or 0) if media else 0,
        getattr(media, "mime_type", None) if media else None,
        getattr(msg, "caption", None) or "",
        _msg_date_epoch(msg),
        getattr(media, "file_unique_id", None) if media else None,
    )


_original_auth_create = Auth.create
_auth_key_cache = {}
_auth_locks_by_loop: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()


def _get_auth_lock(cache_key) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    locks = _auth_locks_by_loop.get(loop)
    if locks is None:
        locks = {}
        _auth_locks_by_loop[loop] = locks
    lock = locks.get(cache_key)
    if lock is None:
        lock = asyncio.Lock()
        locks[cache_key] = lock
    return lock


def _invalidate_auth_keys(api_id=None, dc_id=None):
    if api_id is None and dc_id is None:
        _auth_key_cache.clear()
        return
    for key in list(_auth_key_cache.keys()):
        k_api, k_dc, _ = key
        if (api_id is None or k_api == api_id) and (dc_id is None or k_dc == dc_id):
            _auth_key_cache.pop(key, None)


async def _patched_auth_create(self):
    api_id = getattr(getattr(self, "client", None), "api_id", None)
    cache_key = (api_id, self.dc_id, getattr(self, "test_mode", False))
    if cache_key in _auth_key_cache:
        return _auth_key_cache[cache_key]

    lock = _get_auth_lock(cache_key)
    async with lock:
        if cache_key in _auth_key_cache:
            return _auth_key_cache[cache_key]
        logger.info(f"Generating new auth key for DC{self.dc_id}...")
        key = await _original_auth_create(self)
        _auth_key_cache[cache_key] = key
        return key


Auth.create = _patched_auth_create


_MAX_CDN_REUPLOADS = 3
_RPC_TIMEOUT_S = 30.0


async def _patched_get_file(
    self: Client,
    file_id: FileId,
    file_size: int = 0,
    limit: int = 0,
    offset: int = 0,
    progress: Callable = None,
    progress_args: tuple = (),
) -> Optional[AsyncGenerator[bytes, None]]:
    mgr = tg_client_manager
    mgr.raise_if_blocked()

    async with mgr.acquire_media_slot():
        mgr.raise_if_blocked()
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

        session = None
        async with self.media_sessions_lock:
            session = self.media_sessions.get(dc_id)
            if session is None:
                mgr.raise_if_blocked()
                logger.info(f"Creating media session for DC{dc_id}")
                new_session = Session(
                    self,
                    dc_id,
                    await Auth(self, dc_id, await self.storage.test_mode()).create()
                    if dc_id != await self.storage.dc_id()
                    else await self.storage.auth_key(),
                    await self.storage.test_mode(),
                    is_media=True,
                )
                try:
                    await asyncio.wait_for(new_session.start(), timeout=_RPC_TIMEOUT_S)
                    if dc_id != await self.storage.dc_id():
                        exported_auth = await asyncio.wait_for(
                            self.invoke(
                                raw.functions.auth.ExportAuthorization(dc_id=dc_id),
                                sleep_threshold=0,
                            ),
                            timeout=_RPC_TIMEOUT_S,
                        )
                        await asyncio.wait_for(
                            new_session.invoke(
                                raw.functions.auth.ImportAuthorization(
                                    id=exported_auth.id,
                                    bytes=exported_auth.bytes,
                                ),
                                sleep_threshold=0,
                            ),
                            timeout=_RPC_TIMEOUT_S,
                        )
                    self.media_sessions[dc_id] = new_session
                    session = new_session
                    mgr.record_rpc_success()
                except BaseException as setup_err:
                    if isinstance(setup_err, Exception):
                        mgr.record_rpc_error(setup_err, api_id=getattr(self, "api_id", None), dc_id=dc_id)
                    try:
                        await asyncio.wait_for(new_session.stop(), timeout=5.0)
                    except Exception:
                        pass
                    raise

        try:
            await mgr.pace_media_chunk(0)
            mgr.raise_if_blocked()
            r = await asyncio.wait_for(
                session.invoke(
                    raw.functions.upload.GetFile(
                        location=location,
                        offset=offset_bytes,
                        limit=chunk_size,
                    ),
                    sleep_threshold=0,
                ),
                timeout=_RPC_TIMEOUT_S,
            )
            mgr.record_rpc_success()

            if isinstance(r, raw.types.upload.File):
                while True:
                    chunk = r.bytes
                    mgr.record_media_chunk(len(chunk))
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

                    await mgr.pace_media_chunk(len(chunk))
                    mgr.raise_if_blocked()
                    r = await asyncio.wait_for(
                        session.invoke(
                            raw.functions.upload.GetFile(
                                location=location,
                                offset=offset_bytes,
                                limit=chunk_size,
                            ),
                            sleep_threshold=0,
                        ),
                        timeout=_RPC_TIMEOUT_S,
                    )
                    mgr.record_rpc_success()

            elif isinstance(r, raw.types.upload.FileCdnRedirect):
                cdn_session = Session(
                    self,
                    r.dc_id,
                    await Auth(self, r.dc_id, await self.storage.test_mode()).create(),
                    await self.storage.test_mode(),
                    is_media=True,
                    is_cdn=True,
                )
                reupload_attempts = 0
                last_chunk_len = 0
                try:
                    await asyncio.wait_for(cdn_session.start(), timeout=_RPC_TIMEOUT_S)
                    while True:
                        await mgr.pace_media_chunk(last_chunk_len)
                        mgr.raise_if_blocked()
                        r2 = await asyncio.wait_for(
                            cdn_session.invoke(
                                raw.functions.upload.GetCdnFile(
                                    file_token=r.file_token,
                                    offset=offset_bytes,
                                    limit=chunk_size,
                                ),
                                sleep_threshold=0,
                            ),
                            timeout=_RPC_TIMEOUT_S,
                        )
                        if isinstance(r2, raw.types.upload.CdnFileReuploadNeeded):
                            reupload_attempts += 1
                            if reupload_attempts > _MAX_CDN_REUPLOADS:
                                logger.warning(f"CDN reupload retry limit exceeded on DC{r.dc_id}")
                                break
                            try:
                                await asyncio.wait_for(
                                    session.invoke(
                                        raw.functions.upload.ReuploadCdnFile(
                                            file_token=r.file_token,
                                            request_token=r2.request_token,
                                        ),
                                        sleep_threshold=0,
                                    ),
                                    timeout=_RPC_TIMEOUT_S,
                                )
                            except VolumeLocNotFound:
                                break
                            else:
                                continue

                        reupload_attempts = 0
                        chunk = r2.bytes
                        last_chunk_len = len(chunk)
                        decrypted_chunk = aes.ctr256_decrypt(
                            chunk,
                            r.encryption_key,
                            bytearray(
                                r.encryption_iv[:-4] + (offset_bytes // 16).to_bytes(4, "big")
                            ),
                        )

                        hashes = await asyncio.wait_for(
                            session.invoke(
                                raw.functions.upload.GetCdnFileHashes(
                                    file_token=r.file_token,
                                    offset=offset_bytes,
                                ),
                                sleep_threshold=0,
                            ),
                            timeout=_RPC_TIMEOUT_S,
                        )
                        for i, h in enumerate(hashes):
                            cdn_chunk = decrypted_chunk[h.limit * i:h.limit * (i + 1)]
                            CDNFileHashMismatch.check(
                                h.hash == sha256(cdn_chunk).digest(),
                                "h.hash == sha256(cdn_chunk).digest()",
                            )

                        mgr.record_rpc_success()
                        mgr.record_media_chunk(len(decrypted_chunk))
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
                    try:
                        await asyncio.wait_for(cdn_session.stop(), timeout=5.0)
                    except Exception:
                        pass
        except Exception as e:
            if not isinstance(e, (pyrogram.StopTransmission, asyncio.CancelledError, TelegramCooldownError)):
                mgr.record_rpc_error(e, api_id=getattr(self, "api_id", None), dc_id=dc_id)

            per_file_errors = (
                pyrogram.StopTransmission,
                asyncio.CancelledError,
                FileReferenceExpired,
                FileIdInvalid,
                FloodWait,
                VolumeLocNotFound,
                TelegramCooldownError,
            )
            is_slowmode = _is_flood_or_slowmode(e) is not None
            if not isinstance(e, per_file_errors) and not is_slowmode:
                logger.warning(f"Media session error on DC{dc_id}, dropping cached session: {type(e).__name__}: {e}")
                async with self.media_sessions_lock:
                    if self.media_sessions.get(dc_id) is session:
                        self.media_sessions.pop(dc_id, None)
                try:
                    await asyncio.wait_for(session.stop(), timeout=5.0)
                except Exception:
                    pass
            raise


Client.get_file = _patched_get_file


_LIVE_MSG_TTL = 1200  # 20 min (Telegram file references last ~1-2h)
_MAX_MSG_CACHE = 1024
_MAX_LIVE_CACHE = 512
_MAX_SEARCH_CACHE = 256
_MAX_LOG_CACHE = 2048
_MAX_MISSING_CACHE = 1024
_MAX_REFRESH_CACHE = 1024
_MAX_SIG_CACHE = 2048
_MAX_SPLIT_NEIGHBOR_BATCHES = 5
_MAX_SPLIT_SEARCH_QUERIES = 5
_GET_MESSAGES_BATCH_SIZE = 100
_LOG_DEDUP_TTL = 900
_LOG_FAILURE_RETRY_TTL = 60


class _MediaSlotContext:
    def __init__(self, mgr: "TelegramClientManager"):
        self._mgr = mgr
        self._sem = None
        self._acquired = False

    async def __aenter__(self):
        self._sem = self._mgr._get_media_sem()
        await self._sem.acquire()
        self._acquired = True
        self._mgr._active_media_streams += 1
        return self

    async def __aexit__(self, exc_type, exc, tb):
        if self._acquired:
            self._mgr._active_media_streams = max(0, self._mgr._active_media_streams - 1)
            self._acquired = False
            self._sem.release()


class TelegramClientManager:
    def __init__(self):
        self.client = None
        self.is_running = False
        self._search_cache: OrderedDict = OrderedDict()
        self._message_cache: OrderedDict = OrderedDict()
        self._live_msg_cache: OrderedDict = OrderedDict()
        self._log_cache: OrderedDict = OrderedDict()
        self._missing_msg_cache: OrderedDict = OrderedDict()
        self._last_refresh_at: OrderedDict = OrderedDict()
        self._indexed_sigs: OrderedDict = OrderedDict()
        self._resolved_chat_ids = set()

        # Legacy attribute names retained; live primitives are loop-scoped below
        self._tg_semaphore = asyncio.Semaphore(1)
        self._tg_spacing_lock = asyncio.Lock()
        self._sync_lock = asyncio.Lock()
        self._log_lock = asyncio.Lock()
        self._loop_primitives: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()

        self._last_tg_call = 0.0
        self._last_log_call = 0.0
        self._last_sync_at = 0.0
        self._last_media_chunk_mono = 0.0
        self._next_media_allowed_mono = 0.0

        # Global circuit breaker state (monotonic deadlines + wall timestamp for status)
        self._flood_wait_until = 0.0
        self._flood_wait_mono = 0.0
        self._cooldown_reason = ""
        self._last_flood_mono = 0.0
        self._consecutive_floods = 0
        self._flood_streak = 0
        self._clean_rpcs_since_flood = 0
        self._transient_backoff_mono = 0.0
        self._consecutive_transient = 0
        self._fatal_error: Optional[dict] = None
        self._cred_fingerprint = ""
        self._last_cooldown_warn_mono = 0.0

        self._active_media_streams = 0
        self._index_version = 0
        self._bg_tasks = set()
        self._gap_sync_task: Optional[asyncio.Task] = None
        self._last_disconnect_at = 0.0
        self._channel_last_msg_id: dict = {}
        self._pending_albums: dict = {}
        self._album_flush_tasks: dict = {}
        self._stats = {
            "rpc_calls": 0,
            "flood_waits": 0,
            "slowmode_waits": 0,
            "transient_errors": 0,
            "fatal_errors": 0,
            "coalesced_lookups": 0,
            "negative_cache_hits": 0,
            "refresh_cooldown_skips": 0,
            "media_chunks": 0,
            "media_bytes": 0,
        }

    def _get_primitives(self) -> dict:
        loop = asyncio.get_running_loop()
        prims = self._loop_primitives.get(loop)
        media_cap = max(1, min(4, int(getattr(Config, "TG_MAX_CONCURRENT_MEDIA", 2) or 2)))
        if prims is None:
            prims = {
                "tg_sem": asyncio.Semaphore(1),
                "spacing_lock": asyncio.Lock(),
                "sync_lock": asyncio.Lock(),
                "log_lock": asyncio.Lock(),
                "media_pace_lock": asyncio.Lock(),
                "media_sem": asyncio.Semaphore(media_cap),
                "media_cap": media_cap,
                "inflight": {},
            }
            self._loop_primitives[loop] = prims
        elif prims["media_cap"] != media_cap and self._active_media_streams == 0:
            prims["media_sem"] = asyncio.Semaphore(media_cap)
            prims["media_cap"] = media_cap
        return prims

    def _get_tg_sem(self) -> asyncio.Semaphore:
        return self._get_primitives()["tg_sem"]

    def _get_spacing_lock(self) -> asyncio.Lock:
        return self._get_primitives()["spacing_lock"]

    def _get_sync_lock(self) -> asyncio.Lock:
        return self._get_primitives()["sync_lock"]

    def _get_log_lock(self) -> asyncio.Lock:
        return self._get_primitives()["log_lock"]

    def _get_media_pace_lock(self) -> asyncio.Lock:
        return self._get_primitives()["media_pace_lock"]

    def _get_media_sem(self) -> asyncio.Semaphore:
        return self._get_primitives()["media_sem"]

    def _get_inflight_map(self) -> dict:
        return self._get_primitives()["inflight"]

    def acquire_media_slot(self) -> _MediaSlotContext:
        return _MediaSlotContext(self)

    def _compute_cred_fingerprint(self) -> str:
        raw_fp = f"{Config.API_ID}|{Config.API_HASH}|{Config.BOT_TOKEN}|{Config.USER_SESSION_STRING}"
        return hashlib.sha256(raw_fp.encode("utf-8", errors="ignore")).hexdigest()

    def _min_rpc_gap(self) -> float:
        try:
            return max(0.25, float(getattr(Config, "TG_MIN_RPC_GAP", 1.0) or 1.0))
        except (TypeError, ValueError):
            return 1.0

    def _album_debounce_s(self) -> float:
        try:
            raw = getattr(Config, "ALBUM_DEBOUNCE_S", 0.75)
            val = 0.75 if raw is None else float(raw)
            if not math.isfinite(val):
                return 0.75
            return max(0.0, min(5.0, val))
        except (TypeError, ValueError):
            return 0.75

    def _gap_sync_enabled(self) -> bool:
        return bool(getattr(Config, "ENABLE_GAP_SYNC", True))

    def effective_rpc_gap(self) -> float:
        base_gap = self._min_rpc_gap()
        if self._flood_streak < 2:
            return round(base_gap, 3)
        mult = min(4.0, 1.0 + 0.5 * (self._flood_streak - 1))
        cap = min(base_gap * 4.0, 10.0) if base_gap < 10.0 else base_gap
        return round(min(cap, base_gap * mult), 3)

    def get_channel_display_list(self) -> list:
        """Return neutral channel display metadata for internal routing and catalog rows."""
        return [
            {"id": cid, "index": idx, "label": f"Channel {idx}"}
            for idx, cid in enumerate(self.get_channel_ids(), start=1)
        ]

    def _build_channel_status_summary(self) -> list:
        """Return non-secret per-channel cursor summary without chat IDs, names, or filenames."""
        by_cid = {}
        for row in cache.channel_cursors_get():
            by_cid[str(row.get("chat_id"))] = row
        summary = []
        for item in self.get_channel_display_list():
            cid = item["id"]
            cur = by_cid.get(str(cid))
            summary.append({
                "index": item["index"],
                "indexed_count": int(cur["indexed_count"]) if cur else int(cache.channel_count(cid)),
                "last_event_at": float(cur["last_event_at"]) if cur else 0.0,
                "last_sync_at": float(cur["last_sync_at"]) if cur else 0.0,
            })
        return summary

    def get_recent_messages(self, limit: int = 50, offset: int = 0, chat_id=None) -> list:
        """Flush queued albums and return recently indexed message dicts from SQLite (0 RPCs)."""
        self.flush_pending_albums()
        return cache.channel_recent_messages(limit=limit, offset=offset, chat_id=chat_id)

    def clear_search_caches(self) -> int:
        """Clear RAM and SQLite search/negative caches without touching history, overrides, or index."""
        self._search_cache.clear()
        return cache.clear_search_caches_only()

    def _sync_cooldown(self) -> int:
        try:
            return max(30, int(getattr(Config, "TG_SYNC_COOLDOWN", 120) or 120))
        except (TypeError, ValueError):
            return 120

    def _refresh_cooldown(self) -> int:
        try:
            return max(5, int(getattr(Config, "TG_FILE_REF_REFRESH_COOLDOWN", 30) or 30))
        except (TypeError, ValueError):
            return 30

    def _neg_ttl(self) -> int:
        try:
            return max(15, int(getattr(Config, "NEGATIVE_CACHE_TTL", 300) or 300))
        except (TypeError, ValueError):
            return 300

    def _max_flood_sleep_cap(self) -> int:
        try:
            return max(5, int(getattr(Config, "TG_MAX_FLOOD_WAIT_SLEEP", 60) or 60))
        except (TypeError, ValueError):
            return 60

    def cooldown_remaining(self) -> float:
        now_mono = time.monotonic()
        now_wall = time.time()
        return max(
            0.0,
            self._flood_wait_mono - now_mono,
            self._transient_backoff_mono - now_mono,
            self._flood_wait_until - now_wall,
        )

    def get_status(self) -> dict:
        """Safe non-secret operational telemetry snapshot for /health and /status."""
        now_mono = time.monotonic()
        now_wall = time.time()
        flood_rem = max(0.0, self._flood_wait_mono - now_mono, self._flood_wait_until - now_wall)
        trans_rem = max(0.0, self._transient_backoff_mono - now_mono)
        base_gap = round(self._min_rpc_gap(), 3)
        eff_gap = self.effective_rpc_gap()
        backoff_active = self._flood_streak >= 2
        return {
            "running": bool(self.is_running),
            "fatal_error": dict(self._fatal_error) if self._fatal_error else None,
            "flood_wait_active": flood_rem > 0,
            "flood_wait_remaining_s": round(flood_rem, 1),
            "transient_backoff_remaining_s": round(trans_rem, 1),
            "last_sync_at": self._last_sync_at,
            "active_media_streams": self._active_media_streams,
            "base_rpc_gap": base_gap,
            "effective_rpc_gap": eff_gap,
            "flood_streak": int(self._flood_streak),
            "backoff_warning": backoff_active,
            "backoff_message": (
                f"Adaptive RPC pacing active ({eff_gap:.2f}s gap after {self._flood_streak} rate-limit events)"
                if backoff_active
                else ""
            ),
            "channels": self._build_channel_status_summary(),
            "stats": dict(self._stats),
        }

    def clear_caches(self):
        self._search_cache.clear()
        self._message_cache.clear()
        self._live_msg_cache.clear()
        self._log_cache.clear()
        self._missing_msg_cache.clear()
        self._last_refresh_at.clear()
        self._indexed_sigs.clear()
        self._last_sync_at = 0.0

    def raise_if_blocked(self):
        if self._fatal_error:
            raise TelegramFatalAuthError(self._fatal_error["type"])
        now_mono = time.monotonic()
        flood_rem = max(self._flood_wait_mono - now_mono, self._flood_wait_until - time.time())
        if flood_rem > 0:
            raise TelegramCooldownError(flood_rem, self._cooldown_reason or "flood_wait")
        trans_rem = self._transient_backoff_mono - now_mono
        if trans_rem > 0:
            raise TelegramCooldownError(trans_rem, "transient_backoff")

    def record_rpc_success(self):
        self._consecutive_transient = 0
        if self._flood_streak > 0:
            self._clean_rpcs_since_flood += 1
            if self._clean_rpcs_since_flood >= 5:
                self._clean_rpcs_since_flood = 0
                self._flood_streak = max(0, self._flood_streak - 1)
                if self._flood_streak == 0:
                    self._consecutive_floods = 0
        elif self._consecutive_floods and (time.monotonic() - self._last_flood_mono) > 300.0:
            self._consecutive_floods = 0

    def record_media_chunk(self, num_bytes: int):
        self._stats["media_chunks"] += 1
        self._stats["media_bytes"] += max(0, int(num_bytes or 0))

    def record_rpc_error(self, exc: BaseException, api_id=None, dc_id=None):
        if isinstance(exc, (TelegramCooldownError, TelegramFatalAuthError, asyncio.CancelledError)):
            return

        fatal_name = _is_fatal_auth_error(exc)
        if fatal_name:
            self._fatal_error = {
                "type": fatal_name,
                "since": time.time(),
            }
            self._stats["fatal_errors"] += 1
            if fatal_name.startswith("AuthKey"):
                _invalidate_auth_keys(api_id=api_id, dc_id=dc_id)
            logger.critical(
                f"FATAL Telegram error ({fatal_name}) — halting further Telegram RPCs until credentials are reconfigured!"
            )
            return

        wait_info = _is_flood_or_slowmode(exc)
        if wait_info is not None:
            kind, wait_s = wait_info
            now_mono = time.monotonic()
            if now_mono - self._last_flood_mono <= 300.0:
                self._consecutive_floods = min(6, self._consecutive_floods + 1)
            else:
                self._consecutive_floods = 1
            self._flood_streak = min(10, self._flood_streak + 1)
            self._clean_rpcs_since_flood = 0
            self._last_flood_mono = now_mono

            # Always respect exact Telegram wait + safety buffer; escalate buffer modestly on repeated floods
            escalation = min(30.0, 2.0 * (2 ** max(0, self._consecutive_floods - 1)) - 2.0)
            buffer_s = 2.0 + random.uniform(0.5, 2.5) + escalation
            total_wait = float(wait_s) + buffer_s

            self._flood_wait_mono = max(self._flood_wait_mono, now_mono + total_wait)
            self._flood_wait_until = max(self._flood_wait_until, time.time() + total_wait)
            self._cooldown_reason = kind
            if kind == "slowmode_wait":
                self._stats["slowmode_waits"] += 1
            else:
                self._stats["flood_waits"] += 1
            logger.warning(
                f"Telegram {kind} ({wait_s}s) — global cooldown active for {total_wait:.1f}s "
                f"(streak={self._flood_streak}, effective_gap={self.effective_rpc_gap():.2f}s)"
            )
            return

        if _is_transient_error(exc):
            now_mono = time.monotonic()
            self._consecutive_transient = min(6, self._consecutive_transient + 1)
            backoff = min(30.0, 2.0 * (2 ** (self._consecutive_transient - 1))) + random.uniform(0.0, 1.0)
            self._transient_backoff_mono = max(self._transient_backoff_mono, now_mono + backoff)
            self._stats["transient_errors"] += 1
            logger.warning(
                f"Transient Telegram error ({type(exc).__name__}); backing off {backoff:.1f}s "
                f"(streak={self._consecutive_transient})"
            )

    async def pace_media_chunk(self, last_chunk_bytes: int = 0):
        """Enforce small jittered inter-chunk gap and optional global MB/s bandwidth ceiling."""
        try:
            min_gap = max(0.0, float(getattr(Config, "TG_MIN_CHUNK_GAP", 0.05) or 0.0))
        except (TypeError, ValueError):
            min_gap = 0.05
        try:
            max_mbps = max(0.0, float(getattr(Config, "TG_MAX_STREAM_MBPS", 0.0) or 0.0))
        except (TypeError, ValueError):
            max_mbps = 0.0

        if min_gap <= 0.0 and max_mbps <= 0.0:
            return

        async with self._get_media_pace_lock():
            now = time.monotonic()
            wait = 0.0
            if min_gap > 0.0:
                jitter = random.uniform(0.0, min(0.03, min_gap * 0.5))
                wait = max(wait, self._last_media_chunk_mono + min_gap + jitter - now)
            if max_mbps > 0.0 and last_chunk_bytes > 0:
                bps = (max_mbps * 1_000_000.0) / 8.0
                bw_delay = last_chunk_bytes / max(1.0, bps)
                wait = max(wait, self._next_media_allowed_mono - now)
                base_t = max(now, self._next_media_allowed_mono)
                self._next_media_allowed_mono = base_t + bw_delay
            if wait > 0:
                await asyncio.sleep(min(wait, 5.0))
            self._last_media_chunk_mono = time.monotonic()

    async def _singleflight(self, key, coro_factory):
        inflight = self._get_inflight_map()
        existing = inflight.get(key)
        if existing is not None:
            self._stats["coalesced_lookups"] += 1
            return await asyncio.shield(existing)

        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        # Prevent "Future exception was never retrieved" warnings when only creator awaits failure
        fut.add_done_callback(lambda f: f.exception() if (f.done() and not f.cancelled()) else None)
        inflight[key] = fut
        try:
            result = await coro_factory()
            if not fut.done():
                fut.set_result(result)
            return result
        except BaseException as exc:
            if not fut.done():
                fut.set_exception(exc)
            raise
        finally:
            if inflight.get(key) is fut:
                inflight.pop(key, None)

    def _create_client(self, **kwargs) -> Client:
        # Disable Pyrogram's hidden internal FloodWait sleeping so our global circuit breaker coordinates waits
        kwargs.setdefault("sleep_threshold", 0)
        try:
            sig = inspect.signature(Client.__init__)
            if "max_concurrent_transmissions" in sig.parameters:
                kwargs["max_concurrent_transmissions"] = max(
                    1, min(4, int(getattr(Config, "TG_MAX_CONCURRENT_MEDIA", 2) or 2))
                )
        except Exception:
            pass
        return Client(**kwargs)

    def initialize(self):
        Config.validate()
        self._cred_fingerprint = self._compute_cred_fingerprint()

        # Keep no_updates=False so Telegram pushes new/edited/deleted channel
        # uploads passively over the socket without polling RPCs.
        if Config.USER_SESSION_STRING:
            logger.info("Initializing User Client...")
            self.client = self._create_client(
                name="tg_stremio_user",
                api_id=Config.API_ID,
                api_hash=Config.API_HASH,
                session_string=Config.USER_SESSION_STRING,
                in_memory=True,
                no_updates=False,
                workers=2,
            )
        elif Config.BOT_TOKEN:
            logger.info("Initializing Bot Client...")
            self.client = self._create_client(
                name="tg_stremio_bot",
                api_id=Config.API_ID,
                api_hash=Config.API_HASH,
                bot_token=Config.BOT_TOKEN,
                in_memory=True,
                no_updates=False,
                workers=2,
            )
        else:
            raise ValueError("Neither USER_SESSION_STRING nor BOT_TOKEN is configured!")

        chat_filter = filters.channel
        group_filter = getattr(filters, "group", None)
        if group_filter is not None:
            chat_filter = chat_filter | group_filter
        self.client.add_handler(MessageHandler(self._on_channel_post, chat_filter))
        self.client.add_handler(EditedMessageHandler(self._on_channel_post, chat_filter))
        self.client.add_handler(DeletedMessagesHandler(self._on_channel_delete))

    def _chat_matches_configured(self, chat) -> bool:
        if not chat:
            return False
        chat_id = getattr(chat, "id", None)
        if chat_id is None:
            return False
        if chat_id in self._resolved_chat_ids:
            return True
        configured = self.get_channel_ids()
        if chat_id in configured:
            self._resolved_chat_ids.add(chat_id)
            return True
        uname = (getattr(chat, "username", None) or "").strip().lstrip("@").lower()
        if uname:
            for item in configured:
                if isinstance(item, str) and item.strip().lstrip("@").lower() == uname:
                    self._resolved_chat_ids.add(chat_id)
                    return True
        return False

    def _schedule_gap_sync(self, reason: str = "gap"):
        """Schedule at most one cooldown-gated catch-up sync task (never polls or bypasses cooldown)."""
        if not self._gap_sync_enabled():
            return
        if not Config.USER_SESSION_STRING:
            return
        if not self.is_running or not self.client:
            return
        if self._fatal_error or self.cooldown_remaining() > 0:
            return
        if (time.time() - self._last_sync_at) < self._sync_cooldown():
            return
        if self._gap_sync_task is not None and not self._gap_sync_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        logger.info(f"Scheduling one-shot cooldown-gated channel catch-up sync ({reason})")
        task = loop.create_task(self.sync_channels(force=False))
        self._gap_sync_task = task
        self._bg_tasks.add(task)

        def _done(t):
            self._bg_tasks.discard(t)
            if self._gap_sync_task is t:
                self._gap_sync_task = None

        task.add_done_callback(_done)

    def _flush_album_keys(self, album_keys: list) -> int:
        entries = []
        current_task = None
        try:
            current_task = asyncio.current_task()
        except RuntimeError:
            pass
        for ak in album_keys:
            task = self._album_flush_tasks.pop(ak, None)
            if task is not None and task is not current_task:
                try:
                    task.cancel()
                except Exception:
                    pass
                self._bg_tasks.discard(task)
            grp = self._pending_albums.pop(ak, None)
            if grp and grp.get("items"):
                entries.extend(grp["items"].values())
        if not entries:
            return 0

        msgs = [e[1] for e in entries]
        changed = cache.channel_upsert_messages(msgs)
        any_missing = False
        any_replaced = False
        max_by_chat = {}
        for chat_id, msg, ts, was_missing, prev_sig, sig in entries:
            ck = f"{chat_id}:{msg.id}"
            _bounded_set(self._message_cache, ck, (ts, msg), _MAX_MSG_CACHE)
            cache.message_cache_set(msg)
            if was_missing:
                any_missing = True
            else:
                cache.negative_cache_delete("msg", ck)
            if prev_sig is not None and prev_sig != sig:
                any_replaced = True
                self._invalidate_downstream_caches(chat_id, msg.id)
            prev_m, prev_t = max_by_chat.get(chat_id, (0, 0.0))
            max_by_chat[chat_id] = (max(prev_m, int(msg.id or 0)), max(prev_t, float(ts or 0.0)))

        for chat_id, (max_mid, max_ts) in max_by_chat.items():
            cache.channel_cursor_update(chat_id, last_msg_id=max_mid, last_event_at=max_ts)

        if changed or any_missing or any_replaced:
            self._index_version += 1
            self._search_cache.clear()
            if not changed:
                cache.clear_search_cache()
            logger.info(f"Flushed {len(msgs)} debounced album item(s) into local index")
        return len(msgs)

    def flush_pending_albums(self) -> int:
        """Immediately flush all debounced media_group_id items into SQLite and update cursors."""
        keys = list(dict.fromkeys(list(self._pending_albums.keys()) + list(self._album_flush_tasks.keys())))
        if not keys:
            return 0
        return self._flush_album_keys(keys)

    async def _album_flush_runner(self, album_key, delay: float):
        try:
            await asyncio.sleep(delay)
            self._flush_album_keys([album_key])
        except asyncio.CancelledError:
            return
        finally:
            try:
                cur_task = asyncio.current_task()
            except RuntimeError:
                cur_task = None
            if cur_task is not None and self._album_flush_tasks.get(album_key) is cur_task:
                self._album_flush_tasks.pop(album_key, None)

    def _schedule_album_flush(self, album_key, debounce_s: float):
        grp = self._pending_albums.get(album_key)
        if not grp:
            return
        elapsed = max(0.0, time.monotonic() - grp["first_mono"])
        max_wait = min(max(debounce_s * 3.0, debounce_s), 5.0)
        wait_s = min(debounce_s, max(0.0, max_wait - elapsed))
        if wait_s <= 0.0:
            self._flush_album_keys([album_key])
            return
        old_task = self._album_flush_tasks.pop(album_key, None)
        if old_task is not None:
            try:
                old_task.cancel()
            except Exception:
                pass
            self._bg_tasks.discard(old_task)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._flush_album_keys([album_key])
            return
        task = loop.create_task(self._album_flush_runner(album_key, wait_s))
        self._album_flush_tasks[album_key] = task
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    def _drop_pending_album_item(self, ck: str):
        empty_keys = []
        for ak, grp in list(self._pending_albums.items()):
            items = grp.get("items")
            if items and ck in items:
                items.pop(ck, None)
                if not items:
                    empty_keys.append(ak)
        for ak in empty_keys:
            task = self._album_flush_tasks.pop(ak, None)
            if task is not None:
                try:
                    task.cancel()
                except Exception:
                    pass
                self._bg_tasks.discard(task)
            self._pending_albums.pop(ak, None)

    async def _on_channel_post(self, client, msg: Message):
        try:
            if not msg or not msg.chat:
                return
            if not self._chat_matches_configured(msg.chat):
                return
            chat_id = msg.chat.id
            msg_id = getattr(msg, "id", None)

            if isinstance(msg_id, int) and msg_id > 0:
                prev_max_id = max(self._channel_last_msg_id.get(chat_id, 0), cache.channel_get_max_id(chat_id))
                if msg_id > self._channel_last_msg_id.get(chat_id, 0):
                    self._channel_last_msg_id[chat_id] = msg_id
                if self._gap_sync_enabled() and prev_max_id > 0 and msg_id > prev_max_id + 1:
                    self._schedule_gap_sync(reason=f"gap:{prev_max_id}->{msg_id}")

            ck = f"{chat_id}:{msg_id}"
            now = time.time()
            if self._has_media(msg):
                sig = _media_signature(msg)
                was_missing = (ck in self._missing_msg_cache) or cache.negative_cache_get("msg", ck)
                # Refresh live file_reference in RAM and clear any stale negative/cooldown entries immediately
                _bounded_set(self._live_msg_cache, ck, (now, msg), _MAX_LIVE_CACHE)
                self._missing_msg_cache.pop(ck, None)
                self._last_refresh_at.pop(ck, None)
                if was_missing:
                    cache.negative_cache_delete("msg", ck)
                prev_sig = self._indexed_sigs.get(ck)
                if prev_sig == sig and not was_missing:
                    return
                _bounded_set(self._indexed_sigs, ck, sig, _MAX_SIG_CACHE)

                mgid = getattr(msg, "media_group_id", None)
                debounce_s = self._album_debounce_s()
                if mgid is not None and str(mgid) != "" and debounce_s > 0.0:
                    album_key = (chat_id, str(mgid))
                    grp = self._pending_albums.get(album_key)
                    if grp is None:
                        if len(self._pending_albums) >= 200:
                            self.flush_pending_albums()
                        grp = {"first_mono": time.monotonic(), "items": {}}
                        self._pending_albums[album_key] = grp
                    grp["items"][ck] = (chat_id, msg, now, was_missing, prev_sig, sig)
                    self._schedule_album_flush(album_key, debounce_s)
                    return

                changed = cache.channel_upsert_messages([msg])
                cache.channel_cursor_update(chat_id, last_msg_id=msg_id, last_event_at=now)
                _bounded_set(self._message_cache, ck, (now, msg), _MAX_MSG_CACHE)
                cache.message_cache_set(msg)
                if not was_missing:
                    cache.negative_cache_delete("msg", ck)
                if changed or was_missing or prev_sig != sig:
                    self._index_version += 1
                    self._search_cache.clear()
                    if not changed:
                        cache.clear_search_cache()
                    if prev_sig is not None and prev_sig != sig:
                        self._invalidate_downstream_caches(chat_id, msg_id)
                    logger.info(f"Indexed channel update: chat={chat_id} msg={msg_id} ({get_message_filename(msg)})")
            else:
                self._drop_pending_album_item(ck)
                self._indexed_sigs.pop(ck, None)
                self._live_msg_cache.pop(ck, None)
                self._message_cache.pop(ck, None)
                self._last_refresh_at.pop(ck, None)
                cache.cache_delete("msg", ck)
                cache.channel_delete_messages(chat_id, [msg_id])
                _bounded_set(self._missing_msg_cache, ck, time.monotonic() + self._neg_ttl(), _MAX_MISSING_CACHE)
                cache.negative_cache_set("msg", ck, ttl=self._neg_ttl())
                self._index_version += 1
                self._search_cache.clear()
                cache.clear_search_cache()
                self._invalidate_downstream_caches(chat_id, msg_id)
        except Exception as e:
            logger.debug(f"Channel update handler error: {e}")

    def _invalidate_downstream_caches(self, chat_id, msg_id):
        import sys
        for mod_name in ("hls", "streaming", "zip_helper"):
            mod = sys.modules.get(mod_name)
            if mod is None:
                continue
            try:
                fn = getattr(mod, "invalidate_message_caches", None)
                if callable(fn):
                    fn(chat_id, msg_id)
            except Exception:
                pass

    async def _on_channel_delete(self, client, messages: list):
        try:
            by_chat = {}
            neg_until = time.monotonic() + self._neg_ttl()
            for msg in messages or []:
                chat = getattr(msg, "chat", None)
                mid = getattr(msg, "id", None)
                if mid and self._chat_matches_configured(chat):
                    by_chat.setdefault(chat.id, []).append(mid)
            for cid, mids in by_chat.items():
                cache.channel_delete_messages(cid, mids)
                for mid in mids:
                    ck = f"{cid}:{mid}"
                    self._drop_pending_album_item(ck)
                    self._live_msg_cache.pop(ck, None)
                    self._message_cache.pop(ck, None)
                    self._indexed_sigs.pop(ck, None)
                    self._last_refresh_at.pop(ck, None)
                    cache.cache_delete("msg", ck)
                    _bounded_set(self._missing_msg_cache, ck, neg_until, _MAX_MISSING_CACHE)
                    cache.negative_cache_set("msg", ck, ttl=self._neg_ttl())
                    self._invalidate_downstream_caches(cid, mid)
                logger.info(f"Removed {len(mids)} deleted message(s) from index in {cid}")
            if by_chat:
                self._index_version += 1
                self._search_cache.clear()
                cache.clear_search_cache()
        except Exception as e:
            logger.debug(f"Channel delete handler error: {e}")

    async def start(self):
        if not self.client:
            self.initialize()

        if self._fatal_error:
            raise TelegramFatalAuthError(self._fatal_error["type"])

        if not self.is_running:
            self.raise_if_blocked()
            # Pre-seed numeric channel IDs before connecting so passive uploads
            # arriving during startup/get_chat resolution are indexed immediately.
            self._resolved_chat_ids = {
                raw_id for raw_id in self.get_channel_ids() if isinstance(raw_id, int)
            }
            logger.info("Starting Pyrogram client...")
            try:
                await asyncio.wait_for(self.client.start(), timeout=45.0)
                self.record_rpc_success()
            except Exception as e:
                self.record_rpc_error(e, api_id=Config.API_ID)
                raise
            self.is_running = True

            # Restore last_sync_at across quick restarts to avoid re-scanning history immediately
            persisted_sync = cache.cache_get("tg_sync", "last_sync_at")
            if isinstance(persisted_sync, (int, float)) and persisted_sync <= time.time():
                self._last_sync_at = max(self._last_sync_at, float(persisted_sync))

            unresolved = []
            for raw_id in self.get_channel_ids():
                if not await self._respect_flood_wait():
                    unresolved.append(raw_id)
                    continue
                try:
                    async with self._get_tg_sem():
                        await self._throttle()
                        self._stats["rpc_calls"] += 1
                        chat = await asyncio.wait_for(self.client.get_chat(raw_id), timeout=_RPC_TIMEOUT_S)
                    self.record_rpc_success()
                    self._resolved_chat_ids.add(chat.id)
                    logger.info(f"Resolved channel: {getattr(chat, 'title', raw_id)} ({chat.id})")
                except Exception as e:
                    self.record_rpc_error(e, api_id=Config.API_ID)
                    unresolved.append(raw_id)
                    if self._fatal_error or self.cooldown_remaining() > 0:
                        logger.warning("Aborting remaining startup channel resolution due to active Telegram block/cooldown")
                        break

            if unresolved and Config.USER_SESSION_STRING and not self._fatal_error and self.cooldown_remaining() <= 0:
                try:
                    async with self._get_tg_sem():
                        await self._throttle()
                        self._stats["rpc_calls"] += 1
                        async for dialog in self.client.get_dialogs(limit=250):
                            if dialog.chat.id in unresolved:
                                self._resolved_chat_ids.add(dialog.chat.id)
                                unresolved.remove(dialog.chat.id)
                                logger.info(f"Resolved channel via dialogs: {dialog.chat.title} ({dialog.chat.id})")
                                if not unresolved:
                                    break
                    self.record_rpc_success()
                except Exception as e:
                    self.record_rpc_error(e, api_id=Config.API_ID)
                    logger.warning(f"Dialog scan for unresolved channels failed: {e}")

            for raw_id in unresolved:
                if isinstance(raw_id, int):
                    self._resolved_chat_ids.add(raw_id)
                logger.warning(f"Channel {raw_id} could not be pre-resolved")

            if Config.LOG_CHANNEL_ID and not self._fatal_error and self.cooldown_remaining() <= 0:
                try:
                    async with self._get_tg_sem():
                        await self._throttle()
                        self._stats["rpc_calls"] += 1
                        await asyncio.wait_for(self.client.get_chat(Config.LOG_CHANNEL_ID), timeout=_RPC_TIMEOUT_S)
                    self.record_rpc_success()
                except Exception as e:
                    self.record_rpc_error(e, api_id=Config.API_ID)
                    logger.warning(f"Failed to cache log channel {Config.LOG_CHANNEL_ID}: {e}")

            reason = "reconnect" if self._last_disconnect_at > 0 else "startup"
            self._last_disconnect_at = 0.0
            if self._gap_sync_enabled():
                self._schedule_gap_sync(reason=reason)

    async def stop(self):
        self._last_disconnect_at = time.time()
        self.flush_pending_albums()
        pending = [t for t in list(self._bg_tasks) if not t.done()]
        for t in pending:
            t.cancel()
        if pending:
            try:
                await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), timeout=2.0)
            except Exception:
                pass
        self._bg_tasks.clear()
        self._gap_sync_task = None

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
        old_fp = self._cred_fingerprint
        new_fp = self._compute_cred_fingerprint()
        await self.stop()
        self.client = None
        self.is_running = False
        self.clear_caches()
        self._resolved_chat_ids.clear()
        self._channel_last_msg_id.clear()
        self._fatal_error = None
        self._consecutive_transient = 0
        self._transient_backoff_mono = 0.0
        # Preserve FloodWait if reconfiguring the exact same credentials so saves cannot bypass cooldowns
        if new_fp != old_fp:
            self._flood_wait_mono = 0.0
            self._flood_wait_until = 0.0
            self._cooldown_reason = ""
            self._consecutive_floods = 0
            self._flood_streak = 0
            self._clean_rpcs_since_flood = 0
            _invalidate_auth_keys()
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

    async def _throttle(self, min_gap: float = None):
        gap = self.effective_rpc_gap() if min_gap is None else max(0.0, float(min_gap))
        async with self._get_spacing_lock():
            now = time.monotonic()
            jitter = random.uniform(0.0, min(0.35, max(0.05, gap * 0.25)))
            wait = self._last_tg_call + gap + jitter - now
            if wait > 0:
                await asyncio.sleep(wait)
            self._last_tg_call = time.monotonic()

    async def _respect_flood_wait(self) -> bool:
        if self._fatal_error:
            now = time.monotonic()
            if now - self._last_cooldown_warn_mono > 15.0:
                self._last_cooldown_warn_mono = now
                logger.error(f"Fatal Telegram error active ({self._fatal_error['type']}), skipping RPC")
            return False
        remaining = self.cooldown_remaining()
        if remaining > 0:
            now = time.monotonic()
            if now - self._last_cooldown_warn_mono > 10.0:
                self._last_cooldown_warn_mono = now
                logger.warning(f"Telegram cooldown active ({remaining:.1f}s left), skipping RPC")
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
        if not self.is_running or not self.client:
            return
        if event_type in ("start", "seek", "stop", "finish") and not Config.WATCH_LOG_EVENTS:
            return
        if not await self._respect_flood_wait():
            return

        key = (event_type, str(chat_id), str(message_id))
        now = time.time()
        last_sent = self._log_cache.get(key)
        if last_sent and now < last_sent:
            return

        async with self._get_log_lock():
            if not await self._respect_flood_wait():
                return
            now = time.time()
            last_sent = self._log_cache.get(key)
            if last_sent and now < last_sent:
                return

            gap = self._last_log_call + 5.0 - time.monotonic()
            if gap > 0:
                await asyncio.sleep(gap)

            if not await self._respect_flood_wait():
                return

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

                async with self._get_tg_sem():
                    await self._throttle()
                    self._stats["rpc_calls"] += 1
                    await asyncio.wait_for(
                        self.client.send_message(chat_id=Config.LOG_CHANNEL_ID, text="\n".join(lines)),
                        timeout=_RPC_TIMEOUT_S,
                    )
                self._last_log_call = time.monotonic()
                self.record_rpc_success()
                _bounded_set(self._log_cache, key, time.time() + _LOG_DEDUP_TTL, _MAX_LOG_CACHE)
            except Exception as e:
                self._last_log_call = time.monotonic()
                self.record_rpc_error(e, api_id=Config.API_ID)
                _bounded_set(self._log_cache, key, time.time() + _LOG_FAILURE_RETRY_TTL, _MAX_LOG_CACHE)
                if _is_flood_or_slowmode(e) is None and not _is_fatal_auth_error(e):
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
        if not self.is_running or not self.client:
            return

        async with self._get_sync_lock():
            now = time.time()
            cooldown = self._sync_cooldown()
            if not force and (now - self._last_sync_at) < cooldown:
                return
            if not await self._respect_flood_wait():
                return

            chat_ids = list(self._resolved_chat_ids) or self.get_channel_ids()
            if not chat_ids:
                return

            init_limit = max(1, min(500, int(getattr(Config, "TG_INITIAL_SYNC_LIMIT", 200) or 200)))
            inc_limit = max(1, min(200, int(getattr(Config, "TG_INCREMENTAL_SYNC_LIMIT", 40) or 40)))

            new_total = 0
            for chat_id in chat_ids:
                if not await self._respect_flood_wait():
                    break
                max_id = cache.channel_get_max_id(chat_id)
                max_seen_id = max_id
                fetch_limit = init_limit if max_id == 0 else inc_limit
                batch = []
                try:
                    async with self._get_tg_sem():
                        await self._throttle()
                        self._stats["rpc_calls"] += 1
                        async for msg in self.client.get_chat_history(chat_id=chat_id, limit=fetch_limit):
                            msg_id = getattr(msg, "id", None)
                            if isinstance(msg_id, int) and msg_id > max_seen_id:
                                max_seen_id = msg_id
                            if max_id > 0 and isinstance(msg_id, int) and msg_id <= max_id:
                                break
                            if self._has_media(msg):
                                batch.append(msg)
                    self.record_rpc_success()
                    if batch:
                        new_total += cache.channel_upsert_messages(batch)
                    if max_seen_id > self._channel_last_msg_id.get(chat_id, 0):
                        self._channel_last_msg_id[chat_id] = max_seen_id
                    cache.channel_cursor_update(
                        chat_id,
                        last_msg_id=(max_seen_id if max_seen_id > 0 else None),
                        last_sync_at=time.time(),
                    )
                except Exception as e:
                    self.record_rpc_error(e, api_id=Config.API_ID)
                    if self._fatal_error or self.cooldown_remaining() > 0:
                        logger.warning("Stopping channel sync due to active Telegram block/cooldown")
                        break
                    logger.warning(f"Channel sync failed for {chat_id}: {e}")

            self._last_sync_at = time.time()
            cache.cache_set("tg_sync", "last_sync_at", self._last_sync_at, ttl=86400)
            if new_total > 0:
                self._index_version += 1
                self._search_cache.clear()
                logger.info(f"Synced {new_total} new channel media item(s) into local index")

    def _get_search_mem_cache(self, cache_key: str):
        entry = self._search_cache.get(cache_key)
        if not entry:
            return None
        expires_at, results = entry
        if time.monotonic() > expires_at:
            self._search_cache.pop(cache_key, None)
            return None
        self._search_cache.move_to_end(cache_key)
        return results

    def _set_search_mem_cache(self, cache_key: str, results: list, ttl: int):
        _bounded_set(self._search_cache, cache_key, (time.monotonic() + max(1, int(ttl)), results), _MAX_SEARCH_CACHE)

    async def search_messages(self, query: str = "", limit: int = 50):
        self.flush_pending_albums()
        if not self.is_running:
            await self.start()

        query_str = str(query).strip() if query else ""
        chat_ids = list(self._resolved_chat_ids) or self.get_channel_ids()
        if not chat_ids:
            return []

        # Cold start or stale catalog: run lightweight incremental head sync (never bypass cooldown on empty channels)
        if cache.channel_count() == 0:
            await self.sync_channels(force=(self._last_sync_at == 0.0))
        elif not query_str and (time.time() - self._last_sync_at) >= self._sync_cooldown():
            await self.sync_channels(force=False)

        local_hits = cache.channel_query_messages(chat_ids, query_str, limit=limit)
        if local_hits or not query_str:
            return local_hits

        # Fallback to Telegram search only for deep archives (>180 messages) when local index misses
        deep_archive = any(cache.channel_count(cid) >= 180 for cid in chat_ids)
        if not deep_archive:
            return []

        cache_key = f"{query_str}:{limit}"
        mem_hit = self._get_search_mem_cache(cache_key)
        if mem_hit is not None:
            return mem_hit

        if cache.negative_cache_get("search", cache_key):
            self._stats["negative_cache_hits"] += 1
            self._set_search_mem_cache(cache_key, [], self._neg_ttl())
            return []

        persisted = cache.search_cache_get(cache_key)
        if persisted is not None:
            restored = [cache.dict_to_msg(d) for d in persisted]
            self._set_search_mem_cache(cache_key, restored, Config.CACHE_TTL)
            return restored

        async def _run_search():
            # Double-check caches after joining singleflight / before RPC
            hit = self._get_search_mem_cache(cache_key)
            if hit is not None:
                return hit
            if cache.negative_cache_get("search", cache_key):
                self._stats["negative_cache_hits"] += 1
                self._set_search_mem_cache(cache_key, [], self._neg_ttl())
                return []
            p_hit = cache.search_cache_get(cache_key)
            if p_hit is not None:
                restored_inner = [cache.dict_to_msg(d) for d in p_hit]
                self._set_search_mem_cache(cache_key, restored_inner, Config.CACHE_TTL)
                return restored_inner

            ver_before = self._index_version
            async with self._get_tg_sem():
                self.raise_if_blocked()
                results = await self._search_telegram(query_str, limit, cache_key, index_version=ver_before)

            if results is None:
                return []
            if results:
                cache.channel_upsert_messages(results)
                if self._index_version == ver_before:
                    self._set_search_mem_cache(cache_key, results, Config.CACHE_TTL)
            elif self._index_version == ver_before:
                # Only negatively cache empty results if no passive upload arrived mid-flight
                neg_ttl = self._neg_ttl()
                cache.negative_cache_set("search", cache_key, ttl=neg_ttl)
                self._set_search_mem_cache(cache_key, [], neg_ttl)
            return results

        return await self._singleflight(f"search:{cache_key}", _run_search)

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
        if not results:
            return []

        existing_keys = {(msg.chat.id, msg.id) for msg in results}
        seen_bases = set()
        neighbor_windows = {}
        search_targets = []
        now_mono = time.monotonic()

        for msg in results:
            if not self._has_media(msg):
                continue
            fn = get_message_filename(msg)
            base, part = parse_split_info(fn)
            if not base or part is None:
                continue
            base_key = (msg.chat.id, base.lower())
            if base_key in seen_bases:
                continue
            seen_bases.add(base_key)

            win = neighbor_windows.setdefault(msg.chat.id, set())
            for mid in range(max(1, msg.id - 10), msg.id + 11):
                if (msg.chat.id, mid) in existing_keys:
                    continue
                ck = f"{msg.chat.id}:{mid}"
                neg_until = self._missing_msg_cache.get(ck)
                if neg_until and now_mono < neg_until:
                    continue
                win.add(mid)
            for q in self._split_search_queries(base):
                target = (msg.chat.id, q)
                if target not in search_targets:
                    search_targets.append(target)

        if not neighbor_windows and not search_targets:
            return []

        extra = []
        # Check local index first before spending Telegram RPCs
        for chat_id in list(neighbor_windows.keys()):
            for mid in list(neighbor_windows[chat_id]):
                cached = cache.message_cache_get(chat_id, mid)
                if cached and self._has_media(cached):
                    extra.append(cached)
                    existing_keys.add((chat_id, mid))
                    neighbor_windows[chat_id].discard(mid)

        neighbor_batches = 0
        for chat_id, id_set in neighbor_windows.items():
            if not id_set or neighbor_batches >= _MAX_SPLIT_NEIGHBOR_BATCHES:
                break
            sorted_ids = sorted(id_set)
            for i in range(0, len(sorted_ids), _GET_MESSAGES_BATCH_SIZE):
                if neighbor_batches >= _MAX_SPLIT_NEIGHBOR_BATCHES:
                    break
                if not await self._respect_flood_wait():
                    return extra
                batch = sorted_ids[i:i + _GET_MESSAGES_BATCH_SIZE]
                neighbor_batches += 1
                try:
                    await self._throttle()
                    self._stats["rpc_calls"] += 1
                    fetched = await asyncio.wait_for(
                        self.client.get_messages(chat_id=chat_id, message_ids=batch),
                        timeout=_RPC_TIMEOUT_S,
                    )
                    self.record_rpc_success()
                    if not isinstance(fetched, list):
                        fetched = [fetched] if fetched else []
                    returned_ids = set()
                    for m in fetched:
                        if m and not getattr(m, "empty", False):
                            returned_ids.add(m.id)
                            if self._has_media(m):
                                extra.append(m)
                                existing_keys.add((chat_id, m.id))
                    neg_until = time.monotonic() + self._neg_ttl()
                    for missing_id in batch:
                        if missing_id not in returned_ids:
                            _bounded_set(self._missing_msg_cache, f"{chat_id}:{missing_id}", neg_until, _MAX_MISSING_CACHE)
                except Exception as e:
                    self.record_rpc_error(e, api_id=Config.API_ID)
                    if self._fatal_error or self.cooldown_remaining() > 0:
                        return extra
                    logger.debug(f"Split neighbor scan failed in {chat_id}: {e}")

        for chat_id, q in search_targets[:_MAX_SPLIT_SEARCH_QUERIES]:
            if not await self._respect_flood_wait():
                break
            try:
                await self._throttle()
                self._stats["rpc_calls"] += 1
                async for msg in self.client.search_messages(chat_id=chat_id, query=q, limit=50):
                    if self._has_media(msg) and (msg.chat.id, msg.id) not in existing_keys:
                        extra.append(msg)
                        existing_keys.add((msg.chat.id, msg.id))
                self.record_rpc_success()
            except Exception as e:
                self.record_rpc_error(e, api_id=Config.API_ID)
                if self._fatal_error or self.cooldown_remaining() > 0:
                    break
                logger.debug(f"Split search failed for '{q}' in {chat_id}: {e}")

        return extra

    async def _search_telegram(self, query_str: str, limit: int, cache_key: str, index_version: int = None):
        """Called while holding _get_tg_sem(). Returns None if aborted by error/cooldown."""
        chat_ids = list(self._resolved_chat_ids) or self.get_channel_ids()
        results = []
        per_channel_limit = max(80, min(limit, 200))
        had_error = False

        if not await self._respect_flood_wait():
            self.raise_if_blocked()

        for chat_id in chat_ids:
            if not await self._respect_flood_wait():
                had_error = True
                break
            try:
                await self._throttle()
                self._stats["rpc_calls"] += 1
                async for msg in self.client.search_messages(
                    chat_id=chat_id, query=query_str, limit=per_channel_limit
                ):
                    if self._has_media(msg):
                        results.append(msg)
                self.record_rpc_success()
            except Exception as e:
                self.record_rpc_error(e, api_id=Config.API_ID)
                if self._fatal_error or self.cooldown_remaining() > 0:
                    raise TelegramFatalAuthError(self._fatal_error["type"]) if self._fatal_error else TelegramCooldownError(
                        self.cooldown_remaining(), self._cooldown_reason or "flood_wait"
                    )
                had_error = True
                logger.warning(f"Telegram query failed for {chat_id}: {e}")

        additional_messages = await self._fetch_split_siblings(results)

        deduped = {(msg.chat.id, msg.id): msg for msg in results}
        for msg in additional_messages:
            deduped[(msg.chat.id, msg.id)] = msg

        all_msgs = list(deduped.values())
        all_msgs.sort(key=_msg_date_epoch, reverse=True)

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
            if index_version is None or self._index_version == index_version:
                try:
                    cache.search_cache_set(cache_key, [cache.msg_to_dict(m) for m in final_results], ttl=Config.CACHE_TTL)
                except Exception as e:
                    logger.debug(f"Failed persisting search cache: {e}")
            return final_results

        if had_error:
            return None
        return []

    def _default_chat_id(self, chat_id):
        if chat_id is not None:
            return chat_id
        ids = self.get_channel_ids()
        if not ids:
            raise ValueError("No TELEGRAM_CHANNEL_ID configured")
        return ids[0]

    def _is_negatively_cached_msg(self, ck: str) -> bool:
        now_mono = time.monotonic()
        until = self._missing_msg_cache.get(ck)
        if until is not None:
            if now_mono < until:
                return True
            self._missing_msg_cache.pop(ck, None)
        if cache.negative_cache_get("msg", ck):
            _bounded_set(self._missing_msg_cache, ck, now_mono + min(60.0, self._neg_ttl()), _MAX_MISSING_CACHE)
            return True
        return False

    async def get_message(self, message_id: int, chat_id: int = None) -> Optional[Message]:
        if not self.is_running:
            await self.start()

        target_chat = self._default_chat_id(chat_id)
        cache_key = f"{target_chat}:{message_id}"
        now = time.time()

        entry = self._message_cache.get(cache_key)
        if entry is not None:
            cached_time, cached_msg = entry
            if now - cached_time < Config.CACHE_TTL:
                self._message_cache.move_to_end(cache_key)
                return cached_msg
            self._message_cache.pop(cache_key, None)

        persisted = cache.message_cache_get(target_chat, message_id)
        if persisted is not None:
            _bounded_set(self._message_cache, cache_key, (now, persisted), _MAX_MSG_CACHE)
            return persisted

        if self._is_negatively_cached_msg(cache_key):
            self._stats["negative_cache_hits"] += 1
            return None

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
        Reuses a 20-minute RAM cache, enforces cooldown on force_refresh (prevents
        FileReferenceExpired refresh loops), negatively caches misses, coalesces
        concurrent identical lookups, and routes RPCs through global pacing & circuit breaker.
        """
        if not self.is_running:
            await self.start()
        if not message_ids:
            return []

        target_chat = self._default_chat_id(chat_id)
        dedup_ids = list(dict.fromkeys(message_ids))
        now = time.time()
        now_mono = time.monotonic()
        refresh_cd = self._refresh_cooldown()

        by_id = {}
        missing = []
        for mid in dedup_ids:
            ck = f"{target_chat}:{mid}"
            cached_entry = self._live_msg_cache.get(ck)
            if cached_entry is not None:
                ts, cached_msg = cached_entry
                if now - ts < _LIVE_MSG_TTL:
                    if not force_refresh:
                        self._live_msg_cache.move_to_end(ck)
                        by_id[mid] = cached_msg
                        continue
                    last_ref = self._last_refresh_at.get(ck)
                    if last_ref is not None and (now_mono - last_ref) < refresh_cd:
                        self._stats["refresh_cooldown_skips"] += 1
                        by_id[mid] = cached_msg
                        continue

            if self._is_negatively_cached_msg(ck):
                last_ref = self._last_refresh_at.get(ck)
                if not force_refresh or (last_ref is not None and (now_mono - last_ref) < refresh_cd):
                    self._stats["negative_cache_hits"] += 1
                    continue

            missing.append(mid)

        if missing:
            sf_key = ("msgs", str(target_chat), tuple(sorted(missing)), bool(force_refresh))

            async def _fetch_missing():
                fetched_map = {}
                still_missing = []
                cur_wall = time.time()
                cur_mono = time.monotonic()
                for mid in missing:
                    ck = f"{target_chat}:{mid}"
                    ce = self._live_msg_cache.get(ck)
                    if ce is not None and (cur_wall - ce[0]) < _LIVE_MSG_TTL:
                        last_ref = self._last_refresh_at.get(ck)
                        if not force_refresh or (last_ref is not None and (cur_mono - last_ref) < refresh_cd):
                            fetched_map[mid] = ce[1]
                            continue
                    if self._is_negatively_cached_msg(ck):
                        last_ref = self._last_refresh_at.get(ck)
                        if not force_refresh or (last_ref is not None and (cur_mono - last_ref) < refresh_cd):
                            continue
                    still_missing.append(mid)

                if not still_missing:
                    return fetched_map

                async with self._get_tg_sem():
                    self.raise_if_blocked()
                    for i in range(0, len(still_missing), _GET_MESSAGES_BATCH_SIZE):
                        self.raise_if_blocked()
                        batch = still_missing[i:i + _GET_MESSAGES_BATCH_SIZE]
                        ids_arg = batch[0] if len(batch) == 1 else batch
                        try:
                            await self._throttle()
                            self._stats["rpc_calls"] += 1
                            raw_res = await asyncio.wait_for(
                                self.client.get_messages(chat_id=target_chat, message_ids=ids_arg),
                                timeout=_RPC_TIMEOUT_S,
                            )
                            self.record_rpc_success()
                        except Exception as e:
                            self.record_rpc_error(e, api_id=Config.API_ID)
                            if self._fatal_error:
                                raise TelegramFatalAuthError(self._fatal_error["type"])
                            if self.cooldown_remaining() > 0:
                                raise TelegramCooldownError(
                                    self.cooldown_remaining(), self._cooldown_reason or "flood_wait"
                                )
                            raise

                        msg_list = raw_res if isinstance(raw_res, list) else ([raw_res] if raw_res else [])
                        store_wall = time.time()
                        store_mono = time.monotonic()
                        returned_ids = set()
                        for msg in msg_list:
                            if not msg or getattr(msg, "empty", False):
                                continue
                            returned_ids.add(msg.id)
                            ck = f"{target_chat}:{msg.id}"
                            fetched_map[msg.id] = msg
                            _bounded_set(self._live_msg_cache, ck, (store_wall, msg), _MAX_LIVE_CACHE)
                            _bounded_set(self._message_cache, ck, (store_wall, msg), _MAX_MSG_CACHE)
                            _bounded_set(self._last_refresh_at, ck, store_mono, _MAX_REFRESH_CACHE)
                            self._missing_msg_cache.pop(ck, None)
                            cache.negative_cache_delete("msg", ck)
                            try:
                                cache.message_cache_set(msg)
                            except Exception:
                                pass

                        neg_ttl = self._neg_ttl()
                        neg_until = store_mono + neg_ttl
                        for mid in batch:
                            if mid not in returned_ids:
                                ck = f"{target_chat}:{mid}"
                                _bounded_set(self._last_refresh_at, ck, store_mono, _MAX_REFRESH_CACHE)
                                _bounded_set(self._missing_msg_cache, ck, neg_until, _MAX_MISSING_CACHE)
                                cache.negative_cache_set("msg", ck, ttl=neg_ttl)

                return fetched_map

            fetched = await self._singleflight(sf_key, _fetch_missing)
            by_id.update(fetched)

        return [by_id[mid] for mid in message_ids if mid in by_id]

    def _has_media(self, msg) -> bool:
        return bool(getattr(msg, "video", None) or getattr(msg, "document", None) or getattr(msg, "audio", None))


tg_client_manager = TelegramClientManager()
