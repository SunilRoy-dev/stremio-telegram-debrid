"""
SQLite-backed cache and watch history store.
Persists search results, message metadata, ZIP listings, and playback progress
across restarts so Telegram API calls stay minimal.
"""

import os
import json
import time
import sqlite3
import logging
import re
import threading
import unicodedata
from datetime import datetime, timezone
from typing import List, Optional

from utils import parse_split_info, get_message_filename

logger = logging.getLogger("cache")

_DEFAULT_DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "addon_cache.db")

conn = None
_db_lock = threading.RLock()
DB_PATH = _DEFAULT_DB


class MediaInfo:
    """Lightweight stand-in for pyrogram media metadata."""

    def __init__(self, file_name, file_size, mime_type):
        self.file_name = file_name
        self.file_size = file_size
        self.mime_type = mime_type


class ChatInfo:
    def __init__(self, chat_id):
        self.id = chat_id


class CachedMessage:
    """Lightweight stand-in for pyrogram Message objects restored from cache."""

    def __init__(self, msg_id, chat_id, kind, file_name, file_size, mime_type, caption, date):
        self.id = msg_id
        self.chat = ChatInfo(chat_id)
        media = MediaInfo(file_name, file_size, mime_type) if kind else None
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
    )


def _max_cache_entries() -> int:
    try:
        from config import Config
        return max(200, int(getattr(Config, "CACHE_MAX_ENTRIES", 5000) or 5000))
    except Exception:
        return 5000


_SCHEMA_VERSION = 2
_PRUNE_INTERVAL_S = 300.0
_PRUNE_EVERY_WRITES = 100
_last_prune_mono = 0.0
_writes_since_prune = 0
_fts_enabled = False


_APOSTROPHE_RE = re.compile(r"['\u2019]+")
_SEP_RE = re.compile(r"[._\-]+")
_NON_WORD_SEP_RE = re.compile(r"[\W_]+", re.UNICODE)
_IMDB_ID_RE = re.compile(r"^tt\d{4,12}$", re.IGNORECASE)
_VIDEO_EXT_RE = re.compile(r"\.(?:mp4|mkv|avi|mov|wmv|flv|webm|ts|m2ts|m4v)$", re.IGNORECASE)
_SUB_EXT_RE = re.compile(r"\.(?:srt|vtt)$", re.IGNORECASE)
_COMPANION_SUB_TAG_RE = re.compile(
    r"(?:[._\- ]+(?:eng|en|en-us|en-gb|english|spa|es|es-419|spanish|fre|fr|fr-fr|french|"
    r"hin|hi|hi-in|hindi|tam|tel|mal|kan|por|pt|pt-br|ger|deu|de|de-de|ita|rus|jpn|kor|"
    r"chi|zho|zh-cn|zh-tw|ara|dut|nld|pol|tur|ind|sdh|forced|cc|sub|subtitle|srt|vtt))+$",
    re.IGNORECASE,
)
_norm_conn_id = None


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
    src_rows = c.execute("SELECT rowid, chat_id, msg_id, file_name, caption FROM channel_messages").fetchall()
    if src_rows:
        _fts_insert_rows_locked(
            c,
            [(r[0], r[1], r[2], _fts_row_text(r[3], r[4])) for r in src_rows],
        )


def _ensure_norm_func(c: sqlite3.Connection):
    global _norm_conn_id
    if _norm_conn_id == id(c):
        return
    try:
        c.create_function("norm_text", 1, _normalize_search_text, deterministic=True)
    except TypeError:
        c.create_function("norm_text", 1, _normalize_search_text)
    _norm_conn_id = id(c)


