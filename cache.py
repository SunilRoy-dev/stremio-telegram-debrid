"""
SQLite-backed cache and watch history store.
Persists search results, message metadata, ZIP listings, and playback progress
across restarts so Telegram API calls stay minimal.
"""

import os
import json
import math
import time
import sqlite3
import logging
import re
import secrets
import threading
import unicodedata
from datetime import datetime, timezone
from typing import List, Optional
from urllib.parse import urlsplit

from utils import (
    IMDB_ID_RE,
    clean_title_prefix,
    get_message_filename,
    is_video_media,
    parse_split_info,
)

logger = logging.getLogger("cache")

_DEFAULT_DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "addon_cache.db")

conn = None
_db_lock = threading.RLock()
DB_PATH = _DEFAULT_DB


class MediaInfo:
    """Lightweight stand-in for pyrogram media metadata."""

    def __init__(self, file_name, file_size, mime_type, file_unique_id: str = ""):
        self.file_name = file_name
        self.file_size = file_size
        self.mime_type = mime_type
        self.file_unique_id = file_unique_id or ""


class ChatInfo:
    def __init__(self, chat_id):
        self.id = chat_id


class CachedMessage:
    """Lightweight stand-in for pyrogram Message objects restored from cache."""

    def __init__(
        self,
        msg_id,
        chat_id,
        kind,
        file_name,
        file_size,
        mime_type,
        caption,
        date,
        file_unique_id: str = "",
    ):
        self.id = msg_id
        self.chat = ChatInfo(chat_id)
        media = MediaInfo(file_name, file_size, mime_type, file_unique_id=file_unique_id) if kind else None
        self.video = media if kind == "video" else None
        self.document = media if kind == "document" else None
        self.audio = media if kind == "audio" else None
        self.caption = caption
        self.date = date

    @property
    def media(self):
        return self.video or self.document or self.audio


def msg_to_dict(msg) -> dict:
    media = getattr(msg, "video", None) or getattr(msg, "document", None) or getattr(msg, "audio", None)
    kind = (
        "video" if getattr(msg, "video", None)
        else ("document" if getattr(msg, "document", None)
              else ("audio" if getattr(msg, "audio", None) else None))
    )
    date = getattr(msg, "date", None)
    if isinstance(date, datetime):
        if date.tzinfo is None:
            date_epoch = date.replace(tzinfo=timezone.utc).timestamp()
        else:
            date_epoch = date.timestamp()
    elif isinstance(date, (int, float)):
        date_epoch = float(date)
    else:
        date_epoch = 0.0
    return {
        "chat_id": msg.chat.id,
        "msg_id": msg.id,
        "kind": kind,
        "file_name": getattr(media, "file_name", None) if media else None,
        "file_size": getattr(media, "file_size", 0) if media else 0,
        "mime_type": getattr(media, "mime_type", None) if media else None,
        "caption": getattr(msg, "caption", None) or "",
        "date": date_epoch,
        "file_unique_id": (getattr(media, "file_unique_id", None) or "") if media else "",
    }


