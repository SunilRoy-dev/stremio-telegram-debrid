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


_SCHEMA_VERSION = 1
_PRUNE_INTERVAL_S = 300.0
_PRUNE_EVERY_WRITES = 100
_last_prune_mono = 0.0
_writes_since_prune = 0


_APOSTROPHE_RE = re.compile(r"['\u2019]+")
_SEP_RE = re.compile(r"[._\-]+")
_norm_conn_id = None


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
    c.execute("CREATE INDEX IF NOT EXISTS idx_kv_expires ON kv_cache (expires)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_kv_ns_expires ON kv_cache (ns, expires)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_chan_date ON channel_messages (chat_id, date DESC, msg_id DESC)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_watch_kind_seen ON watch_sessions (kind, last_seen DESC)")
    ver_row = c.execute("PRAGMA user_version").fetchone()
    ver = int(ver_row[0] or 0) if ver_row else 0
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
        logger.info(f"Persistent cache initialized at {DB_PATH}")


def close():
    global conn, _norm_conn_id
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
        with _db_lock:
            for pk, row in rows_by_pk.items():
                cur = conn.execute(
                    "SELECT kind, file_name, file_size, mime_type, caption, date "
                    "FROM channel_messages WHERE chat_id=? AND msg_id=?",
                    pk,
                ).fetchone()
                if cur != row[2:]:
                    changed.append(row)
            if not changed:
                return 0
            conn.executemany(
                "INSERT OR REPLACE INTO channel_messages "
                "(chat_id, msg_id, kind, file_name, file_size, mime_type, caption, date) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                changed,
            )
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
        params = [(str(chat_id), int(mid)) for mid in msg_ids]
        with _db_lock:
            cur = conn.executemany(
                "DELETE FROM channel_messages WHERE chat_id=? AND msg_id=?",
                params,
            )
            deleted = cur.rowcount or 0
            if deleted > 0:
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


def _row_to_cached_msg(r) -> CachedMessage:
    return dict_to_msg({
        "chat_id": _coerce_chat_id(r[0]),
        "msg_id": r[1],
        "kind": r[2],
        "file_name": r[3],
        "file_size": r[4],
        "mime_type": r[5],
        "caption": r[6],
        "date": r[7],
    })


def channel_query_messages(chat_ids: list, query: str = "", limit: int = 150) -> list:
    """
    Search the local channel_messages index using SQL-level filtering and bounded
    limits, normalizing punctuation/underscores and keeping split-part siblings together.
    """
    if conn is None or not chat_ids:
        return []
    safe_limit = max(1, min(int(limit or 150), 1000))
    str_ids = [str(c) for c in chat_ids]
    placeholders = ",".join("?" for _ in str_ids)
    q_tokens = [t for t in _normalize_search_text(query or "").split() if t]
    norm_expr = "norm_text(COALESCE(file_name,'') || ' ' || COALESCE(caption,''))"

    try:
        with _db_lock:
            _ensure_norm_func(conn)
            if q_tokens:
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
            hay = _normalize_search_text(f"{get_message_filename(m)} {m.caption or ''}")
            if all(tok in hay for tok in q_tokens):
                matched.append(m)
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