def _open_and_migrate(path: str) -> sqlite3.Connection:
    global _fts_enabled
    c = sqlite3.connect(path, timeout=30.0, check_same_thread=False)
    c.execute("PRAGMA busy_timeout=5000")
    check = c.execute("PRAGMA quick_check(1)").fetchone()
    if not check or str(check[0]).lower() != "ok":
        c.close()
        raise sqlite3.DatabaseError(f"SQLite quick_check failed: {check}")
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA synchronous=NORMAL")
    c.execute("PRAGMA temp_store=MEMORY")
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
            completed INTEGER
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
            updated_at REAL NOT NULL DEFAULT 0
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
    c.execute("CREATE INDEX IF NOT EXISTS idx_kv_expires ON kv_cache (expires)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_kv_ns_expires ON kv_cache (ns, expires)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_chan_date ON channel_messages (chat_id, date DESC, msg_id DESC)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_chan_all_date ON channel_messages (date DESC, msg_id DESC)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_watch_kind_seen ON watch_sessions (kind, last_seen DESC)")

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


def _backup_corrupt_db(path: str):
    ts = int(time.time())
    for suffix in ("", "-wal", "-shm"):
        src = path + suffix
        if os.path.exists(src):
            dst = f"{src}.corrupt.{ts}"
            try:
                os.replace(src, dst)
                logger.warning(f"Moved corrupted SQLite file {src} -> {dst}")
            except OSError as e:
                logger.warning(f"Failed moving corrupted SQLite file {src}: {e}")


def init(db_path: str = None):
    global conn, DB_PATH, _last_prune_mono, _writes_since_prune
    if db_path:
        DB_PATH = db_path
    db_dir = os.path.dirname(DB_PATH)
    if db_dir:
        os.makedirs(db_dir, exist_ok=True)
    with _db_lock:
        if conn is not None:
            return
        try:
            conn = _open_and_migrate(DB_PATH)
        except sqlite3.DatabaseError as e:
            logger.error(f"Database at {DB_PATH} appears corrupted ({e}); rebuilding fresh cache DB")
            _backup_corrupt_db(DB_PATH)
            conn = _open_and_migrate(DB_PATH)
        _last_prune_mono = time.monotonic()
        _writes_since_prune = 0
        logger.info(f"Persistent cache initialized at {DB_PATH} (fts5={_fts_enabled})")


def close():
    global conn, _norm_conn_id, _fts_enabled
    with _db_lock:
        if conn is not None:
            try:
                conn.commit()
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except Exception:
                pass
            try:
                conn.close()
            except Exception:
                pass
            conn = None
            _norm_conn_id = None
            _fts_enabled = False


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
    row = conn.execute("SELECT COUNT(*) FROM kv_cache WHERE ns != 'wizard_session'").fetchone()
    count = int(row[0] or 0) if row else 0
    if count > max_entries:
        excess = count - max_entries
        conn.execute(
            "DELETE FROM kv_cache WHERE rowid IN ("
            "SELECT rowid FROM kv_cache WHERE ns != 'wizard_session' "
            "ORDER BY expires ASC LIMIT ?"
            ")",
            (excess,),
        )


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
        with _db_lock:
            conn.execute(
                "INSERT OR REPLACE INTO kv_cache (ns, key, value, expires) VALUES (?, ?, ?, ?)",
                (ns, key, payload, now_wall + safe_ttl),
            )
            _maybe_prune_locked(now_wall)
            conn.commit()
    except Exception as e:
        logger.debug(f"cache_set failed for {ns}:{key}: {e}")


def cache_delete(ns: str, key: str) -> None:
    if conn is None:
        return
    try:
        with _db_lock:
            conn.execute("DELETE FROM kv_cache WHERE ns=? AND key=?", (ns, key))
            conn.commit()
    except Exception as e:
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


def clear_search_cache() -> None:
    if conn is None:
        return
    try:
        with _db_lock:
            conn.execute("DELETE FROM kv_cache WHERE ns IN ('search', 'neg:search')")
            conn.commit()
    except Exception as e:
        logger.debug(f"clear_search_cache failed: {e}")