def dict_to_msg(d: dict) -> CachedMessage:
    date = d.get("date") or 0
    try:
        date_dt = datetime.fromtimestamp(float(date), tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        date_dt = datetime.fromtimestamp(0, tz=timezone.utc)
    return CachedMessage(
        msg_id=d["msg_id"],
        chat_id=d["chat_id"],
        kind=d.get("kind"),
        file_name=d.get("file_name"),
        file_size=d.get("file_size") or 0,
        mime_type=d.get("mime_type"),
        caption=d.get("caption") or "",
        date=date_dt,
        file_unique_id=d.get("file_unique_id") or "",
    )


def _max_cache_entries() -> int:
    try:
        from config import Config
        return max(200, int(getattr(Config, "CACHE_MAX_ENTRIES", 5000) or 5000))
    except Exception:
        return 5000


_SCHEMA_VERSION = 5
_PRUNE_INTERVAL_S = 300.0
_PRUNE_EVERY_WRITES = 100
_CKPT_INTERVAL_S = 600.0
_CKPT_EVERY_WRITES = 500
_FTS_REBUILD_BATCH = 500
_LIKE_FALLBACK_SCAN_LIMIT = 2000
_last_prune_mono = 0.0
_writes_since_prune = 0
_last_ckpt_mono = 0.0
_writes_since_ckpt = 0
_fts_enabled = False
_overrides_cache: Optional[list] = None

_BW_MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
_BW_FLUSH_BYTES = 1024 * 1024  # 1 MB
_BW_FLUSH_INTERVAL_S = 10.0
_BYTES_PER_GB = float(1024 ** 3)
_bw_lock = threading.Lock()
_pending_bw_bytes: dict = {}
_last_bw_flush_mono = 0.0

_APOSTROPHE_RE = re.compile(r"['\u2019\u2018\u02bc]+")
_SEP_RE = re.compile(r"[._\-]+")
_NON_WORD_SEP_RE = re.compile(r"[\W_]+", re.UNICODE)
_IMDB_ID_RE = re.compile(r"^tt\d{4,12}$", re.IGNORECASE)
_ANIME_ID_RE = re.compile(r"^(?:kitsu|anilist|mal):[1-9]\d{0,9}$", re.IGNORECASE)
_PROFILE_RE = re.compile(r"^[a-z0-9_-]{1,24}$")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_DESC_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_EP_KEY_EXACT_RE = re.compile(r"^(\d{1,4}):(\d{1,5})$")
_EP_KEY_RANGE_RE = re.compile(r"^(\d{1,4}):(\d{1,5})-(\d{1,5})$")
_EP_KEY_SEASON_RE = re.compile(r"^(\d{1,4})\*$")
_EP_VAL_EXACT_RE = re.compile(r"^(\d{1,4}):(\d{1,5})$")
_EP_VAL_RANGE_RE = re.compile(r"^(\d{1,4}):(\d{1,5})-(\d{1,5})$")
_EP_VAL_ABS_RE = re.compile(r"^(\d{1,5})$")
_EP_VAL_ABS_RANGE_RE = re.compile(r"^(\d{1,5})-(\d{1,5})$")
_EP_VAL_OFFSET_RE = re.compile(r"^(abs:)?([+-]\d{1,5})$", re.IGNORECASE)
_VIDEO_EXT_RE = re.compile(r"\.(?:mp4|mkv|avi|mov|wmv|flv|webm|ts|m2ts|m4v)$", re.IGNORECASE)
_SPLIT_TAIL_RE = re.compile(r"\.0\d{2,3}$")
_SUB_EXT_RE = re.compile(r"\.(?:srt|vtt|ass|ssa|sub)$", re.IGNORECASE)
_NON_VIDEO_EXT_RE = re.compile(
    r"\.(?:srt|vtt|ass|ssa|sub|idx|sup|nfo|txt|md|json|xml|jpg|jpeg|png|webp|gif|bmp|"
    r"mp3|flac|aac|m4a|ogg|opus|wav|wma|zip|rar|7z|tar|gz|pdf)$",
    re.IGNORECASE,
)
_RELEASE_TAG_TOKENS = frozenset({
    "2160p", "1440p", "1080p", "720p", "576p", "480p", "360p", "4k", "8k", "uhd",
    "sdr", "hdr", "hdr10", "hdr10plus", "dv", "dovi", "remux", "bluray", "bdrip",
    "brrip", "webrip", "webdl", "web", "dl", "hdrip", "hdtv", "dvdrip", "tvrip",
    "x264", "x265", "h264", "h265", "hevc", "avc", "av1", "vp9", "10bit", "8bit",
    "aac", "aac2", "ac3", "eac3", "ddp", "dd5", "dts", "dtshd", "truehd", "atmos",
    "flac", "mp3", "dual", "multi", "audio", "esub", "msub", "sub", "subs", "eng",
    "hin", "tam", "tel", "mal", "kan", "jpn", "kor", "spa", "fre", "ger", "ita",
    "rus", "por", "chi", "ara", "proper", "repack", "extended", "uncut", "unrated",
})
_COMPANION_SUB_TAG_RE = re.compile(
    r"(?<![._\- ])(?:(?:[._\- ]{1,8}[\(\[]?|[\(\[])(?:en-us|en-gb|english|eng|en|es-419|es-es|spanish|spa|es|fr-fr|french|fre|fra|fr|"
    r"hi-in|hindi|hin|hi|tam|ta|tel|te|mal|ml|kan|kn|pt-br|por|pt|de-de|ger|deu|de|ita|it|rus|ru|jpn|ja|kor|ko|"
    r"zh-cn|zh-tw|chi|zho|zh|ara|ar|dut|nld|nl|pol|pl|tur|tr|ind|id|subtitle|forced|sdh|sub|cc|srt|vtt|ass|ssa)[\)\]]?){1,12}$",
    re.IGNORECASE,
)
_bw_db_cache: dict = {}
_BW_CACHE_UNSET = object()
_conn_seq = 0
_norm_conn_ref = None
_norm_conn_gen = -1


def _safe_rollback_locked(c: sqlite3.Connection = None):
    target = c if c is not None else conn
    if target is None:
        return
    try:
        if target.in_transaction:
            target.rollback()
    except Exception:
        pass


def _norm_text_py(text) -> str:
    """Fold Unicode accents, remove apostrophes, normalize separators, and collapse whitespace."""
    if not text:
        return ""
    s = str(text)
    if not s.isascii():
        s = unicodedata.normalize("NFKD", s)
        s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = s.lower()
    if "'" in s or "\u2019" in s:
        s = _APOSTROPHE_RE.sub("", s)
    s = _NON_WORD_SEP_RE.sub(" ", s)
    return " ".join(s.split())


def _normalize_search_text(text) -> str:
    if not text:
        return ""
    s = str(text)
    if not s.isascii():
        s = unicodedata.normalize("NFKD", s)
        s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = s.lower()
    if "'" in s or "\u2019" in s:
        s = _APOSTROPHE_RE.sub("", s)
    return _SEP_RE.sub(" ", s)


def _fts_row_text(file_name, caption) -> str:
    return _norm_text_py(f"{file_name or ''} {caption or ''}")


def _fts_delete_rowids_locked(c: sqlite3.Connection, rowids: list):
    if not rowids:
        return
    c.executemany("DELETE FROM channel_messages_fts WHERE rowid=?", [(int(rid),) for rid in rowids])


def _fts_insert_rows_locked(c: sqlite3.Connection, rows: list):
    if not rows:
        return
    c.executemany(
        "INSERT INTO channel_messages_fts (rowid, chat_id, msg_id, search_text) VALUES (?, ?, ?, ?)",
        rows,
    )


def _fts_rebuild_locked(c: sqlite3.Connection):
    c.execute("DELETE FROM channel_messages_fts")
    cur = c.execute("SELECT rowid, chat_id, msg_id, file_name, caption FROM channel_messages")
    while True:
        batch = cur.fetchmany(_FTS_REBUILD_BATCH)
        if not batch:
            break
        _fts_insert_rows_locked(
            c,
            [(r[0], r[1], r[2], _fts_row_text(r[3], r[4])) for r in batch],
        )


def _ensure_norm_func(c: sqlite3.Connection):
    global _norm_conn_ref, _norm_conn_gen, _conn_seq
    if _norm_conn_ref is c and _norm_conn_gen == _conn_seq:
        return
    try:
        c.create_function("norm_text", 1, _normalize_search_text, deterministic=True)
    except TypeError:
        c.create_function("norm_text", 1, _normalize_search_text)
    _norm_conn_ref = c
    _norm_conn_gen = _conn_seq


def _ensure_column(c: sqlite3.Connection, table: str, column: str, ddl_type: str):
    cols = {r[1] for r in c.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in cols:
        c.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl_type}")


def _open_and_migrate(path: str) -> sqlite3.Connection:
    global _fts_enabled, _conn_seq, _norm_conn_ref, _norm_conn_gen
    c = sqlite3.connect(path, timeout=30.0, check_same_thread=False)
    try:
        c.execute("PRAGMA busy_timeout=5000")
        page_count_row = c.execute("PRAGMA page_count").fetchone()
        is_fresh = not page_count_row or int(page_count_row[0] or 0) == 0
        if is_fresh:
            c.execute("PRAGMA auto_vacuum=INCREMENTAL")
        check = c.execute("PRAGMA quick_check(1)").fetchone()
        if not check or str(check[0]).lower() != "ok":
            raise sqlite3.DatabaseError(f"SQLite quick_check failed: {check}")
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=NORMAL")
        c.execute("PRAGMA temp_store=MEMORY")

        _conn_seq += 1
        _norm_conn_ref = None
        _norm_conn_gen = -1
        _ensure_norm_func(c)

        c.execute("""
            CREATE TABLE IF NOT EXISTS kv_cache (
                ns TEXT NOT NULL,
                key TEXT NOT NULL,
                value TEXT NOT NULL,
                expires REAL NOT NULL,
                PRIMARY KEY (ns, key)
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS watch_sessions (
                file_key TEXT PRIMARY KEY,
                meta_id TEXT,
                display_name TEXT,
                poster TEXT,
                kind TEXT,
                show_meta_id TEXT,
                show_name TEXT,
                show_poster TEXT,
                total_bytes INTEGER,
                max_pos INTEGER,
                last_pos INTEGER,
                play_count INTEGER,
                started_at REAL,
                last_seen REAL,
                completed INTEGER,
                seek_count INTEGER NOT NULL DEFAULT 0,
                bytes_sent INTEGER NOT NULL DEFAULT 0,
                profile TEXT NOT NULL DEFAULT ''
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS show_map (
                chat_id TEXT,
                msg_id INTEGER,
                show_meta_id TEXT,
                show_name TEXT,
                PRIMARY KEY (chat_id, msg_id)
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS channel_messages (
                chat_id TEXT NOT NULL,
                msg_id INTEGER NOT NULL,
                kind TEXT,
                file_name TEXT,
                file_size INTEGER,
                mime_type TEXT,
                caption TEXT,
                date REAL,
                file_unique_id TEXT DEFAULT '',
                PRIMARY KEY (chat_id, msg_id)
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS media_overrides (
                match_key TEXT PRIMARY KEY,
                title TEXT NOT NULL DEFAULT '',
                imdb_id TEXT NOT NULL DEFAULT '',
                year INTEGER,
                media_type TEXT NOT NULL DEFAULT '',
                notes TEXT NOT NULL DEFAULT '',
                updated_at REAL NOT NULL DEFAULT 0,
                poster_url TEXT NOT NULL DEFAULT '',
                description TEXT NOT NULL DEFAULT '',
                episode_map TEXT NOT NULL DEFAULT '',
                anime_id TEXT NOT NULL DEFAULT ''
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS channel_cursors (
                chat_id TEXT PRIMARY KEY,
                last_msg_id INTEGER NOT NULL DEFAULT 0,
                last_event_at REAL NOT NULL DEFAULT 0,
                last_sync_at REAL NOT NULL DEFAULT 0,
                indexed_count INTEGER NOT NULL DEFAULT 0
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS bandwidth_monthly (
                month TEXT PRIMARY KEY,
                bytes_sent INTEGER NOT NULL DEFAULT 0,
                updated_at REAL NOT NULL DEFAULT 0
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS upload_tags (
                chat_id TEXT NOT NULL,
                msg_id INTEGER NOT NULL,
                title TEXT NOT NULL DEFAULT '',
                imdb_id TEXT NOT NULL DEFAULT '',
                anime_id TEXT NOT NULL DEFAULT '',
                year INTEGER,
                media_type TEXT NOT NULL DEFAULT 'movie',
                season INTEGER,
                episode INTEGER,
                poster_url TEXT NOT NULL DEFAULT '',
                description TEXT NOT NULL DEFAULT '',
                session_id TEXT NOT NULL DEFAULT '',
                notes TEXT NOT NULL DEFAULT '',
                tagged_at REAL NOT NULL DEFAULT 0,
                PRIMARY KEY (chat_id, msg_id)
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS profile_prefs (
                profile TEXT PRIMARY KEY,
                max_quality TEXT NOT NULL DEFAULT '',
                sort_order TEXT NOT NULL DEFAULT 'best',
                updated_at REAL NOT NULL DEFAULT 0
            )
        """)

        # Non-destructive schema migrations for existing DBs
        _ensure_column(c, "channel_messages", "file_unique_id", "TEXT DEFAULT ''")
        _ensure_column(c, "watch_sessions", "seek_count", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(c, "watch_sessions", "bytes_sent", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(c, "watch_sessions", "profile", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(c, "media_overrides", "poster_url", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(c, "media_overrides", "description", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(c, "media_overrides", "episode_map", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(c, "media_overrides", "anime_id", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(c, "channel_cursors", "oldest_msg_id", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(c, "channel_cursors", "backfill_done", "INTEGER NOT NULL DEFAULT 0")

        c.execute("CREATE INDEX IF NOT EXISTS idx_kv_expires ON kv_cache (expires)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_kv_ns_expires ON kv_cache (ns, expires)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_chan_date ON channel_messages (chat_id, date DESC, msg_id DESC)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_chan_all_date ON channel_messages (date DESC, msg_id DESC)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_watch_kind_seen ON watch_sessions (kind, last_seen DESC)")
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_watch_profile_kind_seen ON watch_sessions (profile, kind, last_seen DESC)"
        )
        c.execute("CREATE INDEX IF NOT EXISTS idx_upload_tags_imdb ON upload_tags (imdb_id)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_upload_tags_anime ON upload_tags (anime_id)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_upload_tags_session ON upload_tags (session_id)")
        try:
            c.execute(
                "CREATE INDEX IF NOT EXISTS idx_chan_file_uid ON channel_messages (file_unique_id) "
                "WHERE file_unique_id IS NOT NULL AND file_unique_id != ''"
            )
        except sqlite3.OperationalError:
            c.execute("CREATE INDEX IF NOT EXISTS idx_chan_file_uid ON channel_messages (file_unique_id)")

        ver_row = c.execute("PRAGMA user_version").fetchone()
        ver = int(ver_row[0] or 0) if ver_row else 0

        # Non-destructive seed of channel_cursors for existing rows
        cursor_rows = c.execute(
            "SELECT chat_id, MAX(msg_id), COUNT(*) FROM channel_messages GROUP BY chat_id"
        ).fetchall()
        for cid, max_mid, cnt in cursor_rows:
            c.execute(
                "INSERT INTO channel_cursors (chat_id, last_msg_id, last_event_at, last_sync_at, indexed_count) "
                "VALUES (?, ?, 0, 0, ?) "
                "ON CONFLICT(chat_id) DO UPDATE SET "
                "last_msg_id = MAX(channel_cursors.last_msg_id, excluded.last_msg_id), "
                "indexed_count = excluded.indexed_count",
                (str(cid), int(max_mid or 0), int(cnt or 0)),
            )

        fts_ok = False
        try:
            existed = c.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='channel_messages_fts'"
            ).fetchone() is not None
            c.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS channel_messages_fts USING fts5("
                "chat_id UNINDEXED, msg_id UNINDEXED, search_text, "
                "tokenize='unicode61 remove_diacritics 2')"
            )
            fts_ok = True
            msg_cnt = int(c.execute("SELECT COUNT(*) FROM channel_messages").fetchone()[0] or 0)
            fts_cnt = int(c.execute("SELECT COUNT(*) FROM channel_messages_fts").fetchone()[0] or 0)
            if not existed or ver < _SCHEMA_VERSION or msg_cnt != fts_cnt:
                _fts_rebuild_locked(c)
        except sqlite3.DatabaseError as e:
            fts_ok = False
            logger.info(f"SQLite FTS5 unavailable ({e}); using normalized LIKE search fallback")

        _fts_enabled = fts_ok
        if ver < _SCHEMA_VERSION:
            c.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")
        c.commit()
        return c
    except BaseException:
        _safe_rollback_locked(c)
        try:
            c.close()
        except Exception:
            pass
        raise


def _is_corruption_error(exc: BaseException) -> bool:
    code = getattr(exc, "sqlite_errorcode", None)
    if isinstance(code, int) and (code & 0xFF) in (11, 26):
        # 11 = SQLITE_CORRUPT, 26 = SQLITE_NOTADB
        return True
    msg = str(exc).lower()
    return any(
        tok in msg
        for tok in (
            "malformed",
            "not a database",
            "corrupt",
            "file is encrypted",
            "quick_check failed",
        )
    )


def _backup_corrupt_db(path: str) -> bool:
    ts = int(time.time())
    all_moved = True
    for suffix in ("", "-wal", "-shm"):
        src = path + suffix
        if os.path.exists(src):
            dst = f"{src}.corrupt.{ts}"
            try:
                os.replace(src, dst)
                logger.warning(f"Moved corrupted SQLite file {src} -> {dst}")
            except OSError as e:
                all_moved = False
                logger.warning(f"Failed moving corrupted SQLite file {src}: {e}")
    return all_moved


_opened_db_path: Optional[str] = None


def init(db_path: str = None):
    global conn, DB_PATH, _opened_db_path, _last_prune_mono, _writes_since_prune, _last_ckpt_mono, _writes_since_ckpt, _overrides_cache, _last_bw_flush_mono
    with _db_lock:
        if conn is not None:
            return
        if db_path:
            DB_PATH = db_path
        resolved_path = os.path.abspath(DB_PATH)
        db_path_changed = _opened_db_path is not None and resolved_path != _opened_db_path
        db_dir = os.path.dirname(DB_PATH)
        if db_dir:
            os.makedirs(db_dir, exist_ok=True)
        try:
            conn = _open_and_migrate(DB_PATH)
        except sqlite3.DatabaseError as e:
            if not _is_corruption_error(e):
                logger.error(f"Database open failed for {DB_PATH} (non-corruption error): {e}")
                raise
            logger.error(f"Database at {DB_PATH} appears corrupted ({e}); rebuilding fresh cache DB")
            if not _backup_corrupt_db(DB_PATH):
                logger.error(
                    f"Could not move all corrupted SQLite files for {DB_PATH} (file locked?); refusing to open stale WAL."
                )
                raise
            conn = _open_and_migrate(DB_PATH)
        now_mono = time.monotonic()
        _last_prune_mono = now_mono
        _writes_since_prune = 0
        _last_ckpt_mono = now_mono
        _writes_since_ckpt = 0
        _overrides_cache = None
        _opened_db_path = resolved_path
        with _bw_lock:
            _bw_db_cache.clear()
            if db_path_changed:
                _pending_bw_bytes.clear()
            _last_bw_flush_mono = now_mono
        logger.info(f"Persistent cache initialized at {DB_PATH} (fts5={_fts_enabled})")


def close():
    global conn, _norm_conn_ref, _norm_conn_gen, _conn_seq, _fts_enabled, _overrides_cache
    with _db_lock:
        if conn is not None:
            try:
                _flush_bandwidth_locked()
            except Exception:
                pass
            try:
                conn.commit()
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except Exception:
                _safe_rollback_locked(conn)
            try:
                conn.close()
            except Exception:
                pass
            conn = None
            _conn_seq += 1
            _norm_conn_ref = None
            _norm_conn_gen = -1
            _fts_enabled = False
            _overrides_cache = None
        with _bw_lock:
            _bw_db_cache.clear()


def _maybe_prune_locked(now_wall: float, force: bool = False):
    global _last_prune_mono, _writes_since_prune
    mono = time.monotonic()
    _writes_since_prune += 1
    if not force and _writes_since_prune < _PRUNE_EVERY_WRITES and (mono - _last_prune_mono) < _PRUNE_INTERVAL_S:
        return
    _last_prune_mono = mono
    _writes_since_prune = 0
    conn.execute("DELETE FROM kv_cache WHERE expires > 0 AND expires < ?", (now_wall,))
    max_entries = _max_cache_entries()
    row = conn.execute(
        "SELECT COUNT(*) FROM kv_cache WHERE ns NOT IN ('wizard_session', 'upload_session')"
    ).fetchone()
    count = int(row[0] or 0) if row else 0
    if count > max_entries:
        excess = count - max_entries
        conn.execute(
            "DELETE FROM kv_cache WHERE rowid IN ("
            "SELECT rowid FROM kv_cache WHERE ns NOT IN ('wizard_session', 'upload_session') "
            "ORDER BY expires ASC LIMIT ?"
            ")",
            (excess,),
        )


def _maybe_wal_checkpoint_locked():
    """Run a periodic non-blocking PASSIVE WAL checkpoint outside active transactions."""
    global _last_ckpt_mono, _writes_since_ckpt
    if conn is None or conn.in_transaction:
        return
    mono = time.monotonic()
    _writes_since_ckpt += 1
    if _writes_since_ckpt < _CKPT_EVERY_WRITES and (mono - _last_ckpt_mono) < _CKPT_INTERVAL_S:
        return
    _last_ckpt_mono = mono
    _writes_since_ckpt = 0
    try:
        conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
    except Exception as e:
        logger.debug(f"Passive WAL checkpoint skipped: {e}")


def cache_get(ns: str, key: str):
    if conn is None:
        return None
    try:
        with _db_lock:
            row = conn.execute(
                "SELECT value, expires FROM kv_cache WHERE ns=? AND key=?", (ns, key)
            ).fetchone()
        if not row:
            return None
        value, expires = row
        if expires and time.time() > expires:
            return None
        return json.loads(value)
    except Exception as e:
        logger.debug(f"cache_get failed for {ns}:{key}: {e}")
        return None


def cache_set(ns: str, key: str, value, ttl: int = 1800):
    if conn is None:
        return
    try:
        payload = json.dumps(value, ensure_ascii=False)
        now_wall = time.time()
        safe_ttl = max(1, int(ttl if ttl is not None else 1800))
    except Exception as e:
        logger.debug(f"cache_set encode failed for {ns}:{key}: {e}")
        return
    with _db_lock:
        try:
            conn.execute(
                "INSERT OR REPLACE INTO kv_cache (ns, key, value, expires) VALUES (?, ?, ?, ?)",
                (ns, key, payload, now_wall + safe_ttl),
            )
            _maybe_prune_locked(now_wall)
            conn.commit()
            _maybe_wal_checkpoint_locked()
        except Exception as e:
            _safe_rollback_locked()
            logger.debug(f"cache_set failed for {ns}:{key}: {e}")


def cache_delete(ns: str, key: str) -> None:
    if conn is None:
        return
    with _db_lock:
        try:
            conn.execute("DELETE FROM kv_cache WHERE ns=? AND key=?", (ns, key))
            conn.commit()
        except Exception as e:
            _safe_rollback_locked()
            logger.debug(f"cache_delete failed for {ns}:{key}: {e}")


def negative_cache_set(ns: str, key: str, ttl: int = 300) -> None:
    """Record a negative (missing/404/empty) lookup so callers skip re-fetching until TTL expires."""
    cache_set(f"neg:{ns}", key, True, ttl=max(1, int(ttl if ttl is not None else 300)))


def negative_cache_get(ns: str, key: str) -> bool:
    return bool(cache_get(f"neg:{ns}", key))


def negative_cache_delete(ns: str, key: str) -> None:
    cache_delete(f"neg:{ns}", key)


def search_cache_get(key: str):
    return cache_get("search", key)


def search_cache_set(key: str, msg_dicts: list, ttl: int):
    cache_set("search", key, msg_dicts, ttl)


def message_cache_get(chat_id, message_id):
    d = cache_get("msg", f"{chat_id}:{message_id}")
    return dict_to_msg(d) if d else None


def message_cache_set(msg) -> None:
    try:
        d = msg_to_dict(msg)
        cache_set("msg", f"{d['chat_id']}:{d['msg_id']}", d, ttl=86400)
    except Exception as e:
        logger.debug(f"message_cache_set failed: {e}")


def message_cache_set_many(msgs: list, ttl: int = 86400) -> int:
    """Persist multiple cached message metadata blobs in a single transaction."""
    if conn is None or not msgs:
        return 0
    now_wall = time.time()
    safe_ttl = max(1, int(ttl if ttl is not None else 86400))
    expires = now_wall + safe_ttl
    rows = []
    for msg in msgs:
        try:
            d = msg if isinstance(msg, dict) else msg_to_dict(msg)
            payload = json.dumps(d, ensure_ascii=False)
            rows.append(("msg", f"{d['chat_id']}:{d['msg_id']}", payload, expires))
        except Exception:
            continue
    if not rows:
        return 0
    with _db_lock:
        try:
            conn.executemany(
                "INSERT OR REPLACE INTO kv_cache (ns, key, value, expires) VALUES (?, ?, ?, ?)",
                rows,
            )
            _maybe_prune_locked(now_wall)
            conn.commit()
            _maybe_wal_checkpoint_locked()
            return len(rows)
        except Exception as e:
            _safe_rollback_locked()
            logger.debug(f"message_cache_set_many failed: {e}")
            return 0


def clear_search_cache() -> None:
    if conn is None:
        return
    with _db_lock:
        try:
            conn.execute("DELETE FROM kv_cache WHERE ns IN ('search', 'neg:search')")
            conn.commit()
        except Exception as e:
            _safe_rollback_locked()
            logger.debug(f"clear_search_cache failed: {e}")


def clear_search_caches_only() -> int:
    """Clear only search and negative-lookup caches, preserving history, overrides, and index."""
    if conn is None:
        return 0
    with _db_lock:
        try:
            cur = conn.execute(
                "DELETE FROM kv_cache WHERE ns IN ('search', 'neg:search', 'neg:tg_search', 'neg:msg')"
            )
            deleted = max(0, int(cur.rowcount or 0))
            conn.commit()
            return deleted
        except Exception as e:
            _safe_rollback_locked()
            logger.debug(f"clear_search_caches_only failed: {e}")
            return 0


def clear_channel_messages_and_fts() -> int:
    """Atomically clear channel_messages, channel_messages_fts, and channel_cursors."""
    if conn is None:
        return 0
    with _db_lock:
        try:
            cur = conn.execute("DELETE FROM channel_messages")
            deleted = max(0, int(cur.rowcount or 0))
            if _fts_enabled:
                conn.execute("DELETE FROM channel_messages_fts")
            else:
                has_fts = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='channel_messages_fts'"
                ).fetchone()
                if has_fts is not None:
                    conn.execute("DELETE FROM channel_messages_fts")
            conn.execute("DELETE FROM channel_cursors")
            conn.commit()
            _maybe_wal_checkpoint_locked()
            return deleted
        except Exception as e:
            _safe_rollback_locked()
            logger.debug(f"clear_channel_messages_and_fts failed: {e}")
            return 0


def _cursor_touch_locked(
    chat_id_str: str,
    last_msg_id: Optional[int] = None,
    last_event_at: Optional[float] = None,
    last_sync_at: Optional[float] = None,
    added_count: Optional[int] = None,
) -> None:
    prev = conn.execute(
        "SELECT last_msg_id, last_event_at, last_sync_at, indexed_count, "
        "COALESCE(oldest_msg_id, 0), COALESCE(backfill_done, 0) "
        "FROM channel_cursors WHERE chat_id=?",
        (chat_id_str,),
    ).fetchone()
    if prev is not None and added_count is not None:
        indexed_count = max(0, int(prev[3] or 0) + int(added_count))
        db_max_id = 0
    else:
        cnt_row = conn.execute(
            "SELECT COUNT(*), COALESCE(MAX(msg_id), 0) FROM channel_messages WHERE chat_id=?",
            (chat_id_str,),
        ).fetchone()
        indexed_count = int(cnt_row[0] or 0) if cnt_row else 0
        db_max_id = int(cnt_row[1] or 0) if cnt_row else 0

    prev_msg = int(prev[0] or 0) if prev else 0
    prev_ev = float(prev[1] or 0.0) if prev else 0.0
    prev_sy = float(prev[2] or 0.0) if prev else 0.0
    prev_oldest = int(prev[4] or 0) if prev else 0
    prev_done = int(prev[5] or 0) if prev else 0

    new_msg = max(prev_msg, db_max_id)
    if last_msg_id is not None:
        try:
            new_msg = max(new_msg, int(last_msg_id))
        except (TypeError, ValueError):
            pass
    new_ev = prev_ev
    if last_event_at is not None:
        try:
            new_ev = max(new_ev, float(last_event_at))
        except (TypeError, ValueError):
            pass
    new_sy = prev_sy
    if last_sync_at is not None:
        try:
            new_sy = max(new_sy, float(last_sync_at))
        except (TypeError, ValueError):
            pass

    conn.execute(
        "INSERT OR REPLACE INTO channel_cursors "
        "(chat_id, last_msg_id, last_event_at, last_sync_at, indexed_count, oldest_msg_id, backfill_done) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (chat_id_str, new_msg, new_ev, new_sy, indexed_count, prev_oldest, prev_done),
    )


def channel_cursor_update(
    chat_id,
    last_msg_id: Optional[int] = None,
    last_event_at: Optional[float] = None,
    last_sync_at: Optional[float] = None,
) -> None:
    if conn is None or chat_id is None:
        return
    with _db_lock:
        try:
            _cursor_touch_locked(
                str(chat_id),
                last_msg_id=last_msg_id,
                last_event_at=last_event_at,
                last_sync_at=last_sync_at,
                added_count=0,
            )
            conn.commit()
        except Exception as e:
            _safe_rollback_locked()
            logger.debug(f"channel_cursor_update failed: {e}")


def channel_get_min_id(chat_id) -> int:
    if conn is None or chat_id is None:
        return 0
    try:
        with _db_lock:
            row = conn.execute(
                "SELECT COALESCE(MIN(msg_id), 0) FROM channel_messages WHERE chat_id=?",
                (str(chat_id),),
            ).fetchone()
            return int(row[0] or 0) if row else 0
    except Exception as e:
        logger.debug(f"channel_get_min_id failed: {e}")
        return 0


def channel_cursor_get_backfill(chat_id) -> dict:
    if conn is None or chat_id is None:
        return {"oldest_msg_id": 0, "backfill_done": False}
    try:
        with _db_lock:
            row = conn.execute(
                "SELECT COALESCE(oldest_msg_id, 0), COALESCE(backfill_done, 0) "
                "FROM channel_cursors WHERE chat_id=?",
                (str(chat_id),),
            ).fetchone()
        if not row:
            return {"oldest_msg_id": 0, "backfill_done": False}
        return {"oldest_msg_id": int(row[0] or 0), "backfill_done": bool(row[1])}
    except Exception as e:
        logger.debug(f"channel_cursor_get_backfill failed: {e}")
        return {"oldest_msg_id": 0, "backfill_done": False}


def channel_cursor_update_backfill(
    chat_id,
    oldest_msg_id: Optional[int] = None,
    backfill_done: Optional[bool] = None,
) -> None:
    if conn is None or chat_id is None:
        return
    chat_id_str = str(chat_id)
    with _db_lock:
        try:
            _cursor_touch_locked(chat_id_str, added_count=0)
            row = conn.execute(
                "SELECT COALESCE(oldest_msg_id, 0), COALESCE(backfill_done, 0) "
                "FROM channel_cursors WHERE chat_id=?",
                (chat_id_str,),
            ).fetchone()
            cur_oldest = int(row[0] or 0) if row else 0
            cur_done = int(row[1] or 0) if row else 0
            new_oldest = cur_oldest
            if oldest_msg_id is not None:
                try:
                    cand = max(0, int(oldest_msg_id))
                    if cand > 0:
                        new_oldest = cand if cur_oldest <= 0 else min(cur_oldest, cand)
                except (TypeError, ValueError):
                    pass
            new_done = cur_done if backfill_done is None else (1 if backfill_done else 0)
            conn.execute(
                "UPDATE channel_cursors SET oldest_msg_id=?, backfill_done=? WHERE chat_id=?",
                (new_oldest, new_done, chat_id_str),
            )
            conn.commit()
        except Exception as e:
            _safe_rollback_locked()
            logger.debug(f"channel_cursor_update_backfill failed: {e}")


def channel_cursors_get() -> List[dict]:
    if conn is None:
        return []
    try:
        with _db_lock:
            rows = conn.execute(
                "SELECT chat_id, last_msg_id, last_event_at, last_sync_at, indexed_count, "
                "COALESCE(oldest_msg_id, 0), COALESCE(backfill_done, 0) "
                "FROM channel_cursors ORDER BY chat_id ASC"
            ).fetchall()
        return [
            {
                "chat_id": _coerce_chat_id(r[0]),
                "last_msg_id": int(r[1] or 0),
                "last_event_at": float(r[2] or 0.0),
                "last_sync_at": float(r[3] or 0.0),
                "indexed_count": int(r[4] or 0),
                "oldest_msg_id": int(r[5] or 0),
                "backfill_done": bool(r[6]),
            }
            for r in rows
        ]
    except Exception as e:
        logger.debug(f"channel_cursors_get failed: {e}")
        return []


def channel_upsert_messages(messages: list) -> int:
    """Persist new or changed channel media messages and invalidate search cache only if changed."""
    if conn is None or not messages:
        return 0
    rows_by_pk = {}
    for msg in messages:
        try:
            d = msg if isinstance(msg, dict) else msg_to_dict(msg)
            if not d.get("kind"):
                continue
            pk = (str(d["chat_id"]), int(d["msg_id"]))
            rows_by_pk[pk] = (
                pk[0],
                pk[1],
                d.get("kind"),
                d.get("file_name"),
                int(d.get("file_size") or 0),
                d.get("mime_type"),
                d.get("caption") or "",
                float(d.get("date") or 0.0),
                str(d.get("file_unique_id") or ""),
            )
        except Exception:
            continue
    if not rows_by_pk:
        return 0
    changed = []
    old_rowids = []
    affected_max_ids = {}
    added_by_chat = {}
    with _db_lock:
        try:
            for pk, row in rows_by_pk.items():
                cur = conn.execute(
                    "SELECT rowid, kind, file_name, file_size, mime_type, caption, date, COALESCE(file_unique_id, '') "
                    "FROM channel_messages WHERE chat_id=? AND msg_id=?",
                    pk,
                ).fetchone()
                if cur is None or cur[1:] != row[2:]:
                    changed.append(row)
                    if cur is not None:
                        old_rowids.append(cur[0])
                    else:
                        added_by_chat[pk[0]] = added_by_chat.get(pk[0], 0) + 1
                    prev_max = affected_max_ids.get(pk[0], 0)
                    if pk[1] > prev_max:
                        affected_max_ids[pk[0]] = pk[1]
            if not changed:
                return 0
            if _fts_enabled and old_rowids:
                _fts_delete_rowids_locked(conn, old_rowids)
            fts_rows = []
            for row in changed:
                cur_ins = conn.execute(
                    "INSERT OR REPLACE INTO channel_messages "
                    "(chat_id, msg_id, kind, file_name, file_size, mime_type, caption, date, file_unique_id) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    row,
                )
                if _fts_enabled:
                    fts_rows.append((cur_ins.lastrowid, row[0], row[1], _fts_row_text(row[3], row[6])))
            if _fts_enabled and fts_rows:
                _fts_insert_rows_locked(conn, fts_rows)
            for cid_str, max_mid in affected_max_ids.items():
                _cursor_touch_locked(
                    cid_str,
                    last_msg_id=max_mid,
                    added_count=added_by_chat.get(cid_str, 0),
                )
            conn.execute("DELETE FROM kv_cache WHERE ns IN ('search', 'neg:search')")
            conn.commit()
            _maybe_wal_checkpoint_locked()
            return len(changed)
        except Exception as e:
            _safe_rollback_locked()
            logger.debug(f"channel_upsert_messages failed: {e}")
            return 0


def channel_delete_messages(chat_id, msg_ids: list) -> int:
    if conn is None or not msg_ids:
        return 0
    try:
        cid_str = str(chat_id)
        params = [(cid_str, int(mid)) for mid in msg_ids]
    except Exception as e:
        logger.debug(f"channel_delete_messages bad input: {e}")
        return 0
    with _db_lock:
        try:
            old_rowids = []
            if _fts_enabled:
                for pk in params:
                    r = conn.execute(
                        "SELECT rowid FROM channel_messages WHERE chat_id=? AND msg_id=?", pk
                    ).fetchone()
                    if r is not None:
                        old_rowids.append(r[0])
            cur = conn.executemany(
                "DELETE FROM channel_messages WHERE chat_id=? AND msg_id=?",
                params,
            )
            deleted = max(0, int(cur.rowcount or 0))
            if _fts_enabled and old_rowids:
                _fts_delete_rowids_locked(conn, old_rowids)
            if deleted > 0:
                _cursor_touch_locked(cid_str)
                conn.execute("DELETE FROM kv_cache WHERE ns IN ('search', 'neg:search')")
            conn.commit()
            if deleted > 0:
                _maybe_wal_checkpoint_locked()
            return deleted
        except Exception as e:
            _safe_rollback_locked()
            logger.debug(f"channel_delete_messages failed: {e}")
            return 0


def channel_get_max_id(chat_id) -> int:
    if conn is None:
        return 0
    try:
        with _db_lock:
            row = conn.execute(
                "SELECT MAX(msg_id) FROM channel_messages WHERE chat_id=?",
                (str(chat_id),),
            ).fetchone()
        return int(row[0] or 0) if row else 0
    except Exception:
        return 0


def channel_count(chat_id=None) -> int:
    if conn is None:
        return 0
    try:
        with _db_lock:
            if chat_id is None:
                row = conn.execute("SELECT COUNT(*) FROM channel_messages").fetchone()
            else:
                row = conn.execute(
                    "SELECT COUNT(*) FROM channel_messages WHERE chat_id=?",
                    (str(chat_id),),
                ).fetchone()
        return int(row[0] or 0) if row else 0
    except Exception:
        return 0


def _coerce_chat_id(cid_str: str):
    if cid_str.startswith("-") or cid_str.isdigit():
        try:
            return int(cid_str)
        except ValueError:
            pass
    return cid_str


def _escape_like(s: str) -> str:
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _damerau_levenshtein_le(a: str, b: str, max_dist: int) -> bool:
    """Return True if optimal string alignment distance between a and b is <= max_dist."""
    if a == b:
        return True
    la, lb = len(a), len(b)
    if abs(la - lb) > max_dist:
        return False
    prev2 = None
    prev = list(range(lb + 1))
    for i in range(1, la + 1):
        ca = a[i - 1]
        cur = [i] + [0] * lb
        row_min = i
        for j in range(1, lb + 1):
            cb = b[j - 1]
            cost = 0 if ca == cb else 1
            val = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost)
            if i > 1 and j > 1 and ca == b[j - 2] and a[i - 2] == cb:
                val = min(val, prev2[j - 2] + 1)
            cur[j] = val
            if val < row_min:
                row_min = val
        if row_min > max_dist:
            return False
        prev2 = prev
        prev = cur
    return prev[lb] <= max_dist


def _token_typo_match(qt: str, hay_tokens: list) -> bool:
    if any(qt in ht for ht in hay_tokens):
        return True
    ql = len(qt)
    if ql < 4:
        return False
    max_dist = 1 if ql <= 7 else 2
    for ht in hay_tokens:
        if abs(len(ht) - ql) > max_dist:
            continue
        if ql == 4 and ht:
            if qt[0] != ht[0] and not (len(ht) >= 2 and qt[0] == ht[1] and qt[1] == ht[0]):
                continue
        if _damerau_levenshtein_le(qt, ht, max_dist):
            return True
    return False


def _row_to_msg_dict(r) -> dict:
    return {
        "chat_id": _coerce_chat_id(r[0]),
        "msg_id": r[1],
        "kind": r[2],
        "file_name": r[3],
        "file_size": r[4],
        "mime_type": r[5],
        "caption": r[6],
        "date": r[7],
        "file_unique_id": (r[8] or "") if len(r) > 8 else "",
    }


def _row_to_cached_msg(r) -> CachedMessage:
    return dict_to_msg(_row_to_msg_dict(r))


def _build_fts_prefix_query(tokens: list) -> str:
    parts = []
    for tok in tokens:
        safe = tok.replace('"', '""').strip()
        if safe:
            parts.append(f'"{safe}"*')
    return " ".join(parts)


def channel_query_messages(chat_ids: list, query: str = "", limit: int = 150) -> list:
    """
    Search the local channel_messages index using SQLite FTS5 prefix/token matching
    (falling back gracefully to bounded norm_text LIKE and conservative typo matching),
    preserving accent/apostrophe folding and split-part sibling grouping.
    """
    if conn is None or not chat_ids:
        return []
    safe_limit = max(1, min(int(limit or 150), 1000))
    str_ids = [str(c) for c in chat_ids]
    placeholders = ",".join("?" for _ in str_ids)
    raw_query = "" if query is None else str(query).strip()
    q_tokens = [t for t in _norm_text_py(raw_query).split() if t]
    if raw_query and not q_tokens:
        return []
    norm_expr = "norm_text(COALESCE(file_name,'') || ' ' || COALESCE(caption,''))"

    rows = []
    try:
        with _db_lock:
            _ensure_norm_func(conn)
            fts_ran_ok = False
            if q_tokens:
                if _fts_enabled:
                    fts_q = _build_fts_prefix_query(q_tokens)
                    if fts_q:
                        try:
                            rows = conn.execute(
                                f"SELECT m.chat_id, m.msg_id, m.kind, m.file_name, m.file_size, "
                                f"m.mime_type, m.caption, m.date, COALESCE(m.file_unique_id, '') "
                                f"FROM channel_messages_fts "
                                f"JOIN channel_messages m "
                                f"ON m.chat_id = channel_messages_fts.chat_id "
                                f"AND m.msg_id = channel_messages_fts.msg_id "
                                f"WHERE channel_messages_fts MATCH ? AND m.chat_id IN ({placeholders}) "
                                f"ORDER BY m.date DESC, m.msg_id DESC LIMIT ?",
                                [fts_q] + list(str_ids) + [2000],
                            ).fetchall()
                            fts_ran_ok = True
                        except sqlite3.OperationalError as fts_err:
                            logger.debug(f"FTS5 query fallback to LIKE: {fts_err}")
                            rows = []
                if not fts_ran_ok and not rows:
                    like_clauses = [f"{norm_expr} LIKE ? ESCAPE '\\'" for _ in q_tokens]
                    params = (
                        list(str_ids)
                        + [_LIKE_FALLBACK_SCAN_LIMIT]
                        + [f"%{_escape_like(tok)}%" for tok in q_tokens]
                        + [2000]
                    )
                    rows = conn.execute(
                        f"SELECT chat_id, msg_id, kind, file_name, file_size, mime_type, caption, date, "
                        f"COALESCE(file_unique_id, '') "
                        f"FROM ("
                        f"  SELECT chat_id, msg_id, kind, file_name, file_size, mime_type, caption, date, file_unique_id "
                        f"  FROM channel_messages WHERE chat_id IN ({placeholders}) "
                        f"  ORDER BY date DESC, msg_id DESC LIMIT ?"
                        f") WHERE {' AND '.join(like_clauses)} "
                        f"ORDER BY date DESC, msg_id DESC LIMIT ?",
                        params,
                    ).fetchall()
            else:
                rows = conn.execute(
                    f"SELECT chat_id, msg_id, kind, file_name, file_size, mime_type, caption, date, "
                    f"COALESCE(file_unique_id, '') "
                    f"FROM channel_messages WHERE chat_id IN ({placeholders}) "
                    f"ORDER BY date DESC, msg_id DESC LIMIT ?",
                    list(str_ids) + [safe_limit],
                ).fetchall()
    except Exception as e:
        logger.debug(f"channel_query_messages failed: {e}")
        return []

    candidates = [_row_to_cached_msg(r) for r in rows]
    if q_tokens:
        matched = []
        for m in candidates:
            media_obj = getattr(m, "video", None) or getattr(m, "document", None) or getattr(m, "audio", None)
            raw_fn = getattr(media_obj, "file_name", "") or "" if media_obj else ""
            hay = _norm_text_py(f"{raw_fn} {get_message_filename(m)} {m.caption or ''}")
            if all(tok in hay for tok in q_tokens):
                matched.append(m)
        if not matched and any(len(tok) >= 4 for tok in q_tokens):
            try:
                with _db_lock:
                    typo_rows = conn.execute(
                        f"SELECT chat_id, msg_id, kind, file_name, file_size, mime_type, caption, date, "
                        f"COALESCE(file_unique_id, '') "
                        f"FROM channel_messages WHERE chat_id IN ({placeholders}) "
                        f"ORDER BY date DESC, msg_id DESC LIMIT 1000",
                        list(str_ids),
                    ).fetchall()
            except Exception as e:
                logger.debug(f"channel_query_messages typo fallback failed: {e}")
                typo_rows = []
            for r in typo_rows:
                m = _row_to_cached_msg(r)
                hay_tokens = _norm_text_py(f"{get_message_filename(m)} {m.caption or ''}").split()
                if hay_tokens and all(_token_typo_match(qt, hay_tokens) for qt in q_tokens):
                    matched.append(m)
                    if len(matched) >= safe_limit:
                        break
        matched = matched[:safe_limit]
    else:
        matched = candidates[:safe_limit]

    # Attach any split-part siblings via bounded targeted SQL lookup
    kept_keys = {(str(m.chat.id), m.id) for m in matched}
    active_bases = set()
    base_tokens_by_chat = {}
    for m in matched:
        base, part = parse_split_info(get_message_filename(m))
        if base and part is not None:
            cid_str = str(m.chat.id)
            active_bases.add((cid_str, base.lower()))
            toks = [t for t in _normalize_search_text(base).split() if len(t) >= 2]
            if toks:
                base_tokens_by_chat.setdefault(cid_str, set()).add(tuple(toks[:3]))

    if active_bases and base_tokens_by_chat:
        sibling_rows = []
        try:
            with _db_lock:
                _ensure_norm_func(conn)
                for cid_str, tok_sets in base_tokens_by_chat.items():
                    for toks in list(tok_sets)[:25]:
                        clauses = [f"{norm_expr} LIKE ? ESCAPE '\\'" for _ in toks]
                        params = (
                            [cid_str, _LIKE_FALLBACK_SCAN_LIMIT]
                            + [f"%{_escape_like(t)}%" for t in toks]
                            + [200]
                        )
                        sibling_rows.extend(
                            conn.execute(
                                f"SELECT chat_id, msg_id, kind, file_name, file_size, mime_type, caption, date, "
                                f"COALESCE(file_unique_id, '') "
                                f"FROM ("
                                f"  SELECT chat_id, msg_id, kind, file_name, file_size, mime_type, caption, date, file_unique_id "
                                f"  FROM channel_messages WHERE chat_id=? "
                                f"  ORDER BY date DESC, msg_id DESC LIMIT ?"
                                f") WHERE {' AND '.join(clauses)} "
                                f"ORDER BY date DESC, msg_id DESC LIMIT ?",
                                params,
                            ).fetchall()
                        )
        except Exception as e:
            logger.debug(f"channel_query_messages sibling lookup failed: {e}")

        for r in sibling_rows:
            m = _row_to_cached_msg(r)
            key = (str(m.chat.id), m.id)
            if key in kept_keys:
                continue
            base, part = parse_split_info(get_message_filename(m))
            if base and part is not None and (str(m.chat.id), base.lower()) in active_bases:
                matched.append(m)
                kept_keys.add(key)

    return matched


def channel_recent_messages(limit: int = 50, offset: int = 0, chat_id=None) -> List[dict]:
    """Return recently indexed channel messages as dicts sorted by (date DESC, msg_id DESC)."""
    if conn is None:
        return []
    try:
        safe_limit = 50 if limit is None else int(limit)
    except (TypeError, ValueError):
        safe_limit = 50
    if safe_limit <= 0:
        return []
    safe_limit = min(safe_limit, 500)
    try:
        safe_offset = max(0, int(offset or 0))
    except (TypeError, ValueError):
        safe_offset = 0
    try:
        with _db_lock:
            if chat_id is None:
                rows = conn.execute(
                    "SELECT chat_id, msg_id, kind, file_name, file_size, mime_type, caption, date, "
                    "COALESCE(file_unique_id, '') "
                    "FROM channel_messages ORDER BY date DESC, msg_id DESC LIMIT ? OFFSET ?",
                    (safe_limit, safe_offset),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT chat_id, msg_id, kind, file_name, file_size, mime_type, caption, date, "
                    "COALESCE(file_unique_id, '') "
                    "FROM channel_messages WHERE chat_id=? "
                    "ORDER BY date DESC, msg_id DESC LIMIT ? OFFSET ?",
                    (str(chat_id), safe_limit, safe_offset),
                ).fetchall()
        return [_row_to_msg_dict(r) for r in rows]
    except Exception as e:
        logger.debug(f"channel_recent_messages failed: {e}")
        return []


def channel_find_companion_subtitles(base_name: str, chat_id=None, limit: int = 20) -> List[dict]:
    """Find indexed .srt/.vtt companion subtitle messages sharing the normalized base name (0 RPCs)."""
    if conn is None or not base_name:
        return []
    try:
        safe_limit = 20 if limit is None else int(limit)
    except (TypeError, ValueError):
        safe_limit = 20
    if safe_limit <= 0:
        return []
    safe_limit = min(safe_limit, 100)

    raw_base = str(base_name).strip()
    exact_base = _SUB_EXT_RE.sub("", _VIDEO_EXT_RE.sub("", raw_base)).strip()
    exact_norm = _norm_text_py(exact_base)
    sp_base, sp_part = parse_split_info(raw_base)
    split_norm = ""
    if sp_base and sp_part is not None:
        split_clean = _SUB_EXT_RE.sub("", _VIDEO_EXT_RE.sub("", sp_base)).strip()
        cand_norm = _norm_text_py(split_clean)
        if cand_norm and cand_norm != exact_norm:
            split_norm = cand_norm
    if not exact_norm and not split_norm:
        return []

    query_basis = split_norm or exact_norm
    tokens = [t for t in query_basis.split() if len(t) >= 2][:3]
    if not tokens:
        tokens = query_basis.split()[:3]

    try:
        with _db_lock:
            _ensure_norm_func(conn)
            where_parts = [
                "(LOWER(COALESCE(file_name,'')) LIKE '%.srt' "
                "OR LOWER(COALESCE(file_name,'')) LIKE '%.vtt' "
                "OR LOWER(COALESCE(file_name,'')) LIKE '%.ass' "
                "OR LOWER(COALESCE(file_name,'')) LIKE '%.ssa' "
                "OR LOWER(COALESCE(file_name,'')) LIKE '%.sub')"
            ]
            params = []
            if chat_id is not None:
                where_parts.append("chat_id=?")
                params.append(str(chat_id))
            # Include episode token if present so Season 1 subs aren't dropped by LIMIT 200 on large series
            se_tok_m = re.search(r"\b(s\d{1,2}\s*e\d{1,3})\b", query_basis, re.IGNORECASE)
            se_tok = re.sub(r"\s+", "", se_tok_m.group(1).lower()) if se_tok_m else ""
            for tok in tokens:
                if se_tok and tok == se_tok:
                    where_parts.append("REPLACE(norm_text(COALESCE(file_name,'')), ' ', '') LIKE ? ESCAPE '\\'")
                else:
                    where_parts.append("norm_text(COALESCE(file_name,'')) LIKE ? ESCAPE '\\'")
                params.append(f"%{_escape_like(tok)}%")
            if se_tok and se_tok not in tokens:
                where_parts.append("REPLACE(norm_text(COALESCE(file_name,'')), ' ', '') LIKE ? ESCAPE '\\'")
                params.append(f"%{_escape_like(se_tok)}%")
            params.append(200)
            rows = conn.execute(
                f"SELECT chat_id, msg_id, kind, file_name, file_size, mime_type, caption, date, "
                f"COALESCE(file_unique_id, '') "
                f"FROM channel_messages WHERE {' AND '.join(where_parts)} "
                f"ORDER BY date DESC, msg_id DESC LIMIT ?",
                params,
            ).fetchall()
    except Exception as e:
        logger.debug(f"channel_find_companion_subtitles failed: {e}")
        return []

    _se_space_re = re.compile(r"\b(s\d{1,2})\s+(e\d{1,3})\b")
    exact_cmp = _se_space_re.sub(r"\1\2", exact_norm)
    split_cmp = _se_space_re.sub(r"\1\2", split_norm)

    exact_matches = []
    base_matches = []
    for r in rows:
        fname = (r[3] or "").strip()
        if not fname.lower().endswith((".srt", ".vtt", ".ass", ".ssa", ".sub")):
            continue
        stem = _SUB_EXT_RE.sub("", fname)
        if len(stem) > 160:
            stem_clean = (stem[:-160] + _COMPANION_SUB_TAG_RE.sub("", stem[-160:])).strip(" ._-")
        else:
            stem_clean = _COMPANION_SUB_TAG_RE.sub("", stem).strip(" ._-")
        sub_cmp = _se_space_re.sub(r"\1\2", _norm_text_py(stem_clean))
        if exact_cmp and sub_cmp == exact_cmp:
            exact_matches.append(_row_to_msg_dict(r))
        elif split_cmp and sub_cmp == split_cmp:
            base_matches.append(_row_to_msg_dict(r))
        else:
            sb, sp = parse_split_info(stem_clean)
            if sb and sp is not None and exact_cmp:
                sb_cmp = _se_space_re.sub(r"\1\2", _norm_text_py(_VIDEO_EXT_RE.sub("", sb)))
                if sb_cmp == exact_cmp:
                    base_matches.append(_row_to_msg_dict(r))
    return (exact_matches + base_matches)[:safe_limit]


_OVERRIDE_SELECT_COLS = (
    "match_key, title, imdb_id, year, media_type, notes, updated_at, "
    "poster_url, description, episode_map, anime_id"
)


def _validate_poster_url(raw) -> str:
    """Validate an optional HTTPS-only poster URL (max 500 chars, no control chars or whitespace)."""
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise ValueError("poster_url must be a string")
    s = raw.strip()
    if not s:
        return ""
    if len(s) > 500:
        raise ValueError("poster_url must be at most 500 characters")
    if _CONTROL_CHAR_RE.search(s) or any(ch.isspace() for ch in s):
        raise ValueError("poster_url must not contain control characters or whitespace")
    low = s.lower()
    if "javascript:" in low or not low.startswith("https://"):
        raise ValueError("poster_url must use https://")
    parts = urlsplit(s)
    if parts.scheme.lower() != "https" or not parts.netloc or not parts.hostname:
        raise ValueError("poster_url must include a valid HTTPS host")
    if "\\" in parts.netloc or "\\" in parts.path:
        raise ValueError("poster_url contains invalid path characters")
    return s


def validate_episode_map(raw) -> tuple:
    """Validate an episode_map (dict, JSON string, or '') and return (canonical_json_str, error_msg)."""
    if raw is None:
        return "", ""
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return "", ""
        if len(s) > 4096:
            return "", "episode_map exceeds 4096 characters"
        try:
            obj = json.loads(s)
        except Exception:
            return "", "episode_map must be valid JSON"
    elif isinstance(raw, dict):
        obj = raw
    else:
        return "", "episode_map must be a JSON object"

    if not isinstance(obj, dict):
        return "", "episode_map must be a JSON object"
    if not obj:
        return "", ""

    cleaned = {}
    for raw_k, raw_v in obj.items():
        if not isinstance(raw_k, str) or not isinstance(raw_v, str):
            return "", "episode_map keys and values must be strings"
        k = raw_k.strip()
        v = raw_v.strip()
        if not k or not v:
            return "", "episode_map keys and values must not be empty"

        m_exact = _EP_KEY_EXACT_RE.match(k)
        m_range = _EP_KEY_RANGE_RE.match(k) if not m_exact else None
        m_season = _EP_KEY_SEASON_RE.match(k) if (not m_exact and not m_range) else None

        if m_exact:
            s_num, e_num = int(m_exact.group(1)), int(m_exact.group(2))
            if s_num < 0 or e_num < 1:
                return "", f"Invalid episode_map key: {k[:40]}"
            k_canon = f"{s_num}:{e_num}"
            vm_exact = _EP_VAL_EXACT_RE.match(v)
            vm_abs = _EP_VAL_ABS_RE.match(v) if not vm_exact else None
            if vm_exact:
                ts_num, te_num = int(vm_exact.group(1)), int(vm_exact.group(2))
                if ts_num < 0 or te_num < 1:
                    return "", f"Invalid episode_map target for {k_canon}"
                v_canon = f"{ts_num}:{te_num}"
            elif vm_abs:
                abs_num = int(vm_abs.group(1))
                if abs_num < 1:
                    return "", f"Invalid absolute episode target for {k_canon}"
                v_canon = f"{abs_num}"
            else:
                return "", f"Invalid episode_map target for {k_canon}: expected 'S:E' or absolute episode"
        elif m_range:
            s_num, e1, e2 = int(m_range.group(1)), int(m_range.group(2)), int(m_range.group(3))
            if s_num < 0 or e1 < 1 or e2 < e1:
                return "", f"Invalid episode_map range key: {k[:40]}"
            span = e2 - e1
            k_canon = f"{s_num}:{e1}-{e2}"
            vm_range = _EP_VAL_RANGE_RE.match(v)
            vm_abs_range = _EP_VAL_ABS_RANGE_RE.match(v) if not vm_range else None
            if vm_range:
                ts_num, te1, te2 = int(vm_range.group(1)), int(vm_range.group(2)), int(vm_range.group(3))
                if ts_num < 0 or te1 < 1 or te2 < te1 or (te2 - te1) != span:
                    return "", f"Invalid episode_map range target for {k_canon}: span must match"
                v_canon = f"{ts_num}:{te1}-{te2}"
            elif vm_abs_range:
                a1, a2 = int(vm_abs_range.group(1)), int(vm_abs_range.group(2))
                if a1 < 1 or a2 < a1 or (a2 - a1) != span:
                    return "", f"Invalid episode_map absolute range target for {k_canon}: span must match"
                v_canon = f"{a1}-{a2}"
            else:
                return "", f"Invalid episode_map range target for {k_canon}: expected 'S:E1-E2' or 'ABS1-ABS2'"
        elif m_season:
            s_num = int(m_season.group(1))
            if s_num < 0:
                return "", f"Invalid episode_map season key: {k[:40]}"
            k_canon = f"{s_num}*"
            vm_off = _EP_VAL_OFFSET_RE.match(v)
            if not vm_off:
                return "", f"Invalid episode_map offset for {k_canon}: expected '+N', '-N', 'abs:+N', or 'abs:-N'"
            prefix = (vm_off.group(1) or "").lower()
            offset_str = vm_off.group(2)
            v_canon = f"{prefix}{offset_str}"
        else:
            return "", f"Invalid episode_map key: {k[:40]}"

        if k_canon in cleaned:
            return "", f"Duplicate episode_map key: {k_canon}"
        cleaned[k_canon] = v_canon

    canonical = json.dumps(cleaned, sort_keys=True, separators=(",", ":"))
    if len(canonical) > 4096:
        return "", "episode_map exceeds 4096 characters"
    return canonical, ""


def resolve_override_episode(override: dict, season: int, episode: int) -> dict:
    """Resolve (season, episode) against an override's episode_map (exact > range > season offset)."""
    unmapped = {
        "target_season": None,
        "target_episode": None,
        "target_abs": None,
        "mapped": False,
    }
    if not isinstance(override, dict):
        return unmapped
    if isinstance(season, bool) or isinstance(episode, bool):
        return unmapped
    try:
        s_num = int(season)
        e_num = int(episode)
    except (TypeError, ValueError):
        return unmapped
    if s_num < 0 or e_num < 1:
        return unmapped

    raw_map = override.get("episode_map")
    if not raw_map:
        return unmapped
    if isinstance(raw_map, dict):
        ep_map = raw_map
    elif isinstance(raw_map, str):
        try:
            ep_map = json.loads(raw_map)
        except Exception:
            return unmapped
        if not isinstance(ep_map, dict):
            return unmapped
    else:
        return unmapped

    # 1. Exact S:E match
    exact_val = ep_map.get(f"{s_num}:{e_num}")
    if isinstance(exact_val, str):
        v = exact_val.strip()
        vm_exact = _EP_VAL_EXACT_RE.match(v)
        if vm_exact:
            ts_num, te_num = int(vm_exact.group(1)), int(vm_exact.group(2))
            if ts_num >= 0 and te_num >= 1:
                return {"target_season": ts_num, "target_episode": te_num, "target_abs": None, "mapped": True}
        vm_abs = _EP_VAL_ABS_RE.match(v)
        if vm_abs:
            abs_num = int(vm_abs.group(1))
            if abs_num >= 1:
                return {"target_season": None, "target_episode": None, "target_abs": abs_num, "mapped": True}

    # 2. Range S:E1-E2 match (prefer narrowest matching span)
    best_range = None
    for k, raw_v in ep_map.items():
        if not isinstance(k, str) or not isinstance(raw_v, str):
            continue
        m_range = _EP_KEY_RANGE_RE.match(k.strip())
        if not m_range:
            continue
        ks, e1, e2 = int(m_range.group(1)), int(m_range.group(2)), int(m_range.group(3))
        if ks == s_num and e1 >= 1 and e1 <= e_num <= e2:
            span = e2 - e1
            if best_range is None or span < best_range[0]:
                best_range = (span, e1, raw_v.strip())
    if best_range is not None:
        _, e1, v = best_range
        delta = e_num - e1
        vm_range = _EP_VAL_RANGE_RE.match(v)
        if vm_range:
            ts_num, te1, te2 = int(vm_range.group(1)), int(vm_range.group(2)), int(vm_range.group(3))
            target_ep = te1 + delta
            if ts_num >= 0 and te1 >= 1 and te1 <= target_ep <= te2:
                return {"target_season": ts_num, "target_episode": target_ep, "target_abs": None, "mapped": True}
        vm_abs_range = _EP_VAL_ABS_RANGE_RE.match(v)
        if vm_abs_range:
            a1, a2 = int(vm_abs_range.group(1)), int(vm_abs_range.group(2))
            target_abs = a1 + delta
            if a1 >= 1 and a1 <= target_abs <= a2:
                return {"target_season": None, "target_episode": None, "target_abs": target_abs, "mapped": True}

    # 3. Season offset S* match
    season_val = ep_map.get(f"{s_num}*")
    if isinstance(season_val, str):
        vm_off = _EP_VAL_OFFSET_RE.match(season_val.strip())
        if vm_off:
            is_abs = bool(vm_off.group(1))
            offset = int(vm_off.group(2))
            target = e_num + offset
            if target >= 1:
                if is_abs:
                    return {"target_season": None, "target_episode": None, "target_abs": target, "mapped": True}
                return {"target_season": s_num, "target_episode": target, "target_abs": None, "mapped": True}

    return unmapped


def _row_to_override(r) -> dict:
    return {
        "match_key": r[0],
        "title": r[1] or "",
        "imdb_id": r[2] or "",
        "year": int(r[3]) if r[3] is not None else None,
        "media_type": r[4] or "",
        "notes": r[5] or "",
        "updated_at": float(r[6] or 0.0),
        "poster_url": (r[7] or "") if len(r) > 7 else "",
        "description": (r[8] or "") if len(r) > 8 else "",
        "episode_map": (r[9] or "") if len(r) > 9 else "",
        "anime_id": (r[10] or "") if len(r) > 10 else "",
    }


def _validate_override_fields(
    match_key: str,
    title: str = "",
    imdb_id: str = "",
    year=None,
    media_type: str = "",
    notes: str = "",
    poster_url: str = "",
    description: str = "",
    episode_map="",
    anime_id: str = "",
) -> tuple:
    norm_key = _norm_text_py(str(match_key or "").strip()[:200])
    if not norm_key:
        raise ValueError("match_key must not be empty")
    clean_title = str(title or "").strip()[:200]
    clean_imdb = str(imdb_id or "").strip().lower()
    if clean_imdb and not _IMDB_ID_RE.match(clean_imdb):
        raise ValueError("imdb_id must match tt followed by 4-12 digits")
    clean_year = None
    if year is not None and str(year).strip() != "":
        if isinstance(year, bool):
            raise ValueError("year must be an integer between 1900 and 2100")
        try:
            clean_year = int(year)
        except (TypeError, ValueError):
            raise ValueError("year must be an integer between 1900 and 2100")
        if clean_year < 1900 or clean_year > 2100:
            raise ValueError("year must be between 1900 and 2100")
    clean_type = str(media_type or "").strip().lower()
    if clean_type not in ("", "movie", "series"):
        raise ValueError("media_type must be '', 'movie', or 'series'")
    clean_notes = str(notes or "").strip()[:200]
    clean_poster = _validate_poster_url(poster_url)
    clean_desc = _DESC_CTRL_RE.sub("", str(description or "")).strip()[:1000]
    clean_ep_map, ep_err = validate_episode_map(episode_map)
    if ep_err:
        raise ValueError(ep_err)
    clean_anime_id = str(anime_id or "").strip().lower()
    if clean_anime_id and not _ANIME_ID_RE.match(clean_anime_id):
        raise ValueError("anime_id must match kitsu:<id>, anilist:<id>, or mal:<id>")
    return (
        norm_key,
        clean_title,
        clean_imdb,
        clean_year,
        clean_type,
        clean_notes,
        clean_poster,
        clean_desc,
        clean_ep_map,
        clean_anime_id,
    )


def _load_overrides_cache() -> list:
    global _overrides_cache
    if conn is None:
        return []
    cached = _overrides_cache
    if cached is not None:
        return cached
    try:
        with _db_lock:
            if _overrides_cache is None:
                rows = conn.execute(
                    f"SELECT {_OVERRIDE_SELECT_COLS} "
                    "FROM media_overrides ORDER BY LENGTH(match_key) DESC, updated_at DESC"
                ).fetchall()
                _overrides_cache = [_row_to_override(r) for r in rows]
            return _overrides_cache
    except Exception as e:
        logger.debug(f"_load_overrides_cache failed: {e}")
        return []


def override_set(
    match_key: str,
    title: str = "",
    imdb_id: str = "",
    year=None,
    media_type: str = "",
    notes: str = "",
    poster_url: str = "",
    description: str = "",
    episode_map="",
    anime_id: str = "",
) -> dict:
    """Create or update a normalized manual title/metadata override entry."""
    global _overrides_cache
    (
        norm_key,
        clean_title,
        clean_imdb,
        clean_year,
        clean_type,
        clean_notes,
        clean_poster,
        clean_desc,
        clean_ep_map,
        clean_anime_id,
    ) = _validate_override_fields(
        match_key,
        title=title,
        imdb_id=imdb_id,
        year=year,
        media_type=media_type,
        notes=notes,
        poster_url=poster_url,
        description=description,
        episode_map=episode_map,
        anime_id=anime_id,
    )
    updated_at = time.time()

    if conn is None:
        return {}
    with _db_lock:
        try:
            conn.execute(
                "INSERT OR REPLACE INTO media_overrides "
                "(match_key, title, imdb_id, year, media_type, notes, updated_at, "
                "poster_url, description, episode_map, anime_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    norm_key,
                    clean_title,
                    clean_imdb,
                    clean_year,
                    clean_type,
                    clean_notes,
                    updated_at,
                    clean_poster,
                    clean_desc,
                    clean_ep_map,
                    clean_anime_id,
                ),
            )
            conn.commit()
            _overrides_cache = None
            return {
                "match_key": norm_key,
                "title": clean_title,
                "imdb_id": clean_imdb,
                "year": clean_year,
                "media_type": clean_type,
                "notes": clean_notes,
                "updated_at": updated_at,
                "poster_url": clean_poster,
                "description": clean_desc,
                "episode_map": clean_ep_map,
                "anime_id": clean_anime_id,
            }
        except Exception as e:
            _safe_rollback_locked()
            logger.debug(f"override_set failed: {e}")
            return {}


def override_get(match_key: str) -> Optional[dict]:
    if conn is None:
        return None
    norm_key = _norm_text_py(str(match_key or "").strip()[:200])
    if not norm_key:
        return None
    try:
        with _db_lock:
            row = conn.execute(
                f"SELECT {_OVERRIDE_SELECT_COLS} FROM media_overrides WHERE match_key=?",
                (norm_key,),
            ).fetchone()
        return _row_to_override(row) if row else None
    except Exception as e:
        logger.debug(f"override_get failed: {e}")
        return None


def override_delete(match_key: str) -> bool:
    global _overrides_cache
    if conn is None:
        return False
    norm_key = _norm_text_py(str(match_key or "").strip()[:200])
    if not norm_key:
        return False
    with _db_lock:
        try:
            cur = conn.execute("DELETE FROM media_overrides WHERE match_key=?", (norm_key,))
            deleted = (cur.rowcount or 0) > 0
            conn.commit()
            if deleted:
                _overrides_cache = None
            return deleted
        except Exception as e:
            _safe_rollback_locked()
            logger.debug(f"override_delete failed: {e}")
            return False


def override_list(limit: int = 200) -> List[dict]:
    if conn is None:
        return []
    try:
        safe_limit = 200 if limit is None else int(limit)
    except (TypeError, ValueError):
        safe_limit = 200
    if safe_limit <= 0:
        return []
    safe_limit = min(safe_limit, 1000)
    try:
        with _db_lock:
            rows = conn.execute(
                f"SELECT {_OVERRIDE_SELECT_COLS} "
                "FROM media_overrides ORDER BY updated_at DESC, match_key ASC LIMIT ?",
                (safe_limit,),
            ).fetchall()
        return [_row_to_override(r) for r in rows]
    except Exception as e:
        logger.debug(f"override_list failed: {e}")
        return []


def override_match_text(text: str) -> Optional[dict]:
    """Match normalized exact or token-bounded override key against text (longest match wins)."""
    if conn is None or not text:
        return None
    norm_hay = _norm_text_py(text)
    if not norm_hay:
        return None
    padded_hay = f" {norm_hay} "
    cached = _load_overrides_cache()
    for ov in cached:
        key = ov.get("match_key") or ""
        if not key:
            continue
        if key == norm_hay or f" {key} " in padded_hay:
            return dict(ov)
    return None


def override_list_for_anime(anime_id: str) -> List[dict]:
    """Return all overrides linked to the given kitsu:/anilist:/mal: ID using _overrides_cache."""
    if conn is None or not anime_id:
        return []
    clean = str(anime_id).strip().lower()
    if not _ANIME_ID_RE.match(clean):
        return []
    cached = _load_overrides_cache()
    return [dict(ov) for ov in cached if (ov.get("anime_id") or "") == clean]


def show_map_put(chat_id, msg_ids: list, show_meta_id: str, show_name: str):
    if conn is None or not msg_ids:
        return
    try:
        params = [(str(chat_id), int(m), show_meta_id, show_name) for m in msg_ids]
    except Exception as e:
        logger.debug(f"show_map_put bad input: {e}")
        return
    with _db_lock:
        try:
            conn.executemany(
                "INSERT OR REPLACE INTO show_map (chat_id, msg_id, show_meta_id, show_name) VALUES (?, ?, ?, ?)",
                params,
            )
            conn.commit()
        except Exception as e:
            _safe_rollback_locked()
            logger.debug(f"show_map_put failed: {e}")


def show_map_put_many(items: list) -> int:
    """Persist multiple (chat_id, msg_id, show_meta_id, show_name) entries in a single transaction."""
    if conn is None or not items:
        return 0
    rows = []
    for item in items:
        try:
            if isinstance(item, dict):
                cid = item["chat_id"]
                mid = item["msg_id"]
                smeta = item.get("show_meta_id")
                sname = item.get("show_name")
            else:
                cid, mid, smeta, sname = item
            rows.append((str(cid), int(mid), str(smeta or ""), str(sname or "")))
        except Exception:
            continue
    if not rows:
        return 0
    with _db_lock:
        try:
            conn.executemany(
                "INSERT OR REPLACE INTO show_map (chat_id, msg_id, show_meta_id, show_name) VALUES (?, ?, ?, ?)",
                rows,
            )
            conn.commit()
            return len(rows)
        except Exception as e:
            _safe_rollback_locked()
            logger.debug(f"show_map_put_many failed: {e}")
            return 0


def show_map_get(chat_id, msg_id):
    if conn is None:
        return None, None
    try:
        with _db_lock:
            row = conn.execute(
                "SELECT show_meta_id, show_name FROM show_map WHERE chat_id=? AND msg_id=?",
                (str(chat_id), int(msg_id)),
            ).fetchone()
        return (row[0], row[1]) if row else (None, None)
    except Exception as e:
        logger.debug(f"show_map_get failed: {e}")
        return None, None


_MIN_START_GAP = 900
_SEEK_THRESHOLD = 4 * 1024 * 1024
_STOP_IDLE = 600
_PROBE_POS_RATIO = 0.90
_PROBE_ELAPSED_S = 5.0
_PROBE_BYTES_MIN = 2 * 1024 * 1024
_PROBE_BYTES_MAX = 16 * 1024 * 1024


def _is_tiny_transfer(total_bytes: int, bytes_sent: int) -> bool:
    if total_bytes <= 0:
        return bytes_sent <= 0
    pct_cap = min(int(total_bytes * 0.02), _PROBE_BYTES_MAX)
    if bytes_sent < pct_cap:
        return True
    if total_bytes >= 10 * 1024 * 1024 and bytes_sent < _PROBE_BYTES_MIN:
        return True
    return False


def _safe_nonneg_int(val, default: int = 0) -> int:
    if isinstance(val, bool) or val is None:
        return default
    try:
        return max(0, int(val))
    except (TypeError, ValueError):
        return default


def normalize_profile(profile: str = "") -> str:
    """Return a normalized lowercase profile slug matching ^[a-z0-9_-]{1,24}$, or '' if invalid."""
    if not isinstance(profile, str):
        return ""
    s = profile.strip().lower()
    return s if _PROFILE_RE.match(s) else ""


def record_watch(
    file_key: str,
    meta_id: str,
    display_name: str,
    total_bytes: int,
    position: int,
    kind: str = "movie",
    chat_id=None,
    msg_id=None,
    poster: str = None,
    bytes_sent: int = 0,
    profile: str = "",
) -> dict:
    """Record a byte-range playback position while filtering EOF header probes."""
    if conn is None or not file_key:
        return {"type": None}
    raw_prof = str(profile).strip() if isinstance(profile, str) else ""
    prof = normalize_profile(profile)
    if raw_prof and not prof:
        return {"type": None}
    session_key = f"p:{prof}:{file_key}" if prof else file_key
    now = time.time()
    position = _safe_nonneg_int(position, 0)
    total_bytes = _safe_nonneg_int(total_bytes, 0)
    delta_bytes = _safe_nonneg_int(bytes_sent, 0)
    event = {"type": "progress"}

    with _db_lock:
        try:
            row = conn.execute(
                "SELECT total_bytes, max_pos, last_pos, play_count, started_at, last_seen, completed, "
                "display_name, poster, seek_count, bytes_sent "
                "FROM watch_sessions WHERE file_key=?",
                (session_key,),
            ).fetchone()

            if row is None:
                is_probe = (
                    total_bytes > 0
                    and position >= total_bytes * _PROBE_POS_RATIO
                    and (delta_bytes <= 0 or _is_tiny_transfer(total_bytes, delta_bytes))
                )
                stored_pos = 0 if is_probe else position
                conn.execute(
                    "INSERT INTO watch_sessions (file_key, meta_id, display_name, poster, kind, show_meta_id, "
                    "show_name, show_poster, total_bytes, max_pos, last_pos, play_count, started_at, last_seen, "
                    "completed, seek_count, bytes_sent, profile) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (session_key, meta_id, display_name, poster, kind, None, None, None,
                     total_bytes, stored_pos, stored_pos, 1, now, now, 0, 0, delta_bytes, prof),
                )
                if is_probe:
                    event = {"type": "progress", "probe": True}
                else:
                    event = {"type": "start", "play_count": 1, "position": position}
            else:
                (
                    db_total, max_pos, last_pos, play_count, started_at, last_seen, _,
                    db_name, db_poster, db_seek_count, db_bytes_sent,
                ) = row
                eff_total = total_bytes or _safe_nonneg_int(db_total, 0)
                eff_poster = poster if poster else db_poster
                new_session = (now - (last_seen or 0)) > _MIN_START_GAP
                cur_seek_count = 0 if new_session else _safe_nonneg_int(db_seek_count, 0)
                cur_bytes_sent = delta_bytes if new_session else (_safe_nonneg_int(db_bytes_sent, 0) + delta_bytes)
                elapsed = 0.0 if new_session else max(0.0, now - float(started_at or now))

                is_near_eof = eff_total > 0 and position >= eff_total * _PROBE_POS_RATIO
                is_probe = False
                if is_near_eof and cur_seek_count == 0:
                    if new_session and (delta_bytes <= 0 or _is_tiny_transfer(eff_total, cur_bytes_sent)):
                        is_probe = True
                    elif not new_session and (
                        elapsed < _PROBE_ELAPSED_S
                        or (delta_bytes > 0 and _is_tiny_transfer(eff_total, cur_bytes_sent))
                    ):
                        is_probe = True

                name = display_name or db_name
                if is_probe:
                    conn.execute(
                        "UPDATE watch_sessions SET meta_id=?, display_name=?, poster=?, kind=?, total_bytes=?, "
                        "bytes_sent=?, profile=? WHERE file_key=?",
                        (meta_id, name, eff_poster, kind, eff_total, cur_bytes_sent, prof, session_key),
                    )
                    event = {"type": "progress", "probe": True}
                else:
                    if new_session:
                        play_count = (play_count or 0) + 1
                        started_at = now
                        # Preserve saved progress when a resume starts with a bytes=0 header read
                        if position > 0:
                            max_pos = max(max_pos or 0, position)
                        event = {"type": "start", "play_count": play_count, "position": position}
                    elif abs(position - (last_pos or 0)) > _SEEK_THRESHOLD:
                        cur_seek_count += 1
                        event = {
                            "type": "seek",
                            "play_count": play_count or 1,
                            "position": position,
                            "from_position": last_pos or 0,
                        }

                    max_pos = max(max_pos or 0, position)
                    conn.execute(
                        "UPDATE watch_sessions SET meta_id=?, display_name=?, poster=?, kind=?, total_bytes=?, "
                        "max_pos=?, last_pos=?, play_count=?, started_at=?, last_seen=?, completed=0, "
                        "seek_count=?, bytes_sent=?, profile=? WHERE file_key=?",
                        (meta_id, name, eff_poster, kind, eff_total, max_pos, position,
                         play_count or 1, started_at or now, now, cur_seek_count, cur_bytes_sent, prof, session_key),
                    )

            if kind == "series" and chat_id is not None and msg_id is not None:
                srow = conn.execute(
                    "SELECT show_meta_id, show_name FROM show_map WHERE chat_id=? AND msg_id=?",
                    (str(chat_id), int(msg_id)),
                ).fetchone()
                if srow and srow[0]:
                    conn.execute(
                        "UPDATE watch_sessions SET show_meta_id=?, show_name=?, kind='series' WHERE file_key=?",
                        (srow[0], srow[1], session_key),
                    )
            conn.commit()
        except Exception as e:
            _safe_rollback_locked()
            logger.debug(f"record_watch failed: {e}")

    return event


def finalize_stale_sessions(idle_seconds: int = _STOP_IDLE) -> list:
    """Mark idle sessions as finalized so stop/finish events are logged once."""
    if conn is None:
        return []
    now = time.time()
    finalized = []
    with _db_lock:
        try:
            rows = conn.execute(
                "SELECT file_key, display_name, show_name, total_bytes, max_pos, play_count, "
                "last_seen, completed, started_at, seek_count, bytes_sent "
                "FROM watch_sessions WHERE completed=0 AND last_seen < ?",
                (now - idle_seconds,),
            ).fetchall()
            if rows:
                conn.execute(
                    "UPDATE watch_sessions SET completed=1 WHERE completed=0 AND last_seen < ?",
                    (now - idle_seconds,),
                )
                conn.commit()
        except Exception as e:
            _safe_rollback_locked()
            logger.debug(f"finalize_stale_sessions failed: {e}")
            return []
    for r in rows:
        total = _safe_nonneg_int(r[3], 0)
        max_pos = _safe_nonneg_int(r[4], 0)
        last_seen = float(r[6] or 0.0)
        started_at = float(r[8] or 0.0)
        seek_count = _safe_nonneg_int(r[9], 0)
        bytes_sent = _safe_nonneg_int(r[10], 0)
        progress = (max_pos / total * 100) if total else 0
        is_probe_row = (
            total > 0
            and seek_count == 0
            and (last_seen - started_at) < _PROBE_ELAPSED_S
            and (bytes_sent <= 0 or _is_tiny_transfer(total, bytes_sent))
        )
        finalized.append({
            "file_key": r[0],
            "display_name": r[1],
            "show_name": r[2],
            "progress": round(progress, 1),
            "play_count": r[5] or 1,
            "last_seen": last_seen,
            "finished": bool(progress >= 92 and not is_probe_row),
        })
    return finalized


def list_profiles() -> List[str]:
    """Return sorted distinct non-empty normalized watch profile names."""
    if conn is None:
        return []
    try:
        with _db_lock:
            rows = conn.execute(
                "SELECT DISTINCT profile FROM watch_sessions "
                "WHERE profile IS NOT NULL AND profile != '' ORDER BY profile ASC"
            ).fetchall()
        return sorted({p for p in (normalize_profile(r[0]) for r in rows) if p})
    except Exception as e:
        logger.debug(f"list_profiles failed: {e}")
        return []


def get_continue_watching(kind: str = "movie", limit: int = 20, profile: str = "") -> list:
    """Return partially-watched items (0.5% - 95%), deduplicated by show/item, newest first."""
    if conn is None:
        return []
    raw_prof = str(profile).strip() if isinstance(profile, str) else ""
    prof = normalize_profile(profile)
    if raw_prof and not prof:
        return []
    if limit is None:
        safe_limit = 20
    else:
        try:
            safe_limit = int(limit)
        except (TypeError, ValueError):
            safe_limit = 20
    if safe_limit <= 0:
        return []
    safe_limit = min(safe_limit, 200)
    scan_limit = max(safe_limit * 20, 400)
    try:
        with _db_lock:
            rows = conn.execute(
                "SELECT meta_id, display_name, poster, show_meta_id, show_name, show_poster, "
                "total_bytes, max_pos, play_count, last_seen, kind, profile "
                "FROM watch_sessions "
                "WHERE profile=? AND kind=? AND total_bytes > 0 "
                "AND (CAST(max_pos AS REAL) * 100.0 / total_bytes) >= 0.5 "
                "ORDER BY last_seen DESC LIMIT ?",
                (prof, kind, scan_limit),
            ).fetchall()
        items = []
        seen_ids = set()
        for r in rows:
            total = r[6] or 0
            max_pos = r[7] or 0
            pct = (max_pos / total * 100) if total else 0
            if pct < 0.5:
                continue
            dedup_id = r[3] if (kind == "series" and r[3]) else r[0]
            if not dedup_id or dedup_id in seen_ids:
                continue
            seen_ids.add(dedup_id)
            # If the most recently watched episode of this show is already finished (>95%),
            # suppress older unfinished episodes from resurfacing in Continue Watching.
            if pct > 95.0:
                continue
            items.append({
                "meta_id": r[0],
                "display_name": r[1],
                "poster": r[2],
                "show_meta_id": r[3],
                "show_name": r[4],
                "show_poster": r[5],
                "progress_pct": round(pct, 1),
                "play_count": r[8] or 1,
                "last_seen": r[9],
                "kind": r[10],
                "profile": normalize_profile(r[11] or ""),
            })
            if len(items) >= safe_limit:
                break
        return items
    except Exception as e:
        logger.debug(f"get_continue_watching failed: {e}")
        return []


def _channel_index_map(chat_id_strs: set) -> dict:
    """Assign 1-based channel indices matching Config.TELEGRAM_CHANNEL_ID order (never skipping empty slots)."""
    ordered = []
    try:
        from tg_client import tg_client_manager
        disp = tg_client_manager.get_channel_display_list()
        if disp:
            for item in disp:
                cid = str(item.get("id") or item.get("chat_id") or "").strip()
                if cid:
                    ordered.append(cid)
    except Exception:
        pass
    if not ordered:
        try:
            from config import Config
            raw_cfg = getattr(Config, "TELEGRAM_CHANNEL_ID", None)
            if raw_cfg:
                for part in str(raw_cfg).split(","):
                    tok = part.strip()
                    if tok:
                        ordered.append(tok)
        except Exception:
            pass
    mapping = {}
    next_idx = 1
    for tok in ordered:
        if tok not in mapping:
            mapping[tok] = next_idx
            next_idx += 1
    for cid_str in sorted(chat_id_strs):
        if cid_str not in mapping:
            mapping[cid_str] = next_idx
            next_idx += 1
    return mapping


def find_duplicate_messages(limit: int = 100) -> dict:
    """
    Detect duplicate indexed media items locally (0 Telegram RPCs), grouping by
    non-empty file_unique_id and by (normalized_name, file_size).
    Omits raw private chat IDs in favor of 1-based channel_index.
    """
    empty = {"groups": [], "total_duplicate_files": 0, "reclaimable_bytes": 0}
    if conn is None:
        return empty
    try:
        safe_limit = 100 if limit is None else int(limit)
    except (TypeError, ValueError):
        safe_limit = 100
    safe_limit = max(1, min(safe_limit, 500))

    try:
        with _db_lock:
            rows = conn.execute(
                "SELECT chat_id, msg_id, file_name, file_size, date, COALESCE(file_unique_id, '') "
                "FROM channel_messages ORDER BY date ASC, msg_id ASC"
            ).fetchall()
    except Exception as e:
        logger.debug(f"find_duplicate_messages failed: {e}")
        return empty

    if not rows:
        return empty

    chat_ids = {str(r[0]) for r in rows}
    ch_idx_map = _channel_index_map(chat_ids)

    by_uid = {}
    by_name_size = {}
    for cid, mid, fname, fsize, date_val, fuid in rows:
        cid_str = str(cid)
        size_int = _safe_nonneg_int(fsize, 0)
        entry = (cid_str, int(mid), fname or "", size_int, float(date_val or 0.0))
        uid = (fuid or "").strip()
        if uid:
            by_uid.setdefault(uid, []).append(entry)
        norm_name = _norm_text_py(fname or "")
        if norm_name and size_int > 0:
            by_name_size.setdefault((norm_name, size_int), []).append(entry)

    groups = []
    seen_pks_by_reason = set()
    counted_extra_pks = set()
    total_dup_files = 0
    total_reclaimable = 0

    def _add_group(reason: str, key_str: str, entries: list):
        nonlocal total_dup_files, total_reclaimable
        if len(entries) < 2:
            return
        pk_sig = frozenset((e[0], e[1]) for e in entries)
        if pk_sig in seen_pks_by_reason:
            return
        seen_pks_by_reason.add(pk_sig)
        rep_size = max(e[3] for e in entries)
        extras = [e for e in entries[1:]]
        grp_reclaim = sum(e[3] for e in extras)
        for e in extras:
            pk = (e[0], e[1])
            if pk not in counted_extra_pks:
                counted_extra_pks.add(pk)
                total_dup_files += 1
                total_reclaimable += e[3]
        groups.append({
            "reason": reason,
            "key": key_str[:160],
            "count": len(entries),
            "file_size": rep_size,
            "reclaimable_bytes": grp_reclaim,
            "items": [
                {
                    "channel_index": ch_idx_map[e[0]],
                    "msg_id": e[1],
                    "file_name": e[2],
                    "file_size": e[3],
                    "date": e[4],
                }
                for e in entries
            ],
        })

    for uid, entries in by_uid.items():
        if len(entries) >= 2:
            _add_group("file_unique_id", uid, entries)

    for (norm_name, size_int), entries in by_name_size.items():
        if len(entries) >= 2:
            _add_group("name_and_size", f"{norm_name}|{size_int}", entries)

    groups.sort(key=lambda g: (g["reclaimable_bytes"], g["count"]), reverse=True)
    return {
        "groups": groups[:safe_limit],
        "total_duplicate_files": total_dup_files,
        "reclaimable_bytes": total_reclaimable,
    }


def _current_month_key(month: str = "") -> str:
    if isinstance(month, str):
        s = month.strip()
        if _BW_MONTH_RE.match(s):
            return s
    return datetime.now(timezone.utc).strftime("%Y-%m")


def _flush_bandwidth_locked() -> None:
    """Flush buffered outbound bandwidth bytes while caller holds _db_lock."""
    global _last_bw_flush_mono
    if conn is None:
        return
    with _bw_lock:
        if not _pending_bw_bytes:
            _last_bw_flush_mono = time.monotonic()
            return
        snapshot = dict(_pending_bw_bytes)
        _pending_bw_bytes.clear()
        _last_bw_flush_mono = time.monotonic()
    now_wall = time.time()
    rows = [(m, int(b), now_wall) for m, b in snapshot.items() if b > 0]
    if not rows:
        return
    try:
        conn.executemany(
            "INSERT INTO bandwidth_monthly (month, bytes_sent, updated_at) "
            "VALUES (?, ?, ?) "
            "ON CONFLICT(month) DO UPDATE SET "
            "bytes_sent = bandwidth_monthly.bytes_sent + excluded.bytes_sent, "
            "updated_at = excluded.updated_at",
            rows,
        )
        conn.commit()
    except Exception as e:
        _safe_rollback_locked()
        with _bw_lock:
            for m, b, _ in rows:
                _pending_bw_bytes[m] = _pending_bw_bytes.get(m, 0) + b
        logger.debug(f"flush_bandwidth failed: {e}")
    else:
        with _bw_lock:
            for m, b, _ in rows:
                if m in _bw_db_cache:
                    _bw_db_cache[m] += b


def flush_bandwidth() -> None:
    """Persist buffered monthly outbound bandwidth counters to SQLite."""
    if conn is None:
        return
    with _bw_lock:
        if not _pending_bw_bytes:
            return
    with _db_lock:
        _flush_bandwidth_locked()


def _bandwidth_thresholds() -> tuple:
    try:
        from config import Config
        warn_gb = max(0.0, float(getattr(Config, "MONTHLY_BANDWIDTH_WARN_GB", 0.0) or 0.0))
        cap_gb = max(0.0, float(getattr(Config, "MONTHLY_BANDWIDTH_CAP_GB", 0.0) or 0.0))
        if not math.isfinite(warn_gb):
            warn_gb = 0.0
        if not math.isfinite(cap_gb):
            cap_gb = 0.0
        return warn_gb, cap_gb
    except Exception:
        return 0.0, 0.0


def get_monthly_bandwidth(month: str = "") -> dict:
    """Return outbound bandwidth usage and warning/cap status for a UTC month (YYYY-MM)."""
    m = _current_month_key(month)
    db_bytes = _BW_CACHE_UNSET
    with _bw_lock:
        if m in _bw_db_cache:
            db_bytes = _bw_db_cache[m]
        pending_bytes = _safe_nonneg_int(_pending_bw_bytes.get(m, 0), 0)
    if db_bytes is _BW_CACHE_UNSET:
        if conn is not None:
            try:
                with _db_lock:
                    row = conn.execute(
                        "SELECT bytes_sent FROM bandwidth_monthly WHERE month=?",
                        (m,),
                    ).fetchone()
                    db_bytes = _safe_nonneg_int(row[0], 0) if row else 0
                    with _bw_lock:
                        _bw_db_cache[m] = db_bytes
                        pending_bytes = _safe_nonneg_int(_pending_bw_bytes.get(m, 0), 0)
            except Exception as e:
                logger.debug(f"get_monthly_bandwidth failed: {e}")
                db_bytes = 0
        else:
            db_bytes = 0

    total_bytes = int(db_bytes) + pending_bytes
    warn_gb, cap_gb = _bandwidth_thresholds()
    raw_gb = total_bytes / _BYTES_PER_GB
    if cap_gb > 0.0 and raw_gb >= cap_gb:
        status = "cap_exceeded"
    elif warn_gb > 0.0 and raw_gb >= warn_gb:
        status = "warn"
    else:
        status = "ok"
    return {
        "month": m,
        "bytes_sent": int(total_bytes),
        "gb_sent": round(raw_gb, 4),
        "warn_gb": round(warn_gb, 4),
        "cap_gb": round(cap_gb, 4),
        "status": status,
    }


def add_bandwidth_bytes(n: int, month: str = "") -> int:
    """Buffer outbound bytes for a UTC month and flush every >= 1 MB or >= 10s."""
    global _last_bw_flush_mono
    m = _current_month_key(month)
    delta = _safe_nonneg_int(n, 0)
    if delta <= 0:
        return int(get_monthly_bandwidth(m)["bytes_sent"])
    should_flush = False
    with _bw_lock:
        _pending_bw_bytes[m] = _pending_bw_bytes.get(m, 0) + delta
        total_pending = sum(_pending_bw_bytes.values())
        now_mono = time.monotonic()
        if _last_bw_flush_mono == 0.0:
            _last_bw_flush_mono = now_mono
        if total_pending >= _BW_FLUSH_BYTES or (now_mono - _last_bw_flush_mono) >= _BW_FLUSH_INTERVAL_S:
            should_flush = True
    if should_flush and conn is not None:
        flush_bandwidth()
    return int(get_monthly_bandwidth(m)["bytes_sent"])


def _is_video_candidate(kind: str, file_name: str, mime_type: str) -> bool:
    fname = _SPLIT_TAIL_RE.sub("", (file_name or "").strip())
    if fname and _NON_VIDEO_EXT_RE.search(fname):
        return False
    if (kind or "").strip().lower() == "video":
        return True
    mime = (mime_type or "").strip().lower()
    if mime.startswith("video/"):
        return True
    return bool(fname and _VIDEO_EXT_RE.search(fname))


def _suggested_match_key(file_name: str, caption: str) -> str:
    source = (file_name or "").strip()
    if not source and caption:
        source = str(caption).strip().splitlines()[0].strip()
    if not source:
        return ""
    stem = _VIDEO_EXT_RE.sub("", source).strip()
    try:
        from utils import strip_anime_noise
        stem = strip_anime_noise(stem) or stem
    except Exception:
        pass
    prefix = clean_title_prefix(stem) or stem
    tokens = _norm_text_py(prefix).split()
    while tokens and tokens[-1] in _RELEASE_TAG_TOKENS:
        tokens.pop()
    return " ".join(tokens)[:120].strip()


def _collect_cached_meta_titles_locked(now_wall: float) -> set:
    titles = set()
    rows = conn.execute(
        "SELECT ns, key, value FROM kv_cache "
        "WHERE ns IN ('meta_tmdb', 'meta_cinemeta', 'meta') "
        "AND (expires = 0 OR expires > ?)",
        (now_wall,),
    ).fetchall()
    for ns, key, raw_val in rows:
        key_str = str(key or "").strip()
        if ns == "meta" and key_str.startswith("tmdbgenres:"):
            continue
        try:
            val = json.loads(raw_val)
        except Exception:
            continue
        if not isinstance(val, dict) or not val:
            continue
        if ns == "meta":
            poster = val.get("poster")
            if not (isinstance(poster, str) and poster.strip()):
                continue
        for field in ("name", "title"):
            fval = val.get(field)
            if isinstance(fval, str) and fval.strip():
                norm = _norm_text_py(fval)
                if norm:
                    titles.add(norm)
        if ns == "meta":
            key_no_prov = key_str.split("|", 1)[0]
            parts = key_no_prov.split(":", 3)
            if len(parts) == 4 and parts[0] in ("movie", "series") and parts[3].strip():
                norm = _norm_text_py(parts[3])
                if norm:
                    titles.add(norm)
        else:
            rem = key_str
            for pfx in ("movie:", "series:"):
                if rem.lower().startswith(pfx):
                    rem = rem[len(pfx):].strip()
                    break
            if rem and not _IMDB_ID_RE.match(rem):
                norm = _norm_text_py(rem)
                if norm:
                    titles.add(norm)
    return titles


def list_unmatched_media(limit: int = 100) -> List[dict]:
    """
    Scan indexed video messages locally (0 Telegram RPCs) and return items matching
    neither media_overrides nor cached meta_tmdb/meta_cinemeta (or postered meta) entries.
    Never exposes raw private chat IDs.
    """
    if conn is None:
        return []
    try:
        safe_limit = 100 if limit is None else int(limit)
    except (TypeError, ValueError):
        safe_limit = 100
    if safe_limit <= 0:
        return []
    safe_limit = min(safe_limit, 500)

    now_wall = time.time()
    try:
        overrides = _load_overrides_cache()
        ov_keys = [ov["match_key"] for ov in overrides if ov.get("match_key")]
        with _db_lock:
            cached_titles = _collect_cached_meta_titles_locked(now_wall)
            tagged_pks = {
                (str(r[0]), int(r[1]))
                for r in conn.execute("SELECT chat_id, msg_id FROM upload_tags").fetchall()
            }
            rows = conn.execute(
                "SELECT chat_id, msg_id, kind, file_name, file_size, mime_type, caption, date "
                "FROM channel_messages ORDER BY date DESC, msg_id DESC"
            ).fetchall()
    except Exception as e:
        logger.debug(f"list_unmatched_media failed: {e}")
        return []

    if not rows:
        return []

    ch_idx_map = _channel_index_map({str(r[0]) for r in rows})
    results = []
    for cid, mid, kind, fname, fsize, mime, caption, date_val in rows:
        if not _is_video_candidate(kind, fname, mime):
            continue
        if (str(cid), int(mid)) in tagged_pks:
            continue
        fname_str = fname or ""
        caption_str = caption or ""
        suggested = _suggested_match_key(fname_str, caption_str)
        norm_hay = _norm_text_py(f"{fname_str} {caption_str}")
        padded_hay = f" {norm_hay} " if norm_hay else ""
        padded_sugg = f" {suggested} " if suggested else ""

        matched_override = False
        for key in ov_keys:
            if (
                (norm_hay and (key == norm_hay or f" {key} " in padded_hay))
                or (suggested and (key == suggested or f" {key} " in padded_sugg))
            ):
                matched_override = True
                break
        if matched_override:
            continue

        if suggested and suggested in cached_titles:
            continue

        s_guess, e_guess = None, None
        try:
            from utils import parse_season_episode
            s_guess, e_guess = parse_season_episode(fname_str)
        except Exception:
            pass
        results.append({
            "channel_index": ch_idx_map[str(cid)],
            "msg_id": int(mid),
            "file_name": fname_str,
            "caption": caption_str[:300],
            "file_size": _safe_nonneg_int(fsize, 0),
            "date": float(date_val or 0.0),
            "suggested_match_key": suggested,
            "media_type": "series" if (s_guess is not None and e_guess is not None) else "movie",
            "reason": "unmatched",
        })
        if len(results) >= safe_limit:
            break
    return results


_USER_DATA_VERSION = 1
_MAX_EXPORT_OVERRIDES = 500
_MAX_EXPORT_WATCH_SESSIONS = 1000
_MAX_EXPORT_SHOW_MAP = 500
_MAX_EXPORT_UPLOAD_TAGS = 1000

_UPLOAD_SESSION_NS = "upload_session"
_UPLOAD_SESSION_KEY = "active"
_UPLOAD_NUMERIC_CHAT_ID_RE = re.compile(r"^-?\d+\Z")
_UPLOAD_INT_RE = re.compile(r"^-?\d+\Z")
_UPLOAD_TAG_SELECT_COLS = (
    "chat_id, msg_id, title, imdb_id, anime_id, year, media_type, "
    "season, episode, poster_url, description, session_id, notes, tagged_at"
)


def _safe_finite_float(val, default: float = 0.0) -> float:
    if isinstance(val, bool) or val is None:
        return default
    try:
        parsed = float(val)
        return parsed if math.isfinite(parsed) and parsed >= 0.0 else default
    except (TypeError, ValueError):
        return default


def _parse_optional_int_range(val, name: str, lo: int, hi: int) -> Optional[int]:
    if val is None:
        return None
    if isinstance(val, bool):
        raise ValueError(f"{name} must be an integer between {lo} and {hi}")
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        if not _UPLOAD_INT_RE.match(s):
            raise ValueError(f"{name} must be an integer between {lo} and {hi}")
        parsed = int(s)
    elif isinstance(val, int):
        parsed = val
    else:
        raise ValueError(f"{name} must be an integer between {lo} and {hi}")
    if parsed < lo or parsed > hi:
        raise ValueError(f"{name} must be between {lo} and {hi}")
    return parsed


def _parse_upload_duration(duration_minutes) -> int:
    if isinstance(duration_minutes, bool) or duration_minutes is None:
        raise ValueError("duration_minutes must be an integer")
    if isinstance(duration_minutes, float):
        if not math.isfinite(duration_minutes) or not duration_minutes.is_integer():
            raise ValueError("duration_minutes must be an integer")
        parsed = int(duration_minutes)
    elif isinstance(duration_minutes, str):
        s = duration_minutes.strip()
        if not s or not _UPLOAD_INT_RE.match(s):
            raise ValueError("duration_minutes must be an integer")
        parsed = int(s)
    elif isinstance(duration_minutes, int):
        parsed = duration_minutes
    else:
        raise ValueError("duration_minutes must be an integer")
    return max(5, min(240, parsed))


def _validate_upload_str(raw, name: str, max_len: int, allow_newlines: bool = False) -> str:
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise ValueError(f"{name} must be a string")
    cleaner = _DESC_CTRL_RE if allow_newlines else _CONTROL_CHAR_RE
    return cleaner.sub("", raw).strip()[:max_len]


def _validate_upload_ids(imdb_id, anime_id) -> tuple:
    if imdb_id is None:
        clean_imdb = ""
    elif not isinstance(imdb_id, str):
        raise ValueError("imdb_id must be a string")
    else:
        clean_imdb = imdb_id.strip().lower()
    if clean_imdb and (not IMDB_ID_RE.match(clean_imdb) or len(clean_imdb) < 7):
        raise ValueError("imdb_id must match ^tt\\d{5,12}$")

    if anime_id is None:
        clean_anime = ""
    elif not isinstance(anime_id, str):
        raise ValueError("anime_id must be a string")
    else:
        clean_anime = anime_id.strip().lower()
    if clean_anime:
        if not _ANIME_ID_RE.match(clean_anime):
            raise ValueError("anime_id must match ^(kitsu|anilist|mal):[1-9]\\d{0,9}$")
        _, num_part = clean_anime.split(":", 1)
        if not num_part or num_part[0] == "0" or len(num_part) > 10:
            raise ValueError("anime_id must match ^(kitsu|anilist|mal):[1-9]\\d{0,9}$")
    return clean_imdb, clean_anime


def _validate_upload_chat_msg(chat_id, msg_id) -> tuple:
    if chat_id is None or isinstance(chat_id, bool):
        raise ValueError("chat_id must be non-empty")
    if isinstance(chat_id, (int, str)):
        cid_str = _CONTROL_CHAR_RE.sub("", str(chat_id)).strip()
    else:
        raise ValueError("chat_id must be a string or integer")
    if not cid_str or len(cid_str) > 64:
        raise ValueError("chat_id must be non-empty and at most 64 characters")

    if isinstance(msg_id, bool) or msg_id is None:
        raise ValueError("msg_id must be a positive integer")
    if isinstance(msg_id, str):
        ms = msg_id.strip()
        if not ms or not _UPLOAD_INT_RE.match(ms):
            raise ValueError("msg_id must be a positive integer")
        mid_int = int(ms)
    elif isinstance(msg_id, int):
        mid_int = msg_id
    else:
        raise ValueError("msg_id must be a positive integer")
    if mid_int <= 0:
        raise ValueError("msg_id must be a positive integer")
    return cid_str, mid_int


def _validate_upload_meta(
    title: str = "",
    imdb_id: str = "",
    anime_id: str = "",
    year=None,
    media_type: str = "movie",
    season=None,
    episode=None,
    poster_url: str = "",
    description: str = "",
    notes: str = "",
    session_id: str = "",
) -> dict:
    clean_title = _validate_upload_str(title, "title", 300)
    clean_imdb, clean_anime = _validate_upload_ids(imdb_id, anime_id)
    if not (clean_title or clean_imdb or clean_anime):
        raise ValueError("At least one of title, imdb_id, or anime_id is required")

    if not isinstance(media_type, str):
        raise ValueError("media_type must be 'movie' or 'series'")
    clean_type = media_type.strip().lower()
    if clean_type not in ("movie", "series"):
        raise ValueError("media_type must be 'movie' or 'series'")

    clean_year = _parse_optional_int_range(year, "year", 1888, 2100)
    clean_season = _parse_optional_int_range(season, "season", 0, 999)
    clean_episode = _parse_optional_int_range(episode, "episode", 0, 99999)
    clean_poster = _validate_poster_url(poster_url)
    clean_desc = _validate_upload_str(description, "description", 1000, allow_newlines=True)
    clean_notes = _validate_upload_str(notes, "notes", 500)
    clean_session_id = _validate_upload_str(session_id, "session_id", 64)
    return {
        "title": clean_title,
        "imdb_id": clean_imdb,
        "anime_id": clean_anime,
        "year": clean_year,
        "media_type": clean_type,
        "season": clean_season,
        "episode": clean_episode,
        "poster_url": clean_poster,
        "description": clean_desc,
        "notes": clean_notes,
        "session_id": clean_session_id,
    }


def _row_to_upload_tag(r) -> dict:
    return {
        "chat_id": str(r[0]),
        "msg_id": int(r[1]),
        "title": r[2] or "",
        "imdb_id": r[3] or "",
        "anime_id": r[4] or "",
        "year": int(r[5]) if r[5] is not None else None,
        "media_type": r[6] if r[6] in ("movie", "series") else "movie",
        "season": int(r[7]) if r[7] is not None else None,
        "episode": int(r[8]) if r[8] is not None else None,
        "poster_url": r[9] or "",
        "description": r[10] or "",
        "session_id": r[11] or "",
        "notes": r[12] or "",
        "tagged_at": _safe_finite_float(r[13], 0.0),
    }


def _load_upload_session_locked(now_wall: float) -> Optional[dict]:
    row = conn.execute(
        "SELECT value, expires FROM kv_cache WHERE ns=? AND key=?",
        (_UPLOAD_SESSION_NS, _UPLOAD_SESSION_KEY),
    ).fetchone()
    if not row:
        return None
    raw_val, db_expires = row
    try:
        data = json.loads(raw_val)
    except Exception:
        conn.execute("DELETE FROM kv_cache WHERE ns=? AND key=?", (_UPLOAD_SESSION_NS, _UPLOAD_SESSION_KEY))
        conn.commit()
        return None
    if not isinstance(data, dict):
        conn.execute("DELETE FROM kv_cache WHERE ns=? AND key=?", (_UPLOAD_SESSION_NS, _UPLOAD_SESSION_KEY))
        conn.commit()
        return None
    db_exp = _safe_finite_float(db_expires, 0.0)
    sess_exp = _safe_finite_float(data.get("expires_at"), db_exp)
    if sess_exp <= 0.0 or now_wall >= sess_exp or (db_exp > 0.0 and now_wall >= db_exp):
        conn.execute("DELETE FROM kv_cache WHERE ns=? AND key=?", (_UPLOAD_SESSION_NS, _UPLOAD_SESSION_KEY))
        conn.commit()
        return None
    return data


def _save_upload_session_locked(session: dict, expires_at: float, now_wall: float) -> None:
    payload = json.dumps(session, ensure_ascii=False)
    conn.execute(
        "INSERT OR REPLACE INTO kv_cache (ns, key, value, expires) VALUES (?, ?, ?, ?)",
        (_UPLOAD_SESSION_NS, _UPLOAD_SESSION_KEY, payload, float(expires_at)),
    )
    _maybe_prune_locked(now_wall)


def _upload_split_key(file_name: str) -> str:
    base, part = parse_split_info(file_name)
    if not base or part is None:
        return ""
    norm = _VIDEO_EXT_RE.sub("", base.strip().lower()).strip(" ._-")
    return norm or base.strip().lower()


def _collect_all_chat_ids_locked() -> set:
    rows = conn.execute(
        "SELECT DISTINCT chat_id FROM channel_messages "
        "UNION "
        "SELECT DISTINCT chat_id FROM upload_tags"
    ).fetchall()
    return {str(r[0]) for r in rows if r and r[0] is not None and str(r[0]).strip()}


def upload_session_start(
    title: str = "",
    imdb_id: str = "",
    anime_id: str = "",
    year=None,
    media_type: str = "series",
    season=None,
    next_episode=None,
    auto_increment: bool = True,
    channel_filter: str = "",
    poster_url: str = "",
    description: str = "",
    notes: str = "",
    duration_minutes: int = 30,
) -> dict:
    """Start and persist a time-bounded zero-RPC manual upload tagging session."""
    meta = _validate_upload_meta(
        title=title,
        imdb_id=imdb_id,
        anime_id=anime_id,
        year=year,
        media_type=media_type,
        season=season,
        episode=next_episode,
        poster_url=poster_url,
        description=description,
        notes=notes,
    )
    clean_type = meta["media_type"]
    clean_auto_inc = bool(auto_increment) if clean_type == "series" else False
    clean_next_ep = meta["episode"]
    clean_season = meta["season"]
    if clean_type == "series":
        if clean_next_ep is None and clean_auto_inc:
            clean_next_ep = 1
        if clean_season is None and clean_next_ep is not None:
            clean_season = 1
    else:
        clean_next_ep = None
        clean_season = None

    if channel_filter is None:
        clean_filter = ""
    elif isinstance(channel_filter, bool):
        raise ValueError("channel_filter must be empty or a numeric chat ID")
    elif isinstance(channel_filter, (int, str)):
        clean_filter = str(channel_filter).strip()[:64]
    else:
        raise ValueError("channel_filter must be empty or a numeric chat ID")
    if clean_filter and not _UPLOAD_NUMERIC_CHAT_ID_RE.match(clean_filter):
        raise ValueError("channel_filter must be empty or a numeric chat ID")

    dur = _parse_upload_duration(duration_minutes)
    now_wall = time.time()
    expires_at = now_wall + dur * 60
    session = {
        "session_id": secrets.token_hex(6),
        "title": meta["title"],
        "imdb_id": meta["imdb_id"],
        "anime_id": meta["anime_id"],
        "year": meta["year"],
        "media_type": clean_type,
        "season": clean_season,
        "next_episode": clean_next_ep,
        "auto_increment": clean_auto_inc,
        "channel_filter": clean_filter,
        "poster_url": meta["poster_url"],
        "description": meta["description"],
        "notes": meta["notes"],
        "started_at": now_wall,
        "expires_at": expires_at,
        "duration_minutes": dur,
        "tagged_count": 0,
        "last_split_key": "",
        "last_episode": None,
        "last_tag": None,
    }
    if conn is None:
        return {}
    with _db_lock:
        try:
            _save_upload_session_locked(session, expires_at, now_wall)
            conn.commit()
            _maybe_wal_checkpoint_locked()
            return dict(session)
        except Exception as e:
            _safe_rollback_locked()
            logger.debug(f"upload_session_start failed: {e}")
            return {}


def upload_session_get() -> Optional[dict]:
    """Return the active upload tagging session, auto-deleting it if expired."""
    if conn is None:
        return None
    try:
        with _db_lock:
            sess = _load_upload_session_locked(time.time())
            return dict(sess) if sess is not None else None
    except Exception as e:
        logger.debug(f"upload_session_get failed: {e}")
        return None


def upload_session_stop() -> bool:
    """Stop and delete the active upload tagging session."""
    if conn is None:
        return False
    with _db_lock:
        try:
            sess = _load_upload_session_locked(time.time())
            if sess is None:
                return False
            cur = conn.execute(
                "DELETE FROM kv_cache WHERE ns=? AND key=?",
                (_UPLOAD_SESSION_NS, _UPLOAD_SESSION_KEY),
            )
            conn.commit()
            return (cur.rowcount or 0) > 0
        except Exception as e:
            _safe_rollback_locked()
            logger.debug(f"upload_session_stop failed: {e}")
            return False


def upload_session_undo_last() -> Optional[dict]:
    """Delete the most recently auto-tagged item and restore session episode cursor state."""
    if conn is None:
        return None
    with _db_lock:
        try:
            now_wall = time.time()
            sess = _load_upload_session_locked(now_wall)
            if sess is None:
                return None
            expires_at = _safe_finite_float(sess.get("expires_at"), now_wall + 60.0)
            last_tag = sess.get("last_tag")
            if not isinstance(last_tag, dict):
                return None
            try:
                cid_str, mid_int = _validate_upload_chat_msg(last_tag.get("chat_id"), last_tag.get("msg_id"))
            except ValueError:
                sess["last_tag"] = None
                _save_upload_session_locked(sess, expires_at, now_wall)
                conn.commit()
                return None

            row = conn.execute(
                f"SELECT {_UPLOAD_TAG_SELECT_COLS} FROM upload_tags WHERE chat_id=? AND msg_id=?",
                (cid_str, mid_int),
            ).fetchone()
            deleted_info = _row_to_upload_tag(row) if row is not None else None
            cur = conn.execute(
                "DELETE FROM upload_tags WHERE chat_id=? AND msg_id=?",
                (cid_str, mid_int),
            )
            sess["last_tag"] = None
            if (cur.rowcount or 0) > 0:
                sess["tagged_count"] = max(0, _safe_nonneg_int(sess.get("tagged_count"), 0) - 1)
                sess["next_episode"] = last_tag.get("prev_next_episode")
                sess["last_split_key"] = str(last_tag.get("prev_split_key") or "")
                sess["last_episode"] = last_tag.get("prev_episode")
            _save_upload_session_locked(sess, expires_at, now_wall)
            conn.commit()
            _maybe_wal_checkpoint_locked()
            return deleted_info
        except Exception as e:
            _safe_rollback_locked()
            logger.debug(f"upload_session_undo_last failed: {e}")
            return None


def upload_tag_apply_to_messages(msgs: list) -> List[dict]:
    """Passively tag newly arrived video messages under the active upload session (0 RPCs)."""
    if conn is None or not msgs:
        return []
    candidates = []
    for item in msgs:
        try:
            if isinstance(item, dict):
                cid_str, mid_int = _validate_upload_chat_msg(item.get("chat_id"), item.get("msg_id"))
                msg_obj = dict_to_msg(item)
            else:
                chat = getattr(item, "chat", None)
                cid_str, mid_int = _validate_upload_chat_msg(getattr(chat, "id", None), getattr(item, "id", None))
                msg_obj = item
            fname = get_message_filename(msg_obj)
            candidates.append((cid_str, mid_int, msg_obj, fname))
        except Exception:
            continue
    if not candidates:
        return []

    candidates.sort(key=lambda t: (t[0], t[1]))
    deduped = []
    seen_pks = set()
    for entry in candidates:
        pk = (entry[0], entry[1])
        if pk in seen_pks:
            continue
        seen_pks.add(pk)
        deduped.append(entry)

    with _db_lock:
        try:
            now_wall = time.time()
            sess = _load_upload_session_locked(now_wall)
            if sess is None:
                return []
            channel_filter = str(sess.get("channel_filter") or "").strip()
            media_type = str(sess.get("media_type") or "series").strip().lower()
            if media_type not in ("movie", "series"):
                media_type = "series"
            auto_inc = bool(sess.get("auto_increment")) if media_type == "series" else False
            expires_at = _safe_finite_float(sess.get("expires_at"), now_wall + 60.0)
            applied = []
            db_rows = []

            for cid_str, mid_int, msg_obj, fname in deduped:
                if channel_filter and cid_str != channel_filter:
                    continue
                if not is_video_media(msg_obj, fname):
                    continue
                existing = conn.execute(
                    "SELECT 1 FROM upload_tags WHERE chat_id=? AND msg_id=?",
                    (cid_str, mid_int),
                ).fetchone()
                if existing is not None:
                    continue

                split_key = _upload_split_key(fname)
                prev_next_ep = sess.get("next_episode")
                prev_split_key = str(sess.get("last_split_key") or "")
                prev_ep = sess.get("last_episode")

                if media_type == "series":
                    season_val = sess.get("season")
                    if split_key and split_key == prev_split_key and prev_ep is not None:
                        ep_val = prev_ep
                    else:
                        ep_val = prev_next_ep
                        if auto_inc and ep_val is not None:
                            sess["next_episode"] = min(99999, int(ep_val) + 1)
                    sess["last_split_key"] = split_key
                    sess["last_episode"] = ep_val
                else:
                    season_val = None
                    ep_val = None
                    sess["last_split_key"] = split_key
                    sess["last_episode"] = None

                tag_ts = now_wall
                sess["tagged_count"] = _safe_nonneg_int(sess.get("tagged_count"), 0) + 1
                tag_entry = {
                    "chat_id": cid_str,
                    "msg_id": mid_int,
                    "file_name": fname,
                    "season": season_val,
                    "episode": ep_val,
                    "prev_next_episode": prev_next_ep,
                    "prev_split_key": prev_split_key,
                    "prev_episode": prev_ep,
                    "tagged_at": tag_ts,
                }
                sess["last_tag"] = tag_entry
                row_tuple = (
                    cid_str,
                    mid_int,
                    sess.get("title") or "",
                    sess.get("imdb_id") or "",
                    sess.get("anime_id") or "",
                    sess.get("year"),
                    media_type,
                    season_val,
                    ep_val,
                    sess.get("poster_url") or "",
                    sess.get("description") or "",
                    sess.get("session_id") or "",
                    sess.get("notes") or "",
                    tag_ts,
                )
                db_rows.append(row_tuple)
                tag_dict = _row_to_upload_tag(row_tuple)
                tag_dict["file_name"] = fname
                applied.append(tag_dict)

            if not db_rows:
                return []

            conn.executemany(
                "INSERT OR REPLACE INTO upload_tags "
                "(chat_id, msg_id, title, imdb_id, anime_id, year, media_type, "
                "season, episode, poster_url, description, session_id, notes, tagged_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                db_rows,
            )
            _save_upload_session_locked(sess, expires_at, now_wall)
            conn.commit()
            _maybe_wal_checkpoint_locked()
            return applied
        except Exception as e:
            _safe_rollback_locked()
            logger.debug(f"upload_tag_apply_to_messages failed: {e}")
            return []


def upload_tag_set(
    chat_id,
    msg_id,
    title: str = "",
    imdb_id: str = "",
    anime_id: str = "",
    year=None,
    media_type: str = "movie",
    season=None,
    episode=None,
    poster_url: str = "",
    description: str = "",
    notes: str = "",
    session_id: str = "",
) -> dict:
    """Create or replace a manual upload tag entry for a specific (chat_id, msg_id)."""
    cid_str, mid_int = _validate_upload_chat_msg(chat_id, msg_id)
    meta = _validate_upload_meta(
        title=title,
        imdb_id=imdb_id,
        anime_id=anime_id,
        year=year,
        media_type=media_type,
        season=season,
        episode=episode,
        poster_url=poster_url,
        description=description,
        notes=notes,
        session_id=session_id,
    )
    tagged_at = time.time()
    if conn is None:
        return {}
    row_tuple = (
        cid_str,
        mid_int,
        meta["title"],
        meta["imdb_id"],
        meta["anime_id"],
        meta["year"],
        meta["media_type"],
        meta["season"],
        meta["episode"],
        meta["poster_url"],
        meta["description"],
        meta["session_id"],
        meta["notes"],
        tagged_at,
    )
    with _db_lock:
        try:
            conn.execute(
                "INSERT OR REPLACE INTO upload_tags "
                "(chat_id, msg_id, title, imdb_id, anime_id, year, media_type, "
                "season, episode, poster_url, description, session_id, notes, tagged_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                row_tuple,
            )
            conn.commit()
            _maybe_wal_checkpoint_locked()
            return _row_to_upload_tag(row_tuple)
        except Exception as e:
            _safe_rollback_locked()
            logger.debug(f"upload_tag_set failed: {e}")
            return {}


def upload_tag_get(chat_id, msg_id) -> Optional[dict]:
    """Return the upload tag dict for (chat_id, msg_id), or None."""
    if conn is None:
        return None
    try:
        cid_str, mid_int = _validate_upload_chat_msg(chat_id, msg_id)
        with _db_lock:
            row = conn.execute(
                f"SELECT {_UPLOAD_TAG_SELECT_COLS} FROM upload_tags WHERE chat_id=? AND msg_id=?",
                (cid_str, mid_int),
            ).fetchone()
        return _row_to_upload_tag(row) if row is not None else None
    except Exception:
        return None


def upload_tag_delete(chat_id, msg_id) -> bool:
    """Delete an upload tag for (chat_id, msg_id); return True if a row was removed."""
    if conn is None:
        return False
    try:
        cid_str, mid_int = _validate_upload_chat_msg(chat_id, msg_id)
    except Exception:
        return False
    with _db_lock:
        try:
            cur = conn.execute(
                "DELETE FROM upload_tags WHERE chat_id=? AND msg_id=?",
                (cid_str, mid_int),
            )
            deleted = (cur.rowcount or 0) > 0
            conn.commit()
            return deleted
        except Exception as e:
            _safe_rollback_locked()
            logger.debug(f"upload_tag_delete failed: {e}")
            return False


def upload_tag_list(limit: int = 200, session_id: str = "", mask_channels: bool = False) -> List[dict]:
    """List upload tags LEFT JOINed with channel_messages, newest first."""
    if conn is None:
        return []
    try:
        safe_limit = 200 if limit is None else int(limit)
    except (TypeError, ValueError):
        safe_limit = 200
    if safe_limit <= 0:
        return []
    safe_limit = min(safe_limit, 1000)
    clean_sid = str(session_id or "").strip()[:64]
    try:
        with _db_lock:
            all_cids = _collect_all_chat_ids_locked() if mask_channels else set()
            sql = (
                "SELECT ut.chat_id, ut.msg_id, ut.title, ut.imdb_id, ut.anime_id, ut.year, "
                "ut.media_type, ut.season, ut.episode, ut.poster_url, ut.description, "
                "ut.session_id, ut.notes, ut.tagged_at, cm.file_name, cm.file_size "
                "FROM upload_tags ut "
                "LEFT JOIN channel_messages cm ON cm.chat_id = ut.chat_id AND cm.msg_id = ut.msg_id "
            )
            params = []
            if clean_sid:
                sql += "WHERE ut.session_id = ? "
                params.append(clean_sid)
            sql += "ORDER BY ut.tagged_at DESC, ut.msg_id DESC LIMIT ?"
            params.append(safe_limit)
            rows = conn.execute(sql, params).fetchall()
    except Exception as e:
        logger.debug(f"upload_tag_list failed: {e}")
        return []

    ch_idx_map = _channel_index_map(all_cids) if mask_channels else {}
    results = []
    for r in rows:
        item = _row_to_upload_tag(r)
        item["file_name"] = r[14] or ""
        item["file_size"] = _safe_nonneg_int(r[15], 0)
        if mask_channels:
            cid_str = item.pop("chat_id")
            item["channel_index"] = ch_idx_map.get(cid_str, 0)
        results.append(item)
    return results


def upload_tags_for_id(target_id: str, media_type: str = "", season=None, episode=None) -> List[dict]:
    """Return upload tags matching a normalized imdb_id or anime_id with optional type/season/episode filters."""
    if conn is None or not target_id or not isinstance(target_id, str):
        return []
    clean_id = target_id.strip().lower()
    if IMDB_ID_RE.match(clean_id):
        where = ["ut.imdb_id = ?"]
        params = [clean_id]
    elif _ANIME_ID_RE.match(clean_id):
        where = ["ut.anime_id = ?"]
        params = [clean_id]
    else:
        return []

    clean_type = str(media_type or "").strip().lower()
    if clean_type:
        if clean_type not in ("movie", "series"):
            return []
        where.append("ut.media_type = ?")
        params.append(clean_type)

    if season is not None:
        if isinstance(season, bool):
            return []
        try:
            s_int = int(season)
        except (TypeError, ValueError):
            return []
        if clean_type == "movie":
            where.append("(ut.season = ? OR ut.season IS NULL)")
        else:
            where.append("ut.season = ?")
        params.append(s_int)

    if episode is not None:
        if isinstance(episode, bool):
            return []
        try:
            e_int = int(episode)
        except (TypeError, ValueError):
            return []
        if clean_type == "movie":
            where.append("(ut.episode = ? OR ut.episode IS NULL)")
        else:
            where.append("ut.episode = ?")
        params.append(e_int)

    try:
        with _db_lock:
            rows = conn.execute(
                "SELECT ut.chat_id, ut.msg_id, ut.title, ut.imdb_id, ut.anime_id, ut.year, "
                "ut.media_type, ut.season, ut.episode, ut.poster_url, ut.description, "
                "ut.session_id, ut.notes, ut.tagged_at, cm.file_name, cm.file_size "
                "FROM upload_tags ut "
                "LEFT JOIN channel_messages cm ON cm.chat_id = ut.chat_id AND cm.msg_id = ut.msg_id "
                f"WHERE {' AND '.join(where)} "
                "ORDER BY ut.tagged_at DESC, ut.msg_id DESC",
                params,
            ).fetchall()
        results = []
        for r in rows:
            item = _row_to_upload_tag(r)
            item["file_name"] = r[14] or ""
            item["file_size"] = _safe_nonneg_int(r[15], 0)
            results.append(item)
        return results
    except Exception as e:
        logger.debug(f"upload_tags_for_id failed: {e}")
        return []


def upload_tags_map() -> dict:
    """Return {(str(chat_id), int(msg_id)): row_dict} for O(1) lookup."""
    if conn is None:
        return {}
    try:
        with _db_lock:
            rows = conn.execute(f"SELECT {_UPLOAD_TAG_SELECT_COLS} FROM upload_tags").fetchall()
        return {(str(r[0]), int(r[1])): _row_to_upload_tag(r) for r in rows}
    except Exception as e:
        logger.debug(f"upload_tags_map failed: {e}")
        return {}


def resolve_channel_index_to_chat_id(channel_index: int, configured_chat_ids: list = None) -> Optional[str]:
    """Resolve a 1-based channel_index to its chat_id string."""
    if isinstance(channel_index, bool) or channel_index is None:
        return None
    try:
        target_idx = int(channel_index)
    except (TypeError, ValueError):
        return None
    if target_idx < 1:
        return None
    if configured_chat_ids is not None:
        ordered = [str(c).strip() for c in configured_chat_ids if c is not None and str(c).strip()]
        if 1 <= target_idx <= len(ordered):
            return ordered[target_idx - 1]
        return None
    if conn is None:
        return None
    try:
        with _db_lock:
            all_cids = _collect_all_chat_ids_locked()
        mapping = _channel_index_map(all_cids)
        for cid_str, idx in mapping.items():
            if idx == target_idx:
                return cid_str
        return None
    except Exception:
        return None


_MAX_EXPORT_PROFILE_PREFS = 100
_VALID_PROFILE_MAX_QUALITIES = ("", "2160p", "1080p", "720p", "480p")
_VALID_PROFILE_SORT_ORDERS = ("best", "smallest", "newest")


def normalize_profile_pref_values(max_quality: str = "", sort_order: str = "best") -> tuple[str, str]:
    """Validate and normalize per-profile quality cap and sort order."""
    raw_q = str(max_quality or "").strip().lower()
    if raw_q in ("", "all", "any", "none"):
        clean_q = ""
    elif raw_q in ("4k", "uhd", "2160", "2160p"):
        clean_q = "2160p"
    elif raw_q in ("1080", "1080p", "fhd"):
        clean_q = "1080p"
    elif raw_q in ("720", "720p", "hd"):
        clean_q = "720p"
    elif raw_q in ("480", "480p", "sd"):
        clean_q = "480p"
    else:
        raise ValueError("max_quality must be one of: '', '2160p', '1080p', '720p', '480p'")

    raw_s = str(sort_order or "best").strip().lower()
    if raw_s in ("", "best", "quality"):
        clean_s = "best"
    elif raw_s in ("smallest", "size_asc", "small"):
        clean_s = "smallest"
    elif raw_s in ("newest", "latest", "date_desc"):
        clean_s = "newest"
    else:
        raise ValueError("sort_order must be one of: 'best', 'smallest', 'newest'")
    return clean_q, clean_s


def get_profile_prefs(profile: str) -> dict:
    """Return saved quality/sort preferences for a profile, or safe defaults."""
    clean_p = normalize_profile(profile)
    default = {"profile": clean_p, "max_quality": "", "sort_order": "best", "updated_at": 0.0}
    if not clean_p or conn is None:
        return default
    try:
        with _db_lock:
            row = conn.execute(
                "SELECT max_quality, sort_order, updated_at FROM profile_prefs WHERE profile=?",
                (clean_p,),
            ).fetchone()
        if not row:
            return default
        clean_q, clean_s = normalize_profile_pref_values(row[0] or "", row[1] or "best")
        return {
            "profile": clean_p,
            "max_quality": clean_q,
            "sort_order": clean_s,
            "updated_at": _safe_finite_float(row[2], 0.0),
        }
    except Exception:
        return default


def list_profile_prefs() -> List[dict]:
    """List all saved per-profile quality/sort preferences sorted by profile name."""
    if conn is None:
        return []
    try:
        with _db_lock:
            rows = conn.execute(
                "SELECT profile, max_quality, sort_order, updated_at "
                "FROM profile_prefs ORDER BY profile ASC LIMIT ?",
                (_MAX_EXPORT_PROFILE_PREFS,),
            ).fetchall()
    except Exception:
        return []
    out = []
    for p, mq, so, upd in rows:
        clean_p = normalize_profile(p)
        if not clean_p:
            continue
        try:
            clean_q, clean_s = normalize_profile_pref_values(mq or "", so or "best")
        except ValueError:
            clean_q, clean_s = "", "best"
        out.append({
            "profile": clean_p,
            "max_quality": clean_q,
            "sort_order": clean_s,
            "updated_at": _safe_finite_float(upd, 0.0),
        })
    return out


def set_profile_prefs(profile: str, max_quality: str = "", sort_order: str = "best") -> dict:
    """Create or update per-profile quality cap and sort order."""
    clean_p = normalize_profile(profile)
    if not clean_p:
        raise ValueError("Profile name must be 1-32 characters (a-z, 0-9, _ or -)")
    clean_q, clean_s = normalize_profile_pref_values(max_quality, sort_order)
    if conn is None:
        raise RuntimeError("Cache database is not initialized")
    now = time.time()
    with _db_lock:
        conn.execute(
            "INSERT OR REPLACE INTO profile_prefs (profile, max_quality, sort_order, updated_at) "
            "VALUES (?, ?, ?, ?)",
            (clean_p, clean_q, clean_s, now),
        )
        conn.commit()
    return {"profile": clean_p, "max_quality": clean_q, "sort_order": clean_s, "updated_at": now}


def delete_profile_prefs(profile: str) -> bool:
    """Delete saved preferences for a profile. Returns True if a row was removed."""
    clean_p = normalize_profile(profile)
    if not clean_p or conn is None:
        return False
    with _db_lock:
        cur = conn.execute("DELETE FROM profile_prefs WHERE profile=?", (clean_p,))
        conn.commit()
        return (cur.rowcount or 0) > 0


def export_user_data() -> dict:
    """Export non-secret overrides, watch history, show_map, upload_tags, and profile_prefs (no credentials/tokens)."""
    if conn is None:
        return {
            "version": _USER_DATA_VERSION,
            "media_overrides": [],
            "watch_sessions": [],
            "show_map": [],
            "upload_tags": [],
            "profile_prefs": [],
        }
    with _db_lock:
        ov_rows = conn.execute(
            f"SELECT {_OVERRIDE_SELECT_COLS} "
            "FROM media_overrides ORDER BY updated_at DESC, match_key ASC LIMIT ?",
            (_MAX_EXPORT_OVERRIDES,),
        ).fetchall()
        ws_rows = conn.execute(
            "SELECT file_key, meta_id, display_name, poster, kind, show_meta_id, show_name, show_poster, "
            "total_bytes, max_pos, last_pos, play_count, started_at, last_seen, completed, "
            "seek_count, bytes_sent, profile "
            "FROM watch_sessions ORDER BY last_seen DESC LIMIT ?",
            (_MAX_EXPORT_WATCH_SESSIONS,),
        ).fetchall()
        sm_rows = conn.execute(
            "SELECT chat_id, msg_id, show_meta_id, show_name "
            "FROM show_map ORDER BY chat_id ASC, msg_id ASC LIMIT ?",
            (_MAX_EXPORT_SHOW_MAP,),
        ).fetchall()
        ut_rows = conn.execute(
            f"SELECT {_UPLOAD_TAG_SELECT_COLS} "
            "FROM upload_tags ORDER BY tagged_at DESC, chat_id ASC, msg_id ASC LIMIT ?",
            (_MAX_EXPORT_UPLOAD_TAGS,),
        ).fetchall()
        pp_rows = conn.execute(
            "SELECT profile, max_quality, sort_order, updated_at "
            "FROM profile_prefs ORDER BY profile ASC LIMIT ?",
            (_MAX_EXPORT_PROFILE_PREFS,),
        ).fetchall()
    return {
        "version": _USER_DATA_VERSION,
        "truncated": {
            "media_overrides": len(ov_rows) >= _MAX_EXPORT_OVERRIDES,
            "watch_sessions": len(ws_rows) >= _MAX_EXPORT_WATCH_SESSIONS,
            "show_map": len(sm_rows) >= _MAX_EXPORT_SHOW_MAP,
            "upload_tags": len(ut_rows) >= _MAX_EXPORT_UPLOAD_TAGS,
            "profile_prefs": len(pp_rows) >= _MAX_EXPORT_PROFILE_PREFS,
        },
        "media_overrides": [_row_to_override(r) for r in ov_rows],
        "watch_sessions": [
            {
                "file_key": r[0] or "",
                "meta_id": r[1] or "",
                "display_name": r[2] or "",
                "poster": r[3] or None,
                "kind": r[4] if r[4] in ("movie", "series") else "movie",
                "show_meta_id": r[5] or None,
                "show_name": r[6] or None,
                "show_poster": r[7] or None,
                "total_bytes": _safe_nonneg_int(r[8], 0),
                "max_pos": _safe_nonneg_int(r[9], 0),
                "last_pos": _safe_nonneg_int(r[10], 0),
                "play_count": max(1, _safe_nonneg_int(r[11], 1)),
                "started_at": _safe_finite_float(r[12], 0.0),
                "last_seen": _safe_finite_float(r[13], 0.0),
                "completed": 1 if r[14] else 0,
                "seek_count": _safe_nonneg_int(r[15], 0),
                "bytes_sent": _safe_nonneg_int(r[16], 0),
                "profile": normalize_profile(r[17] or "") if len(r) > 17 else "",
            }
            for r in ws_rows
        ],
        "show_map": [
            {
                "chat_id": str(r[0]),
                "msg_id": int(r[1]),
                "show_meta_id": r[2] or "",
                "show_name": r[3] or "",
            }
            for r in sm_rows
        ],
        "upload_tags": [_row_to_upload_tag(r) for r in ut_rows],
        "profile_prefs": [
            {
                "profile": normalize_profile(r[0] or ""),
                "max_quality": str(r[1] or ""),
                "sort_order": str(r[2] or "best"),
                "updated_at": _safe_finite_float(r[3], 0.0),
            }
            for r in pp_rows
            if normalize_profile(r[0] or "")
        ],
    }


def import_user_data(payload: dict, merge_strategy: str = "newer_wins") -> dict:
    """Validate and atomically import overrides, watch history, show_map, and optional upload_tags (version 1).

    merge_strategy: 'newer_wins' (default, keeps newer updated_at/last_seen) or 'replace'.
    """
    global _overrides_cache
    if not isinstance(payload, dict):
        raise ValueError("Payload must be a JSON object")
    if payload.get("version") != _USER_DATA_VERSION or isinstance(payload.get("version"), bool):
        raise ValueError(f"Unsupported backup version; expected {_USER_DATA_VERSION}")

    raw_overrides = payload.get("media_overrides", [])
    raw_sessions = payload.get("watch_sessions", [])
    raw_show_map = payload.get("show_map", [])
    raw_upload_tags = payload.get("upload_tags", [])
    raw_profile_prefs = payload.get("profile_prefs", [])
    if not isinstance(raw_overrides, list):
        raise ValueError("media_overrides must be a list")
    if not isinstance(raw_sessions, list):
        raise ValueError("watch_sessions must be a list")
    if not isinstance(raw_show_map, list):
        raise ValueError("show_map must be a list")
    if not isinstance(raw_upload_tags, list):
        raise ValueError("upload_tags must be a list")
    if not isinstance(raw_profile_prefs, list):
        raise ValueError("profile_prefs must be a list")
    if len(raw_overrides) > _MAX_EXPORT_OVERRIDES:
        raise ValueError(f"media_overrides exceeds maximum of {_MAX_EXPORT_OVERRIDES} items")
    if len(raw_sessions) > _MAX_EXPORT_WATCH_SESSIONS:
        raise ValueError(f"watch_sessions exceeds maximum of {_MAX_EXPORT_WATCH_SESSIONS} items")
    if len(raw_show_map) > _MAX_EXPORT_SHOW_MAP:
        raise ValueError(f"show_map exceeds maximum of {_MAX_EXPORT_SHOW_MAP} items")
    if len(raw_upload_tags) > _MAX_EXPORT_UPLOAD_TAGS:
        raise ValueError(f"upload_tags exceeds maximum of {_MAX_EXPORT_UPLOAD_TAGS} items")
    if len(raw_profile_prefs) > _MAX_EXPORT_PROFILE_PREFS:
        raise ValueError(f"profile_prefs exceeds maximum of {_MAX_EXPORT_PROFILE_PREFS} items")

    pp_params = []
    for idx, item in enumerate(raw_profile_prefs):
        if not isinstance(item, dict):
            raise ValueError(f"profile_prefs[{idx}] must be an object")
        clean_p = normalize_profile(item.get("profile", ""))
        if not clean_p:
            raise ValueError(f"profile_prefs[{idx}].profile must be 1-32 characters (a-z, 0-9, _ or -)")
        clean_q, clean_s = normalize_profile_pref_values(
            item.get("max_quality", ""), item.get("sort_order", "best")
        )
        pp_params.append((clean_p, clean_q, clean_s, _safe_finite_float(item.get("updated_at"), time.time())))

    ov_params = []
    for idx, item in enumerate(raw_overrides):
        if not isinstance(item, dict):
            raise ValueError(f"media_overrides[{idx}] must be an object")
        (
            norm_key,
            clean_title,
            clean_imdb,
            clean_year,
            clean_type,
            clean_notes,
            clean_poster,
            clean_desc,
            clean_ep_map,
            clean_anime_id,
        ) = _validate_override_fields(
            item.get("match_key", ""),
            title=item.get("title", ""),
            imdb_id=item.get("imdb_id", ""),
            year=item.get("year"),
            media_type=item.get("media_type", ""),
            notes=item.get("notes", ""),
            poster_url=item.get("poster_url", ""),
            description=item.get("description", ""),
            episode_map=item.get("episode_map", ""),
            anime_id=item.get("anime_id", ""),
        )
        updated_at = _safe_finite_float(item.get("updated_at"), time.time())
        ov_params.append((
            norm_key,
            clean_title,
            clean_imdb,
            clean_year,
            clean_type,
            clean_notes,
            updated_at,
            clean_poster,
            clean_desc,
            clean_ep_map,
            clean_anime_id,
        ))

    ws_params = []
    for idx, item in enumerate(raw_sessions):
        if not isinstance(item, dict):
            raise ValueError(f"watch_sessions[{idx}] must be an object")
        file_key = _CONTROL_CHAR_RE.sub("", str(item.get("file_key") or "")).strip()
        if not file_key or len(file_key) > 300:
            raise ValueError(f"watch_sessions[{idx}].file_key is invalid")
        kind = str(item.get("kind") or "movie").strip().lower()
        if kind not in ("movie", "series"):
            raise ValueError(f"watch_sessions[{idx}].kind must be 'movie' or 'series'")
        raw_poster = item.get("poster")
        poster_val = _validate_poster_url(raw_poster) if isinstance(raw_poster, str) and raw_poster.strip() else None
        raw_show_meta = item.get("show_meta_id")
        show_meta_val = _CONTROL_CHAR_RE.sub("", raw_show_meta).strip()[:128] if isinstance(raw_show_meta, str) and raw_show_meta.strip() else None
        raw_show_name = item.get("show_name")
        show_name_val = _CONTROL_CHAR_RE.sub("", raw_show_name).strip()[:300] if isinstance(raw_show_name, str) and raw_show_name.strip() else None
        raw_show_poster = item.get("show_poster")
        show_poster_val = _validate_poster_url(raw_show_poster) if isinstance(raw_show_poster, str) and raw_show_poster.strip() else None
        completed = 1 if bool(item.get("completed")) else 0
        raw_prof = item.get("profile")
        raw_prof_str = str(raw_prof).strip() if isinstance(raw_prof, str) else ""
        prof = normalize_profile(raw_prof_str)
        if raw_prof_str and not prof:
            raise ValueError(f"watch_sessions[{idx}].profile is invalid")
        ws_params.append((
            file_key,
            _CONTROL_CHAR_RE.sub("", str(item.get("meta_id") or "")).strip()[:300],
            _CONTROL_CHAR_RE.sub("", str(item.get("display_name") or "")).strip()[:300],
            poster_val,
            kind,
            show_meta_val,
            show_name_val,
            show_poster_val,
            _safe_nonneg_int(item.get("total_bytes"), 0),
            _safe_nonneg_int(item.get("max_pos"), 0),
            _safe_nonneg_int(item.get("last_pos"), 0),
            max(1, _safe_nonneg_int(item.get("play_count"), 1)),
            _safe_finite_float(item.get("started_at"), 0.0),
            _safe_finite_float(item.get("last_seen"), 0.0),
            completed,
            _safe_nonneg_int(item.get("seek_count"), 0),
            _safe_nonneg_int(item.get("bytes_sent"), 0),
            prof,
        ))

    sm_params = []
    for idx, item in enumerate(raw_show_map):
        if not isinstance(item, dict):
            raise ValueError(f"show_map[{idx}] must be an object")
        cid = str(item.get("chat_id") or "").strip()
        if not cid or len(cid) > 64:
            raise ValueError(f"show_map[{idx}].chat_id is invalid")
        mid_raw = item.get("msg_id")
        if isinstance(mid_raw, bool):
            raise ValueError(f"show_map[{idx}].msg_id must be a positive integer")
        try:
            mid = int(mid_raw)
        except (TypeError, ValueError):
            raise ValueError(f"show_map[{idx}].msg_id must be a positive integer")
        if mid <= 0:
            raise ValueError(f"show_map[{idx}].msg_id must be a positive integer")
        sm_params.append((
            cid,
            mid,
            str(item.get("show_meta_id") or "").strip()[:128],
            str(item.get("show_name") or "").strip()[:300],
        ))

    ut_params = []
    for idx, item in enumerate(raw_upload_tags):
        if not isinstance(item, dict):
            raise ValueError(f"upload_tags[{idx}] must be an object")
        try:
            cid_str, mid_int = _validate_upload_chat_msg(item.get("chat_id"), item.get("msg_id"))
            meta = _validate_upload_meta(
                title=item.get("title", ""),
                imdb_id=item.get("imdb_id", ""),
                anime_id=item.get("anime_id", ""),
                year=item.get("year"),
                media_type=item.get("media_type", "movie"),
                season=item.get("season"),
                episode=item.get("episode"),
                poster_url=item.get("poster_url", ""),
                description=item.get("description", ""),
                notes=item.get("notes", ""),
                session_id=item.get("session_id", ""),
            )
        except ValueError as exc:
            raise ValueError(f"upload_tags[{idx}]: {exc}")
        tagged_at = _safe_finite_float(item.get("tagged_at"), time.time())
        ut_params.append((
            cid_str,
            mid_int,
            meta["title"],
            meta["imdb_id"],
            meta["anime_id"],
            meta["year"],
            meta["media_type"],
            meta["season"],
            meta["episode"],
            meta["poster_url"],
            meta["description"],
            meta["session_id"],
            meta["notes"],
            tagged_at,
        ))

    if conn is None:
        raise RuntimeError("Cache database is not initialized")

    strategy = str(merge_strategy if merge_strategy is not None else "newer_wins").strip().lower()
    if strategy == "":
        strategy = "newer_wins"
    if strategy not in ("newer_wins", "replace"):
        raise ValueError("merge_strategy must be 'newer_wins' or 'replace'")
    use_newer_wins = strategy != "replace"
    with _db_lock:
        try:
            if ov_params:
                ov_sql = (
                    "INSERT INTO media_overrides "
                    "(match_key, title, imdb_id, year, media_type, notes, updated_at, "
                    "poster_url, description, episode_map, anime_id) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(match_key) DO UPDATE SET "
                    "title=excluded.title, imdb_id=excluded.imdb_id, year=excluded.year, "
                    "media_type=excluded.media_type, notes=excluded.notes, updated_at=excluded.updated_at, "
                    "poster_url=excluded.poster_url, description=excluded.description, "
                    "episode_map=excluded.episode_map, anime_id=excluded.anime_id "
                    "WHERE excluded.updated_at >= media_overrides.updated_at"
                    if use_newer_wins else
                    "INSERT OR REPLACE INTO media_overrides "
                    "(match_key, title, imdb_id, year, media_type, notes, updated_at, "
                    "poster_url, description, episode_map, anime_id) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                )
                conn.executemany(ov_sql, ov_params)
            if ws_params:
                ws_sql = (
                    "INSERT INTO watch_sessions "
                    "(file_key, meta_id, display_name, poster, kind, show_meta_id, show_name, show_poster, "
                    "total_bytes, max_pos, last_pos, play_count, started_at, last_seen, completed, "
                    "seek_count, bytes_sent, profile) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(file_key) DO UPDATE SET "
                    "meta_id=excluded.meta_id, display_name=excluded.display_name, poster=excluded.poster, "
                    "kind=excluded.kind, show_meta_id=excluded.show_meta_id, show_name=excluded.show_name, "
                    "show_poster=excluded.show_poster, total_bytes=excluded.total_bytes, "
                    "max_pos=excluded.max_pos, last_pos=excluded.last_pos, play_count=excluded.play_count, "
                    "started_at=excluded.started_at, last_seen=excluded.last_seen, completed=excluded.completed, "
                    "seek_count=excluded.seek_count, bytes_sent=excluded.bytes_sent, profile=excluded.profile "
                    "WHERE excluded.last_seen >= watch_sessions.last_seen"
                    if use_newer_wins else
                    "INSERT OR REPLACE INTO watch_sessions "
                    "(file_key, meta_id, display_name, poster, kind, show_meta_id, show_name, show_poster, "
                    "total_bytes, max_pos, last_pos, play_count, started_at, last_seen, completed, "
                    "seek_count, bytes_sent, profile) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
                )
                conn.executemany(ws_sql, ws_params)
            if sm_params:
                conn.executemany(
                    "INSERT OR REPLACE INTO show_map (chat_id, msg_id, show_meta_id, show_name) VALUES (?, ?, ?, ?)",
                    sm_params,
                )
            if ut_params:
                ut_sql = (
                    "INSERT INTO upload_tags "
                    "(chat_id, msg_id, title, imdb_id, anime_id, year, media_type, "
                    "season, episode, poster_url, description, session_id, notes, tagged_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(chat_id, msg_id) DO UPDATE SET "
                    "title=excluded.title, imdb_id=excluded.imdb_id, anime_id=excluded.anime_id, "
                    "year=excluded.year, media_type=excluded.media_type, season=excluded.season, "
                    "episode=excluded.episode, poster_url=excluded.poster_url, "
                    "description=excluded.description, session_id=excluded.session_id, "
                    "notes=excluded.notes, tagged_at=excluded.tagged_at "
                    "WHERE excluded.tagged_at >= upload_tags.tagged_at"
                    if use_newer_wins else
                    "INSERT OR REPLACE INTO upload_tags "
                    "(chat_id, msg_id, title, imdb_id, anime_id, year, media_type, "
                    "season, episode, poster_url, description, session_id, notes, tagged_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                )
                conn.executemany(ut_sql, ut_params)
            if pp_params:
                pp_sql = (
                    "INSERT INTO profile_prefs (profile, max_quality, sort_order, updated_at) "
                    "VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(profile) DO UPDATE SET "
                    "max_quality=excluded.max_quality, sort_order=excluded.sort_order, "
                    "updated_at=excluded.updated_at "
                    "WHERE excluded.updated_at >= profile_prefs.updated_at"
                    if use_newer_wins else
                    "INSERT OR REPLACE INTO profile_prefs (profile, max_quality, sort_order, updated_at) "
                    "VALUES (?, ?, ?, ?)"
                )
                conn.executemany(pp_sql, pp_params)
            conn.commit()
            _overrides_cache = None
            return {
                "ok": True,
                "imported_overrides": len(ov_params),
                "imported_watch_sessions": len(ws_params),
                "imported_show_map": len(sm_params),
                "imported_upload_tags": len(ut_params),
                "imported_profile_prefs": len(pp_params),
            }
        except Exception:
            _safe_rollback_locked()
            raise


def get_stats() -> dict:
    if conn is None:
        return {}
    try:
        now_wall = time.time()
        with _db_lock:
            n_cache = conn.execute("SELECT COUNT(*) FROM kv_cache").fetchone()[0]
            n_expired = conn.execute(
                "SELECT COUNT(*) FROM kv_cache WHERE expires > 0 AND expires < ?", (now_wall,)
            ).fetchone()[0]
            n_sessions = conn.execute("SELECT COUNT(*) FROM watch_sessions").fetchone()[0]
            n_profiles = conn.execute(
                "SELECT COUNT(DISTINCT profile) FROM watch_sessions WHERE profile IS NOT NULL AND profile != ''"
            ).fetchone()[0]
            n_shows = conn.execute("SELECT COUNT(DISTINCT show_meta_id) FROM show_map").fetchone()[0]
            n_indexed = conn.execute("SELECT COUNT(*) FROM channel_messages").fetchone()[0]
            n_overrides = conn.execute("SELECT COUNT(*) FROM media_overrides").fetchone()[0]
            n_cursors = conn.execute("SELECT COUNT(*) FROM channel_cursors").fetchone()[0]
            n_upload_tags = conn.execute("SELECT COUNT(*) FROM upload_tags").fetchone()[0]
            sess_row = conn.execute(
                "SELECT value, expires FROM kv_cache WHERE ns=? AND key=?",
                (_UPLOAD_SESSION_NS, _UPLOAD_SESSION_KEY),
            ).fetchone()
            active_upload_session = False
            if sess_row:
                try:
                    sess_obj = json.loads(sess_row[0])
                    if isinstance(sess_obj, dict):
                        db_exp = _safe_finite_float(sess_row[1], 0.0)
                        s_exp = _safe_finite_float(sess_obj.get("expires_at"), db_exp)
                        active_upload_session = s_exp > now_wall and (db_exp <= 0.0 or db_exp > now_wall)
                except Exception:
                    active_upload_session = False
        bw = get_monthly_bandwidth()
        db_size = 0
        for suffix in ("", "-wal"):
            p = DB_PATH + suffix
            try:
                if os.path.exists(p):
                    db_size += os.path.getsize(p)
            except OSError:
                pass
        return {
            "cached_entries": n_cache,
            "expired_entries": n_expired,
            "watch_sessions": n_sessions,
            "profiles_count": n_profiles,
            "tracked_shows": n_shows,
            "indexed_messages": n_indexed,
            "fts_enabled": bool(_fts_enabled),
            "overrides_count": n_overrides,
            "upload_tags_count": n_upload_tags,
            "active_upload_session": active_upload_session,
            "channel_cursors_count": n_cursors,
            "bandwidth": bw,
            "db_size_bytes": db_size,
            "db_path": DB_PATH,
        }
    except Exception as e:
        logger.debug(f"get_stats failed: {e}")
        return {}


def friendly_ts(epoch: float) -> str:
    try:
        return datetime.fromtimestamp(float(epoch), tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    except Exception:
        return "unknown"