def clear_search_caches_only() -> int:
    """Clear only search and negative-lookup caches, preserving history, overrides, and index."""
    if conn is None:
        return 0
    try:
        with _db_lock:
            cur = conn.execute(
                "DELETE FROM kv_cache WHERE ns IN ('search', 'neg:search', 'neg:tg_search', 'neg:msg')"
            )
            deleted = max(0, int(cur.rowcount or 0))
            conn.commit()
        return deleted
    except Exception as e:
        logger.debug(f"clear_search_caches_only failed: {e}")
        return 0


def _cursor_touch_locked(
    chat_id_str: str,
    last_msg_id: Optional[int] = None,
    last_event_at: Optional[float] = None,
    last_sync_at: Optional[float] = None,
) -> None:
    cnt_row = conn.execute(
        "SELECT COUNT(*), COALESCE(MAX(msg_id), 0) FROM channel_messages WHERE chat_id=?",
        (chat_id_str,),
    ).fetchone()
    indexed_count = int(cnt_row[0] or 0) if cnt_row else 0
    db_max_id = int(cnt_row[1] or 0) if cnt_row else 0
    prev = conn.execute(
        "SELECT last_msg_id, last_event_at, last_sync_at FROM channel_cursors WHERE chat_id=?",
        (chat_id_str,),
    ).fetchone()
    prev_msg = int(prev[0] or 0) if prev else 0
    prev_ev = float(prev[1] or 0.0) if prev else 0.0
    prev_sy = float(prev[2] or 0.0) if prev else 0.0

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
        "(chat_id, last_msg_id, last_event_at, last_sync_at, indexed_count) "
        "VALUES (?, ?, ?, ?, ?)",
        (chat_id_str, new_msg, new_ev, new_sy, indexed_count),
    )


def channel_cursor_update(
    chat_id,
    last_msg_id: Optional[int] = None,
    last_event_at: Optional[float] = None,
    last_sync_at: Optional[float] = None,
) -> None:
    if conn is None or chat_id is None:
        return
    try:
        with _db_lock:
            _cursor_touch_locked(
                str(chat_id),
                last_msg_id=last_msg_id,
                last_event_at=last_event_at,
                last_sync_at=last_sync_at,
            )
            conn.commit()
    except Exception as e:
        logger.debug(f"channel_cursor_update failed: {e}")


def channel_cursors_get() -> List[dict]:
    if conn is None:
        return []
    try:
        with _db_lock:
            rows = conn.execute(
                "SELECT chat_id, last_msg_id, last_event_at, last_sync_at, indexed_count "
                "FROM channel_cursors ORDER BY chat_id ASC"
            ).fetchall()
        return [
            {
                "chat_id": _coerce_chat_id(r[0]),
                "last_msg_id": int(r[1] or 0),
                "last_event_at": float(r[2] or 0.0),
                "last_sync_at": float(r[3] or 0.0),
                "indexed_count": int(r[4] or 0),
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
            )
        except Exception:
            continue
    if not rows_by_pk:
        return 0
    try:
        changed = []
        old_rowids = []
        affected_max_ids = {}
        with _db_lock:
            for pk, row in rows_by_pk.items():
                cur = conn.execute(
                    "SELECT rowid, kind, file_name, file_size, mime_type, caption, date "
                    "FROM channel_messages WHERE chat_id=? AND msg_id=?",
                    pk,
                ).fetchone()
                if cur is None or cur[1:] != row[2:]:
                    changed.append(row)
                    if cur is not None:
                        old_rowids.append(cur[0])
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
                    "(chat_id, msg_id, kind, file_name, file_size, mime_type, caption, date) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    row,
                )
                if _fts_enabled:
                    fts_rows.append((cur_ins.lastrowid, row[0], row[1], _fts_row_text(row[3], row[6])))
            if _fts_enabled and fts_rows:
                _fts_insert_rows_locked(conn, fts_rows)
            for cid_str, max_mid in affected_max_ids.items():
                _cursor_touch_locked(cid_str, last_msg_id=max_mid)
            conn.execute("DELETE FROM kv_cache WHERE ns IN ('search', 'neg:search')")
            conn.commit()
        return len(changed)
    except Exception as e:
        logger.debug(f"channel_upsert_messages failed: {e}")
        return 0


def channel_delete_messages(chat_id, msg_ids: list) -> None:
    if conn is None or not msg_ids:
        return
    try:
        cid_str = str(chat_id)
        params = [(cid_str, int(mid)) for mid in msg_ids]
        with _db_lock:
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
            deleted = cur.rowcount or 0
            if _fts_enabled and old_rowids:
                _fts_delete_rowids_locked(conn, old_rowids)
            if deleted > 0:
                _cursor_touch_locked(cid_str)
                conn.execute("DELETE FROM kv_cache WHERE ns IN ('search', 'neg:search')")
            conn.commit()
    except Exception as e:
        logger.debug(f"channel_delete_messages failed: {e}")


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
    (falling back gracefully to norm_text LIKE and conservative typo matching),
    preserving accent/apostrophe folding and split-part sibling grouping.
    """
    if conn is None or not chat_ids:
        return []
    safe_limit = max(1, min(int(limit or 150), 1000))
    str_ids = [str(c) for c in chat_ids]
    placeholders = ",".join("?" for _ in str_ids)
    q_tokens = [t for t in _norm_text_py(query or "").split() if t]
    norm_expr = "norm_text(COALESCE(file_name,'') || ' ' || COALESCE(caption,''))"

    rows = []
    try:
        with _db_lock:
            _ensure_norm_func(conn)
            if q_tokens:
                if _fts_enabled:
                    fts_q = _build_fts_prefix_query(q_tokens)
                    if fts_q:
                        try:
                            rows = conn.execute(
                                f"SELECT m.chat_id, m.msg_id, m.kind, m.file_name, m.file_size, "
                                f"m.mime_type, m.caption, m.date "
                                f"FROM channel_messages_fts "
                                f"JOIN channel_messages m ON m.rowid = channel_messages_fts.rowid "
                                f"WHERE channel_messages_fts MATCH ? AND m.chat_id IN ({placeholders}) "
                                f"ORDER BY m.date DESC, m.msg_id DESC LIMIT ?",
                                [fts_q] + list(str_ids) + [2000],
                            ).fetchall()
                        except sqlite3.OperationalError as fts_err:
                            logger.debug(f"FTS5 query fallback to LIKE: {fts_err}")
                            rows = []
                if not rows:
                    like_clauses = [f"{norm_expr} LIKE ? ESCAPE '\\'" for _ in q_tokens]
                    params = list(str_ids) + [f"%{_escape_like(tok)}%" for tok in q_tokens] + [2000]
                    rows = conn.execute(
                        f"SELECT chat_id, msg_id, kind, file_name, file_size, mime_type, caption, date "
                        f"FROM channel_messages WHERE chat_id IN ({placeholders}) "
                        f"AND {' AND '.join(like_clauses)} "
                        f"ORDER BY date DESC, msg_id DESC LIMIT ?",
                        params,
                    ).fetchall()
            else:
                rows = conn.execute(
                    f"SELECT chat_id, msg_id, kind, file_name, file_size, mime_type, caption, date "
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
            hay = _norm_text_py(f"{get_message_filename(m)} {m.caption or ''}")
            if all(tok in hay for tok in q_tokens):
                matched.append(m)
        if not matched and any(len(tok) >= 4 for tok in q_tokens):
            try:
                with _db_lock:
                    typo_rows = conn.execute(
                        f"SELECT chat_id, msg_id, kind, file_name, file_size, mime_type, caption, date "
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

    # Attach any split-part siblings via targeted SQL lookup instead of loading the entire table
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
                for cid_str, tok_sets in base_tokens_by_chat.items():
                    for toks in list(tok_sets)[:25]:
                        clauses = [f"{norm_expr} LIKE ? ESCAPE '\\'" for _ in toks]
                        params = [cid_str] + [f"%{_escape_like(t)}%" for t in toks] + [200]
                        sibling_rows.extend(
                            conn.execute(
                                f"SELECT chat_id, msg_id, kind, file_name, file_size, mime_type, caption, date "
                                f"FROM channel_messages WHERE chat_id=? "
                                f"AND {' AND '.join(clauses)} "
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
                    "SELECT chat_id, msg_id, kind, file_name, file_size, mime_type, caption, date "
                    "FROM channel_messages ORDER BY date DESC, msg_id DESC LIMIT ? OFFSET ?",
                    (safe_limit, safe_offset),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT chat_id, msg_id, kind, file_name, file_size, mime_type, caption, date "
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
            where_parts = ["(LOWER(COALESCE(file_name,'')) LIKE '%.srt' OR LOWER(COALESCE(file_name,'')) LIKE '%.vtt')"]
            params = []
            if chat_id is not None:
                where_parts.append("chat_id=?")
                params.append(str(chat_id))
            for tok in tokens:
                where_parts.append("norm_text(COALESCE(file_name,'')) LIKE ? ESCAPE '\\'")
                params.append(f"%{_escape_like(tok)}%")
            params.append(200)
            rows = conn.execute(
                f"SELECT chat_id, msg_id, kind, file_name, file_size, mime_type, caption, date "
                f"FROM channel_messages WHERE {' AND '.join(where_parts)} "
                f"ORDER BY date DESC, msg_id DESC LIMIT ?",
                params,
            ).fetchall()
    except Exception as e:
        logger.debug(f"channel_find_companion_subtitles failed: {e}")
        return []

    exact_matches = []
    base_matches = []
    for r in rows:
        fname = (r[3] or "").strip()
        if not fname.lower().endswith((".srt", ".vtt")):
            continue
        stem = _SUB_EXT_RE.sub("", fname)
        stem_clean = _COMPANION_SUB_TAG_RE.sub("", stem).strip(" ._-")
        sub_norm = _norm_text_py(stem_clean)
        if exact_norm and sub_norm == exact_norm:
            exact_matches.append(_row_to_msg_dict(r))
        elif split_norm and sub_norm == split_norm:
            base_matches.append(_row_to_msg_dict(r))
        else:
            sb, sp = parse_split_info(stem_clean)
            if sb and sp is not None and exact_norm and _norm_text_py(_VIDEO_EXT_RE.sub("", sb)) == exact_norm:
                base_matches.append(_row_to_msg_dict(r))
    return (exact_matches + base_matches)[:safe_limit]


def _row_to_override(r) -> dict:
    return {
        "match_key": r[0],
        "title": r[1] or "",
        "imdb_id": r[2] or "",
        "year": int(r[3]) if r[3] is not None else None,
        "media_type": r[4] or "",
        "notes": r[5] or "",
        "updated_at": float(r[6] or 0.0),
    }


def override_set(
    match_key: str,
    title: str = "",
    imdb_id: str = "",
    year=None,
    media_type: str = "",
    notes: str = "",
) -> dict:
    """Create or update a normalized manual title/IMDb override entry."""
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
    updated_at = time.time()

    if conn is None:
        return {}
    try:
        with _db_lock:
            conn.execute(
                "INSERT OR REPLACE INTO media_overrides "
                "(match_key, title, imdb_id, year, media_type, notes, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (norm_key, clean_title, clean_imdb, clean_year, clean_type, clean_notes, updated_at),
            )
            conn.commit()
        return {
            "match_key": norm_key,
            "title": clean_title,
            "imdb_id": clean_imdb,
            "year": clean_year,
            "media_type": clean_type,
            "notes": clean_notes,
            "updated_at": updated_at,
        }
    except Exception as e:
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
                "SELECT match_key, title, imdb_id, year, media_type, notes, updated_at "
                "FROM media_overrides WHERE match_key=?",
                (norm_key,),
            ).fetchone()
        return _row_to_override(row) if row else None
    except Exception as e:
        logger.debug(f"override_get failed: {e}")
        return None


def override_delete(match_key: str) -> bool:
    if conn is None:
        return False
    norm_key = _norm_text_py(str(match_key or "").strip()[:200])
    if not norm_key:
        return False
    try:
        with _db_lock:
            cur = conn.execute("DELETE FROM media_overrides WHERE match_key=?", (norm_key,))
            deleted = (cur.rowcount or 0) > 0
            conn.commit()
        return deleted
    except Exception as e:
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
                "SELECT match_key, title, imdb_id, year, media_type, notes, updated_at "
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
    try:
        with _db_lock:
            rows = conn.execute(
                "SELECT match_key, title, imdb_id, year, media_type, notes, updated_at "
                "FROM media_overrides ORDER BY LENGTH(match_key) DESC, updated_at DESC"
            ).fetchall()
    except Exception as e:
        logger.debug(f"override_match_text failed: {e}")
        return None
    for r in rows:
        key = r[0] or ""
        if not key:
            continue
        if key == norm_hay or f" {key} " in padded_hay:
            return _row_to_override(r)
    return None


def show_map_put(chat_id, msg_ids: list, show_meta_id: str, show_name: str):
    if conn is None or not msg_ids:
        return
    try:
        with _db_lock:
            conn.executemany(
                "INSERT OR REPLACE INTO show_map (chat_id, msg_id, show_meta_id, show_name) VALUES (?, ?, ?, ?)",
                [(str(chat_id), int(m), show_meta_id, show_name) for m in msg_ids],
            )
            conn.commit()
    except Exception as e:
        logger.debug(f"show_map_put failed: {e}")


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
) -> dict:
    """Record a byte-range playback position; returns notable events ('start', 'seek', 'progress')."""
    if conn is None or not file_key:
        return {"type": None}
    now = time.time()
    position = max(0, int(position or 0))
    event = {"type": "progress"}

    try:
        with _db_lock:
            row = conn.execute(
                "SELECT total_bytes, max_pos, last_pos, play_count, started_at, last_seen, completed, display_name "
                "FROM watch_sessions WHERE file_key=?",
                (file_key,),
            ).fetchone()

            if row is None:
                conn.execute(
                    "INSERT INTO watch_sessions (file_key, meta_id, display_name, poster, kind, show_meta_id, "
                    "show_name, show_poster, total_bytes, max_pos, last_pos, play_count, started_at, last_seen, completed) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (file_key, meta_id, display_name, poster, kind, None, None, None,
                     total_bytes, position, position, 1, now, now, 0),
                )
                event = {"type": "start", "play_count": 1, "position": position}
            else:
                (db_total, max_pos, last_pos, play_count, started_at, last_seen, _, db_name) = row
                new_session = (now - (last_seen or 0)) > _MIN_START_GAP
                if new_session:
                    play_count = (play_count or 0) + 1
                    started_at = now
                    max_pos = position
                    event = {"type": "start", "play_count": play_count, "position": position}
                elif abs(position - (last_pos or 0)) > _SEEK_THRESHOLD:
                    event = {
                        "type": "seek",
                        "play_count": play_count or 1,
                        "position": position,
                        "from_position": last_pos or 0,
                    }

                max_pos = max(max_pos or 0, position)
                name = display_name or db_name
                conn.execute(
                    "UPDATE watch_sessions SET meta_id=?, display_name=?, poster=?, kind=?, total_bytes=?, "
                    "max_pos=?, last_pos=?, play_count=?, started_at=?, last_seen=?, completed=0 WHERE file_key=?",
                    (meta_id, name, poster, kind, total_bytes or db_total, max_pos, position,
                     play_count or 1, started_at or now, now, file_key),
                )

            if kind == "series" and chat_id is not None and msg_id is not None:
                srow = conn.execute(
                    "SELECT show_meta_id, show_name FROM show_map WHERE chat_id=? AND msg_id=?",
                    (str(chat_id), int(msg_id)),
                ).fetchone()
                if srow and srow[0]:
                    conn.execute(
                        "UPDATE watch_sessions SET show_meta_id=?, show_name=?, kind='series' WHERE file_key=?",
                        (srow[0], srow[1], file_key),
                    )
            conn.commit()
    except Exception as e:
        logger.debug(f"record_watch failed: {e}")

    return event


def finalize_stale_sessions(idle_seconds: int = _STOP_IDLE) -> list:
    """Mark idle sessions as finalized so stop/finish events are logged once."""
    if conn is None:
        return []
    now = time.time()
    finalized = []
    try:
        with _db_lock:
            rows = conn.execute(
                "SELECT file_key, display_name, show_name, total_bytes, max_pos, play_count, last_seen, completed "
                "FROM watch_sessions WHERE completed=0 AND last_seen < ?",
                (now - idle_seconds,),
            ).fetchall()
            if rows:
                conn.execute(
                    "UPDATE watch_sessions SET completed=1 WHERE completed=0 AND last_seen < ?",
                    (now - idle_seconds,),
                )
                conn.commit()
        for r in rows:
            total = r[3] or 0
            max_pos = r[4] or 0
            progress = (max_pos / total * 100) if total else 0
            finalized.append({
                "file_key": r[0],
                "display_name": r[1],
                "show_name": r[2],
                "progress": round(progress, 1),
                "play_count": r[5] or 1,
                "last_seen": r[6],
                "finished": progress >= 92,
            })
    except Exception as e:
        logger.debug(f"finalize_stale_sessions failed: {e}")
    return finalized


def get_continue_watching(kind: str = "movie", limit: int = 20) -> list:
    """Return partially-watched items (0.5% - 95%), deduplicated by show/item, newest first."""
    if conn is None:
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
    try:
        with _db_lock:
            rows = conn.execute(
                "SELECT meta_id, display_name, poster, show_meta_id, show_name, show_poster, "
                "total_bytes, max_pos, play_count, last_seen, kind "
                "FROM watch_sessions WHERE kind=? ORDER BY last_seen DESC LIMIT ?",
                (kind, safe_limit * 4),
            ).fetchall()
        items = []
        seen_ids = set()
        for r in rows:
            total = r[6] or 0
            max_pos = r[7] or 0
            pct = (max_pos / total * 100) if total else 0
            if pct < 0.5 or pct > 95:
                continue
            dedup_id = r[3] if (kind == "series" and r[3]) else r[0]
            if not dedup_id or dedup_id in seen_ids:
                continue
            seen_ids.add(dedup_id)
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
            })
            if len(items) >= safe_limit:
                break
        return items
    except Exception as e:
        logger.debug(f"get_continue_watching failed: {e}")
        return []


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
            n_shows = conn.execute("SELECT COUNT(DISTINCT show_meta_id) FROM show_map").fetchone()[0]
            n_indexed = conn.execute("SELECT COUNT(*) FROM channel_messages").fetchone()[0]
            n_overrides = conn.execute("SELECT COUNT(*) FROM media_overrides").fetchone()[0]
            n_cursors = conn.execute("SELECT COUNT(*) FROM channel_cursors").fetchone()[0]
        try:
            db_size = os.path.getsize(DB_PATH) if os.path.exists(DB_PATH) else 0
        except OSError:
            db_size = 0
        return {
            "cached_entries": n_cache,
            "expired_entries": n_expired,
            "watch_sessions": n_sessions,
            "tracked_shows": n_shows,
            "indexed_messages": n_indexed,
            "fts_enabled": bool(_fts_enabled),
            "overrides_count": n_overrides,
            "channel_cursors_count": n_cursors,
            "db_size_bytes": db_size,
            "db_path": DB_PATH,
        }
    except Exception as e:
        logger.debug(f"get_stats failed: {e}")
        return {}


def format_player_position(position: int) -> str:
    if not position or position <= 0:
        return "0m"
    seconds = position / (5_000_000 / 8)
    m = int(seconds // 60) % 60
    h = int(seconds // 3600)
    if h > 0:
        return f"{h}h{m:02d}m"
    return f"{m}m"


def friendly_ts(epoch: float) -> str:
    try:
        return datetime.fromtimestamp(float(epoch), tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    except Exception:
        return "unknown"
