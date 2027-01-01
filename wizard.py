"""
Web configuration wizard (/configure) for setting up credentials and options
from a browser without editing environment variables.
"""

import asyncio
import hashlib
import inspect
import json
import logging
import math
import os
import re
import secrets
import shutil
import threading
import time
from types import SimpleNamespace
from typing import Callable, Optional
from urllib.parse import quote, urlparse

import markupsafe
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse

import cache
import config_store
from config import Config
from ratelimit import _client_ip
from utils import format_size

logger = logging.getLogger("wizard")

router = APIRouter()

WIZARD_COOKIE = "tg_wizard_session"
SESSION_TTL = 12 * 3600
MAX_SESSIONS = 50
LOGIN_WINDOW_SEC = 300
LOGIN_MAX_PER_IP = 5
LOGIN_MAX_GLOBAL = 50
LOGIN_MAX_GLOBAL_LOGIN = 100
MAX_FAILED_IPS = 1024
TEST_COOLDOWN_SEC = 5.0
SAVE_RESTART_COOLDOWN_SEC = 5.0
MAX_SMALL_BODY_BYTES = 65_536
MAX_SAVE_BODY_BYTES = 131_072
MAX_IMPORT_BYTES = MAX_SMALL_BODY_BYTES
MAX_RESTORE_BYTES = 2 * 1024 * 1024
MAX_EPISODE_MAP_CHARS = 4096
_FORM_CONTENT_TYPES = (
    "application/x-www-form-urlencoded",
    "multipart/form-data",
    "text/plain",
)
_ENV_SECRET_KEYS = frozenset({
    "API_ID",
    "API_HASH",
    "BOT_TOKEN",
    "USER_SESSION_STRING",
    "API_KEY",
    "TMDB_API_KEY",
    "TVDB_API_KEY",
    "TVDB_PIN",
    "CF_STREAM_SECRET",
    "GDRIVE_RCLONE_PASS",
    "CONFIG_PASSWORD",
})
_BLANK_PRESERVE_KEYS = frozenset({
    "TVDB_API_KEY",
    "TVDB_PIN",
    "CF_STREAM_SECRET",
    "GDRIVE_RCLONE_PASS",
})
_AUTH_SEM = asyncio.Semaphore(4)
_TG_RECONFIGURE_KEYS = (
    "API_ID",
    "API_HASH",
    "BOT_TOKEN",
    "USER_SESSION_STRING",
    "TELEGRAM_CHANNEL_ID",
    "LOG_CHANNEL_ID",
)

# Maps sha256(token) -> expiry epoch seconds (never stores raw session tokens).
_sessions: dict[str, float] = {}
# Per-IP failed attempts keyed by ip (login) or "claim:<ip>" (claim).
_failed_logins: dict[str, list[float]] = {}
# Global claim failures (kept separate from login global failures so bad traffic on one
# endpoint cannot lock out the other).
_global_failed_logins: list[float] = []
_global_login_failures: list[float] = []
_on_reconfigure: Optional[Callable] = None
_save_lock = asyncio.Lock()
_test_lock = asyncio.Lock()
_rclone_test_lock = asyncio.Lock()
_resync_lock = asyncio.Lock()
_backfill_lock = asyncio.Lock()
_last_test_at = 0.0
_last_rclone_test_at = 0.0
_last_backfill_at = 0.0
_last_scan_range_at = 0.0
_last_reconfigure_at = 0.0
_setup_token_log_lock = threading.Lock()
_logged_setup_token_id: Optional[tuple[str, str]] = None

_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")
_CTRL_OR_WS_RE = re.compile(r"[\s\x00-\x1f\x7f]")
_OVERRIDE_IMDB_RE = re.compile(r"^tt\d{4,12}$", re.IGNORECASE)
_OVERRIDE_ANIME_ID_RE = re.compile(r"^(?:kitsu|anilist|mal):\d{1,12}$", re.IGNORECASE)
_EP_MAP_KEY_RE = re.compile(r"^(?:\d{1,2}:\d{1,4}|\d{1,2}\*|\d{1,4})$")
_EP_MAP_VAL_RE = re.compile(r"^(?:\d{1,2}:\d{1,4}|abs:[+-]?\d{1,4}|[+-]\d{1,4})$", re.IGNORECASE)
_FANSUB_HEAD_RE = re.compile(r"^\s*(?:\[[^\]]{1,48}\]\s*)+")
_CRC_TAG_RE = re.compile(r"\s*\[[0-9A-Fa-f]{8}\](?=\s|$|\.|\[|\()")
_INCOMPAT_MEDIA_RE = re.compile(
    r"(?<![a-z0-9])(?:hevc|x265|h\.?265|av1|vp9|flac|dts|truehd|atmos|ac3|eac3)(?![a-z0-9])",
    re.IGNORECASE,
)


def set_on_reconfigure(cb: Callable):
    global _on_reconfigure
    _on_reconfigure = cb


def log_setup_token_if_needed() -> bool:
    """Create and log the one-time first-run setup token once per token/process."""
    global _logged_setup_token_id
    if getattr(Config, "DISABLE_WIZARD", False) or not config_store.is_first_run():
        return False
    token = config_store.get_or_create_setup_token()
    if not token:
        logger.error(
            "Unable to create or read first-run Setup Token in DATA_DIR (%s). "
            "Check directory permissions (e.g. UID 1000 in Docker) or set CONFIG_PASSWORD.",
            config_store.DATA_DIR,
        )
        return False
    token_id = (config_store.DATA_DIR, _hash_token(token))
    with _setup_token_log_lock:
        if _logged_setup_token_id == token_id:
            return False
        _logged_setup_token_id = token_id
    logger.warning("=" * 64)
    logger.warning("FIRST-RUN SETUP TOKEN (one-time, required to claim /configure):")
    logger.warning("  %s", token)
    logger.warning("Paste this token at /configure to set your owner password,")
    logger.warning("or set CONFIG_PASSWORD in your environment variables and restart.")
    logger.warning("=" * 64)
    return True


def _apply_security_headers(resp):
    """Apply safe headers for /configure without blocking HF Spaces iframes."""
    resp.headers.setdefault("Referrer-Policy", "no-referrer")
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Cache-Control", "no-store")
    resp.headers.setdefault(
        "Content-Security-Policy",
        "base-uri 'self'; object-src 'none'; frame-ancestors 'self' https://huggingface.co https://*.hf.space",
    )
    return resp


def _is_https(request: Request) -> bool:
    if request.url.scheme == "https":
        return True
    if getattr(Config, "TRUST_PROXY_HEADERS", False):
        proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
        return proto == "https"
    return False


def _set_wizard_cookie(resp: JSONResponse, request: Request, token: str):
    https = _is_https(request)
    resp.set_cookie(
        WIZARD_COOKIE,
        token,
        httponly=True,
        samesite="none" if https else "lax",
        secure=https,
        max_age=SESSION_TTL,
        path="/configure",
    )


def _ip_bucket_key(ip: str, scope: str) -> str:
    return f"claim:{ip}" if scope == "claim" else ip


def _prune_failed_logins(now: float):
    global _global_failed_logins, _global_login_failures
    cutoff = now - LOGIN_WINDOW_SEC
    _global_failed_logins = [t for t in _global_failed_logins if t > cutoff]
    _global_login_failures = [t for t in _global_login_failures if t > cutoff]
    stale = []
    for key, attempts in _failed_logins.items():
        kept = [t for t in attempts if t > cutoff]
        if kept:
            _failed_logins[key] = kept
        else:
            stale.append(key)
    for key in stale:
        _failed_logins.pop(key, None)
    if len(_failed_logins) > MAX_FAILED_IPS:
        overflow = len(_failed_logins) - MAX_FAILED_IPS
        oldest = sorted(_failed_logins.items(), key=lambda kv: kv[1][-1])[:overflow]
        for key, _ in oldest:
            _failed_logins.pop(key, None)


def _login_retry_after(ip: str, scope: str = "login") -> int:
    now = time.time()
    _prune_failed_logins(now)
    bucket_key = _ip_bucket_key(ip, scope)
    ip_attempts = _failed_logins.get(bucket_key, [])
    if len(ip_attempts) >= LOGIN_MAX_PER_IP:
        return max(1, int(ip_attempts[0] + LOGIN_WINDOW_SEC - now) + 1)
    if scope == "claim":
        if len(_global_failed_logins) >= LOGIN_MAX_GLOBAL:
            return max(1, int(_global_failed_logins[0] + LOGIN_WINDOW_SEC - now) + 1)
    else:
        if len(_global_login_failures) >= LOGIN_MAX_GLOBAL_LOGIN:
            return max(1, int(_global_login_failures[0] + LOGIN_WINDOW_SEC - now) + 1)
    return 0


def _record_failed_login(ip: str, scope: str = "login"):
    now = time.time()
    _prune_failed_logins(now)
    bucket_key = _ip_bucket_key(ip, scope)
    _failed_logins.setdefault(bucket_key, []).append(now)
    if scope == "claim":
        _global_failed_logins.append(now)
    else:
        _global_login_failures.append(now)


def _clear_failed_logins(ip: str, scope: str = "login"):
    _failed_logins.pop(_ip_bucket_key(ip, scope), None)


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _prune_sessions(now: float):
    expired = [h for h, exp in _sessions.items() if exp <= now]
    for h in expired:
        _sessions.pop(h, None)
    if len(_sessions) > MAX_SESSIONS:
        overflow = len(_sessions) - MAX_SESSIONS
        oldest = sorted(_sessions.items(), key=lambda kv: kv[1])[:overflow]
        for h, _ in oldest:
            _sessions.pop(h, None)


def _prune_sqlite_sessions(now: float):
    try:
        if getattr(cache, "conn", None) is not None:
            with cache._db_lock:
                cache.conn.execute(
                    "DELETE FROM kv_cache WHERE ns='wizard_session' AND expires > 0 AND expires <= ?",
                    (now,),
                )
                cache.conn.execute(
                    "DELETE FROM kv_cache WHERE ns='wizard_session' AND key NOT IN ("
                    "SELECT key FROM kv_cache WHERE ns='wizard_session' ORDER BY expires DESC LIMIT ?"
                    ")",
                    (MAX_SESSIONS,),
                )
                cache.conn.commit()
    except Exception:
        pass


def _issue_session() -> str:
    now = time.time()
    exp = now + SESSION_TTL
    _prune_sessions(now)
    token = secrets.token_urlsafe(32)
    tok_hash = _hash_token(token)
    _sessions[tok_hash] = exp
    _prune_sessions(now)
    try:
        cache.cache_set("wizard_session", tok_hash, {"exp": exp}, ttl=SESSION_TTL)
        _prune_sqlite_sessions(now)
    except Exception:
        pass
    return token


def _is_valid_token(token: str) -> bool:
    if not token or not isinstance(token, str):
        return False
    tok = token.strip()
    if not tok or len(tok) > 256:
        return False
    now = time.time()
    tok_hash = _hash_token(tok)
    exp = _sessions.get(tok_hash)
    if exp is not None:
        if exp > now:
            return True
        _sessions.pop(tok_hash, None)
        return False
    try:
        stored_exp = None
        if getattr(cache, "conn", None) is not None:
            with cache._db_lock:
                row = cache.conn.execute(
                    "SELECT value, expires FROM kv_cache WHERE ns='wizard_session' AND key=?",
                    (tok_hash,),
                ).fetchone()
            if not row:
                return False
            raw_val, row_expires = row[0], row[1]
            try:
                parsed = json.loads(raw_val) if isinstance(raw_val, str) else raw_val
            except Exception:
                parsed = None
            if isinstance(parsed, dict) and "exp" in parsed:
                stored_exp = _safe_float(parsed.get("exp"), 0.0)
            elif isinstance(parsed, (int, float)) and not isinstance(parsed, bool):
                stored_exp = _safe_float(parsed, 0.0)
            else:
                stored_exp = _safe_float(row_expires, 0.0)
            if stored_exp <= now:
                _revoke_token(tok)
                return False
        else:
            cached = cache.cache_get("wizard_session", tok_hash)
            if not cached:
                return False
            if isinstance(cached, dict) and "exp" in cached:
                stored_exp = _safe_float(cached.get("exp"), 0.0)
            elif isinstance(cached, (int, float)) and not isinstance(cached, bool):
                stored_exp = _safe_float(cached, 0.0)
            else:
                stored_exp = now + SESSION_TTL
            if stored_exp <= now:
                return False
        _prune_sessions(now)
        _sessions[tok_hash] = stored_exp
        _prune_sessions(now)
        return True
    except Exception:
        pass
    return False


def _revoke_token(token: str):
    if not token or not isinstance(token, str):
        return
    tok = token.strip()
    if not tok:
        return
    tok_hash = _hash_token(tok)
    _sessions.pop(tok_hash, None)
    try:
        del_fn = getattr(cache, "cache_delete", None)
        if callable(del_fn):
            del_fn("wizard_session", tok_hash)
            del_fn("wizard_session", tok)
        elif getattr(cache, "conn", None) is not None:
            with cache._db_lock:
                cache.conn.execute(
                    "DELETE FROM kv_cache WHERE ns='wizard_session' AND key IN (?, ?)",
                    (tok_hash, tok),
                )
                cache.conn.commit()
    except Exception:
        pass


def _clear_all_sessions():
    _sessions.clear()
    try:
        if getattr(cache, "conn", None) is not None:
            with cache._db_lock:
                cache.conn.execute("DELETE FROM kv_cache WHERE ns='wizard_session'")
                cache.conn.commit()
    except Exception:
        pass


def _extract_header_token(request: Request) -> str:
    header_token = request.headers.get("x-wizard-token", "").strip()
    if header_token:
        return header_token
    auth = request.headers.get("authorization", "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return ""


def _authorized(request: Request) -> bool:
    if _is_valid_token(request.cookies.get(WIZARD_COOKIE, "")):
        return True
    if _is_valid_token(_extract_header_token(request)):
        return True
    return False


def _check_csrf(request: Request) -> Optional[JSONResponse]:
    """Block cross-site cookie-only POSTs (e.g. SameSite=None form submissions)."""
    header_tok = _extract_header_token(request)
    if header_tok and _is_valid_token(header_tok):
        return None
    sec_fetch = request.headers.get("sec-fetch-site", "").strip().lower()
    if sec_fetch == "cross-site":
        return _apply_security_headers(
            JSONResponse({"detail": "Cross-site request blocked"}, status_code=403)
        )
    host = request.headers.get("host", "").strip().lower()
    origin = request.headers.get("origin", "").strip()
    if origin:
        if origin.lower() == "null":
            return _apply_security_headers(
                JSONResponse({"detail": "Cross-site request blocked"}, status_code=403)
            )
        origin_host = urlparse(origin).netloc.lower()
        if not origin_host or not host or origin_host != host:
            return _apply_security_headers(
                JSONResponse({"detail": "Cross-site request blocked"}, status_code=403)
            )
    else:
        referer = request.headers.get("referer", "").strip()
        if referer:
            ref_host = urlparse(referer).netloc.lower()
            if not ref_host or not host or ref_host != host:
                return _apply_security_headers(
                    JSONResponse({"detail": "Cross-site request blocked"}, status_code=403)
                )
    return None


def _is_form_content_type(request: Request) -> bool:
    ctype = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    return ctype in _FORM_CONTENT_TYPES


async def _read_json_limited(
    request: Request,
    max_bytes: int,
    allow_empty: bool = False,
) -> tuple[Optional[object], Optional[JSONResponse]]:
    """Read and decode a JSON request body while strictly enforcing max_bytes."""
    cl_raw = request.headers.get("content-length")
    if cl_raw is not None:
        try:
            if int(cl_raw.strip()) > max_bytes:
                return None, _apply_security_headers(
                    JSONResponse({"ok": False, "detail": "Request payload is too large."}, status_code=413)
                )
        except (TypeError, ValueError):
            pass

    buf = bytearray()
    async for chunk in request.stream():
        if not chunk:
            continue
        buf.extend(chunk)
        if len(buf) > max_bytes:
            return None, _apply_security_headers(
                JSONResponse({"ok": False, "detail": "Request payload is too large."}, status_code=413)
            )

    if not buf or not buf.strip():
        if allow_empty:
            return {}, None
        return None, _apply_security_headers(
            JSONResponse({"ok": False, "detail": "Invalid JSON body"}, status_code=400)
        )

    def _reject_constant(val: str):
        raise ValueError(f"Unsupported JSON constant: {val}")

    try:
        parsed = json.loads(buf.decode("utf-8"), parse_constant=_reject_constant)
    except (UnicodeDecodeError, ValueError):
        return None, _apply_security_headers(
            JSONResponse({"ok": False, "detail": "Invalid JSON body"}, status_code=400)
        )
    return parsed, None


def _sanitize_error(err: Exception, secrets_list: list[str] = ()) -> str:
    msg = str(err) or type(err).__name__
    for s in secrets_list:
        if s and len(s) >= 4:
            msg = msg.replace(s, "[redacted]")
    msg = _CTRL_RE.sub(" ", msg).strip()
    if len(msg) > 220:
        msg = msg[:217] + "..."
    return msg


def _safe_stats() -> dict:
    try:
        stats = cache.get_stats()
        return stats if isinstance(stats, dict) else {}
    except Exception:
        return {}


def _build_base_url(request: Optional[Request] = None) -> str:
    from config import get_effective_addon_url
    base = get_effective_addon_url()
    if not base and request is not None:
        scheme = "https" if _is_https(request) else request.url.scheme
        host = (request.headers.get("host") or request.url.netloc or "").strip()
        if host:
            base = f"{scheme}://{host}"
    if not base:
        base = f"http://localhost:{getattr(Config, 'PORT', 7860)}"
    return base


def _build_manifest_url(request: Optional[Request] = None) -> str:
    base = _build_base_url(request)
    api_key = str(getattr(Config, "API_KEY", "") or "").strip()
    if api_key:
        return f"{base}/{quote(api_key, safe='')}/manifest.json"
    return f"{base}/manifest.json"


def _safe_float(val, default: float = 0.0) -> float:
    if isinstance(val, bool):
        return default
    try:
        n = float(val)
        return n if math.isfinite(n) else default
    except (TypeError, ValueError, OverflowError):
        return default


def _safe_int(val, default: int = 0) -> int:
    parsed = config_store._parse_strict_int(val)
    return default if parsed is None else parsed


def _collect_health_snapshot(request: Optional[Request] = None) -> dict:
    """Aggregate safe non-secret health telemetry with zero Telegram RPCs."""
    # Telegram status (allowlisted fields only; never leak private chat IDs/secrets/paths).
    tg_raw = {}
    try:
        from tg_client import tg_client_manager
        get_st = getattr(tg_client_manager, "get_status", None)
        if callable(get_st):
            res = get_st()
            if isinstance(res, dict):
                tg_raw = res
    except Exception:
        tg_raw = {}

    last_sync_at = _safe_float(tg_raw.get("last_sync_at"), 0.0)
    sync_cd_cfg = max(30, _safe_int(getattr(Config, "TG_SYNC_COOLDOWN", 120), 120))
    sync_cd_rem = max(0.0, sync_cd_cfg - (time.time() - last_sync_at)) if last_sync_at > 0 else 0.0
    if "sync_cooldown_remaining_s" in tg_raw:
        sync_cd_rem = max(0.0, _safe_float(tg_raw.get("sync_cooldown_remaining_s"), sync_cd_rem))

    base_gap = _safe_float(tg_raw.get("base_rpc_gap"), _safe_float(getattr(Config, "TG_MIN_RPC_GAP", 1.0), 1.0))
    eff_gap = _safe_float(tg_raw.get("effective_rpc_gap"), base_gap)
    flood_streak = _safe_int(tg_raw.get("flood_streak"), 0)
    flood_wait_rem = max(0.0, _safe_float(tg_raw.get("flood_wait_remaining_s"), 0.0))
    trans_rem = max(0.0, _safe_float(tg_raw.get("transient_backoff_remaining_s"), 0.0))
    flood_active = bool(tg_raw.get("flood_wait_active")) or flood_wait_rem > 0

    raw_bw = tg_raw.get("backoff_warning")
    raw_bm = tg_raw.get("backoff_message")
    backoff_warning = bool(raw_bw) or flood_streak >= 2 or eff_gap > base_gap * 1.05
    msg_src = raw_bw if isinstance(raw_bw, str) and raw_bw.strip() else raw_bm
    if isinstance(msg_src, str) and msg_src.strip():
        backoff_warning_msg = _CTRL_RE.sub(" ", msg_src.strip())[:160]
    elif backoff_warning:
        backoff_warning_msg = (
            f"Adaptive backoff active (effective RPC gap {round(eff_gap, 2)}s vs base {round(base_gap, 2)}s)."
        )
    else:
        backoff_warning_msg = ""

    fatal_raw = tg_raw.get("fatal_error")
    fatal_safe = None
    if isinstance(fatal_raw, dict) and fatal_raw.get("type"):
        fatal_safe = {
            "type": _CTRL_RE.sub("", str(fatal_raw.get("type")))[:64],
            "since": _safe_float(fatal_raw.get("since"), 0.0),
        }

    channels_safe = []
    raw_channels = tg_raw.get("channels")
    if isinstance(raw_channels, list):
        for idx, ch in enumerate(raw_channels, start=1):
            if not isinstance(ch, dict):
                continue
            channels_safe.append({
                "index": max(1, _safe_int(ch.get("index"), idx)),
                "indexed_count": max(0, _safe_int(ch.get("indexed_count"), 0)),
                "last_event_at": max(0.0, _safe_float(ch.get("last_event_at"), 0.0)),
                "last_sync_at": max(0.0, _safe_float(ch.get("last_sync_at"), 0.0)),
            })

    stats_safe = {}
    raw_tg_stats = tg_raw.get("stats")
    if isinstance(raw_tg_stats, dict):
        for k, v in raw_tg_stats.items():
            if isinstance(k, str) and isinstance(v, (int, float)) and not isinstance(v, bool):
                stats_safe[k] = v

    telegram_info = {
        "running": bool(tg_raw.get("running", False)),
        "fatal_error": fatal_safe,
        "flood_wait_active": flood_active,
        "flood_wait_remaining_s": round(flood_wait_rem, 1),
        "transient_backoff_remaining_s": round(trans_rem, 1),
        "sync_cooldown_remaining_s": round(sync_cd_rem, 1),
        "last_sync_at": last_sync_at,
        "active_media_streams": max(0, _safe_int(tg_raw.get("active_media_streams"), 0)),
        "base_rpc_gap": round(base_gap, 3),
        "effective_rpc_gap": round(eff_gap, 3),
        "flood_streak": max(0, flood_streak),
        "backoff_warning": backoff_warning,
        "backoff_warning_message": backoff_warning_msg,
        "channels": channels_safe,
        "stats": stats_safe,
    }

    # Cache stats (explicit allowlist — excludes db_path).
    c_raw = _safe_stats()
    cache_info = {
        "cached_entries": max(0, _safe_int(c_raw.get("cached_entries"), 0)),
        "expired_entries": max(0, _safe_int(c_raw.get("expired_entries"), 0)),
        "watch_sessions": max(0, _safe_int(c_raw.get("watch_sessions"), 0)),
        "tracked_shows": max(0, _safe_int(c_raw.get("tracked_shows"), 0)),
        "indexed_messages": max(0, _safe_int(c_raw.get("indexed_messages"), 0)),
        "db_size_bytes": max(0, _safe_int(c_raw.get("db_size_bytes"), 0)),
        "fts_enabled": bool(c_raw.get("fts_enabled", False)),
        "overrides_count": max(0, _safe_int(c_raw.get("overrides_count"), 0)),
        "channel_cursors_count": max(0, _safe_int(c_raw.get("channel_cursors_count"), len(channels_safe))),
    }

    # Metadata stats.
    m_raw = {}
    try:
        import metadata
        get_m = getattr(metadata, "get_stats", None)
        if callable(get_m):
            res = get_m()
            if isinstance(res, dict):
                m_raw = res
    except Exception:
        m_raw = {}

    cooldown_map = {}
    if isinstance(m_raw.get("provider_cooldown_s"), dict):
        for p in ("tmdb", "cinemeta"):
            if p in m_raw["provider_cooldown_s"]:
                cooldown_map[p] = round(max(0.0, _safe_float(m_raw["provider_cooldown_s"][p], 0.0)), 1)
    metadata_info = {
        "tmdb_configured": bool(m_raw.get("tmdb_configured", bool(getattr(Config, "TMDB_API_KEY", "")))),
        "provider_cooldown_s": cooldown_map,
        "l1_cache_entries": max(0, _safe_int(m_raw.get("l1_cache_entries"), 0)),
        "hits": max(0, _safe_int(m_raw.get("hits"), 0)),
        "misses": max(0, _safe_int(m_raw.get("misses"), 0)),
        "negative_hits": max(0, _safe_int(m_raw.get("negative_hits"), 0)),
        "rate_limited": max(0, _safe_int(m_raw.get("rate_limited"), 0)),
        "errors": max(0, _safe_int(m_raw.get("errors"), 0)),
    }

    # HLS stats.
    h_raw = {}
    try:
        import hls
        get_h = getattr(hls, "get_stats", None)
        if callable(get_h):
            res = get_h()
            if isinstance(res, dict):
                h_raw = res
    except Exception:
        h_raw = {}
    ffmpeg_ok = bool(h_raw["ffmpeg_available"]) if "ffmpeg_available" in h_raw else (shutil.which("ffmpeg") is not None)
    hls_info = {
        "ffmpeg_available": ffmpeg_ok,
        "active_hls_sessions": max(0, _safe_int(h_raw.get("active_hls_sessions"), 0)),
        "seg_cache_items": max(0, _safe_int(h_raw.get("seg_cache_items"), 0)),
        "seg_cache_bytes": max(0, _safe_int(h_raw.get("seg_cache_bytes"), 0)),
        "temp_disk_bytes": max(0, _safe_int(h_raw.get("temp_disk_bytes"), 0)),
    }

    # Streaming stats.
    s_raw = {}
    try:
        import streaming
        get_s = getattr(streaming, "get_stats", None)
        if callable(get_s):
            res = get_s()
            if isinstance(res, dict):
                s_raw = res
    except Exception:
        s_raw = {}
    streaming_info = {
        "block_cache_items": max(0, _safe_int(s_raw.get("block_cache_items"), 0)),
        "block_cache_bytes": max(0, _safe_int(s_raw.get("block_cache_bytes"), 0)),
    }

    bandwidth_info = _collect_bandwidth_snapshot()
    status_alert = _build_status_alert(tg_raw, telegram_info, bandwidth_info)
    config_warnings = _build_config_warnings(request=request)

    return {
        "ok": True,
        "indexed_messages": cache_info["indexed_messages"],
        "fts_enabled": cache_info["fts_enabled"],
        "overrides_count": cache_info["overrides_count"],
        "channel_cursors_count": cache_info["channel_cursors_count"],
        "ffmpeg_available": ffmpeg_ok,
        "flood_wait_active": telegram_info["flood_wait_active"],
        "flood_wait_remaining_s": telegram_info["flood_wait_remaining_s"],
        "backoff_warning": telegram_info["backoff_warning"],
        "backoff_warning_message": telegram_info["backoff_warning_message"],
        "effective_rpc_gap": telegram_info["effective_rpc_gap"],
        "alert": status_alert,
        "config_warnings": config_warnings,
        "bandwidth": bandwidth_info,
        "telegram": telegram_info,
        "cache": cache_info,
        "metadata": metadata_info,
        "hls": hls_info,
        "streaming": streaming_info,
    }


def _collect_bandwidth_snapshot() -> dict:
    """Return normalized monthly outbound bandwidth metrics (0 Telegram RPCs)."""
    raw = {}
    try:
        fn = getattr(cache, "get_monthly_bandwidth", None)
        if callable(fn):
            res = fn()
            if isinstance(res, dict):
                raw = res
    except Exception:
        raw = {}

    month = _CTRL_RE.sub("", str(raw.get("month") or time.strftime("%Y-%m", time.gmtime()))).strip()[:16]
    bytes_sent = max(0, _safe_int(raw.get("bytes_sent", raw.get("total_bytes", raw.get("bytes", 0))), 0))
    used_gb = max(
        0.0,
        _safe_float(raw.get("gb_sent", raw.get("used_gb", raw.get("gb_used", bytes_sent / (1024 ** 3)))), 0.0),
    )
    cfg_warn = max(0.0, _safe_float(getattr(Config, "MONTHLY_BANDWIDTH_WARN_GB", 0.0), 0.0))
    cfg_cap = max(0.0, _safe_float(getattr(Config, "MONTHLY_BANDWIDTH_CAP_GB", 0.0), 0.0))
    warn_gb = max(0.0, _safe_float(raw["warn_gb"], cfg_warn)) if "warn_gb" in raw else cfg_warn
    cap_gb = max(0.0, _safe_float(raw["cap_gb"], cfg_cap)) if "cap_gb" in raw else cfg_cap
    raw_status = str(raw.get("status") or "").strip().lower()
    warn_exceeded = (
        bool(raw.get("warn_exceeded", raw.get("warning", False)))
        or raw_status in ("warn", "warning")
        or (warn_gb > 0 and used_gb >= warn_gb)
    )
    cap_exceeded = (
        bool(raw.get("cap_exceeded", raw.get("capped", raw.get("blocked", False))))
        or raw_status in ("cap_exceeded", "capped")
        or (cap_gb > 0 and used_gb >= cap_gb)
    )
    if cap_exceeded:
        status = "capped"
    elif warn_exceeded:
        status = "warning"
    else:
        status = "ok"
    ref_gb = cap_gb if cap_gb > 0 else warn_gb
    pct = round(min(100.0, (used_gb / ref_gb) * 100.0), 1) if ref_gb > 0 else None
    return {
        "month": month,
        "bytes_sent": bytes_sent,
        "used_gb": round(used_gb, 3),
        "gb_sent": round(used_gb, 4),
        "warn_gb": round(warn_gb, 2),
        "cap_gb": round(cap_gb, 2),
        "warn_exceeded": warn_exceeded,
        "cap_exceeded": cap_exceeded,
        "percent": pct,
        "status": status,
    }


def _sanitize_alert_text(val, limit: int = 240) -> str:
    if not isinstance(val, str):
        return ""
    return _CTRL_RE.sub(" ", val).strip()[:limit]


def _build_status_alert(tg_raw: dict, telegram_info: dict, bandwidth_info: dict) -> Optional[dict]:
    """Normalize tg_client_manager.get_status()['alert'] or synthesize a plain-English alert."""
    bw_alert = None
    if bandwidth_info.get("cap_exceeded"):
        bw_alert = {
            "level": "error",
            "code": "bandwidth_cap",
            "title": "Monthly bandwidth cap reached",
            "message": (
                f"Outbound traffic reached {bandwidth_info.get('used_gb', 0):.2f} GB "
                f"against your {bandwidth_info.get('cap_gb', 0):.2f} GB monthly cap."
            ),
            "next_step": "Streaming resumes next month or after you raise/disable MONTHLY_BANDWIDTH_CAP_GB in Section 6.",
        }
    elif bandwidth_info.get("warn_exceeded"):
        bw_alert = {
            "level": "warn",
            "code": "bandwidth_warn",
            "title": "Monthly bandwidth warning",
            "message": (
                f"Outbound traffic reached {bandwidth_info.get('used_gb', 0):.2f} GB "
                f"(warning threshold: {bandwidth_info.get('warn_gb', 0):.2f} GB)."
            ),
            "next_step": "Monitor usage in the health card or adjust MONTHLY_BANDWIDTH_WARN_GB in Section 6.",
        }

    raw_alert = tg_raw.get("alert") if isinstance(tg_raw, dict) else None
    if isinstance(raw_alert, dict):
        lvl = str(raw_alert.get("level") or raw_alert.get("severity") or "warn").strip().lower()
        if lvl in ("ok", "healthy"):
            return bw_alert
        if lvl in ("critical", "danger", "fatal", "error"):
            level = "error"
        elif lvl in ("warn", "warning"):
            level = "warn"
        elif lvl == "info":
            return bw_alert if bw_alert is not None else {
                "level": "info",
                "code": _sanitize_alert_text(raw_alert.get("code") or raw_alert.get("type"), 64),
                "title": _sanitize_alert_text(raw_alert.get("title"), 120),
                "message": _sanitize_alert_text(raw_alert.get("message") or raw_alert.get("detail"), 280),
                "next_step": _sanitize_alert_text(raw_alert.get("next_step") or raw_alert.get("action") or raw_alert.get("hint"), 240),
            }
        else:
            level = "warn"
        title = _sanitize_alert_text(raw_alert.get("title"), 120)
        message = _sanitize_alert_text(raw_alert.get("message") or raw_alert.get("detail"), 280)
        next_step = _sanitize_alert_text(raw_alert.get("next_step") or raw_alert.get("action") or raw_alert.get("hint"), 240)
        code = _sanitize_alert_text(raw_alert.get("code") or raw_alert.get("type"), 64)
        if message or title:
            return {
                "level": level,
                "code": code,
                "title": title,
                "message": message,
                "next_step": next_step,
            }
    elif isinstance(raw_alert, str) and raw_alert.strip():
        return {
            "level": "warn",
            "code": "",
            "title": "Status notice",
            "message": _sanitize_alert_text(raw_alert, 280),
            "next_step": "",
        }

    fatal = telegram_info.get("fatal_error")
    if isinstance(fatal, dict) and fatal.get("type"):
        err_type = _sanitize_alert_text(str(fatal.get("type")), 64)
        return {
            "level": "error",
            "code": err_type,
            "title": "Telegram session needs attention",
            "message": f"Telegram rejected the current session ({err_type}). Streaming and syncing are paused.",
            "next_step": "Generate a fresh USER_SESSION_STRING (or check BOT_TOKEN) in Section 1, test the connection, and click Save & apply.",
        }
    if telegram_info.get("flood_wait_active"):
        rem = round(max(0.0, _safe_float(telegram_info.get("flood_wait_remaining_s"), 0.0)))
        return {
            "level": "warn",
            "code": "flood_wait",
            "title": "Telegram rate limit pause",
            "message": f"Telegram asked the addon to pause requests for about {rem}s to protect your account.",
            "next_step": "Wait for the cooldown timer to finish before pressing Resync channels or Test Telegram connection.",
        }
    if telegram_info.get("backoff_warning"):
        eff_gap = _safe_float(telegram_info.get("effective_rpc_gap"), 1.0)
        return {
            "level": "warn",
            "code": "adaptive_backoff",
            "title": "Automatic slowdown active",
            "message": f"Requests are temporarily spaced {eff_gap:.2f}s apart after recent Telegram rate-limit notices.",
            "next_step": "Normal playback keeps working; pacing relaxes back to your configured gap automatically after clean requests.",
        }
    return bw_alert


def _parse_bool_loose(val) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return bool(val)
    if val is None:
        return False
    return str(val).strip().lower() in ("1", "true", "yes", "on")


def _extract_request_hostname(request: Optional[Request]) -> str:
    if request is None:
        return ""
    for hdr in ("x-forwarded-host", "host"):
        raw = (request.headers.get(hdr) or "").split(",")[0].strip()
        if not raw:
            continue
        parsed = urlparse(f"//{raw}")
        host = (parsed.hostname or "").strip().lower()
        if host:
            return host
    return (getattr(getattr(request, "url", None), "hostname", None) or "").strip().lower()


def _is_loopback_host(host: str) -> bool:
    h = (host or "").strip().lower().strip("[]")
    return h in ("localhost", "127.0.0.1", "::1", "0.0.0.0") or h.startswith("127.")


def _build_config_warnings(cfg=None, request: Optional[Request] = None) -> list[dict]:
    """Return non-secret configuration sanity warnings/tips for /configure."""
    source = Config if cfg is None else cfg

    def _get(key: str, default=None):
        if isinstance(source, dict):
            return source.get(key, default)
        return getattr(source, key, default)

    warnings: list[dict] = []

    bot_token = str(_get("BOT_TOKEN", "") or "").strip()
    user_session = str(_get("USER_SESSION_STRING", "") or "").strip()
    if bot_token and not user_session:
        warnings.append({
            "level": "info",
            "title": "Bot token mode active (2 GB limit)",
            "message": (
                "BOT_TOKEN-only mode works great for new uploads and forwards (up to Telegram's 2 GB bot cap) "
                "and keeps your personal account separate. To index older files already in a channel, "
                "use Section 14 (ID-range import)."
            ),
        })

    warn_gb = max(0.0, _safe_float(_get("MONTHLY_BANDWIDTH_WARN_GB", 0.0), 0.0))
    cap_gb = max(0.0, _safe_float(_get("MONTHLY_BANDWIDTH_CAP_GB", 0.0), 0.0))
    if warn_gb > 0 and cap_gb > 0 and warn_gb >= cap_gb:
        warnings.append({
            "level": "warn",
            "title": "Bandwidth warning threshold is at or above the cap",
            "message": (
                f"MONTHLY_BANDWIDTH_WARN_GB ({warn_gb:.2f} GB) is at or above "
                f"MONTHLY_BANDWIDTH_CAP_GB ({cap_gb:.2f} GB). Lower the warning threshold in Section 6 "
                "to get an early heads-up before streaming pauses."
            ),
        })

    if _parse_bool_loose(_get("ENABLE_ANIME_KITSU", False)):
        warnings.append({
            "level": "info",
            "title": "Anime lookup enabled",
            "message": (
                "Refresh or reinstall the addon once in Stremio so kitsu:, anilist:, "
                "and mal: ID prefixes are picked up."
            ),
        })

    addon_url = str(_get("ADDON_URL", "") or "").strip()
    dep_mode_early = str(_get("DEPLOYMENT_MODE", "auto") or "auto").strip().lower()
    tunnel_url_early = str(_get("CF_TUNNEL_URL", "") or "").strip()
    tunnel_covers_local = dep_mode_early in ("local_tunnel", "cloud_vps") and tunnel_url_early.startswith("https://")
    if addon_url and not tunnel_covers_local:
        parsed_addon = urlparse(addon_url)
        addon_is_local = (
            parsed_addon.scheme.lower() == "http"
            and (parsed_addon.hostname or "").strip().lower() in ("localhost", "127.0.0.1")
        )
        if addon_is_local:
            req_host = _extract_request_hostname(request)
            if req_host and not _is_loopback_host(req_host):
                warnings.append({
                    "level": "warn",
                    "title": "ADDON_URL still points to localhost",
                    "message": (
                        "ADDON_URL is set to a local address (localhost / 127.0.0.1), so install "
                        "and stream links will not open on phones or TVs. Update ADDON_URL in Section 2 "
                        "to your public server address."
                    ),
                })

    meta_provider = str(_get("META_PROVIDER", "auto") or "auto").strip().lower()
    meta_fallback = str(_get("META_FALLBACK_PROVIDER", "cinemeta") or "cinemeta").strip().lower()
    enable_tvdb = _parse_bool_loose(_get("ENABLE_TVDB", False))
    tvdb_api_key = str(_get("TVDB_API_KEY", "") or "").strip()
    if (meta_provider == "tvdb" or meta_fallback == "tvdb") and (not enable_tvdb or not tvdb_api_key):
        warnings.append({
            "level": "warn",
            "title": "TVDB selected without active credentials",
            "message": (
                "TVDB is selected as a metadata provider or fallback, but it requires both "
                "ENABLE_TVDB enabled and your own TVDB_API_KEY set in Section 6. "
                "Lookups will fall back automatically until both are configured."
            ),
        })

    cf_mode = str(_get("CF_STREAM_MODE", "off") or "off").strip().lower()
    cf_url = str(_get("CF_STREAM_URL", "") or "").strip()
    cf_secret = str(_get("CF_STREAM_SECRET", "") or "").strip()
    if cf_mode and cf_mode != "off" and (not cf_url or len(cf_secret) < 16):
        warnings.append({
            "level": "warn",
            "title": "Cloudflare streaming proxy is incomplete",
            "message": (
                "Cloudflare proxy mode is enabled, but Cloudflare stream links stay disabled "
                "until CF_STREAM_URL is set and CF_STREAM_SECRET is at least 16 characters in Section 6."
            ),
        })

    gd_enabled = _parse_bool_loose(_get("GDRIVE_RCLONE_ENABLED", False))
    gd_url = str(_get("GDRIVE_RCLONE_URL", "") or "").strip()
    if gd_enabled and not gd_url:
        warnings.append({
            "level": "warn",
            "title": "Google Drive (rclone) URL is missing",
            "message": (
                "GDRIVE_RCLONE_ENABLED is turned on, but GDRIVE_RCLONE_URL is empty. "
                "Set your own rclone serve http URL in Section 6 to enable Google Drive catalogs and streams."
            ),
        })

    dep_mode = str(_get("DEPLOYMENT_MODE", "auto") or "auto").strip().lower()
    trust_proxy = _parse_bool_loose(_get("TRUST_PROXY_HEADERS", False))
    if dep_mode in ("local_tunnel", "cloud_vps") and not trust_proxy:
        warnings.append({
            "level": "warn",
            "title": "Enable TRUST_PROXY_HEADERS for Cloudflare Tunnel",
            "message": (
                "You selected a Cloudflare Tunnel mode (Local PC or 24/7 Cloud VPS). "
                "Enable TRUST_PROXY_HEADERS so HTTPS URLs and per-IP rate limits work cleanly behind cloudflared."
            ),
        })
    if dep_mode == "cloud_worker_mtproto" and cf_mode == "off":
        warnings.append({
            "level": "warn",
            "title": "Direct MTProto Worker guide mode selected",
            "message": (
                "deployment/cloudflare-mtproto/ is an architecture & wrangler.toml template for Workers Paid ($5/mo); "
                "once you deploy your own Worker, set CF_STREAM_MODE to 'cloudflare' or 'both' with CF_STREAM_URL and a 16+ char CF_STREAM_SECRET."
            ),
        })

    return warnings


def _validate_episode_map_fallback(parsed_map: dict) -> tuple[Optional[dict], Optional[str]]:
    if not isinstance(parsed_map, dict):
        return None, "episode_map must be a JSON object."
    if len(parsed_map) > 200:
        return None, "episode_map supports at most 200 entries."
    cleaned: dict[str, str] = {}
    for k, v in parsed_map.items():
        if not isinstance(k, str) or not isinstance(v, str):
            return None, "episode_map keys and values must be strings."
        ks = k.strip()
        vs = v.strip()
        if not _EP_MAP_KEY_RE.match(ks):
            return None, f"Invalid episode_map key '{ks[:32]}' (expected e.g. '2:1', '2*', or '13')."
        if not _EP_MAP_VAL_RE.match(vs):
            return None, f"Invalid episode_map target '{vs[:32]}' (expected e.g. '1:14', 'abs:+24', or '+12')."
        cleaned[ks] = vs
    return cleaned, None


def _validate_episode_map_input(raw_val) -> tuple[Optional[dict], object, Optional[str]]:
    """Parse and validate episode_map JSON (dict or string, max 4096 chars).

    Returns (dict_repr, store_repr, error_msg).
    """
    if raw_val is None or raw_val == "":
        return {}, "", None
    if isinstance(raw_val, str):
        if len(raw_val) > MAX_EPISODE_MAP_CHARS:
            return None, None, f"episode_map must be at most {MAX_EPISODE_MAP_CHARS} characters."
        raw_str = raw_val.strip()
        if not raw_str:
            return {}, "", None

        def _reject_const(c: str):
            raise ValueError(f"Unsupported JSON constant: {c}")

        try:
            parsed = json.loads(raw_str, parse_constant=_reject_const)
        except ValueError:
            return None, None, "episode_map must be valid JSON (example: {\"2:1\": \"1:14\", \"2*\": \"abs:+24\"})."
        if not isinstance(parsed, dict):
            return None, None, "episode_map must be a JSON object."
        raw_json = raw_str
    elif isinstance(raw_val, dict):
        try:
            raw_json = json.dumps(raw_val, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError):
            return None, None, "episode_map must be valid JSON."
        if len(raw_json) > MAX_EPISODE_MAP_CHARS:
            return None, None, f"episode_map must be at most {MAX_EPISODE_MAP_CHARS} characters."
        parsed = raw_val
    else:
        return None, None, "episode_map must be a JSON object or JSON string."

    if not parsed:
        return {}, "", None

    val_fn = getattr(cache, "validate_episode_map", None)
    if not callable(val_fn):
        cleaned, err = _validate_episode_map_fallback(parsed)
        if err:
            return None, None, err
        return cleaned, (json.dumps(cleaned, ensure_ascii=False) if cleaned else ""), None

    try:
        res = val_fn(parsed)
    except ValueError as ve:
        return None, None, _sanitize_error(ve)
    except TypeError:
        try:
            res = val_fn(raw_json)
        except ValueError as ve:
            return None, None, _sanitize_error(ve)
    if isinstance(res, tuple) and len(res) == 2:
        first, second = res
        if isinstance(second, str) and second.strip():
            return None, None, _sanitize_error(Exception(second))
        if first is False or first is None:
            return None, None, "Invalid episode_map."
        res = first
    if isinstance(res, dict):
        return res, res, None
    if isinstance(res, str):
        s = res.strip()
        if not s:
            return {}, "", None
        try:
            obj = json.loads(s)
        except ValueError:
            return None, None, "Invalid episode_map JSON."
        if not isinstance(obj, dict):
            return None, None, "episode_map must be a JSON object."
        return obj, s, None
    return parsed, parsed, None


def _parse_episode_map_loose(raw_val) -> dict:
    """Safely convert stored episode_map (dict or JSON string) into a dict for local matching."""
    if isinstance(raw_val, dict):
        return raw_val
    if isinstance(raw_val, str) and raw_val.strip():
        try:
            obj = json.loads(raw_val)
            return obj if isinstance(obj, dict) else {}
        except ValueError:
            return {}
    return {}


def _validate_override_payload(body: dict) -> tuple[Optional[dict], list[str]]:
    errors = []
    if not isinstance(body, dict):
        return None, ["Invalid JSON object."]

    raw_key = body.get("match_key")
    if not isinstance(raw_key, str):
        errors.append("match_key is required.")
        match_key = ""
    else:
        match_key = _CTRL_RE.sub("", raw_key).strip()
        if not match_key:
            errors.append("match_key is required.")
        elif len(match_key) > 200:
            errors.append("match_key must be at most 200 characters.")

    raw_title = body.get("title", "")
    if raw_title is None:
        title = ""
    elif not isinstance(raw_title, str):
        errors.append("title must be a string.")
        title = ""
    else:
        title = _CTRL_RE.sub("", raw_title).strip()
        if len(title) > 200:
            errors.append("title must be at most 200 characters.")

    raw_imdb = body.get("imdb_id", "")
    if raw_imdb is None:
        imdb_id = ""
    elif not isinstance(raw_imdb, str):
        errors.append("imdb_id must be a string.")
        imdb_id = ""
    else:
        imdb_id = raw_imdb.strip().lower()
        if imdb_id and not _OVERRIDE_IMDB_RE.match(imdb_id):
            errors.append("imdb_id must match tt followed by 4 to 12 digits.")

    raw_year = body.get("year")
    year = None
    if raw_year not in (None, ""):
        parsed_year = config_store._parse_strict_int(raw_year)
        if parsed_year is None or parsed_year < 1900 or parsed_year > 2100:
            errors.append("year must be an integer between 1900 and 2100.")
        else:
            year = parsed_year

    raw_mtype = body.get("media_type", "")
    if raw_mtype is None:
        media_type = ""
    elif not isinstance(raw_mtype, str):
        errors.append("media_type must be '', 'movie', or 'series'.")
        media_type = ""
    else:
        media_type = raw_mtype.strip().lower()
        if media_type not in ("", "movie", "series"):
            errors.append("media_type must be '', 'movie', or 'series'.")

    raw_notes = body.get("notes", "")
    if raw_notes is None:
        notes = ""
    elif not isinstance(raw_notes, str):
        errors.append("notes must be a string.")
        notes = ""
    else:
        notes = _CTRL_RE.sub(" ", raw_notes).strip()
        if len(notes) > 200:
            errors.append("notes must be at most 200 characters.")

    raw_poster = body.get("poster_url", "")
    if raw_poster is None:
        poster_url = ""
    elif not isinstance(raw_poster, str):
        errors.append("poster_url must be a string.")
        poster_url = ""
    else:
        poster_url = raw_poster.strip()
        if poster_url:
            if len(poster_url) > 500:
                errors.append("poster_url must be at most 500 characters.")
            elif _CTRL_OR_WS_RE.search(poster_url):
                errors.append("poster_url must not contain whitespace or control characters.")
            else:
                parsed_url = urlparse(poster_url)
                if parsed_url.scheme.lower() != "https" or not parsed_url.netloc:
                    errors.append("poster_url must start with https:// and include a valid host.")

    raw_desc = body.get("description", "")
    if raw_desc is None:
        description = ""
    elif not isinstance(raw_desc, str):
        errors.append("description must be a string.")
        description = ""
    else:
        description = _CTRL_RE.sub(" ", raw_desc).strip()
        if len(description) > 1000:
            errors.append("description must be at most 1000 characters.")

    raw_anime_id = body.get("anime_id", "")
    if raw_anime_id is None:
        anime_id = ""
    elif not isinstance(raw_anime_id, str):
        errors.append("anime_id must be a string.")
        anime_id = ""
    else:
        anime_id = raw_anime_id.strip().lower()
        if anime_id and not _OVERRIDE_ANIME_ID_RE.match(anime_id):
            errors.append("anime_id must match kitsu:123, anilist:123, or mal:123.")

    episode_map_dict, episode_map_store, ep_err = _validate_episode_map_input(body.get("episode_map", ""))
    if ep_err:
        errors.append(ep_err)
        episode_map_dict = {}
        episode_map_store = ""

    if errors:
        return None, errors
    return {
        "match_key": match_key,
        "title": title,
        "imdb_id": imdb_id,
        "year": year,
        "media_type": media_type,
        "notes": notes,
        "poster_url": poster_url,
        "description": description,
        "episode_map": episode_map_dict,
        "episode_map_store": episode_map_store,
        "anime_id": anime_id,
    }, []


LANGUAGES = [
    ("en-US", "English (US)"), ("en-GB", "English (UK)"), ("hi-IN", "Hindi"), ("es-ES", "Spanish"),
    ("fr-FR", "French"), ("de-DE", "German"), ("it-IT", "Italian"), ("pt-BR", "Portuguese (Brazil)"),
    ("ru-RU", "Russian"), ("ar-SA", "Arabic"), ("tr-TR", "Turkish"), ("id-ID", "Indonesian"),
    ("ja-JP", "Japanese"), ("ko-KR", "Korean"), ("zh-CN", "Chinese (Simplified)"),
    ("ta-IN", "Tamil"), ("te-IN", "Telugu"), ("ml-IN", "Malayalam"), ("kn-IN", "Kannada"),
    ("bn-IN", "Bengali"), ("mr-IN", "Marathi"), ("pa-IN", "Punjabi"), ("gu-IN", "Gujarati"),
]

_TUNING_DEFAULTS = {
    "FAST_SEARCH_BUDGET_S": "1.5",
    "ENABLE_CHANNEL_CATALOGS": "true",
    "ALBUM_DEBOUNCE_S": "0.75",
    "ENABLE_GAP_SYNC": "true",
    "MEMORY_MODE": "auto",
    "ENABLE_ANIME_KITSU": "false",
    "PREFERRED_SUB_LANG": "",
    "MONTHLY_BANDWIDTH_WARN_GB": "0",
    "MONTHLY_BANDWIDTH_CAP_GB": "0",
    "META_PROVIDER": "auto",
    "META_FALLBACK_PROVIDER": "cinemeta",
    "ENABLE_TVDB": "false",
    "TVDB_API_KEY": "",
    "TVDB_PIN": "",
    "DEPLOYMENT_MODE": "auto",
    "CF_TUNNEL_URL": "",
    "CF_STREAM_MODE": "off",
    "CF_STREAM_URL": "",
    "CF_STREAM_SECRET": "",
    "CF_STREAM_TTL_HOURS": "24",
    "HLS_SEGMENT_TYPE": "ts",
    "GDRIVE_RCLONE_ENABLED": "false",
    "GDRIVE_RCLONE_URL": "",
    "GDRIVE_RCLONE_USER": "",
    "GDRIVE_RCLONE_PASS": "",
    "GDRIVE_RCLONE_ROOT": "/",
    "GDRIVE_RCLONE_TTL": "300",
}


async def _current_values() -> dict:
    saved = config_store.load_file_config()
    values = {}
    for key in config_store.WIZARD_KEYS:
        if key == "CONFIG_PASSWORD":
            values[key] = ""
            continue
        if key in saved and saved[key] is not None:
            val = saved[key]
        else:
            env_val = getattr(Config, key, None) if hasattr(Config, key) else os.getenv(key, "")
            if env_val in (None, "") and key in _TUNING_DEFAULTS:
                env_val = _TUNING_DEFAULTS[key]
            val = "" if env_val is None else env_val
        if isinstance(val, bool):
            val = "true" if val else "false"
        values[key] = "" if val is None else str(val)
    return values


def _field(
    key: str,
    label: str,
    values: dict,
    placeholder: str = "",
    secret: bool = False,
    hint: str = "",
    input_id: str = None,
    input_type: str = "text",
    min_val: str = None,
    max_val: str = None,
    step: str = None,
    no_echo: bool = False,
) -> str:
    v = values.get(key, "")
    if no_echo:
        shown = ""
        had_value = "0"
        eff_placeholder = "Saved — leave blank to keep current" if v else placeholder
    else:
        shown = markupsafe.escape(config_store.mask_value(key, v) if secret else v)
        had_value = "1" if v else "0"
        eff_placeholder = placeholder
    hint_html = f'<div class="hint">{hint}</div>' if hint else ""
    fid = markupsafe.escape(input_id or key)
    esc_key = markupsafe.escape(key)
    esc_label = markupsafe.escape(label)
    esc_type = markupsafe.escape(input_type)
    extra_attrs = ""
    if min_val is not None:
        extra_attrs += f' min="{markupsafe.escape(min_val)}"'
    if max_val is not None:
        extra_attrs += f' max="{markupsafe.escape(max_val)}"'
    if step is not None:
        extra_attrs += f' step="{markupsafe.escape(step)}"'
    return f"""
    <div class="field">
        <label for="f_{fid}">{esc_label} <code class="env-key" style="font-weight:400;font-size:.66rem;opacity:.7;text-transform:none;">{esc_key}</code></label>
        <input id="f_{fid}" data-key="{esc_key}" data-had-value="{had_value}" type="{esc_type}" value="{shown}" placeholder="{markupsafe.escape(eff_placeholder)}" autocomplete="off" spellcheck="false"{extra_attrs}>
        {hint_html}
    </div>"""


def _render_password_page(error: str = "", first_run: bool = False) -> str:
    err = f'<div class="alert error">{markupsafe.escape(error)}</div>' if error else ""
    if first_run:
        notice = """
        <div class="login-box">
            <h2>First-time setup</h2>
            <p class="sub">
                This is your private <strong>/configure</strong> page where you connect your Telegram channels,
                set posters/language, and copy your Stremio or Nuvio install link.
            </p>
            <div class="alert info">
                <strong>New server detected:</strong> Nobody owns this addon yet. To prove you deployed it,
                paste the one-time <strong>Setup Token</strong> from your host&apos;s startup logs
                (or add <code>CONFIG_PASSWORD</code> in your host&apos;s environment variables / secrets and restart).
            </div>
            <form id="claimForm">
                <div class="field"><label for="setupToken">Setup Token (from server logs)</label>
                <input id="setupToken" type="password" placeholder="Paste the one-time Setup Token from logs" autocomplete="off" spellcheck="false" required></div>
                <div class="field"><label for="newPass">Create owner password (<code>CONFIG_PASSWORD</code>)</label>
                <input id="newPass" type="password" placeholder="Choose a password (min 6 characters)" autocomplete="new-password" required>
                <div class="hint">Remember this password — you will use it whenever you come back to <code>/configure</code>.</div></div>
                <div class="field"><label for="newPass2">Repeat password</label>
                <input id="newPass2" type="password" placeholder="Repeat the password" autocomplete="new-password" required></div>
                <button type="submit" class="btn primary" style="width:100%;margin-top:6px;">Claim &amp; open wizard</button>
            </form>
        </div>"""
        return _wrap_page("First-time setup", notice, page_mode="claim")

    cfg_state = config_store._config_file_state()
    has_env_api_key = bool(os.getenv("API_KEY", "").strip())

    if cfg_state == "error":
        corrupt_msg = """
        <div class="login-box">
            <h2>Settings file could not be read</h2>
            <p class="sub">
                An existing <code>data/config.json</code> file was found, so this server knows you are not a new user —
                but the file looks damaged or unreadable.
            </p>
            <div class="alert error" style="text-align:left;">
                <strong>How to fix:</strong> Repair or delete <code>data/config.json</code>, make sure the folder is writable,
                and restart the app. (Adding <code>CONFIG_PASSWORD</code> alone will not unlock a broken config file.)
            </div>
        </div>"""
        return _wrap_page("Config Error", corrupt_msg, page_mode="locked")

    if not config_store.can_unlock_wizard():
        if has_env_api_key:
            reason_html = """
            <div class="alert info" style="text-align:left;">
                <strong>Existing addon detected:</strong> Your <code>API_KEY</code> and/or settings are already set,
                so this addon knows you are an existing user (not a first-time setup).
                <br><br>
                <strong>Why didn&apos;t it open automatically?</strong><br>
                Your <code>API_KEY</code> only protects your Stremio / Nuvio / M3U links.
                For security, it <strong>cannot</strong> unlock <code>/configure</code> — otherwise anyone who gets
                your shared playlist link could view or change your Telegram settings.
            </div>"""
        else:
            reason_html = """
            <div class="alert info" style="text-align:left;">
                <strong>Existing addon detected:</strong> Credentials or a config file are already present,
                so first-time setup is closed for your safety.
            </div>"""
        locked_msg = f"""
        <div class="login-box">
            <h2>Set a wizard password to unlock</h2>
            <p class="sub">Add a separate <code>CONFIG_PASSWORD</code> so only you can open this settings page.</p>
            {reason_html}
            <ol class="setup-steps">
                <li>Open your host&apos;s <strong>Environment Variables / Secrets</strong> (for example: Hugging Face &rarr; <strong>Settings &rarr; Variables and secrets</strong>, Render &rarr; <strong>Environment</strong>, or your local <code>.env</code>).</li>
                <li>Add a new secret named <code>CONFIG_PASSWORD</code> (at least 6 characters, different from <code>API_KEY</code>).</li>
                <li>Restart the addon, refresh this page, and sign in with that password.</li>
            </ol>
            <div class="hint" style="margin-top:12px;">Your addon keeps streaming normally in Stremio &amp; Nuvio while this page is locked.</div>
        </div>"""
        return _wrap_page("Locked", locked_msg, page_mode="locked")

    api_key_note = (
        '<div class="hint" style="margin-top:6px;">Use <code>CONFIG_PASSWORD</code> here — not your manifest <code>API_KEY</code> (which is only for Stremio / Nuvio / M3U links).</div>'
        if has_env_api_key
        else ""
    )

    return _wrap_page(
        "Sign in",
        f"""
    <form id="loginForm" class="login-box">
        <h2>Sign in to Configure</h2>
        <p class="sub">This is your private admin page for connecting Telegram channels, picking poster languages, and copying install links.</p>
        {err}
        <div class="field"><label for="pass">Owner password (<code>CONFIG_PASSWORD</code>)</label>
        <input id="pass" type="password" placeholder="Enter your CONFIG_PASSWORD" autocomplete="current-password">
        {api_key_note}</div>
        <button type="submit" class="btn primary" style="width:100%;margin-top:6px;">Unlock settings</button>
    </form>""",
        page_mode="login",
    )


def _render_wizard(
    values: dict,
    stats: Optional[dict] = None,
    rate_enabled: bool = False,
    watch_logs: bool = True,
    trust_proxy: bool = False,
    enable_channel_catalogs: bool = True,
    enable_gap_sync: bool = True,
    enable_anime_kitsu: bool = False,
    health: Optional[dict] = None,
    manifest_url: str = "",
    base_url: str = "",
    channels: Optional[list[dict]] = None,
    enable_tvdb: bool = False,
) -> str:
    cur_lang = str(values.get("TMDB_LANGUAGE") or "en-US").strip() or "en-US"
    lang_choices = list(LANGUAGES)
    if cur_lang not in {code for code, _ in lang_choices}:
        lang_choices.append((cur_lang, f"{cur_lang} (custom)"))
    lang_options = "".join(
        f'<option value="{markupsafe.escape(code)}" {"selected" if cur_lang == code else ""}>{markupsafe.escape(name)}</option>'
        for code, name in lang_choices
    )

    cur_mem = str(values.get("MEMORY_MODE") or "auto").strip().lower()
    if cur_mem not in config_store._MEMORY_MODE_SET:
        cur_mem = "auto"
    mem_choices = (
        ("auto", "Auto (detect low-memory hosts)"),
        ("low", "Low (512 MB hosts, e.g. Render free tier)"),
        ("standard", "Standard (1 GB+ RAM)"),
    )
    mem_options = "".join(
        f'<option value="{code}" {"selected" if cur_mem == code else ""}>{markupsafe.escape(label)}</option>'
        for code, label in mem_choices
    )

    meta_provider_choices = (
        ("auto", "Auto (TMDB if key set, else Cinemeta)"),
        ("tmdb", "TMDB"),
        ("cinemeta", "Cinemeta (IMDb)"),
        ("tvdb", "TheTVDB (requires API key & toggle)"),
        ("kitsu", "Kitsu (anime)"),
        ("anilist", "AniList (anime)"),
        ("mal", "MyAnimeList (anime)"),
    )
    cur_meta_provider = str(values.get("META_PROVIDER") or "auto").strip().lower()
    if cur_meta_provider not in {code for code, _ in meta_provider_choices}:
        cur_meta_provider = "auto"
    meta_provider_options = "".join(
        f'<option value="{code}" {"selected" if cur_meta_provider == code else ""}>{markupsafe.escape(label)}</option>'
        for code, label in meta_provider_choices
    )

    meta_fallback_choices = (
        ("cinemeta", "Cinemeta (IMDb)"),
        ("tmdb", "TMDB"),
        ("tvdb", "TheTVDB (requires API key & toggle)"),
        ("kitsu", "Kitsu (anime)"),
        ("anilist", "AniList (anime)"),
        ("mal", "MyAnimeList (anime)"),
        ("none", "None (no fallback)"),
    )
    cur_meta_fallback = str(values.get("META_FALLBACK_PROVIDER") or "cinemeta").strip().lower()
    if cur_meta_fallback not in {code for code, _ in meta_fallback_choices}:
        cur_meta_fallback = "cinemeta"
    meta_fallback_options = "".join(
        f'<option value="{code}" {"selected" if cur_meta_fallback == code else ""}>{markupsafe.escape(label)}</option>'
        for code, label in meta_fallback_choices
    )

    cf_mode_choices = (
        ("off", "Off (stream directly from this server)"),
        ("cloudflare", "Cloudflare Worker only"),
        ("both", "Both (Cloudflare Worker + direct backup)"),
    )
    cur_cf_mode = str(values.get("CF_STREAM_MODE") or "off").strip().lower()
    if cur_cf_mode not in {code for code, _ in cf_mode_choices}:
        cur_cf_mode = "off"
    cf_mode_options = "".join(
        f'<option value="{code}" {"selected" if cur_cf_mode == code else ""}>{markupsafe.escape(label)}</option>'
        for code, label in cf_mode_choices
    )
    dep_mode_choices = (
        ("auto", "Auto (detect from ADDON_URL)"),
        ("local_tunnel", "Local PC + Cloudflare Tunnel (cloudflared)"),
        ("cloud_vps", "24/7 Cloud VPS + Cloudflare Tunnel (Oracle Free / VPS)"),
        ("cloud_worker", "Cloud Host + Self-Hosted Cloudflare Worker (HTTP Proxy)"),
        ("cloud_worker_mtproto", "24/7 Cloudflare Workers Paid ($5/mo) — Direct MTProto Edge (0 Render BW)"),
    )
    cur_dep_mode = str(values.get("DEPLOYMENT_MODE") or "auto").strip().lower()
    if cur_dep_mode not in {code for code, _ in dep_mode_choices}:
        cur_dep_mode = "auto"
    dep_mode_options = "".join(
        f'<option value="{code}" {"selected" if cur_dep_mode == code else ""}>{markupsafe.escape(label)}</option>'
        for code, label in dep_mode_choices
    )
    gdrive_enabled = str(values.get("GDRIVE_RCLONE_ENABLED") or "false").strip().lower() in ("1", "true", "yes", "on")
    cur_hls_seg = str(values.get("HLS_SEGMENT_TYPE") or "ts").strip().lower()
    if cur_hls_seg not in ("ts", "fmp4"):
        cur_hls_seg = "ts"
    hls_seg_options = (
        f'<option value="ts" {"selected" if cur_hls_seg == "ts" else ""}>MPEG-TS (default, widest compatibility)</option>'
        f'<option value="fmp4" {"selected" if cur_hls_seg == "fmp4" else ""}>fMP4 (experimental — enables AV1/VP9 HLS)</option>'
    )

    h = health if isinstance(health, dict) else _collect_health_snapshot()
    c_info = h.get("cache", {}) if isinstance(h.get("cache"), dict) else {}
    t_info = h.get("telegram", {}) if isinstance(h.get("telegram"), dict) else {}
    hl_info = h.get("hls", {}) if isinstance(h.get("hls"), dict) else {}
    st_info = h.get("streaming", {}) if isinstance(h.get("streaming"), dict) else {}
    bw_info = h.get("bandwidth", {}) if isinstance(h.get("bandwidth"), dict) else _collect_bandwidth_snapshot()
    top_alert = h.get("alert") if isinstance(h.get("alert"), dict) else None
    s_info = stats if isinstance(stats, dict) else c_info

    cached_entries = int(s_info.get("cached_entries", c_info.get("cached_entries", 0)) or 0)
    watch_sessions = int(s_info.get("watch_sessions", c_info.get("watch_sessions", 0)) or 0)
    tracked_shows = int(s_info.get("tracked_shows", c_info.get("tracked_shows", 0)) or 0)
    indexed_msgs = int(c_info.get("indexed_messages", 0) or 0)
    fts_label = "Yes" if c_info.get("fts_enabled") else "No"
    overrides_count = int(c_info.get("overrides_count", 0) or 0)
    cursor_count = int(c_info.get("channel_cursors_count", 0) or 0)
    active_hls = int(hl_info.get("active_hls_sessions", 0) or 0)
    ffmpeg_label = "Ready" if hl_info.get("ffmpeg_available") else "Missing"
    cache_bytes = int(c_info.get("db_size_bytes", 0) or 0) + int(st_info.get("block_cache_bytes", 0) or 0)
    temp_bytes = int(hl_info.get("temp_disk_bytes", 0) or 0) + int(hl_info.get("seg_cache_bytes", 0) or 0)
    flood_active = bool(t_info.get("flood_wait_active"))
    flood_rem = _safe_float(t_info.get("flood_wait_remaining_s"), 0.0)
    backoff_warn = bool(t_info.get("backoff_warning"))
    backoff_msg = str(t_info.get("backoff_warning_message") or "")
    eff_gap = _safe_float(t_info.get("effective_rpc_gap"), 1.0)
    warn_banner_style = "" if (flood_active or backoff_warn) else "display:none;"
    warn_banner_text = ""
    if flood_active:
        warn_banner_text = f"FloodWait active — cooling down for {flood_rem:.0f}s."
    elif backoff_warn:
        warn_banner_text = backoff_msg or f"Adaptive backoff active (effective RPC gap {eff_gap:.2f}s)."

    alert_cls = "warn"
    alert_style = "display:none;"
    alert_title = ""
    alert_msg = ""
    alert_next = ""
    if top_alert:
        lvl = str(top_alert.get("level") or "warn").lower()
        alert_cls = "error" if lvl == "error" else ("info" if lvl == "info" else "warn")
        alert_style = ""
        alert_title = str(top_alert.get("title") or "")
        alert_msg = str(top_alert.get("message") or "")
        alert_next = str(top_alert.get("next_step") or "")

    bw_month = str(bw_info.get("month") or time.strftime("%Y-%m", time.gmtime()))
    bw_used_gb = _safe_float(bw_info.get("used_gb"), 0.0)
    bw_warn_gb = _safe_float(bw_info.get("warn_gb"), 0.0)
    bw_cap_gb = _safe_float(bw_info.get("cap_gb"), 0.0)
    bw_status = str(bw_info.get("status") or "ok")
    bw_pct = bw_info.get("percent")
    if bw_cap_gb > 0:
        bw_usage_text = f"{bw_used_gb:.2f} GB / {bw_cap_gb:.2f} GB cap"
    elif bw_warn_gb > 0:
        bw_usage_text = f"{bw_used_gb:.2f} GB sent (warn at {bw_warn_gb:.2f} GB)"
    else:
        bw_usage_text = f"{bw_used_gb:.2f} GB sent (no cap set)"
    if bw_status == "capped":
        bw_sub_text = "Monthly cap reached — outbound streaming is paused until next month or until cap is raised."
        bw_bar_cls = "bw-fill bw-err"
    elif bw_status == "warning":
        bw_sub_text = f"Warning threshold reached ({bw_warn_gb:.2f} GB)."
        bw_bar_cls = "bw-fill bw-warn"
    else:
        bw_sub_text = "Within budget." if (bw_cap_gb > 0 or bw_warn_gb > 0) else "Tracking outbound stream bytes locally."
        bw_bar_cls = "bw-fill bw-ok"
    bw_bar_wrap_style = "" if bw_pct is not None else "display:none;"
    bw_bar_width = f"{max(0.0, min(100.0, _safe_float(bw_pct, 0.0))):.1f}%"

    esc_manifest = markupsafe.escape(manifest_url)
    manifest_display = "" if manifest_url else "display:none;"
    safe_base_url = str(base_url or _build_base_url()).strip().rstrip("/")
    esc_base_url = markupsafe.escape(safe_base_url)

    cfg_warnings = h.get("config_warnings") if isinstance(h.get("config_warnings"), list) else []
    cfg_warn_parts = []
    for cw in cfg_warnings:
        if not isinstance(cw, dict):
            continue
        cw_lvl = str(cw.get("level") or "warn").strip().lower()
        cw_cls = "error" if cw_lvl == "error" else ("info" if cw_lvl == "info" else "warn")
        cw_title = markupsafe.escape(str(cw.get("title") or ""))
        cw_msg = markupsafe.escape(str(cw.get("message") or ""))
        if cw_title or cw_msg:
            cfg_warn_parts.append(
                f'<div class="alert {cw_cls}" role="note"><strong>{cw_title}</strong><div>{cw_msg}</div></div>'
            )
    config_warnings_html = "".join(cfg_warn_parts)

    ch_list = channels if isinstance(channels, list) else _get_channel_display_items()
    ch_option_tags = []
    for entry in ch_list:
        if not isinstance(entry, dict):
            continue
        cidx = max(1, _safe_int(entry.get("index"), 0))
        if cidx <= 0:
            continue
        clbl = markupsafe.escape(f"Channel {cidx}")
        ch_option_tags.append(f'<option value="{cidx}">{clbl}</option>')
    ch_options_html = "".join(ch_option_tags)
    us_channel_options = '<option value="0">All channels</option>' + ch_options_html
    qt_channel_options = ch_options_html or '<option value="1">Channel 1</option>'

    html = f"""
    <div class="wizard-header">
        <h1>Setup &amp; Settings</h1>
        <p>Connect your private Telegram channels (and optionally Google Drive) to watch your own videos in <strong>Stremio</strong>, <strong>Nuvio</strong>, or <strong>VLC / MPV / Kodi</strong>.</p>
        <div class="stats-row">
            <div class="stat"><span class="stat-num" id="statCache">{cached_entries}</span><span class="stat-label">cached entries</span></div>
            <div class="stat"><span class="stat-num" id="statSessions">{watch_sessions}</span><span class="stat-label">watch sessions</span></div>
            <div class="stat"><span class="stat-num" id="statShows">{tracked_shows}</span><span class="stat-label">tracked shows</span></div>
        </div>
    </div>

    <div class="quickstart-card">
        <div class="manifest-title">Quick Start &mdash; 3 simple steps</div>
        <ol class="setup-steps" style="margin-top:8px;">
            <li><strong>Fill in Section 1</strong> below with your Telegram API details and channel ID (the only required step).</li>
            <li><strong>Click &ldquo;Save &amp; apply&rdquo;</strong> at the bottom of the page.</li>
            <li><strong>Copy your Addon URL</strong> and paste it into Stremio (&rarr; Add-ons) or Nuvio (&rarr; Settings &rarr; Add-ons).</li>
        </ol>
        <details class="key-guide">
            <summary>Confused about keys &amp; passwords? What each one does</summary>
            <ul>
                <li><code>CONFIG_PASSWORD</code> &mdash; Unlocks <strong>this settings page</strong> (<code>/configure</code>). Keep it private.</li>
                <li><code>API_KEY</code> &mdash; Optional lock on your <strong>Stremio / Nuvio / M3U links</strong>. It is safe to put in your player app, and <em>cannot</em> open this settings page.</li>
                <li><code>USER_SESSION_STRING</code> &mdash; Lets the addon read your private channels and videos over 2 GB (recommended over a bot token).</li>
                <li><code>TMDB_API_KEY</code> &mdash; Optional free key for posters, genres, and your language (without it, English Cinemeta posters are used automatically).</li>
            </ul>
        </details>
    </div>

    <div id="statusAlertBanner" class="alert {alert_cls}" style="{alert_style}" role="status">
        <strong id="statusAlertTitle">{markupsafe.escape(alert_title)}</strong>
        <div id="statusAlertMsg">{markupsafe.escape(alert_msg)}</div>
        <div id="statusAlertNext" class="hint" style="color:inherit;opacity:0.9;">{markupsafe.escape(alert_next)}</div>
    </div>

    <div id="configWarnings" class="config-warnings">{config_warnings_html}</div>

    <div id="alerts"></div>

    <div id="manifestBox" class="manifest-card" style="{manifest_display}">
        <div class="manifest-title">Your Addon Install URL</div>
        <div class="copy-row">
            <input id="savedManifestUrl" type="text" readonly value="{esc_manifest}">
            <button type="button" class="btn secondary" id="btnCopyManifest">Copy URL</button>
        </div>
        <div class="hint">Paste this URL into <strong>Stremio &rarr; Add-ons</strong> or <strong>Nuvio &rarr; Settings &rarr; Add-ons</strong>. If it contains your API key, only share it with people you trust.</div>
    </div>

    <div class="group-label">Essential Setup (start here)</div>

    <details class="sec" open>
        <summary>1. Connect Telegram <span class="tag">required</span></summary>
        <p class="hint" style="margin-top:8px;">Links this addon to the private Telegram channels where your videos live. Click <strong>Test Telegram connection</strong> after filling it in.</p>
        <div class="grid">
            {_field("API_ID", "API ID", values, "1234567", input_type="number", min_val="1")}
            {_field("API_HASH", "API Hash", values, "0123456789abcdef0123456789abcdef", secret=True,
                    hint="From my.telegram.org → API development tools")}
        </div>
        <div class="grid">
            {_field("USER_SESSION_STRING", "User Session String (recommended)", values, "", secret=True,
                    hint="Needed for files > 2 GB and public channels. Generate with the session notebook in /deployment/colab")}
            {_field("BOT_TOKEN", "Bot Token (fallback)", values, "123456:ABC-DEF...", secret=True,
                    hint="Bot must be admin in the target channels")}
        </div>
        <div class="grid">
            {_field("TELEGRAM_CHANNEL_ID", "Media Channel IDs", values, "-1001234567890, -1009876543210",
                    hint="Comma-separated. Right-click a channel in Telegram Desktop → Copy ID (needs developer mode)")}
            {_field("LOG_CHANNEL_ID", "Log Channel ID (optional)", values, "-1001122334455",
                    hint="Play/seek/stop logs with your region time, date, year and play counts are posted here")}
        </div>
        <button type="button" class="btn secondary" id="btnTest">Test Telegram connection</button>
        <span id="testResult" class="test-result"></span>
    </details>

    <details class="sec">
        <summary>2. Public URL, API key &amp; password <span class="tag rec">recommended</span></summary>
        <p class="hint" style="margin-top:8px;">Sets the web address used in video links, lets you lock your Stremio URL with an <code>API_KEY</code>, and lets you change your <code>CONFIG_PASSWORD</code>.</p>
        <div class="grid">
            {_field("ADDON_URL", "Public Addon URL", values, "https://your-app.onrender.com",
                    hint="Where this addon is reachable (used to build stream URLs)")}
            {_field("API_KEY", "Manifest API Key (optional)", values, "", secret=True,
                    hint="If set, the manifest is only served at /&lt;key&gt;/manifest.json (does NOT unlock /configure)")}
        </div>
        <div class="grid">
            {_field("TIMEZONE", "Timezone for logs", values, "Asia/Kolkata",
                    hint="IANA name or UTC+05:30 offset")}
            {_field("CONFIG_PASSWORD", "Wizard password", values, "", secret=True, input_type="password",
                    hint="Leave empty to keep the current password (changing logs out other sessions)")}
        </div>
    </details>

    <details class="sec">
        <summary>3. Posters &amp; language (TMDB) <span class="tag opt">optional</span></summary>
        <p class="hint" style="margin-top:8px;">Adds better movie/show posters and titles in your language. You can skip this — English Cinemeta posters work automatically without a key.</p>
        <div class="grid">
            {_field("TMDB_API_KEY", "TMDB API Key (optional)", values, "", secret=True,
                    hint="Free key from themoviedb.org. Enables TMDB posters + localized titles. Without it, Cinemeta (English) is used")}
            <div class="field">
                <label for="f_TMDB_LANGUAGE">Poster / title language</label>
                <select id="f_TMDB_LANGUAGE" data-key="TMDB_LANGUAGE">{lang_options}</select>
                <div class="hint">Applied as the TMDB language= parameter</div>
            </div>
        </div>
    </details>

    <details class="sec" id="profileLinksBox" data-base-url="{esc_base_url}">
        <summary>Family profiles, Nuvio Collections &amp; VLC/M3U links <span class="tag opt">optional</span></summary>
        <div class="hint" style="margin-top:8px;">Make separate links for each family member (so Continue Watching stays separate), a compact Nuvio Collections import link (<code>/nuvio-collections.json</code>), or an M3U playlist for VLC, MPV, or Kodi (<code>/playlist.m3u</code>).</div>
        <div class="grid" style="margin:12px 0 8px;">
            <div class="field">
                <label for="pfName">Profile name (optional, a-z, 0-9, _ or -)</label>
                <input id="pfName" type="text" maxlength="32" placeholder="e.g. alex or living-room" autocomplete="off" spellcheck="false">
            </div>
            <div class="field">
                <label for="pfApiKey">API key (optional, only if enabled)</label>
                <input id="pfApiKey" type="password" value="" placeholder="Type API key to include it in links" autocomplete="off" spellcheck="false">
            </div>
        </div>
        <div class="field">
            <label for="pfManifestUrl">Stremio / Nuvio Profile Manifest URL</label>
            <div class="copy-row" style="margin-top:4px;">
                <input id="pfManifestUrl" type="text" readonly value="">
                <button type="button" class="btn secondary btn-sm" id="btnCopyProfileManifest">Copy</button>
            </div>
        </div>
        <div class="field" style="margin-top:10px;">
            <label for="pfNuvioUrl">Nuvio Collections JSON URL (compact Home rows import)</label>
            <div class="copy-row" style="margin-top:4px;">
                <input id="pfNuvioUrl" type="text" readonly value="">
                <button type="button" class="btn secondary btn-sm" id="btnCopyNuvioCollections">Copy</button>
            </div>
        </div>
        <div class="field" style="margin-top:10px;">
            <label for="pfPlaylistUrl">VLC / MPV / Kodi M3U Playlist URL</label>
            <div class="copy-row" style="margin-top:4px;">
                <input id="pfPlaylistUrl" type="text" readonly value="">
                <button type="button" class="btn secondary btn-sm" id="btnCopyPlaylistM3u">Copy</button>
            </div>
        </div>
        <div class="us-subhead" style="margin-top:14px;padding-top:12px;">Per-profile quality filter &amp; sort order</div>
        <div class="hint" style="margin-top:4px;">Optional rules applied when a named profile opens streams via <code>/p/&lt;name&gt;/...</code> or <code>?profile=&lt;name&gt;</code>. Unknown resolutions stay visible, and if a cap hides every copy, all copies are shown as a fallback.</div>
        <div class="grid" style="margin:10px 0 8px;">
            <div class="field">
                <label for="pfMaxQuality">Max quality</label>
                <select id="pfMaxQuality">
                    <option value="">All qualities (no cap)</option>
                    <option value="2160p">4K / 2160p</option>
                    <option value="1080p">1080p</option>
                    <option value="720p">720p</option>
                    <option value="480p">480p</option>
                </select>
            </div>
            <div class="field">
                <label for="pfSortOrder">Sort order</label>
                <select id="pfSortOrder">
                    <option value="best">Best quality first (default)</option>
                    <option value="smallest">Smallest file first</option>
                    <option value="newest">Newest upload first</option>
                </select>
            </div>
        </div>
        <div class="actions" style="margin-top:8px;">
            <button type="button" class="btn secondary btn-sm" id="btnSaveProfileRule">Save profile rule</button>
            <button type="button" class="btn secondary btn-sm" id="btnRefreshProfileRules">Refresh rules</button>
        </div>
        <div id="profileRulesList" style="margin-top:10px;"></div>
    </details>

    <details class="sec" id="healthCard">
        <summary>Live status, index &amp; bandwidth monitor <span class="tag opt">info</span></summary>
        <div class="health-head" style="margin-top:10px;">
            <div class="hint" style="margin-top:0;">Shows how many files are indexed, whether <code>ffmpeg</code> is ready, and monthly outbound data usage.</div>
            <button type="button" class="btn secondary btn-sm" id="btnRefreshHealth">Refresh</button>
        </div>
        <div id="healthWarning" class="alert warn" style="{warn_banner_style}">{markupsafe.escape(warn_banner_text)}</div>
        <div class="health-grid">
            <div class="h-item"><span class="h-label">Indexed messages</span><span class="h-val" id="hIndexed">{indexed_msgs}</span></div>
            <div class="h-item"><span class="h-label">FTS5 search</span><span class="h-val" id="hFts">{fts_label}</span></div>
            <div class="h-item"><span class="h-label">Channel cursors</span><span class="h-val" id="hCursors">{cursor_count}</span></div>
            <div class="h-item"><span class="h-label">Manual overrides</span><span class="h-val" id="hOverrides">{overrides_count}</span></div>
            <div class="h-item"><span class="h-label">Effective RPC gap</span><span class="h-val" id="hRpcGap">{eff_gap:.2f}s</span></div>
            <div class="h-item"><span class="h-label">Active HLS sessions</span><span class="h-val" id="hHlsSessions">{active_hls}</span></div>
            <div class="h-item"><span class="h-label">Cache / Temp bytes</span><span class="h-val" id="hBytes">{markupsafe.escape(format_size(cache_bytes))} / {markupsafe.escape(format_size(temp_bytes))}</span></div>
            <div class="h-item"><span class="h-label">ffmpeg</span><span class="h-val" id="hFfmpeg">{ffmpeg_label}</span></div>
        </div>
        <div id="bandwidthCard" class="bw-card">
            <div class="bw-head">
                <span class="h-label">Monthly Outbound Bandwidth (<span id="bwMonth">{markupsafe.escape(bw_month)}</span>)</span>
                <span class="bw-usage" id="bwUsage">{markupsafe.escape(bw_usage_text)}</span>
            </div>
            <div class="bw-bar" id="bwBarWrap" style="{bw_bar_wrap_style}">
                <div id="bwBarFill" class="{bw_bar_cls}" style="width:{bw_bar_width};"></div>
            </div>
            <div class="hint" id="bwSub">{markupsafe.escape(bw_sub_text)}</div>
        </div>
        <div id="hChannels" class="h-channels"></div>
    </details>

    <details class="sec advanced-hub" id="advancedToolsHub">
        <summary>Optional &amp; Advanced Tools <span class="tag adv">skip if you&apos;re new</span></summary>
        <p class="hint" style="margin-top:8px;">Your addon already works fine with the defaults. Open this only if you want rate limiting, Google Drive, Cloudflare proxy, manual title fixes, backups, or older-file scanning.</p>

    <details class="sec">
        <summary>4. Cache &amp; protection</summary>
        <div class="grid">
            {_field("CACHE_TTL", "Search cache TTL (seconds)", values, "1800", input_type="number", min_val="60", max_val="604800",
                    hint="How long catalog/search results are reused before re-querying Telegram (60–604800)")}
            {_field("RATE_LIMIT_REQUESTS", "API requests / window / IP", values, "120", input_type="number", min_val="1")}
        </div>
        <div class="grid">
            {_field("RATE_LIMIT_WINDOW", "Rate limit window (seconds)", values, "60", input_type="number", min_val="1")}
            {_field("RATE_LIMIT_STREAM_REQUESTS", "Stream range requests / window / IP", values, "600", input_type="number", min_val="1",
                    hint="Keep this high - players fire many small range and HLS segment requests")}
        </div>
        <label class="toggle">
            <input type="checkbox" id="f_RATE_LIMIT_ENABLED" data-key="RATE_LIMIT_ENABLED" {"checked" if rate_enabled else ""}>
            <span>Enable per-IP rate limiting (turn on when sharing publicly)</span>
        </label>
    </details>

    <details class="sec">
        <summary>5. Watch history &amp; logs</summary>
        <label class="toggle">
            <input type="checkbox" id="f_WATCH_LOG_EVENTS" data-key="WATCH_LOG_EVENTS" {"checked" if watch_logs else ""}>
            <span>Log start / seek / stop events (builds the Continue Watching feed and Telegram play logs)</span>
        </label>
    </details>

    <details class="sec">
        <summary>6. Advanced &amp; safety</summary>
        <div class="grid">
            {_field("TG_MIN_RPC_GAP", "Min gap between Telegram RPCs (seconds)", values, "1.0", input_type="number", min_val="0.25", max_val="30", step="0.05",
                    hint="Minimum pacing delay between Telegram API requests (0.25–30.0)")}
            {_field("TG_MAX_CONCURRENT_MEDIA", "Max concurrent media streams", values, "2", input_type="number", min_val="1", max_val="4",
                    hint="Hard cap on simultaneous Telegram DC media downloads (1–4; applies on restart/reconnect)")}
        </div>
        <div class="grid">
            {_field("TG_SYNC_COOLDOWN", "Channel sync cooldown (seconds)", values, "120", input_type="number", min_val="30", max_val="86400",
                    hint="Minimum interval between full channel sync scans (30–86400)")}
            {_field("NEGATIVE_CACHE_TTL", "Negative cache TTL (seconds)", values, "300", input_type="number", min_val="15", max_val="86400",
                    hint="How long missing/404 lookups stay cached before retrying (15–86400)")}
        </div>
        <div class="grid">
            {_field("FAST_SEARCH_BUDGET_S", "Fast search metadata budget (seconds)", values, "1.5", input_type="number", min_val="0.2", max_val="15.0", step="0.1",
                    hint="Time cap for cold TMDB/Cinemeta lookups during catalog search (0.2–15.0)")}
            {_field("ALBUM_DEBOUNCE_S", "Album indexing debounce (seconds)", values, "0.75", input_type="number", min_val="0.0", max_val="5.0", step="0.05",
                    hint="Coalesce media_group_id burst writes before updating search index (0.0–5.0)")}
        </div>
        <div class="grid">
            <div class="field">
                <label for="f_MEMORY_MODE">Memory mode</label>
                <select id="f_MEMORY_MODE" data-key="MEMORY_MODE">{mem_options}</select>
                <div class="hint">Tunes in-memory cache and buffer sizes for small 512 MB containers vs standard servers (auto / low / standard)</div>
            </div>
            {_field("PREFERRED_SUB_LANG", "Preferred subtitle language (optional)", values, "en",
                    hint="Optional 2–3 lowercase ISO language code (e.g. en, hi, jpn). Leave empty for no preference.")}
        </div>
        <div class="grid">
            {_field("MONTHLY_BANDWIDTH_WARN_GB", "Monthly bandwidth warning (GB)", values, "0", input_type="number", min_val="0", max_val="100000", step="0.1",
                    hint="Show a warning banner when monthly outbound traffic passes this GB (0 = off)")}
            {_field("MONTHLY_BANDWIDTH_CAP_GB", "Monthly bandwidth cap (GB)", values, "0", input_type="number", min_val="0", max_val="100000", step="0.1",
                    hint="Pause outbound streaming above this monthly GB limit (0 = unlimited)")}
        </div>
        <label class="toggle">
            <input type="checkbox" id="f_ENABLE_ANIME_KITSU" data-key="ENABLE_ANIME_KITSU" {"checked" if enable_anime_kitsu else ""}>
            <span>Enable optional anime metadata lookup via Kitsu (off by default)</span>
        </label>
        <label class="toggle">
            <input type="checkbox" id="f_ENABLE_CHANNEL_CATALOGS" data-key="ENABLE_CHANNEL_CATALOGS" {"checked" if enable_channel_catalogs else ""}>
            <span>Expose channel-scoped catalog rows when multiple channels are configured (no private IDs exposed)</span>
        </label>
        <label class="toggle">
            <input type="checkbox" id="f_ENABLE_GAP_SYNC" data-key="ENABLE_GAP_SYNC" {"checked" if enable_gap_sync else ""}>
            <span>Run one-shot cooldown-gated gap catch-up sync when message ID gaps are detected</span>
        </label>
        <label class="toggle">
            <input type="checkbox" id="f_TRUST_PROXY_HEADERS" data-key="TRUST_PROXY_HEADERS" {"checked" if trust_proxy else ""}>
            <span>Trust reverse-proxy headers (X-Forwarded-For / X-Forwarded-Proto) — enable only behind Traefik, Nginx, Render or Heroku</span>
        </label>

        <h3 class="us-subhead">Metadata Provider &amp; Optional TVDB</h3>
        <div class="grid">
            <div class="field">
                <label for="f_META_PROVIDER">Primary metadata provider</label>
                <select id="f_META_PROVIDER" data-key="META_PROVIDER">{meta_provider_options}</select>
                <div class="hint">Used first for posters, titles, and details. Auto picks TMDB if a key is set, else Cinemeta.</div>
            </div>
            <div class="field">
                <label for="f_META_FALLBACK_PROVIDER">Fallback metadata provider</label>
                <select id="f_META_FALLBACK_PROVIDER" data-key="META_FALLBACK_PROVIDER">{meta_fallback_options}</select>
                <div class="hint">Used automatically when the primary provider is unconfigured or returns no match.</div>
            </div>
        </div>
        <label class="toggle">
            <input type="checkbox" id="f_ENABLE_TVDB" data-key="ENABLE_TVDB" {"checked" if enable_tvdb else ""}>
            <span>Enable optional TheTVDB v4 metadata lookup (off by default; requires your own TVDB v4 API key)</span>
        </label>
        <div class="grid">
            {_field("TVDB_API_KEY", "TVDB API Key (optional)", values, "Your TVDB v4 API key", secret=True, input_type="password", no_echo=True,
                    hint="Secret — never shown again after saving. Leave blank to keep the current value.")}
            {_field("TVDB_PIN", "TVDB PIN (optional)", values, "Optional TVDB subscriber PIN", secret=True, input_type="password", no_echo=True,
                    hint="Optional subscriber PIN (secret — never shown again after saving. Leave blank to keep current).")}
        </div>

        <h3 class="us-subhead">Deployment &amp; Streaming Mode (Cloud or Local)</h3>
        <div class="alert info" style="margin-top:8px;">
            Choose how you host this addon: <strong>Local PC + Cloudflare Tunnel</strong> (<code>deployment/cloudflare-tunnel/</code>), <strong>24/7 Cloud VPS + Cloudflare Tunnel</strong> (<code>deployment/oracle-vps/</code>, PC stays off), or <strong>Cloud Host + Self-Hosted Cloudflare Worker</strong> (<code>deployment/cloudflare/</code>). Note: <code>deployment/cloudflare-mtproto/</code> is a config/architecture template only (no bundled Worker JS). <strong>Cloudflare plan note:</strong> Cloudflare&apos;s CDN terms require qualifying Paid Services (such as Workers Paid at $5/mo, Stream, or Enterprise) to serve video and large files, even with caching turned off. For a free setup with no Cloudflare video restrictions, use direct HTTPS (Caddy/Traefik + Let&apos;s Encrypt) or Tailscale/WireGuard.
        </div>
        <div class="grid">
            <div class="field">
                <label for="f_DEPLOYMENT_MODE">Deployment mode <code class="env-key" style="font-weight:400;font-size:.66rem;opacity:.7;text-transform:none;">DEPLOYMENT_MODE</code></label>
                <select id="f_DEPLOYMENT_MODE" data-key="DEPLOYMENT_MODE">{dep_mode_options}</select>
                <div class="hint">Pick Local Tunnel, 24/7 Cloud VPS Tunnel, or Cloud Worker — switch anytime.</div>
            </div>
            {_field("CF_TUNNEL_URL", "Cloudflare Tunnel HTTPS URL (optional)", values, "Your cloudflared HTTPS URL", input_type="url",
                    hint="Optional HTTPS hostname from your Cloudflare Tunnel (used automatically when ADDON_URL is localhost).")}
        </div>
        <div class="grid">
            <div class="field">
                <label for="f_HLS_SEGMENT_TYPE">HLS segment format <code class="env-key" style="font-weight:400;font-size:.66rem;opacity:.7;text-transform:none;">HLS_SEGMENT_TYPE</code></label>
                <select id="f_HLS_SEGMENT_TYPE" data-key="HLS_SEGMENT_TYPE">{hls_seg_options}</select>
                <div class="hint">MPEG-TS works everywhere; switch to fMP4 to allow AV1/VP9 videos inside HLS.</div>
            </div>
        </div>

        <h3 class="us-subhead">Self-Hosted Cloudflare Streaming Proxy (Optional)</h3>
        <div class="alert info" style="margin-top:8px;">
            Deploy our own <code>deployment/cloudflare/worker.js</code> to your Cloudflare account for faster edge routing and HMAC-signed expiring links. Never send your Telegram session string or bot token to any third-party Worker. <strong>Paid plan note:</strong> Turning off caching does not exempt video from Cloudflare&apos;s CDN terms; heavy video streaming requires qualifying Paid Services (e.g. Workers Paid starting at $5/mo — no extra egress fee, 10M req/mo included).
        </div>
        <div class="grid">
            <div class="field">
                <label for="f_CF_STREAM_MODE">Cloudflare stream mode</label>
                <select id="f_CF_STREAM_MODE" data-key="CF_STREAM_MODE">{cf_mode_options}</select>
                <div class="hint">Off streams directly from this server; Both returns Cloudflare plus a direct backup link.</div>
            </div>
            {_field("CF_STREAM_URL", "Cloudflare Worker URL (optional)", values, "https://your-worker.workers.dev", input_type="url",
                    hint="HTTPS base URL of your own self-hosted Worker.")}
        </div>
        <div class="grid">
            {_field("CF_STREAM_SECRET", "Cloudflare signing secret (optional)", values, "Min 16 characters (HMAC signing secret)", secret=True, input_type="password", no_echo=True,
                    hint="Shared HMAC secret (min 16 chars when enabled; never shown again after saving. Leave blank to keep current).")}
            {_field("CF_STREAM_TTL_HOURS", "Signed link TTL (hours)", values, "24", input_type="number", min_val="1", max_val="168", step="1",
                    hint="How long signed Cloudflare proxy links stay valid (1–168 hours, default 24).")}
        </div>

        <h3 class="us-subhead">Own Google Drive via rclone (Optional)</h3>
        <div class="alert info" style="margin-top:8px;">
            Connect your own <code>rclone serve http gdrive:</code> server to browse and stream your personal Google Drive videos in Stremio &amp; Nuvio with HTTP 206 seeking. Credentials stay strictly on this server.
        </div>
        <label class="toggle">
            <input type="checkbox" id="f_GDRIVE_RCLONE_ENABLED" data-key="GDRIVE_RCLONE_ENABLED" {"checked" if gdrive_enabled else ""}>
            <span>Enable own Google Drive catalogs and streams via rclone</span>
        </label>
        <div class="grid">
            {_field("GDRIVE_RCLONE_URL", "rclone HTTP server URL", values, "Your rclone serve http URL", input_type="url",
                    hint="Base HTTP or HTTPS address of your own rclone serve http instance.")}
            {_field("GDRIVE_RCLONE_ROOT", "Root folder path", values, "/", input_type="text",
                    hint="Optional subfolder inside your rclone remote (default /).")}
        </div>
        <div class="grid">
            {_field("GDRIVE_RCLONE_USER", "rclone Basic Auth username (optional)", values, "rclone user", input_type="text",
                    hint="Optional username if your rclone server uses --user/--pass.")}
            {_field("GDRIVE_RCLONE_PASS", "rclone Basic Auth password (optional)", values, "rclone password", secret=True, input_type="password", no_echo=True,
                    hint="Secret — never shown again after saving. Leave blank to keep current.")}
        </div>
        <div class="grid">
            {_field("GDRIVE_RCLONE_TTL", "Index cache TTL (seconds)", values, "300", input_type="number", min_val="30", max_val="86400", step="30",
                    hint="How long to cache the rclone directory index before refreshing (30–86400s, default 300).")}
            <div class="field" style="display:flex;flex-direction:column;justify-content:flex-end;gap:4px;padding-bottom:18px;">
                <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;">
                    <button type="button" class="btn secondary btn-sm" id="btnTestRclone">Test rclone connection</button>
                    <span id="rcloneTestResult" class="test-result"></span>
                </div>
                <div class="hint">Tests the saved rclone URL (click Save &amp; apply first after changes).</div>
            </div>
        </div>
    </details>

    <details class="sec" id="secOverrides">
        <summary>7. Manual title, poster &amp; episode overrides</summary>
        <p class="hint" style="margin-top:10px;">Map ambiguous personal filenames or caption keywords to a clean title, year, IMDb or anime ID, HTTPS poster URL, short description, or episode remapping (applied locally with zero Telegram RPCs).</p>
        <div class="grid">
            <div class="field">
                <label for="ov_key">Match key (required)</label>
                <input id="ov_key" type="text" maxlength="200" placeholder="e.g. demo anime">
            </div>
            <div class="field">
                <label for="ov_title">Display title</label>
                <input id="ov_title" type="text" maxlength="200" placeholder="e.g. Sample Series">
            </div>
        </div>
        <div class="grid">
            <div class="field">
                <label for="ov_imdb">IMDb ID (optional)</label>
                <input id="ov_imdb" type="text" maxlength="16" placeholder="tt1234567">
            </div>
            <div class="field">
                <label for="ov_anime_id">Anime ID (optional)</label>
                <input id="ov_anime_id" type="text" maxlength="32" placeholder="kitsu:123 / anilist:123 / mal:123">
            </div>
        </div>
        <div class="grid">
            <div class="field">
                <label for="ov_year">Year (optional)</label>
                <input id="ov_year" type="number" min="1900" max="2100" placeholder="2025">
            </div>
            <div class="field">
                <label for="ov_type">Media type (optional)</label>
                <select id="ov_type">
                    <option value="">Auto</option>
                    <option value="movie">Movie</option>
                    <option value="series">Series</option>
                </select>
            </div>
        </div>
        <div class="grid">
            <div class="field">
                <label for="ov_poster">Poster URL (optional, https:// only)</label>
                <input id="ov_poster" type="url" maxlength="500" placeholder="https://example.com/poster.jpg">
            </div>
            <div class="field">
                <label for="ov_notes">Notes (optional)</label>
                <input id="ov_notes" type="text" maxlength="200" placeholder="Short note">
            </div>
        </div>
        <div class="field" style="margin-top:10px;">
            <label for="ov_description">Description (optional, max 1000 chars)</label>
            <textarea id="ov_description" rows="2" maxlength="1000" placeholder="Short custom description shown in Stremio"></textarea>
        </div>
        <div class="field" style="margin-top:10px;">
            <label for="ov_episode_map">Episode map JSON (optional, max 4096 chars)</label>
            <textarea id="ov_episode_map" rows="2" maxlength="4096" placeholder='{{"2:1": "1:14", "2*": "abs:+24"}}'></textarea>
            <div class="hint">Remap season/episode numbering cleanly. Example: <code>{{"2:1": "1:14", "2*": "abs:+24"}}</code></div>
        </div>
        <div class="actions" style="margin-top:12px;">
            <button type="button" class="btn secondary" id="btnAddOverride">Save override</button>
            <button type="button" class="btn secondary" id="btnReloadOverrides">Reload list</button>
        </div>
        <div id="overridesList" class="overrides-list"></div>
    </details>

    <details class="sec">
        <summary>8. Export &amp; import tuning settings (secret-free)</summary>
        <p class="hint" style="margin-top:10px;">Exports only non-secret tuning options. Credentials, tokens, passwords, channel IDs, and hostnames are never included and are ignored on import.</p>
        <div class="actions" style="margin-top:12px;">
            <button type="button" class="btn secondary" id="btnExportSettings">Export tuning JSON</button>
            <label class="btn secondary file-btn" for="importFileInput">Choose JSON file</label>
            <input type="file" id="importFileInput" accept="application/json,.json" style="display:none;">
        </div>
        <div class="field" style="margin-top:8px;">
            <label for="importJsonText">Or paste tuning JSON</label>
            <textarea id="importJsonText" rows="4" placeholder='{{"CACHE_TTL": 1800, "FAST_SEARCH_BUDGET_S": 1.5}}'></textarea>
        </div>
        <div class="actions" style="margin-top:10px;">
            <button type="button" class="btn secondary" id="btnImportSettings">Validate &amp; import JSON</button>
        </div>
    </details>

    <details class="sec">
        <summary>9. Duplicate uploads finder</summary>
        <p class="hint" style="margin-top:10px;">Checks your local search index for duplicate files with matching name and size (zero Telegram API calls).</p>
        <div class="actions" style="margin-top:12px;">
            <button type="button" class="btn secondary" id="btnScanDuplicates">Scan duplicates</button>
        </div>
        <div id="dupSummary" class="hint"></div>
        <div id="duplicatesList" class="overrides-list"></div>
    </details>

    <details class="sec">
        <summary>10. Backup &amp; restore overrides / watch history</summary>
        <p class="hint" style="margin-top:10px;">Downloads or restores your manual title overrides, watch progress, and series mapping as JSON (no credentials, tokens, or passwords are included).</p>
        <div class="actions" style="margin-top:12px;">
            <button type="button" class="btn secondary" id="btnDownloadBackup">Download backup JSON</button>
            <label class="btn secondary file-btn" for="backupFileInput">Choose backup file</label>
            <input type="file" id="backupFileInput" accept="application/json,.json" style="display:none;">
        </div>
        <div class="field" style="margin-top:8px;">
            <label for="backupJsonText">Or paste backup JSON (max 2 MB)</label>
            <textarea id="backupJsonText" rows="4" placeholder='{{"media_overrides": [], "watch_sessions": [], "show_map": []}}'></textarea>
        </div>
        <div class="actions" style="margin-top:10px;">
            <button type="button" class="btn secondary" id="btnRestoreBackup">Restore backup</button>
        </div>
    </details>

    <details class="sec">
        <summary>11. Why didn&apos;t this match? (Match tester)</summary>
        <p class="hint" style="margin-top:10px;">Dry-run filename parsing, fansub/CRC stripping, override matching, episode remapping, and match scoring locally (zero Telegram or provider RPCs).</p>
        <div class="grid">
            <div class="field">
                <label for="mt_filename">Filename</label>
                <input id="mt_filename" type="text" maxlength="500" placeholder="[SampleGroup] Demo Anime - 05 [1080p][ABCD1234].mkv">
            </div>
            <div class="field">
                <label for="mt_caption">Caption (optional)</label>
                <input id="mt_caption" type="text" maxlength="500" placeholder="Optional Telegram message caption">
            </div>
        </div>
        <div class="grid">
            <div class="field">
                <label for="mt_title">Target title (optional)</label>
                <input id="mt_title" type="text" maxlength="200" placeholder="e.g. Demo Anime">
            </div>
            <div class="field">
                <label for="mt_target_id">Target ID (optional)</label>
                <input id="mt_target_id" type="text" maxlength="64" placeholder="tt1234567 or kitsu:123">
            </div>
        </div>
        <div class="grid">
            <div class="field">
                <label for="mt_year">Target year (optional)</label>
                <input id="mt_year" type="number" min="1900" max="2100" placeholder="2025">
            </div>
            <div class="field">
                <label for="mt_season">Target season (optional)</label>
                <input id="mt_season" type="number" min="0" max="99" placeholder="1">
            </div>
        </div>
        <div class="grid">
            <div class="field">
                <label for="mt_episode">Target episode (optional)</label>
                <input id="mt_episode" type="number" min="0" max="9999" placeholder="5">
            </div>
            <div class="field">
                <label for="mt_abs_episode">Target absolute episode (optional)</label>
                <input id="mt_abs_episode" type="number" min="0" max="9999" placeholder="29">
            </div>
        </div>
        <div class="actions" style="margin-top:12px;">
            <button type="button" class="btn secondary" id="btnMatchTest">Test match</button>
        </div>
        <div id="matchTestResult" class="mt-result" style="display:none;"></div>
    </details>

    <details class="sec">
        <summary>12. Unmatched / no-poster files</summary>
        <p class="hint" style="margin-top:10px;">Lists local indexed video files that have no match or poster yet (zero Telegram RPCs). Click <strong>Add Override</strong> to pre-fill Section 7 or <strong>Tag File</strong> to pre-fill Section 13.</p>
        <div class="actions" style="margin-top:12px;">
            <button type="button" class="btn secondary" id="btnLoadUnmatched">Refresh list</button>
        </div>
        <div id="unmatchedSummary" class="hint"></div>
        <div id="unmatchedList" class="overrides-list"></div>
    </details>

    <details class="sec" id="secUploadSession">
        <summary>13. Manual upload tagging session &amp; quick-tag</summary>
        <p class="hint" style="margin-top:10px;">Start a timed tagging session before uploading files to Telegram so new uploads are tagged in your local library without editing Telegram messages. You can undo the last tag anytime or quick-tag older uploads below.</p>

        <div id="uploadSessionCard" class="us-idle" style="margin-top:12px;">
            <div id="usIdleText" class="hint" style="margin-top:0;">No active upload tagging session.</div>
            <div id="usActiveBody" style="display:none;">
                <div class="us-head">
                    <div>
                        <strong id="usActiveTitle">Active session</strong>
                        <span class="badge badge-ok" id="usCountdown" style="margin-left:8px;">00:00</span>
                    </div>
                    <div class="btn-row">
                        <button type="button" class="btn secondary btn-sm" id="btnUsUndo">Undo Last</button>
                        <button type="button" class="btn danger btn-sm" id="btnUsStop">Stop Session</button>
                    </div>
                </div>
                <div class="us-meta" id="usActiveMeta"></div>
                <div class="health-grid" style="margin-top:10px;">
                    <div class="h-item"><span class="h-label">Tagged files</span><span class="h-val" id="usTaggedCount">0</span></div>
                    <div class="h-item"><span class="h-label">Next episode</span><span class="h-val" id="usNextEpisode">-</span></div>
                    <div class="h-item"><span class="h-label">Channel scope</span><span class="h-val" id="usChannelLabel">All channels</span></div>
                </div>
            </div>
        </div>

        <h3 class="us-subhead">Start tagging session</h3>
        <div class="grid">
            <div class="field">
                <label for="us_title">Title</label>
                <input id="us_title" type="text" maxlength="200" placeholder="e.g. Sample Series">
            </div>
            <div class="field">
                <label for="us_type">Media type</label>
                <select id="us_type">
                    <option value="series" selected>Series</option>
                    <option value="movie">Movie</option>
                </select>
            </div>
        </div>
        <div class="grid">
            <div class="field">
                <label for="us_imdb">IMDb ID (optional)</label>
                <input id="us_imdb" type="text" maxlength="16" placeholder="tt1234567">
            </div>
            <div class="field">
                <label for="us_anime_id">Anime ID (optional)</label>
                <input id="us_anime_id" type="text" maxlength="32" placeholder="kitsu:123 / anilist:123 / mal:123">
            </div>
        </div>
        <div class="grid">
            <div class="field">
                <label for="us_year">Year (optional)</label>
                <input id="us_year" type="number" min="1900" max="2100" placeholder="2025">
            </div>
            <div class="field">
                <label for="us_channel">Channel selector</label>
                <select id="us_channel">{us_channel_options}</select>
            </div>
        </div>
        <div class="grid">
            <div class="field">
                <label for="us_season">Season (optional)</label>
                <input id="us_season" type="number" min="0" max="99" placeholder="1">
            </div>
            <div class="field">
                <label for="us_start_ep">Start episode (optional)</label>
                <input id="us_start_ep" type="number" min="0" max="9999" placeholder="1">
            </div>
        </div>
        <div class="grid">
            <div class="field">
                <label for="us_duration">Duration (minutes)</label>
                <input id="us_duration" type="number" min="1" max="1440" value="30">
            </div>
            <div class="field">
                <label for="us_poster">Poster URL (optional, https:// only)</label>
                <input id="us_poster" type="url" maxlength="500" placeholder="https://example.com/poster.jpg">
            </div>
        </div>
        <div class="field" style="margin-top:10px;">
            <label for="us_description">Description (optional, max 1000 chars)</label>
            <textarea id="us_description" rows="2" maxlength="1000" placeholder="Short custom description shown in Stremio"></textarea>
        </div>
        <div class="field" style="margin-top:10px;">
            <label for="us_notes">Notes (optional, max 200 chars)</label>
            <input id="us_notes" type="text" maxlength="200" placeholder="Short note">
        </div>
        <label class="toggle">
            <input type="checkbox" id="us_auto_inc" checked>
            <span>Auto-increment episode number after each uploaded file</span>
        </label>
        <div class="actions" style="margin-top:12px;">
            <button type="button" class="btn primary" id="btnUsStart">Start Session</button>
            <button type="button" class="btn secondary" id="btnUsRefresh">Refresh status</button>
        </div>

        <h3 class="us-subhead">Quick-tag an existing indexed file</h3>
        <div class="grid">
            <div class="field">
                <label for="qt_channel">Channel</label>
                <select id="qt_channel">{qt_channel_options}</select>
            </div>
            <div class="field">
                <label for="qt_msg_id">Message ID</label>
                <input id="qt_msg_id" type="number" min="1" placeholder="42">
            </div>
        </div>
        <div class="grid">
            <div class="field">
                <label for="qt_title">Title</label>
                <input id="qt_title" type="text" maxlength="200" placeholder="e.g. Demo Clip">
            </div>
            <div class="field">
                <label for="qt_type">Media type</label>
                <select id="qt_type">
                    <option value="movie" selected>Movie</option>
                    <option value="series">Series</option>
                </select>
            </div>
        </div>
        <div class="grid">
            <div class="field">
                <label for="qt_imdb">IMDb ID (optional)</label>
                <input id="qt_imdb" type="text" maxlength="16" placeholder="tt1234567">
            </div>
            <div class="field">
                <label for="qt_anime_id">Anime ID (optional)</label>
                <input id="qt_anime_id" type="text" maxlength="32" placeholder="kitsu:123 / anilist:123 / mal:123">
            </div>
        </div>
        <div class="grid">
            <div class="field">
                <label for="qt_year">Year (optional)</label>
                <input id="qt_year" type="number" min="1900" max="2100" placeholder="2025">
            </div>
            <div class="field">
                <label for="qt_notes">Notes (optional)</label>
                <input id="qt_notes" type="text" maxlength="200" placeholder="Short note">
            </div>
        </div>
        <div class="grid">
            <div class="field">
                <label for="qt_season">Season (optional)</label>
                <input id="qt_season" type="number" min="0" max="99" placeholder="1">
            </div>
            <div class="field">
                <label for="qt_episode">Episode (optional)</label>
                <input id="qt_episode" type="number" min="0" max="9999" placeholder="1">
            </div>
        </div>
        <div class="field" style="margin-top:10px;">
            <label for="qt_poster">Poster URL (optional, https:// only)</label>
            <input id="qt_poster" type="url" maxlength="500" placeholder="https://example.com/poster.jpg">
        </div>
        <div class="field" style="margin-top:10px;">
            <label for="qt_description">Description (optional, max 1000 chars)</label>
            <textarea id="qt_description" rows="2" maxlength="1000" placeholder="Short custom description"></textarea>
        </div>
        <div class="actions" style="margin-top:12px;">
            <button type="button" class="btn secondary" id="btnQtSave">Save Tag</button>
            <button type="button" class="btn secondary" id="btnReloadTags">Reload tags</button>
        </div>

        <h3 class="us-subhead">Existing tags</h3>
        <div id="uploadTagsList" class="overrides-list"></div>
    </details>

    <details class="sec" id="secBackfill">
        <summary>14. Older files scan (archive backfill &amp; bot ID-range import)</summary>
        <p class="hint" style="margin-top:10px;">
            New uploads index automatically. Use <strong>Archive Backfill</strong> with a user session to pull older channel history in small safe batches, or use <strong>Message ID Range Import</strong> with a bot (where the bot is an admin) since Telegram does not let bots list old channel history automatically.
        </p>
        <h3 class="us-subhead">Archive backfill (USER_SESSION_STRING)</h3>
        <div class="grid">
            <div class="field">
                <label for="bf_channel">Channel (optional)</label>
                <select id="bf_channel"><option value="">All configured channels</option>{qt_channel_options}</select>
            </div>
            <div class="field">
                <label for="bf_limit">Batch size (1–200)</label>
                <input id="bf_limit" type="number" min="1" max="200" value="100">
            </div>
        </div>
        <div class="actions" style="margin-top:10px;">
            <button type="button" class="btn secondary" id="btnBackfill">Scan next older batch</button>
            <span id="bfStatus" class="hint" style="margin-left:8px;"></span>
        </div>

        <h3 class="us-subhead">Import by message ID range (bot admin or user)</h3>
        <p class="hint">Fetches up to 500 message IDs per click in gentle chunks (100 IDs per request) with FloodWait protection. After each run, Start ID advances automatically.</p>
        <div class="grid">
            <div class="field">
                <label for="sr_channel">Channel</label>
                <select id="sr_channel">{qt_channel_options}</select>
            </div>
            <div class="field">
                <label for="sr_start">Start message ID</label>
                <input id="sr_start" type="number" min="1" placeholder="1">
            </div>
            <div class="field">
                <label for="sr_end">End message ID (max +499)</label>
                <input id="sr_end" type="number" min="1" placeholder="200">
            </div>
        </div>
        <div class="actions" style="margin-top:10px;">
            <button type="button" class="btn secondary" id="btnScanRange">Scan ID range</button>
            <span id="srStatus" class="hint" style="margin-left:8px;"></span>
        </div>
    </details>

    </details>

    <div class="actions">
        <button type="button" class="btn primary" id="btnSave">Save &amp; apply</button>
        <button type="button" class="btn secondary" id="btnResync">Resync channels</button>
        <button type="button" class="btn secondary" id="btnClearSearchCache">Clear search cache</button>
        <button type="button" class="btn danger" id="btnClearCache">Clear persistent cache</button>
        <button type="button" class="btn secondary" id="btnLogout">Lock wizard</button>
    </div>
    <p class="foot-note">Saved config lives in <code>data/config.json</code> and survives restarts. Env vars still work as fallback for anything not set here.</p>
    """
    return _wrap_page("Wizard", html, page_mode="wizard")


def _wrap_page(inner_title: str, body: str, page_mode: str = "wizard") -> str:
    # Single static client script handles login/claim/wizard + iframe token auth
    # via sessionStorage + x-wizard-token header (never putting tokens in URLs).
    safe_mode = markupsafe.escape(page_mode)
    safe_title = markupsafe.escape(inner_title)
    script = r"""
    const TOKEN_KEY = 'tg_wizard_token';
    function getTok() {
        try { return sessionStorage.getItem(TOKEN_KEY) || ''; } catch (e) { return ''; }
    }
    function setTok(tok) {
        try {
            if (tok) sessionStorage.setItem(TOKEN_KEY, tok);
            else sessionStorage.removeItem(TOKEN_KEY);
        } catch (e) {}
    }
    function authHeaders() {
        const h = {'Content-Type': 'application/json'};
        const tok = getTok();
        if (tok) h['x-wizard-token'] = tok;
        return h;
    }
    function authOnlyHeaders() {
        const h = {};
        const tok = getTok();
        if (tok) h['x-wizard-token'] = tok;
        return h;
    }
    function alertBox(msg, ok) {
        const box = document.getElementById('alerts');
        if (!box) { alert(msg); return; }
        box.innerHTML = '';
        const div = document.createElement('div');
        div.className = 'alert ' + (ok ? 'success' : 'error');
        div.textContent = msg;
        box.appendChild(div);
        setTimeout(() => { if (box.contains(div)) box.innerHTML = ''; }, 6000);
    }
    function fmtBytes(n) {
        const b = Math.max(0, Number(n) || 0);
        if (b < 1024) return b + ' B';
        if (b < 1048576) return (b / 1024).toFixed(1) + ' KB';
        if (b < 1073741824) return (b / 1048576).toFixed(1) + ' MB';
        return (b / 1073741824).toFixed(2) + ' GB';
    }
    function fmtTs(ts) {
        const n = Number(ts) || 0;
        if (n <= 0) return 'never';
        try { return new Date(n * 1000).toLocaleString(); } catch (e) { return 'ok'; }
    }
    function showManifestUrl(url) {
        if (!url) return;
        const box = document.getElementById('manifestBox');
        const input = document.getElementById('savedManifestUrl');
        if (input) input.value = url;
        if (box) box.style.display = '';
    }
    function copyTextWithFallback(text, onDone) {
        const fallback = () => {
            try {
                const ta = document.createElement('textarea');
                ta.value = text;
                ta.style.position = 'fixed';
                ta.style.opacity = '0';
                document.body.appendChild(ta);
                ta.focus();
                ta.select();
                const ok = document.execCommand('copy');
                document.body.removeChild(ta);
                onDone(ok);
            } catch (e) {
                onDone(false);
            }
        };
        if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
            navigator.clipboard.writeText(text).then(() => onDone(true)).catch(fallback);
        } else {
            fallback();
        }
    }
    let usTimerId = null;
    function stopUsTimer() {
        if (usTimerId !== null) {
            clearInterval(usTimerId);
            usTimerId = null;
        }
    }
    function formatCountdown(totalSec) {
        const s = Math.max(0, Math.floor(Number(totalSec) || 0));
        const h = Math.floor(s / 3600);
        const m = Math.floor((s % 3600) / 60);
        const rem = s % 60;
        const pad = (n) => String(n).padStart(2, '0');
        return h > 0 ? (pad(h) + ':' + pad(m) + ':' + pad(rem)) : (pad(m) + ':' + pad(rem));
    }
    function startUsTimer(expiresAtSec) {
        stopUsTimer();
        const el = document.getElementById('usCountdown');
        const tick = () => {
            const rem = expiresAtSec - (Date.now() / 1000);
            if (el) el.textContent = formatCountdown(rem);
            if (rem <= 0) {
                stopUsTimer();
                loadUploadSession();
            }
        };
        tick();
        if ((expiresAtSec - (Date.now() / 1000)) > 0) {
            usTimerId = setInterval(tick, 1000);
        }
    }
    function renderConfigWarnings(warnings) {
        const box = document.getElementById('configWarnings');
        if (!box) return;
        box.innerHTML = '';
        if (!Array.isArray(warnings) || warnings.length === 0) return;
        warnings.forEach(w => {
            if (!w || (!w.title && !w.message)) return;
            const lvl = String(w.level || 'warn').toLowerCase();
            const div = document.createElement('div');
            div.className = 'alert ' + (lvl === 'error' ? 'error' : (lvl === 'info' ? 'info' : 'warn'));
            div.setAttribute('role', 'note');
            if (w.title) {
                const strong = document.createElement('strong');
                strong.textContent = String(w.title);
                div.appendChild(strong);
            }
            if (w.message) {
                const msg = document.createElement('div');
                msg.textContent = String(w.message);
                div.appendChild(msg);
            }
            box.appendChild(div);
        });
    }
    function sanitizeProfileName(raw) {
        return String(raw || '').toLowerCase().replace(/[^a-z0-9_-]/g, '').slice(0, 32);
    }
    function getSafeBaseUrl() {
        const box = document.getElementById('profileLinksBox');
        const raw = (box?.dataset?.baseUrl || '').trim().replace(/\/+$/, '');
        if (raw) return raw;
        try { return String(window.location.origin || '').replace(/\/+$/, ''); } catch (e) { return ''; }
    }
    function updateProfileLinks() {
        const nameEl = document.getElementById('pfName');
        const keyEl = document.getElementById('pfApiKey');
        const manEl = document.getElementById('pfManifestUrl');
        const nuvEl = document.getElementById('pfNuvioUrl');
        const m3uEl = document.getElementById('pfPlaylistUrl');
        if (!manEl || !m3uEl) return;
        let profile = '';
        if (nameEl) {
            profile = sanitizeProfileName(nameEl.value);
        }
        const key = (keyEl?.value || '').trim();
        const base = getSafeBaseUrl();
        const prefix = key ? ('/' + encodeURIComponent(key)) : '';
        const profPrefix = profile ? ('/p/' + profile) : '';
        manEl.value = base + prefix + profPrefix + '/manifest.json';
        if (nuvEl) nuvEl.value = base + prefix + profPrefix + '/nuvio-collections.json';
        m3uEl.value = base + prefix + profPrefix + '/playlist.m3u';
    }
    function populateChannelSelects(channels) {
        if (!Array.isArray(channels)) return;
        const usSel = document.getElementById('us_channel');
        const qtSel = document.getElementById('qt_channel');
        if (usSel) {
            const prev = usSel.value || '0';
            usSel.innerHTML = '';
            const allOpt = document.createElement('option');
            allOpt.value = '0';
            allOpt.textContent = 'All channels';
            usSel.appendChild(allOpt);
            channels.forEach(ch => {
                const idx = Number(ch?.index || 0);
                if (idx <= 0) return;
                const opt = document.createElement('option');
                opt.value = String(idx);
                opt.textContent = ch.label ? String(ch.label) : ('Channel ' + idx);
                usSel.appendChild(opt);
            });
            usSel.value = Array.from(usSel.options).some(o => o.value === prev) ? prev : '0';
        }
        if (qtSel) {
            const prev = qtSel.value || '1';
            qtSel.innerHTML = '';
            channels.forEach(ch => {
                const idx = Number(ch?.index || 0);
                if (idx <= 0) return;
                const opt = document.createElement('option');
                opt.value = String(idx);
                opt.textContent = ch.label ? String(ch.label) : ('Channel ' + idx);
                qtSel.appendChild(opt);
            });
            if (qtSel.options.length === 0) {
                const fallbackOpt = document.createElement('option');
                fallbackOpt.value = '1';
                fallbackOpt.textContent = 'Channel 1';
                qtSel.appendChild(fallbackOpt);
            }
            qtSel.value = Array.from(qtSel.options).some(o => o.value === prev) ? prev : qtSel.options[0].value;
        }
    }
    function renderUploadSession(session) {
        const card = document.getElementById('uploadSessionCard');
        const idle = document.getElementById('usIdleText');
        const body = document.getElementById('usActiveBody');
        if (!card || !idle || !body) return;
        const isActive = Boolean(session && typeof session === 'object' && session.active !== false);
        if (!isActive) {
            stopUsTimer();
            card.className = 'us-idle';
            idle.style.display = '';
            body.style.display = 'none';
            return;
        }
        card.className = 'us-active-card';
        idle.style.display = 'none';
        body.style.display = '';
        const titleEl = document.getElementById('usActiveTitle');
        const metaEl = document.getElementById('usActiveMeta');
        const countEl = document.getElementById('usTaggedCount');
        const nextEl = document.getElementById('usNextEpisode');
        const chEl = document.getElementById('usChannelLabel');
        if (titleEl) titleEl.textContent = String(session.title || session.imdb_id || session.anime_id || 'Active session');
        if (metaEl) {
            const parts = [];
            if (session.media_type) parts.push(String(session.media_type));
            if (session.year) parts.push(String(session.year));
            if (session.imdb_id) parts.push(String(session.imdb_id));
            if (session.anime_id) parts.push(String(session.anime_id));
            if (session.season !== null && session.season !== undefined && session.season !== '') {
                parts.push('Season ' + String(session.season));
            }
            if (session.auto_increment === false) parts.push('Auto-increment off');
            else parts.push('Auto-increment on');
            if (session.notes) parts.push(String(session.notes));
            metaEl.textContent = parts.join(' · ');
        }
        if (countEl) countEl.textContent = String(session.tagged_count ?? session.count ?? 0);
        if (nextEl) {
            const nep = session.next_episode;
            nextEl.textContent = (nep !== null && nep !== undefined && nep !== '') ? String(nep) : '-';
        }
        if (chEl) chEl.textContent = String(session.channel_label || 'All channels');

        const expRaw = Number(session.expires_at);
        const remRaw = Number(session.remaining_s);
        let expiresAt = 0;
        if (Number.isFinite(expRaw) && expRaw > 0) {
            expiresAt = expRaw;
        } else if (Number.isFinite(remRaw) && remRaw > 0) {
            expiresAt = (Date.now() / 1000) + remRaw;
        }
        if (expiresAt > 0) {
            startUsTimer(expiresAt);
        } else {
            stopUsTimer();
            const cd = document.getElementById('usCountdown');
            if (cd) cd.textContent = 'active';
        }
    }
    async function loadUploadSession() {
        try {
            const res = await fetch('/configure/upload-session', {headers: authOnlyHeaders(), cache: 'no-store'});
            if (!res.ok) return;
            const j = await res.json().catch(() => null);
            if (!j) return;
            if (Array.isArray(j.channels)) populateChannelSelects(j.channels);
            renderUploadSession(j.session || null);
        } catch (e) {}
    }
    function renderUploadTags(tags) {
        const container = document.getElementById('uploadTagsList');
        if (!container) return;
        container.innerHTML = '';
        if (!Array.isArray(tags) || tags.length === 0) {
            const p = document.createElement('p');
            p.className = 'hint';
            p.textContent = 'No manual upload tags saved yet.';
            container.appendChild(p);
            return;
        }
        const tbl = document.createElement('table');
        tbl.className = 'mini-table';
        const thead = document.createElement('thead');
        const hr = document.createElement('tr');
        ['Location', 'Title', 'IDs', 'Year', 'Type', 'S/E', 'Action'].forEach(lbl => {
            const th = document.createElement('th');
            th.textContent = lbl;
            hr.appendChild(th);
        });
        thead.appendChild(hr);
        tbl.appendChild(thead);
        const tbody = document.createElement('tbody');
        tags.forEach(tag => {
            const tr = document.createElement('tr');
            const cidx = Number(tag.channel_index || 0);
            const msgId = Number(tag.msg_id || 0);
            const chLabel = tag.channel_label ? String(tag.channel_label) : (cidx > 0 ? ('Channel ' + cidx) : 'Channel ?');
            const loc = msgId > 0 ? (chLabel + ' #' + msgId) : chLabel;
            const idParts = [];
            if (tag.imdb_id) idParts.push(String(tag.imdb_id));
            if (tag.anime_id) idParts.push(String(tag.anime_id));
            let se = '';
            if (tag.season !== null && tag.season !== undefined && tag.season !== '') {
                se += 'S' + String(tag.season).padStart(2, '0');
            }
            if (tag.episode !== null && tag.episode !== undefined && tag.episode !== '') {
                se += 'E' + String(tag.episode).padStart(2, '0');
            }
            [
                loc,
                String(tag.title || ''),
                idParts.join(' · '),
                tag.year ? String(tag.year) : '',
                String(tag.media_type || ''),
                se,
            ].forEach(val => {
                const td = document.createElement('td');
                td.textContent = val;
                tr.appendChild(td);
            });
            const act = document.createElement('td');
            const delBtn = document.createElement('button');
            delBtn.type = 'button';
            delBtn.className = 'btn danger btn-sm';
            delBtn.textContent = 'Delete';
            if (cidx <= 0 || msgId <= 0) {
                delBtn.disabled = true;
            } else {
                delBtn.addEventListener('click', async () => {
                    if (!confirm('Delete tag for ' + loc + '?')) return;
                    const res = await fetch(
                        '/configure/upload-tags/' + encodeURIComponent(String(cidx)) + '/' + encodeURIComponent(String(msgId)),
                        {method: 'DELETE', headers: authOnlyHeaders()}
                    );
                    const j = await res.json().catch(() => ({}));
                    alertBox(res.ok ? 'Upload tag deleted.' : ('Delete failed: ' + (j.detail || 'unknown')), res.ok);
                    if (res.ok) { loadUploadTags(); loadUploadSession(); }
                });
            }
            act.appendChild(delBtn);
            tr.appendChild(act);
            tbody.appendChild(tr);
        });
        tbl.appendChild(tbody);
        container.appendChild(tbl);
    }
    async function loadUploadTags() {
        try {
            const res = await fetch('/configure/upload-tags', {headers: authOnlyHeaders(), cache: 'no-store'});
            if (!res.ok) return;
            const j = await res.json().catch(() => ({}));
            renderUploadTags(j.tags || []);
        } catch (e) {}
    }
    function prefillQuickTagForm(item) {
        if (!item) return;
        const setVal = (id, v) => { const el = document.getElementById(id); if (el) el.value = v; };
        const qtCh = document.getElementById('qt_channel');
        const cidx = Number(item.channel_index || 0);
        if (qtCh && cidx > 0) {
            if (!Array.from(qtCh.options).some(o => o.value === String(cidx))) {
                const opt = document.createElement('option');
                opt.value = String(cidx);
                opt.textContent = 'Channel ' + cidx;
                qtCh.appendChild(opt);
            }
            qtCh.value = String(cidx);
        }
        setVal('qt_msg_id', item.msg_id ? String(item.msg_id) : '');
        setVal('qt_title', String(item.title || item.suggested_title || ''));
        setVal('qt_year', item.year ? String(item.year) : '');
        const mt = String(item.media_type || '').toLowerCase();
        setVal('qt_type', (mt === 'series' || mt === 'movie') ? mt : 'movie');
        const hub = document.getElementById('advancedToolsHub');
        if (hub) hub.open = true;
        const det = document.getElementById('secUploadSession');
        if (det) det.open = true;
        const targetEl = document.getElementById('qt_title') || document.getElementById('qt_msg_id');
        if (targetEl) {
            targetEl.scrollIntoView({behavior: 'smooth', block: 'center'});
            setTimeout(() => { try { targetEl.focus(); } catch (e) {} }, 200);
        }
    }
    function renderStatusAlert(alertObj) {
        const box = document.getElementById('statusAlertBanner');
        const tEl = document.getElementById('statusAlertTitle');
        const mEl = document.getElementById('statusAlertMsg');
        const nEl = document.getElementById('statusAlertNext');
        if (!box) return;
        if (!alertObj || (!alertObj.title && !alertObj.message)) {
            box.style.display = 'none';
            if (tEl) tEl.textContent = '';
            if (mEl) mEl.textContent = '';
            if (nEl) nEl.textContent = '';
            return;
        }
        const lvl = String(alertObj.level || 'warn').toLowerCase();
        box.className = 'alert ' + (lvl === 'error' ? 'error' : (lvl === 'info' ? 'info' : 'warn'));
        if (tEl) tEl.textContent = String(alertObj.title || '');
        if (mEl) mEl.textContent = String(alertObj.message || '');
        if (nEl) nEl.textContent = String(alertObj.next_step || '');
        box.style.display = '';
    }
    function renderBandwidth(bw) {
        const monthEl = document.getElementById('bwMonth');
        const usageEl = document.getElementById('bwUsage');
        const subEl = document.getElementById('bwSub');
        const wrapEl = document.getElementById('bwBarWrap');
        const fillEl = document.getElementById('bwBarFill');
        if (!bw || !usageEl) return;
        if (monthEl) monthEl.textContent = String(bw.month || '');
        const usedGb = Number(bw.used_gb) || 0;
        const warnGb = Number(bw.warn_gb) || 0;
        const capGb = Number(bw.cap_gb) || 0;
        if (capGb > 0) {
            usageEl.textContent = usedGb.toFixed(2) + ' GB / ' + capGb.toFixed(2) + ' GB cap';
        } else if (warnGb > 0) {
            usageEl.textContent = usedGb.toFixed(2) + ' GB sent (warn at ' + warnGb.toFixed(2) + ' GB)';
        } else {
            usageEl.textContent = usedGb.toFixed(2) + ' GB sent (no cap set)';
        }
        const st = String(bw.status || 'ok');
        if (subEl) {
            if (st === 'capped') {
                subEl.textContent = 'Monthly cap reached — outbound streaming is paused until next month or until cap is raised.';
            } else if (st === 'warning') {
                subEl.textContent = 'Warning threshold reached (' + warnGb.toFixed(2) + ' GB).';
            } else {
                subEl.textContent = (capGb > 0 || warnGb > 0) ? 'Within budget.' : 'Tracking outbound stream bytes locally.';
            }
        }
        if (wrapEl && fillEl) {
            if (bw.percent === null || bw.percent === undefined) {
                wrapEl.style.display = 'none';
            } else {
                wrapEl.style.display = '';
                const pct = Math.max(0, Math.min(100, Number(bw.percent) || 0));
                fillEl.style.width = pct.toFixed(1) + '%';
                fillEl.className = 'bw-fill ' + (st === 'capped' ? 'bw-err' : (st === 'warning' ? 'bw-warn' : 'bw-ok'));
            }
        }
    }
    function renderHealth(data) {
        if (!data || !data.ok) return;
        const c = data.cache || {};
        const t = data.telegram || {};
        const h = data.hls || {};
        const s = data.streaming || {};
        const setText = (id, val) => { const el = document.getElementById(id); if (el) el.textContent = String(val); };
        setText('statCache', c.cached_entries || 0);
        setText('statSessions', c.watch_sessions || 0);
        setText('statShows', c.tracked_shows || 0);
        setText('hIndexed', c.indexed_messages || 0);
        setText('hFts', c.fts_enabled ? 'Yes' : 'No');
        setText('hCursors', c.channel_cursors_count || 0);
        setText('hOverrides', c.overrides_count || 0);
        setText('hRpcGap', (Number(t.effective_rpc_gap) || 1.0).toFixed(2) + 's');
        setText('hHlsSessions', h.active_hls_sessions || 0);
        setText('hBytes', fmtBytes((c.db_size_bytes || 0) + (s.block_cache_bytes || 0)) + ' / ' + fmtBytes((h.temp_disk_bytes || 0) + (h.seg_cache_bytes || 0)));
        setText('hFfmpeg', h.ffmpeg_available ? 'Ready' : 'Missing');

        renderStatusAlert(data.alert || null);
        renderConfigWarnings(data.config_warnings || []);
        renderBandwidth(data.bandwidth || null);

        const warn = document.getElementById('healthWarning');
        if (warn) {
            if (t.flood_wait_active) {
                warn.textContent = 'FloodWait active — cooling down for ' + Math.round(Number(t.flood_wait_remaining_s) || 0) + 's.';
                warn.style.display = '';
            } else if (t.backoff_warning) {
                warn.textContent = t.backoff_warning_message || ('Adaptive backoff active (effective RPC gap ' + (Number(t.effective_rpc_gap) || 0).toFixed(2) + 's).');
                warn.style.display = '';
            } else {
                warn.textContent = '';
                warn.style.display = 'none';
            }
        }

        const chWrap = document.getElementById('hChannels');
        if (chWrap) {
            chWrap.innerHTML = '';
            const channels = Array.isArray(t.channels) ? t.channels : [];
            if (channels.length > 0) {
                const tbl = document.createElement('table');
                tbl.className = 'mini-table';
                const thead = document.createElement('thead');
                const hr = document.createElement('tr');
                ['Channel', 'Indexed', 'Last Event', 'Last Sync'].forEach(lbl => {
                    const th = document.createElement('th');
                    th.textContent = lbl;
                    hr.appendChild(th);
                });
                thead.appendChild(hr);
                tbl.appendChild(thead);
                const tbody = document.createElement('tbody');
                channels.forEach(ch => {
                    const tr = document.createElement('tr');
                    const vals = [
                        'Channel ' + (ch.index || '?'),
                        String(ch.indexed_count || 0),
                        fmtTs(ch.last_event_at),
                        fmtTs(ch.last_sync_at),
                    ];
                    vals.forEach(v => {
                        const td = document.createElement('td');
                        td.textContent = v;
                        tr.appendChild(td);
                    });
                    tbody.appendChild(tr);
                });
                tbl.appendChild(tbody);
                chWrap.appendChild(tbl);
            }
        }
    }
    async function refreshHealth() {
        try {
            const res = await fetch('/configure/health', {headers: authOnlyHeaders(), cache: 'no-store'});
            if (!res.ok) return;
            const j = await res.json().catch(() => null);
            if (j) renderHealth(j);
        } catch (e) {}
    }
    function prefillOverrideForm(ov) {
        if (!ov) return;
        const setVal = (id, v) => { const el = document.getElementById(id); if (el) el.value = v; };
        setVal('ov_key', String(ov.match_key || ov.suggested_key || ''));
        setVal('ov_title', String(ov.title || ov.suggested_title || ''));
        setVal('ov_imdb', String(ov.imdb_id || ''));
        setVal('ov_anime_id', String(ov.anime_id || ''));
        setVal('ov_year', ov.year ? String(ov.year) : '');
        setVal('ov_type', String(ov.media_type || ''));
        setVal('ov_poster', String(ov.poster_url || ''));
        setVal('ov_notes', String(ov.notes || ''));
        setVal('ov_description', String(ov.description || ''));
        let epText = '';
        if (ov.episode_map && typeof ov.episode_map === 'object' && Object.keys(ov.episode_map).length > 0) {
            try { epText = JSON.stringify(ov.episode_map); } catch (e) { epText = ''; }
        } else if (typeof ov.episode_map === 'string' && ov.episode_map.trim()) {
            epText = ov.episode_map.trim();
        }
        setVal('ov_episode_map', epText);
        const hub = document.getElementById('advancedToolsHub');
        if (hub) hub.open = true;
        const det = document.getElementById('secOverrides');
        if (det) det.open = true;
        const keyEl = document.getElementById('ov_key');
        if (keyEl) {
            keyEl.scrollIntoView({behavior: 'smooth', block: 'center'});
            setTimeout(() => { try { keyEl.focus(); } catch (e) {} }, 200);
        }
    }
    function renderOverrides(list) {
        const container = document.getElementById('overridesList');
        if (!container) return;
        container.innerHTML = '';
        if (!Array.isArray(list) || list.length === 0) {
            const p = document.createElement('p');
            p.className = 'hint';
            p.textContent = 'No manual overrides configured yet.';
            container.appendChild(p);
            return;
        }
        const tbl = document.createElement('table');
        tbl.className = 'mini-table';
        const thead = document.createElement('thead');
        const hr = document.createElement('tr');
        ['Match Key', 'Title', 'IDs', 'Year', 'Type', 'Extras', 'Action'].forEach(lbl => {
            const th = document.createElement('th');
            th.textContent = lbl;
            hr.appendChild(th);
        });
        thead.appendChild(hr);
        tbl.appendChild(thead);
        const tbody = document.createElement('tbody');
        list.forEach(ov => {
            const tr = document.createElement('tr');
            const key = String(ov.match_key || '');
            const idParts = [];
            if (ov.imdb_id) idParts.push(String(ov.imdb_id));
            if (ov.anime_id) idParts.push(String(ov.anime_id));
            const extras = [];
            if (ov.poster_url) extras.push('Poster');
            if (ov.description) extras.push('Desc');
            const hasEpMap = (ov.episode_map && typeof ov.episode_map === 'object' && Object.keys(ov.episode_map).length > 0)
                || (typeof ov.episode_map === 'string' && ov.episode_map.trim() !== '' && ov.episode_map.trim() !== '{}');
            if (hasEpMap) extras.push('EpMap');
            const cols = [
                key,
                String(ov.title || ''),
                idParts.join(' · '),
                ov.year ? String(ov.year) : '',
                String(ov.media_type || ''),
                extras.join(', '),
            ];
            cols.forEach(v => {
                const td = document.createElement('td');
                td.textContent = v;
                tr.appendChild(td);
            });
            const act = document.createElement('td');
            const actWrap = document.createElement('div');
            actWrap.className = 'btn-row';
            const editBtn = document.createElement('button');
            editBtn.type = 'button';
            editBtn.className = 'btn secondary btn-sm';
            editBtn.textContent = 'Edit';
            editBtn.addEventListener('click', () => prefillOverrideForm(ov));
            const delBtn = document.createElement('button');
            delBtn.type = 'button';
            delBtn.className = 'btn danger btn-sm';
            delBtn.textContent = 'Delete';
            delBtn.addEventListener('click', async () => {
                if (!confirm('Delete override "' + key + '"?')) return;
                const res = await fetch('/configure/overrides/' + encodeURIComponent(key), {
                    method: 'DELETE',
                    headers: authOnlyHeaders(),
                });
                const j = await res.json().catch(() => ({}));
                alertBox(res.ok ? 'Override deleted.' : ('Delete failed: ' + (j.detail || 'unknown')), res.ok);
                if (res.ok) { loadOverrides(); refreshHealth(); }
            });
            actWrap.appendChild(editBtn);
            actWrap.appendChild(delBtn);
            act.appendChild(actWrap);
            tr.appendChild(act);
            tbody.appendChild(tr);
        });
        tbl.appendChild(tbody);
        container.appendChild(tbl);
    }
    async function loadOverrides() {
        try {
            const res = await fetch('/configure/overrides', {headers: authOnlyHeaders(), cache: 'no-store'});
            if (!res.ok) return;
            const j = await res.json().catch(() => ({}));
            renderOverrides(j.overrides || []);
        } catch (e) {}
    }
    function appendBadge(parent, text, cls) {
        const span = document.createElement('span');
        span.className = 'badge ' + (cls || 'badge-info');
        span.textContent = String(text);
        parent.appendChild(span);
    }
    function renderMatchTestResult(data) {
        const box = document.getElementById('matchTestResult');
        if (!box) return;
        box.innerHTML = '';
        box.style.display = '';
        if (!data || !data.ok) {
            const err = document.createElement('div');
            err.className = 'alert error';
            err.textContent = String(data?.detail || 'Match test failed.');
            box.appendChild(err);
            return;
        }
        const m = data.matcher || {};
        const p = data.parsed || {};
        const mi = data.media_info || {};
        const ov = data.override || {};
        const verdict = document.createElement('div');
        const isGood = Boolean(data.is_video_media) && (m.matched === true || (m.score === null && ov.matched));
        verdict.className = 'alert ' + (isGood ? 'success' : (data.is_video_media ? 'warn' : 'error'));
        verdict.textContent = String(data.verdict || '');
        box.appendChild(verdict);

        const badges = document.createElement('div');
        badges.className = 'badge-row';
        appendBadge(badges, data.is_video_media ? 'Video media' : 'Not video media', data.is_video_media ? 'badge-ok' : 'badge-err');
        if (mi.resolution && mi.resolution !== 'Unknown') appendBadge(badges, mi.resolution, 'badge-info');
        if (mi.container) appendBadge(badges, mi.container, 'badge-info');
        if (mi.direct_play_badge) appendBadge(badges, mi.direct_play_badge, mi.direct_play ? 'badge-ok' : 'badge-warn');
        if (m.score !== null && m.score !== undefined) {
            appendBadge(badges, 'Score: ' + m.score + ' / ' + (m.threshold || 55) + ' min', m.matched ? 'badge-ok' : 'badge-err');
        }
        box.appendChild(badges);

        const tbl = document.createElement('table');
        tbl.className = 'mini-table';
        const tbody = document.createElement('tbody');
        const splitText = p.split_info ? (String(p.split_info.base_name || '') + ' (Part ' + String(p.split_info.part || '?') + ')') : 'None';
        const epText = (p.season !== null && p.season !== undefined && p.episode !== null && p.episode !== undefined)
            ? ('S' + String(p.season).padStart(2, '0') + 'E' + String(p.episode).padStart(2, '0'))
            : 'None';
        const rows = [
            ['Stripped text (fansub/CRC)', String(data.cleaned_text || '-')],
            ['Parsed title', String(p.title || '-')],
            ['Parsed year', p.year ? String(p.year) : 'None'],
            ['Parsed season / episode', epText],
            ['Parsed absolute episode', (p.abs_episode !== null && p.abs_episode !== undefined) ? String(p.abs_episode) : 'None'],
            ['Split info', splitText],
            ['Matched override', ov.matched ? (String(ov.match_key || '') + (ov.title ? (' → ' + String(ov.title)) : '')) : 'None'],
            ['Remapped episode', ov.remapped_episode ? String(ov.remapped_episode) : 'None'],
        ];
        rows.forEach(([k, v]) => {
            const tr = document.createElement('tr');
            const th = document.createElement('th');
            th.textContent = k;
            const td = document.createElement('td');
            td.textContent = v;
            tr.appendChild(th);
            tr.appendChild(td);
            tbody.appendChild(tr);
        });
        tbl.appendChild(tbody);
        box.appendChild(tbl);
    }
    function renderUnmatched(data) {
        const sumEl = document.getElementById('unmatchedSummary');
        const listEl = document.getElementById('unmatchedList');
        if (!listEl) return;
        listEl.innerHTML = '';
        const items = Array.isArray(data?.items) ? data.items : [];
        if (sumEl) {
            sumEl.textContent = items.length === 0
                ? 'No unmatched or no-poster files found in the local index.'
                : ('Showing ' + items.length + ' unmatched / no-poster file(s) from the local index.');
        }
        if (items.length === 0) return;
        const tbl = document.createElement('table');
        tbl.className = 'mini-table';
        const thead = document.createElement('thead');
        const hr = document.createElement('tr');
        ['File Name', 'Channel', 'Reason', 'Hint', 'Suggested Key', 'Action'].forEach(lbl => {
            const th = document.createElement('th');
            th.textContent = lbl;
            hr.appendChild(th);
        });
        thead.appendChild(hr);
        tbl.appendChild(thead);
        const tbody = document.createElement('tbody');
        items.forEach(item => {
            const tr = document.createElement('tr');
            const ch = item.channel_label ? String(item.channel_label) : ('Channel ' + (item.channel_index || '?'));
            const loc = item.msg_id ? (ch + ' #' + String(item.msg_id)) : ch;
            [
                String(item.file_name || ''),
                loc,
                String(item.reason || 'unmatched'),
                String(item.hint || ''),
                String(item.suggested_key || ''),
            ].forEach(val => {
                const td = document.createElement('td');
                td.textContent = val;
                tr.appendChild(td);
            });
            const act = document.createElement('td');
            const actWrap = document.createElement('div');
            actWrap.className = 'btn-row';
            const btn = document.createElement('button');
            btn.type = 'button';
            btn.className = 'btn secondary btn-sm';
            btn.textContent = 'Add Override';
            btn.addEventListener('click', () => {
                prefillOverrideForm({
                    match_key: String(item.suggested_key || ''),
                    title: String(item.suggested_title || ''),
                    year: item.year || '',
                    media_type: String(item.media_type || ''),
                });
            });
            const tagBtn = document.createElement('button');
            tagBtn.type = 'button';
            tagBtn.className = 'btn secondary btn-sm';
            tagBtn.textContent = 'Tag File';
            tagBtn.addEventListener('click', () => {
                prefillQuickTagForm({
                    channel_index: item.channel_index || 0,
                    msg_id: item.msg_id || 0,
                    title: String(item.suggested_title || ''),
                    year: item.year || '',
                    media_type: String(item.media_type || ''),
                });
            });
            actWrap.appendChild(btn);
            actWrap.appendChild(tagBtn);
            act.appendChild(actWrap);
            tr.appendChild(act);
            tbody.appendChild(tr);
        });
        tbl.appendChild(tbody);
        listEl.appendChild(tbl);
    }
    async function loadUnmatched() {
        try {
            const res = await fetch('/configure/unmatched', {headers: authOnlyHeaders(), cache: 'no-store'});
            if (!res.ok) return;
            const j = await res.json().catch(() => ({}));
            renderUnmatched(j);
        } catch (e) {}
    }
    function renderDuplicates(data) {
        const sumEl = document.getElementById('dupSummary');
        const listEl = document.getElementById('duplicatesList');
        if (!listEl) return;
        listEl.innerHTML = '';
        const groups = Array.isArray(data?.groups) ? data.groups : [];
        const dupCount = Number(data?.duplicate_count || 0);
        const reclaimBytes = Number(data?.reclaimable_bytes || 0);
        if (sumEl) {
            sumEl.textContent = groups.length === 0
                ? 'No duplicate uploads found in the local index.'
                : ('Found ' + groups.length + ' duplicate group(s), ' + dupCount + ' extra copy/copies, approx. ' + fmtBytes(reclaimBytes) + ' reclaimable.');
        }
        if (groups.length === 0) return;
        const tbl = document.createElement('table');
        tbl.className = 'mini-table';
        const thead = document.createElement('thead');
        const hr = document.createElement('tr');
        ['File Name', 'Size', 'Copies', 'Reclaimable', 'Locations'].forEach(lbl => {
            const th = document.createElement('th');
            th.textContent = lbl;
            hr.appendChild(th);
        });
        thead.appendChild(hr);
        tbl.appendChild(thead);
        const tbody = document.createElement('tbody');
        groups.forEach(g => {
            const tr = document.createElement('tr');
            const copies = Array.isArray(g.copies) ? g.copies : [];
            const locText = copies.map(c => {
                const ch = c.chat_label ? String(c.chat_label) : ('Channel ' + (c.channel_index || '?'));
                return c.msg_id ? (ch + ' #' + String(c.msg_id)) : ch;
            }).join(', ');
            [
                String(g.file_name || ''),
                fmtBytes(g.file_size || 0),
                String(g.count || copies.length || 0),
                fmtBytes(g.reclaimable_bytes || 0),
                locText || '-',
            ].forEach(val => {
                const td = document.createElement('td');
                td.textContent = val;
                tr.appendChild(td);
            });
            tbody.appendChild(tr);
        });
        tbl.appendChild(tbody);
        listEl.appendChild(tbl);
    }
    function applyImportedValues(values) {
        if (!values || typeof values !== 'object') return;
        Object.keys(values).forEach(k => {
            const escK = (window.CSS && CSS.escape) ? CSS.escape(k) : k.replace(/["\\]/g, '\\$&');
            const el = document.querySelector('input[data-key="' + escK + '"], select[data-key="' + escK + '"]');
            if (!el) return;
            const v = values[k];
            if (el.type === 'checkbox') {
                el.checked = Boolean(v);
                return;
            }
            const strVal = v === null || v === undefined ? '' : String(v);
            if (el.tagName === 'SELECT' && strVal !== '') {
                const hasOpt = Array.from(el.options).some(opt => opt.value === strVal);
                if (!hasOpt) {
                    const opt = document.createElement('option');
                    opt.value = strVal;
                    opt.textContent = strVal + ' (custom)';
                    el.appendChild(opt);
                }
            }
            el.value = strVal;
            el.dataset.hadValue = strVal !== '' ? '1' : '0';
        });
    }
    function downloadJsonText(txt, filename) {
        const blob = new Blob([txt], {type: 'application/json'});
        const a = document.createElement('a');
        a.href = URL.createObjectURL(blob);
        a.download = filename;
        document.body.appendChild(a);
        a.click();
        setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 200);
    }
    const BLANK_KEEP_SECRETS = new Set(['CONFIG_PASSWORD', 'TVDB_API_KEY', 'TVDB_PIN', 'CF_STREAM_SECRET', 'GDRIVE_RCLONE_PASS']);
    function collect() {
        const data = {};
        document.querySelectorAll('[data-key]').forEach(el => {
            const k = el.dataset.key;
            if (!k || !el.tagName || (el.tagName !== 'INPUT' && el.tagName !== 'SELECT')) return;
            if (el.type === 'checkbox') { data[k] = el.checked; return; }
            const rawVal = k === 'CONFIG_PASSWORD' ? el.value : el.value.trim();
            if (rawVal.includes('••••')) return;
            if (rawVal === '') {
                if (!BLANK_KEEP_SECRETS.has(k) && el.dataset.hadValue === '1') {
                    data[k] = '';
                }
                return;
            }
            data[k] = rawVal;
        });
        return data;
    }
    function updateHadValueFlags() {
        document.querySelectorAll('[data-key]').forEach(el => {
            const k = el.dataset.key;
            if (!k || el.type === 'checkbox' || (el.tagName !== 'INPUT' && el.tagName !== 'SELECT')) return;
            if (BLANK_KEEP_SECRETS.has(k)) {
                if (el.value !== '' && !el.value.includes('••••')) {
                    if (k === 'CONFIG_PASSWORD') {
                        el.dataset.hadValue = '1';
                    } else {
                        el.dataset.hadValue = '0';
                        el.placeholder = 'Saved — leave blank to keep current';
                    }
                    el.value = '';
                }
                return;
            }
            const v = el.value.trim();
            if (v.includes('••••')) return;
            el.dataset.hadValue = v !== '' ? '1' : '0';
        });
    }
    async function loadWizardWithToken(tok) {
        const headers = tok ? {'x-wizard-token': tok} : {};
        const res = await fetch('/configure', {headers, cache: 'no-store'});
        if (!res.ok) return false;
        const html = await res.text();
        const doc = new DOMParser().parseFromString(html, 'text/html');
        if (!doc.getElementById('btnSave')) return false;
        const newWrap = doc.querySelector('.wrap');
        const curWrap = document.querySelector('.wrap');
        if (!newWrap || !curWrap) return false;
        curWrap.innerHTML = newWrap.innerHTML;
        document.title = doc.title;
        if (document.body) document.body.dataset.mode = 'wizard';
        bindWizardHandlers();
        return true;
    }
    function bindWizardHandlers() {
        document.getElementById('btnRefreshHealth')?.addEventListener('click', () => refreshHealth());
        document.getElementById('btnCopyManifest')?.addEventListener('click', () => {
            const input = document.getElementById('savedManifestUrl');
            const btn = document.getElementById('btnCopyManifest');
            if (!input || !input.value) return;
            copyTextWithFallback(input.value, (ok) => {
                if (btn) {
                    const prev = btn.textContent;
                    btn.textContent = ok ? 'Copied!' : 'Copy failed';
                    setTimeout(() => { btn.textContent = prev; }, 2000);
                }
            });
        });
        document.getElementById('btnSave')?.addEventListener('click', async () => {
            const btn = document.getElementById('btnSave');
            btn.disabled = true; btn.textContent = 'Validating & applying...';
            try {
                const res = await fetch('/configure/save', {method:'POST', headers: authHeaders(), body: JSON.stringify(collect())});
                const j = await res.json().catch(() => ({}));
                if (res.ok && j.ok) {
                    if (j.token) setTok(j.token);
                    updateHadValueFlags();
                    if (j.manifest_url) {
                        showManifestUrl(j.manifest_url);
                        const pfBox = document.getElementById('profileLinksBox');
                        if (pfBox) {
                            if (j.base_url) {
                                pfBox.dataset.baseUrl = String(j.base_url).replace(/\/+$/, '');
                            } else {
                                try {
                                    const u = new URL(j.manifest_url);
                                    let p = u.pathname || '';
                                    if (p.endsWith('/manifest.json')) {
                                        p = p.slice(0, -'/manifest.json'.length);
                                        const segs = p.split('/').filter(Boolean);
                                        if (segs.length > 0 && document.getElementById('f_API_KEY')?.dataset?.hadValue === '1') {
                                            segs.pop();
                                        }
                                        p = segs.length ? ('/' + segs.join('/')) : '';
                                    }
                                    pfBox.dataset.baseUrl = u.origin + p;
                                } catch (_) {}
                            }
                        }
                        updateProfileLinks();
                    }
                    alertBox('Saved & applied! ' + (j.note || ''), true);
                    refreshHealth();
                    loadUploadSession();
                } else {
                    alertBox('Error: ' + (j.errors ? j.errors.join(' | ') : (j.detail || 'unknown')), false);
                }
            } catch (err) { alertBox('Request failed: ' + err, false); }
            if (btn) { btn.disabled = false; btn.textContent = 'Save & apply'; }
        });
        document.getElementById('btnTest')?.addEventListener('click', async () => {
            const el = document.getElementById('testResult');
            const btn = document.getElementById('btnTest');
            if (btn) btn.disabled = true;
            if (el) el.textContent = ' Testing... (may take ~15s)';
            try {
                const res = await fetch('/configure/test', {method:'POST', headers: authHeaders(), body: JSON.stringify(collect())});
                const j = await res.json().catch(() => ({}));
                if (el) el.textContent = j.ok ? ' ✓ Connected as ' + j.user : ' ✗ ' + (j.detail || 'Connection failed');
            } catch (err) { if (el) el.textContent = ' ✗ ' + err; }
            if (btn) btn.disabled = false;
        });
        document.getElementById('btnTestRclone')?.addEventListener('click', async () => {
            const el = document.getElementById('rcloneTestResult');
            const btn = document.getElementById('btnTestRclone');
            if (btn) btn.disabled = true;
            if (el) el.textContent = ' Testing...';
            try {
                const res = await fetch('/configure/test-rclone', {method:'POST', headers: authHeaders(), body: JSON.stringify({})});
                const j = await res.json().catch(() => ({}));
                if (el) el.textContent = j.ok ? (' ✓ Connected (' + (j.entries ?? 0) + ' item(s) at root)') : (' ✗ ' + (j.detail || 'Connection failed'));
            } catch (err) { if (el) el.textContent = ' ✗ ' + err; }
            if (btn) btn.disabled = false;
        });
        document.getElementById('btnResync')?.addEventListener('click', async () => {
            const btn = document.getElementById('btnResync');
            if (btn) { btn.disabled = true; btn.textContent = 'Syncing...'; }
            try {
                const res = await fetch('/configure/resync', {method:'POST', headers: authHeaders(), body: '{}'});
                const j = await res.json().catch(() => ({}));
                if (res.ok && j.ok) {
                    alertBox(j.note || 'Channel resync complete.', true);
                } else {
                    alertBox(j.detail || ('Resync returned HTTP ' + res.status), false);
                }
                refreshHealth();
            } catch (err) { alertBox('Resync failed: ' + err, false); }
            if (btn) { btn.disabled = false; btn.textContent = 'Resync channels'; }
        });
        document.getElementById('btnBackfill')?.addEventListener('click', async () => {
            const btn = document.getElementById('btnBackfill');
            const st = document.getElementById('bfStatus');
            const chVal = (document.getElementById('bf_channel')?.value || '').trim();
            const limVal = Number(document.getElementById('bf_limit')?.value || 100);
            const payload = { batch_limit: Number.isFinite(limVal) ? Math.max(1, Math.min(200, Math.round(limVal))) : 100 };
            if (chVal) payload.channel_index = Number(chVal);
            if (btn) { btn.disabled = true; btn.textContent = 'Scanning...'; }
            if (st) st.textContent = '';
            try {
                const res = await fetch('/configure/backfill', {method:'POST', headers: authHeaders(), body: JSON.stringify(payload)});
                const j = await res.json().catch(() => ({}));
                if (res.ok && j.ok) {
                    const summary = 'Added ' + (j.added || 0) + ' media item(s) (scanned ' + (j.scanned || 0) + '). ' + (j.has_more ? 'More older messages remain.' : 'Reached start of channel history.');
                    alertBox(summary, true);
                    if (st) st.textContent = summary;
                } else {
                    const msg = j.detail || ('Backfill returned HTTP ' + res.status);
                    alertBox(msg, false);
                    if (st) st.textContent = msg;
                }
                refreshHealth();
            } catch (err) { alertBox('Backfill failed: ' + err, false); }
            if (btn) { btn.disabled = false; btn.textContent = 'Scan next older batch'; }
        });
        document.getElementById('btnScanRange')?.addEventListener('click', async () => {
            const btn = document.getElementById('btnScanRange');
            const st = document.getElementById('srStatus');
            const chVal = Number(document.getElementById('sr_channel')?.value || 0);
            const startId = Number(document.getElementById('sr_start')?.value || 0);
            const endId = Number(document.getElementById('sr_end')?.value || 0);
            if (!chVal || startId < 1 || endId < startId) {
                alertBox('Choose a channel and enter a valid range (1 <= Start ID <= End ID).', false);
                return;
            }
            if ((endId - startId + 1) > 500) {
                alertBox('Range is capped at 500 message IDs per scan.', false);
                return;
            }
            if (btn) { btn.disabled = true; btn.textContent = 'Scanning...'; }
            if (st) st.textContent = '';
            try {
                const res = await fetch('/configure/scan-range', {
                    method:'POST',
                    headers: authHeaders(),
                    body: JSON.stringify({ channel_index: chVal, start_id: Math.round(startId), end_id: Math.round(endId) }),
                });
                const j = await res.json().catch(() => ({}));
                if (res.ok && j.ok) {
                    const msg = 'Indexed ' + (j.added || 0) + ' new item(s) (' + (j.found_media || 0) + ' media found across ' + (j.scanned_ids || 0) + ' IDs).';
                    alertBox(msg, true);
                    if (st) st.textContent = msg;
                    if (j.next_start_id && document.getElementById('sr_start')) {
                        const nextS = Number(j.next_start_id);
                        document.getElementById('sr_start').value = String(nextS);
                        if (document.getElementById('sr_end') && Number(document.getElementById('sr_end').value) < nextS) {
                            document.getElementById('sr_end').value = String(nextS + 199);
                        }
                    }
                } else {
                    const msg = j.detail || ('Range scan returned HTTP ' + res.status);
                    alertBox(msg, false);
                    if (st) st.textContent = msg;
                }
                refreshHealth();
            } catch (err) { alertBox('Range scan failed: ' + err, false); }
            if (btn) { btn.disabled = false; btn.textContent = 'Scan ID range'; }
        });
        document.getElementById('btnClearSearchCache')?.addEventListener('click', async () => {
            const res = await fetch('/configure/clear-search-cache', {method:'POST', headers: authHeaders(), body: '{}'});
            const j = await res.json().catch(() => ({}));
            alertBox(res.ok ? 'Search caches cleared (history, overrides, and index preserved).' : (j.detail || 'Failed to clear search cache.'), res.ok);
            if (res.ok) refreshHealth();
        });
        document.getElementById('btnClearCache')?.addEventListener('click', async () => {
            if (!confirm('Delete all cached search results, watch history, and indexed messages?')) return;
            const res = await fetch('/configure/clear-cache', {method:'POST', headers: authHeaders(), body: '{}'});
            const j = await res.json().catch(() => ({}));
            alertBox(res.ok ? 'Persistent cache cleared.' : (j.detail || 'Failed to clear cache.'), res.ok);
            if (res.ok) { refreshHealth(); if (typeof loadUploadSession === 'function') loadUploadSession(); }
        });
        document.getElementById('btnAddOverride')?.addEventListener('click', async () => {
            const epRaw = (document.getElementById('ov_episode_map')?.value || '').trim();
            if (epRaw) {
                try {
                    const parsedEp = JSON.parse(epRaw);
                    if (!parsedEp || typeof parsedEp !== 'object' || Array.isArray(parsedEp)) {
                        alertBox('Episode map must be a JSON object (e.g. {"2:1": "1:14", "2*": "abs:+24"}).', false);
                        return;
                    }
                } catch (err) {
                    alertBox('Invalid episode map JSON: ' + err.message, false);
                    return;
                }
            }
            const payload = {
                match_key: (document.getElementById('ov_key')?.value || '').trim(),
                title: (document.getElementById('ov_title')?.value || '').trim(),
                imdb_id: (document.getElementById('ov_imdb')?.value || '').trim(),
                anime_id: (document.getElementById('ov_anime_id')?.value || '').trim(),
                year: (document.getElementById('ov_year')?.value || '').trim(),
                media_type: (document.getElementById('ov_type')?.value || '').trim(),
                poster_url: (document.getElementById('ov_poster')?.value || '').trim(),
                notes: (document.getElementById('ov_notes')?.value || '').trim(),
                description: (document.getElementById('ov_description')?.value || '').trim(),
                episode_map: epRaw,
            };
            const res = await fetch('/configure/overrides', {method:'POST', headers: authHeaders(), body: JSON.stringify(payload)});
            const j = await res.json().catch(() => ({}));
            if (res.ok && j.ok) {
                alertBox('Override saved.', true);
                ['ov_key', 'ov_title', 'ov_imdb', 'ov_anime_id', 'ov_year', 'ov_poster', 'ov_notes', 'ov_description', 'ov_episode_map'].forEach(id => {
                    const el = document.getElementById(id); if (el) el.value = '';
                });
                const sel = document.getElementById('ov_type'); if (sel) sel.value = '';
                loadOverrides();
                refreshHealth();
            } else {
                alertBox('Error: ' + (j.errors ? j.errors.join(' | ') : (j.detail || 'Failed to save override')), false);
            }
        });
        document.getElementById('btnReloadOverrides')?.addEventListener('click', () => loadOverrides());
        document.getElementById('btnExportSettings')?.addEventListener('click', async () => {
            try {
                const res = await fetch('/configure/export', {headers: authOnlyHeaders(), cache: 'no-store'});
                if (!res.ok) { alertBox('Failed to export settings.', false); return; }
                const txt = await res.text();
                downloadJsonText(txt, 'addon-tuning-settings.json');
                alertBox('Exported secret-free tuning JSON.', true);
            } catch (err) { alertBox('Export failed: ' + err, false); }
        });
        document.getElementById('importFileInput')?.addEventListener('change', async (e) => {
            const file = e.target?.files?.[0];
            if (!file) return;
            if (file.size > 65536) { alertBox('Tuning JSON file is too large (max 64 KB).', false); e.target.value = ''; return; }
            try {
                const text = await file.text();
                const ta = document.getElementById('importJsonText');
                if (ta) ta.value = text;
            } catch (err) { alertBox('Could not read file: ' + err, false); }
            e.target.value = '';
        });
        document.getElementById('btnImportSettings')?.addEventListener('click', async () => {
            const raw = (document.getElementById('importJsonText')?.value || '').trim();
            if (!raw) { alertBox('Paste or choose a tuning JSON file first.', false); return; }
            let parsed;
            try { parsed = JSON.parse(raw); } catch (err) { alertBox('Invalid JSON: ' + err.message, false); return; }
            const res = await fetch('/configure/import', {method:'POST', headers: authHeaders(), body: JSON.stringify(parsed)});
            const j = await res.json().catch(() => ({}));
            if (res.ok && j.ok) {
                applyImportedValues(j.values || {});
                alertBox('Imported ' + (j.count || 0) + ' tuning setting(s).' + (j.ignored_count ? ' (' + j.ignored_count + ' unknown/secret key(s) ignored.)' : ''), true);
                refreshHealth();
            } else {
                const msg = j.errors ? Object.values(j.errors).join(' | ') : (j.detail || 'Import failed');
                alertBox('Import error: ' + msg, false);
            }
        });
        document.getElementById('btnScanDuplicates')?.addEventListener('click', async () => {
            const btn = document.getElementById('btnScanDuplicates');
            if (btn) { btn.disabled = true; btn.textContent = 'Scanning...'; }
            try {
                const res = await fetch('/configure/duplicates', {headers: authOnlyHeaders(), cache: 'no-store'});
                const j = await res.json().catch(() => ({}));
                if (res.ok && j.ok) {
                    renderDuplicates(j);
                } else {
                    alertBox('Duplicate scan failed: ' + (j.detail || ('HTTP ' + res.status)), false);
                }
            } catch (err) { alertBox('Duplicate scan failed: ' + err, false); }
            if (btn) { btn.disabled = false; btn.textContent = 'Scan duplicates'; }
        });
        document.getElementById('btnDownloadBackup')?.addEventListener('click', async () => {
            try {
                const res = await fetch('/configure/backup', {headers: authOnlyHeaders(), cache: 'no-store'});
                if (!res.ok) { alertBox('Failed to download backup.', false); return; }
                const txt = await res.text();
                downloadJsonText(txt, 'addon-user-backup.json');
                alertBox('Downloaded overrides & watch-history backup JSON.', true);
            } catch (err) { alertBox('Backup download failed: ' + err, false); }
        });
        document.getElementById('backupFileInput')?.addEventListener('change', async (e) => {
            const file = e.target?.files?.[0];
            if (!file) return;
            if (file.size > 2 * 1024 * 1024) {
                alertBox('Backup file exceeds 2 MB limit.', false);
                e.target.value = '';
                return;
            }
            try {
                const text = await file.text();
                const ta = document.getElementById('backupJsonText');
                if (ta) ta.value = text;
            } catch (err) { alertBox('Could not read backup file: ' + err, false); }
            e.target.value = '';
        });
        document.getElementById('btnRestoreBackup')?.addEventListener('click', async () => {
            const raw = (document.getElementById('backupJsonText')?.value || '').trim();
            if (!raw) { alertBox('Paste or choose a backup JSON file first.', false); return; }
            if (new Blob([raw]).size > 2 * 1024 * 1024) {
                alertBox('Backup JSON exceeds 2 MB limit.', false);
                return;
            }
            let parsed;
            try { parsed = JSON.parse(raw); } catch (err) { alertBox('Invalid JSON: ' + err.message, false); return; }
            const btn = document.getElementById('btnRestoreBackup');
            if (btn) { btn.disabled = true; btn.textContent = 'Restoring...'; }
            try {
                const res = await fetch('/configure/restore', {method:'POST', headers: authHeaders(), body: JSON.stringify(parsed)});
                const j = await res.json().catch(() => ({}));
                if (res.ok && j.ok) {
                    const summary = j.restored ? JSON.stringify(j.restored) : 'done';
                    alertBox('Backup restored: ' + summary, true);
                    loadOverrides();
                    refreshHealth();
                } else {
                    alertBox('Restore error: ' + (j.detail || 'Restore failed'), false);
                }
            } catch (err) { alertBox('Restore failed: ' + err, false); }
            if (btn) { btn.disabled = false; btn.textContent = 'Restore backup'; }
        });
        document.getElementById('btnMatchTest')?.addEventListener('click', async () => {
            const btn = document.getElementById('btnMatchTest');
            if (btn) { btn.disabled = true; btn.textContent = 'Testing...'; }
            try {
                const payload = {
                    filename: (document.getElementById('mt_filename')?.value || '').trim(),
                    caption: (document.getElementById('mt_caption')?.value || '').trim(),
                    target_id: (document.getElementById('mt_target_id')?.value || '').trim(),
                    title: (document.getElementById('mt_title')?.value || '').trim(),
                    year: (document.getElementById('mt_year')?.value || '').trim(),
                    season: (document.getElementById('mt_season')?.value || '').trim(),
                    episode: (document.getElementById('mt_episode')?.value || '').trim(),
                    abs_episode: (document.getElementById('mt_abs_episode')?.value || '').trim(),
                };
                const res = await fetch('/configure/match-test', {method:'POST', headers: authHeaders(), body: JSON.stringify(payload)});
                const j = await res.json().catch(() => ({}));
                renderMatchTestResult(res.ok ? j : {ok: false, detail: j.detail || ('HTTP ' + res.status)});
            } catch (err) {
                renderMatchTestResult({ok: false, detail: String(err)});
            }
            if (btn) { btn.disabled = false; btn.textContent = 'Test match'; }
        });
        document.getElementById('btnLoadUnmatched')?.addEventListener('click', async () => {
            const btn = document.getElementById('btnLoadUnmatched');
            if (btn) { btn.disabled = true; btn.textContent = 'Loading...'; }
            try { await loadUnmatched(); } finally {
                if (btn) { btn.disabled = false; btn.textContent = 'Refresh list'; }
            }
        });
        document.getElementById('pfName')?.addEventListener('input', () => updateProfileLinks());
        document.getElementById('pfApiKey')?.addEventListener('input', () => updateProfileLinks());
        document.getElementById('btnCopyProfileManifest')?.addEventListener('click', () => {
            const input = document.getElementById('pfManifestUrl');
            const btn = document.getElementById('btnCopyProfileManifest');
            if (!input || !input.value) return;
            copyTextWithFallback(input.value, (ok) => {
                if (btn) {
                    const prev = btn.textContent;
                    btn.textContent = ok ? 'Copied!' : 'Copy failed';
                    setTimeout(() => { btn.textContent = prev; }, 2000);
                }
            });
        });
        document.getElementById('btnCopyPlaylistM3u')?.addEventListener('click', () => {
            const input = document.getElementById('pfPlaylistUrl');
            const btn = document.getElementById('btnCopyPlaylistM3u');
            if (!input || !input.value) return;
            copyTextWithFallback(input.value, (ok) => {
                if (btn) {
                    const prev = btn.textContent;
                    btn.textContent = ok ? 'Copied!' : 'Copy failed';
                    setTimeout(() => { btn.textContent = prev; }, 2000);
                }
            });
        });
        document.getElementById('btnCopyNuvioCollections')?.addEventListener('click', () => {
            const input = document.getElementById('pfNuvioUrl');
            const btn = document.getElementById('btnCopyNuvioCollections');
            if (!input || !input.value) return;
            copyTextWithFallback(input.value, (ok) => {
                if (btn) {
                    const prev = btn.textContent;
                    btn.textContent = ok ? 'Copied!' : 'Copy failed';
                    setTimeout(() => { btn.textContent = prev; }, 2000);
                }
            });
        });
        function renderProfileRules(data) {
            const listEl = document.getElementById('profileRulesList');
            if (!listEl) return;
            listEl.innerHTML = '';
            const items = Array.isArray(data?.profiles) ? data.profiles : [];
            if (items.length === 0) {
                const empty = document.createElement('div');
                empty.className = 'hint';
                empty.textContent = 'No saved profile rules yet. All profiles use default quality and sort order.';
                listEl.appendChild(empty);
                return;
            }
            const tbl = document.createElement('table');
            tbl.className = 'mini-table';
            const thead = document.createElement('thead');
            const hr = document.createElement('tr');
            ['Profile', 'Max Quality', 'Sort Order', 'Action'].forEach(lbl => {
                const th = document.createElement('th');
                th.textContent = lbl;
                hr.appendChild(th);
            });
            thead.appendChild(hr);
            tbl.appendChild(thead);
            const tbody = document.createElement('tbody');
            items.forEach(item => {
                const tr = document.createElement('tr');
                const prof = String(item?.profile || '');
                const mq = String(item?.max_quality || '') || 'All';
                const so = String(item?.sort_order || 'best');
                [prof, mq, so].forEach(val => {
                    const td = document.createElement('td');
                    td.textContent = val;
                    tr.appendChild(td);
                });
                const act = document.createElement('td');
                const wrap = document.createElement('div');
                wrap.className = 'btn-row';
                const editBtn = document.createElement('button');
                editBtn.type = 'button';
                editBtn.className = 'btn secondary btn-sm';
                editBtn.textContent = 'Edit';
                editBtn.addEventListener('click', () => {
                    const nameEl = document.getElementById('pfName');
                    const qEl = document.getElementById('pfMaxQuality');
                    const sEl = document.getElementById('pfSortOrder');
                    if (nameEl) nameEl.value = prof;
                    if (qEl) qEl.value = String(item?.max_quality || '');
                    if (sEl) sEl.value = so;
                    updateProfileLinks();
                });
                const delBtn = document.createElement('button');
                delBtn.type = 'button';
                delBtn.className = 'btn secondary btn-sm';
                delBtn.textContent = 'Delete';
                delBtn.addEventListener('click', async () => {
                    try {
                        const r = await fetch('/configure/profiles/' + encodeURIComponent(prof), {
                            method: 'DELETE',
                            headers: authHeaders(),
                        });
                        if (r.ok) {
                            alertBox('Removed rule for profile "' + prof + '".', true);
                            await loadProfileRules();
                        } else {
                            const j = await r.json().catch(() => ({}));
                            alertBox(j.detail || 'Could not remove profile rule.', false);
                        }
                    } catch (e) {
                        alertBox(String(e), false);
                    }
                });
                wrap.appendChild(editBtn);
                wrap.appendChild(delBtn);
                act.appendChild(wrap);
                tr.appendChild(act);
                tbody.appendChild(tr);
            });
            tbl.appendChild(tbody);
            listEl.appendChild(tbl);
        }
        async function loadProfileRules() {
            try {
                const res = await fetch('/configure/profiles', {headers: authOnlyHeaders(), cache: 'no-store'});
                if (!res.ok) return;
                const j = await res.json().catch(() => ({}));
                renderProfileRules(j);
            } catch (e) {}
        }
        document.getElementById('btnRefreshProfileRules')?.addEventListener('click', () => loadProfileRules());
        document.getElementById('btnSaveProfileRule')?.addEventListener('click', async () => {
            const nameEl = document.getElementById('pfName');
            const qEl = document.getElementById('pfMaxQuality');
            const sEl = document.getElementById('pfSortOrder');
            const profile = sanitizeProfileName(nameEl?.value || '');
            if (!profile) {
                alertBox('Enter a valid profile name (a-z, 0-9, _ or -) before saving a rule.', false);
                nameEl?.focus();
                return;
            }
            const btn = document.getElementById('btnSaveProfileRule');
            if (btn) { btn.disabled = true; btn.textContent = 'Saving...'; }
            try {
                const res = await fetch('/configure/profiles', {
                    method: 'POST',
                    headers: authHeaders(),
                    body: JSON.stringify({
                        profile,
                        max_quality: qEl?.value || '',
                        sort_order: sEl?.value || 'best',
                    }),
                });
                const j = await res.json().catch(() => ({}));
                if (res.ok && j.ok) {
                    alertBox('Saved quality & sort rule for profile "' + profile + '".', true);
                    await loadProfileRules();
                } else {
                    alertBox(j.detail || 'Could not save profile rule.', false);
                }
            } catch (e) {
                alertBox(String(e), false);
            }
            if (btn) { btn.disabled = false; btn.textContent = 'Save profile rule'; }
        });
        document.getElementById('btnUsStart')?.addEventListener('click', async () => {
            const btn = document.getElementById('btnUsStart');
            if (btn) { btn.disabled = true; btn.textContent = 'Starting...'; }
            try {
                const payload = {
                    title: (document.getElementById('us_title')?.value || '').trim(),
                    imdb_id: (document.getElementById('us_imdb')?.value || '').trim(),
                    anime_id: (document.getElementById('us_anime_id')?.value || '').trim(),
                    year: (document.getElementById('us_year')?.value || '').trim(),
                    media_type: (document.getElementById('us_type')?.value || 'series').trim(),
                    season: (document.getElementById('us_season')?.value || '').trim(),
                    next_episode: (document.getElementById('us_start_ep')?.value || '').trim(),
                    auto_increment: Boolean(document.getElementById('us_auto_inc')?.checked),
                    channel_index: Number(document.getElementById('us_channel')?.value || '0'),
                    duration_minutes: (document.getElementById('us_duration')?.value || '30').trim(),
                    poster_url: (document.getElementById('us_poster')?.value || '').trim(),
                    description: (document.getElementById('us_description')?.value || '').trim(),
                    notes: (document.getElementById('us_notes')?.value || '').trim(),
                };
                const res = await fetch('/configure/upload-session/start', {
                    method: 'POST', headers: authHeaders(), body: JSON.stringify(payload),
                });
                const j = await res.json().catch(() => ({}));
                if (res.ok && j.ok) {
                    renderUploadSession(j.session || null);
                    alertBox('Upload tagging session started.', true);
                } else {
                    alertBox('Error: ' + (j.errors ? j.errors.join(' | ') : (j.detail || 'Failed to start session')), false);
                }
            } catch (err) {
                alertBox('Request failed: ' + err, false);
            }
            if (btn) { btn.disabled = false; btn.textContent = 'Start Session'; }
        });
        document.getElementById('btnUsStop')?.addEventListener('click', async () => {
            const btn = document.getElementById('btnUsStop');
            if (btn) btn.disabled = true;
            try {
                const res = await fetch('/configure/upload-session/stop', {
                    method: 'POST', headers: authHeaders(), body: '{}',
                });
                const j = await res.json().catch(() => ({}));
                if (res.ok && j.ok) {
                    renderUploadSession(null);
                    alertBox('Upload tagging session stopped.', true);
                } else {
                    alertBox(j.detail || 'Failed to stop session.', false);
                }
            } catch (err) {
                alertBox('Request failed: ' + err, false);
            }
            if (btn) btn.disabled = false;
        });
        document.getElementById('btnUsUndo')?.addEventListener('click', async () => {
            const btn = document.getElementById('btnUsUndo');
            if (btn) btn.disabled = true;
            try {
                const res = await fetch('/configure/upload-session/undo', {
                    method: 'POST', headers: authHeaders(), body: '{}',
                });
                const j = await res.json().catch(() => ({}));
                if (res.ok && j.ok) {
                    renderUploadSession(j.session || null);
                    loadUploadTags();
                    alertBox(j.undone ? 'Last tagged upload removed.' : 'Nothing to undo in this session.', Boolean(j.undone));
                } else {
                    alertBox(j.detail || 'Undo failed.', false);
                }
            } catch (err) {
                alertBox('Request failed: ' + err, false);
            }
            if (btn) btn.disabled = false;
        });
        document.getElementById('btnUsRefresh')?.addEventListener('click', () => loadUploadSession());
        document.getElementById('btnQtSave')?.addEventListener('click', async () => {
            const btn = document.getElementById('btnQtSave');
            if (btn) { btn.disabled = true; btn.textContent = 'Saving...'; }
            try {
                const payload = {
                    channel_index: (document.getElementById('qt_channel')?.value || '').trim(),
                    msg_id: (document.getElementById('qt_msg_id')?.value || '').trim(),
                    title: (document.getElementById('qt_title')?.value || '').trim(),
                    imdb_id: (document.getElementById('qt_imdb')?.value || '').trim(),
                    anime_id: (document.getElementById('qt_anime_id')?.value || '').trim(),
                    year: (document.getElementById('qt_year')?.value || '').trim(),
                    media_type: (document.getElementById('qt_type')?.value || 'movie').trim(),
                    season: (document.getElementById('qt_season')?.value || '').trim(),
                    episode: (document.getElementById('qt_episode')?.value || '').trim(),
                    poster_url: (document.getElementById('qt_poster')?.value || '').trim(),
                    description: (document.getElementById('qt_description')?.value || '').trim(),
                    notes: (document.getElementById('qt_notes')?.value || '').trim(),
                };
                const res = await fetch('/configure/upload-tags', {
                    method: 'POST', headers: authHeaders(), body: JSON.stringify(payload),
                });
                const j = await res.json().catch(() => ({}));
                if (res.ok && j.ok) {
                    alertBox('Upload tag saved.', true);
                    ['qt_msg_id', 'qt_title', 'qt_imdb', 'qt_anime_id', 'qt_year', 'qt_season', 'qt_episode', 'qt_poster', 'qt_description', 'qt_notes'].forEach(id => {
                        const el = document.getElementById(id); if (el) el.value = '';
                    });
                    loadUploadTags();
                } else {
                    alertBox('Error: ' + (j.errors ? j.errors.join(' | ') : (j.detail || 'Failed to save tag')), false);
                }
            } catch (err) {
                alertBox('Request failed: ' + err, false);
            }
            if (btn) { btn.disabled = false; btn.textContent = 'Save Tag'; }
        });
        document.getElementById('btnReloadTags')?.addEventListener('click', () => loadUploadTags());
        document.getElementById('btnLogout')?.addEventListener('click', async () => {
            stopUsTimer();
            try {
                await fetch('/configure/logout', {method:'POST', headers: authHeaders(), body: '{}'});
            } catch(e) {}
            setTok('');
            window.location.replace('/configure');
        });
        refreshHealth();
        loadOverrides();
        loadUnmatched();
        loadUploadSession();
        loadUploadTags();
        updateProfileLinks();
        loadProfileRules();
    }
    function bindAuthHandlers() {
        document.getElementById('loginForm')?.addEventListener('submit', async (e) => {
            e.preventDefault();
            const btn = e.target.querySelector('button[type="submit"]');
            if (btn) { btn.disabled = true; btn.textContent = 'Unlocking...'; }
            try {
                const res = await fetch('/configure/login', {
                    method: 'POST',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({password: document.getElementById('pass').value})
                });
                const j = await res.json().catch(() => ({}));
                if (res.ok && j.token) {
                    setTok(j.token);
                    const ok = await loadWizardWithToken(j.token);
                    if (!ok) window.location.replace('/configure');
                    return;
                }
                alert(j.detail || 'Wrong password');
            } catch (err) {
                alert('Connection error: ' + err);
            }
            if (btn) { btn.disabled = false; btn.textContent = 'Unlock'; }
        });
        document.getElementById('claimForm')?.addEventListener('submit', async (e) => {
            e.preventDefault();
            const setupToken = (document.getElementById('setupToken')?.value || '').trim();
            const p1 = document.getElementById('newPass').value;
            const p2 = document.getElementById('newPass2').value;
            if (!setupToken) {
                alert('Enter the one-time Setup Token from your server logs.');
                return;
            }
            if (!p1.trim() || p1.trim().length < 6 || p1 !== p2) {
                alert('Passwords must match and be at least 6 characters.');
                return;
            }
            const btn = e.target.querySelector('button[type="submit"]');
            if (btn) { btn.disabled = true; btn.textContent = 'Claiming...'; }
            try {
                const res = await fetch('/configure/claim', {
                    method: 'POST',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({password: p1, setup_token: setupToken})
                });
                const j = await res.json().catch(() => ({}));
                if (res.ok && j.token) {
                    setTok(j.token);
                    const ok = await loadWizardWithToken(j.token);
                    if (!ok) window.location.replace('/configure');
                    return;
                }
                alert('Failed to claim: ' + (j.detail || 'Unknown error'));
            } catch (err) {
                alert('Connection error: ' + err);
            }
            if (btn) { btn.disabled = false; btn.textContent = 'Claim & open wizard'; }
        });
    }
    (async () => {
        const mode = document.body.dataset.mode;
        if (mode === 'wizard') {
            bindWizardHandlers();
        } else if (mode === 'login') {
            const saved = getTok();
            if (saved) {
                const ok = await loadWizardWithToken(saved).catch(() => false);
                if (ok) return;
                setTok('');
            }
            bindAuthHandlers();
        } else if (mode === 'claim') {
            bindAuthHandlers();
        }
    })();
    """
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{safe_title} · Telegram Stremio Addon</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@500;600;700;800&family=Inter:wght@400;500;600&display=swap" rel="stylesheet">
<style>
:root {{
  --bg:#09090b; --card:#18181b; --border:#27272a; --text:#f4f4f5; --text2:#a1a1aa;
  --primary:#2563eb; --primary-h:#1d4ed8; --accent:#60a5fa; --green:#22c55e; --red:#ef4444; --amber:#f59e0b;
}}
* {{ box-sizing:border-box; margin:0; padding:0; }}
body {{ font-family:'Inter',-apple-system,sans-serif; background:var(--bg); color:var(--text); min-height:100vh; display:flex; justify-content:center; padding:40px 16px; }}
.wrap {{ width:100%; max-width:880px; }}
h1 {{ font-family:'Plus Jakarta Sans',sans-serif; font-size:1.7rem; letter-spacing:-0.02em; }}
.login-box, .sec, .health-card, .manifest-card {{ background:var(--card); border:1px solid var(--border); border-radius:12px; }}
.login-box {{ padding:32px; max-width:460px; margin:10vh auto 0; }}
.login-box h2 {{ font-family:'Plus Jakarta Sans',sans-serif; margin-bottom:6px; }}
.login-box .sub {{ color:var(--text2); font-size:.86rem; line-height:1.5; margin-bottom:16px; }}
.wizard-header {{ margin-bottom:24px; }}
.wizard-header p {{ color:var(--text2); font-size:.92rem; margin-top:6px; }}
.stats-row {{ display:flex; gap:12px; margin-top:16px; flex-wrap:wrap; }}
.stat {{ background:var(--card); border:1px solid var(--border); border-radius:8px; padding:10px 16px; display:flex; align-items:baseline; gap:8px; }}
.stat-num {{ font-family:'Plus Jakarta Sans',sans-serif; font-weight:700; font-size:1.15rem; color:var(--accent); }}
.stat-label {{ font-size:.76rem; color:var(--text2); }}
.health-card, .manifest-card {{ padding:18px 22px; margin-bottom:16px; }}
.health-head {{ display:flex; justify-content:space-between; align-items:center; margin-bottom:12px; gap:10px; }}
.health-title, .manifest-title {{ font-family:'Plus Jakarta Sans',sans-serif; font-weight:600; font-size:.96rem; }}
.health-grid {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(170px,1fr)); gap:10px; }}
.h-item {{ background:#09090b; border:1px solid var(--border); border-radius:8px; padding:10px 12px; display:flex; flex-direction:column; gap:3px; }}
.h-label {{ font-size:.7rem; text-transform:uppercase; letter-spacing:.04em; color:var(--text2); }}
.h-val {{ font-size:.92rem; font-weight:600; color:var(--text); }}
.h-channels, .overrides-list {{ margin-top:12px; overflow-x:auto; }}
.mini-table {{ width:100%; border-collapse:collapse; font-size:.82rem; }}
.mini-table th, .mini-table td {{ text-align:left; padding:8px 10px; border-bottom:1px solid var(--border); }}
.mini-table th {{ color:var(--text2); font-size:.72rem; text-transform:uppercase; letter-spacing:.04em; }}
.copy-row {{ display:flex; gap:8px; margin-top:10px; flex-wrap:wrap; }}
.copy-row input {{ flex:1; min-width:220px; background:#09090b; border:1px solid var(--border); color:var(--text); padding:10px 12px; border-radius:8px; font-family:monospace; font-size:.84rem; }}
.sec {{ padding:20px 24px; margin-bottom:16px; }}
.sec summary {{ font-family:'Plus Jakarta Sans',sans-serif; font-weight:600; cursor:pointer; user-select:none; outline:none; }}
.sec summary .tag {{ font-size:.66rem; background:rgba(239,68,68,.15); color:var(--red); border:1px solid rgba(239,68,68,.4); padding:2px 8px; border-radius:99px; margin-left:8px; vertical-align:middle; }}
.sec summary .tag.rec {{ background:rgba(96,165,250,.15); color:var(--accent); border-color:rgba(96,165,250,.4); }}
.sec summary .tag.opt {{ background:rgba(161,161,170,.12); color:var(--text2); border-color:rgba(161,161,170,.35); }}
.sec summary .tag.adv {{ background:rgba(245,158,11,.14); color:#fcd34d; border-color:rgba(245,158,11,.4); }}
.quickstart-card {{ background:linear-gradient(180deg,rgba(37,99,235,.09),rgba(24,24,27,.95)); border:1px solid rgba(96,165,250,.35); border-radius:12px; padding:18px 22px; margin-bottom:16px; }}
.setup-steps {{ margin:10px 0 0 20px; font-size:.86rem; color:var(--text2); line-height:1.65; }}
.setup-steps li {{ margin-bottom:6px; }}
.setup-steps strong {{ color:var(--text); }}
.setup-steps code, .key-guide code, .login-box code {{ background:#27272a; padding:1px 5px; border-radius:4px; font-size:.78rem; color:var(--text); }}
.key-guide {{ margin-top:12px; padding-top:10px; border-top:1px solid rgba(96,165,250,.22); font-size:.82rem; color:var(--text2); }}
.key-guide summary {{ cursor:pointer; font-weight:600; color:var(--accent); outline:none; }}
.key-guide ul {{ margin:8px 0 0 18px; line-height:1.6; }}
.group-label {{ font-size:.72rem; font-weight:700; text-transform:uppercase; letter-spacing:.08em; color:var(--text2); margin:18px 0 8px 4px; }}
.advanced-hub {{ border-style:dashed; }}
.advanced-hub > .sec {{ margin-top:12px; margin-bottom:10px; padding:16px 18px; background:#0f0f12; }}
.grid {{ display:grid; grid-template-columns:1fr; gap:14px; margin:18px 0 6px; }}
@media(min-width:640px) {{ .grid {{ grid-template-columns:1fr 1fr; }} }}
.field label, .login-box label {{ display:block; font-size:.78rem; font-weight:600; color:var(--text2); margin-bottom:6px; text-transform:uppercase; letter-spacing:.04em; }}
.field input, .login-box input, .field select, .field textarea {{
  width:100%; background:#09090b; border:1px solid var(--border); color:var(--text);
  padding:11px 14px; border-radius:8px; font-size:.88rem; font-family:'Inter',sans-serif; outline:none; transition:border-color .2s;
}}
.field textarea {{ font-family:monospace; font-size:.82rem; resize:vertical; }}
.sec summary:focus-visible, .btn:focus-visible, .toggle input:focus-visible {{ outline:2px solid var(--primary); outline-offset:2px; }}
.field input:focus, .field select:focus, .field textarea:focus, .login-box input:focus {{ border-color:var(--primary); box-shadow:0 0 0 2px rgba(124,58,237,.25); }}
.hint {{ font-size:.72rem; color:var(--text2); margin-top:5px; line-height:1.45; }}
.toggle {{ display:flex; align-items:center; gap:10px; margin-top:14px; font-size:.86rem; color:var(--text); cursor:pointer; }}
.toggle input {{ width:16px; height:16px; accent-color:var(--primary); }}
.actions {{ display:flex; gap:10px; flex-wrap:wrap; margin:8px 0 18px; }}
.btn {{ padding:12px 22px; border-radius:8px; border:1px solid transparent; font-size:.9rem; font-weight:600; cursor:pointer; font-family:'Inter',sans-serif; transition:all .2s; display:inline-flex; align-items:center; justify-content:center; }}
.btn-sm {{ padding:6px 12px; font-size:.78rem; }}
.file-btn {{ cursor:pointer; }}
.btn.primary {{ background:var(--primary); color:#fff; }} .btn.primary:hover {{ background:var(--primary-h); }}
.btn.secondary {{ background:#27272a; color:var(--text); border-color:#3f3f46; }} .btn.secondary:hover {{ background:#3f3f46; }}
.btn.danger {{ background:transparent; color:var(--red); border-color:rgba(239,68,68,.5); }} .btn.danger:hover {{ background:rgba(239,68,68,.1); }}
.alert {{ padding:12px 16px; border-radius:8px; margin-bottom:14px; font-size:.86rem; line-height:1.5; }}
.alert.error {{ background:rgba(239,68,68,.12); border:1px solid rgba(239,68,68,.4); color:#fca5a5; }}
.alert.success {{ background:rgba(34,197,94,.12); border:1px solid rgba(34,197,94,.4); color:#86efac; }}
.alert.info {{ background:rgba(96,165,250,.1); border:1px solid rgba(96,165,250,.4); color:#93c5fd; }}
.alert.warn {{ background:rgba(245,158,11,.12); border:1px solid rgba(245,158,11,.45); color:#fcd34d; }}
.test-result {{ font-size:.82rem; margin-left:10px; }}
.foot-note {{ color:var(--text2); font-size:.78rem; line-height:1.6; }}
.foot-note code {{ background:#27272a; padding:2px 6px; border-radius:4px; }}
.bw-card {{ margin-top:12px; background:#09090b; border:1px solid var(--border); border-radius:8px; padding:12px 14px; }}
.bw-head {{ display:flex; justify-content:space-between; align-items:center; gap:10px; flex-wrap:wrap; }}
.bw-usage {{ font-size:.86rem; font-weight:600; color:var(--text); }}
.bw-bar {{ height:8px; background:#27272a; border-radius:99px; overflow:hidden; margin-top:8px; }}
.bw-fill {{ height:100%; border-radius:99px; transition:width .25s ease; }}
.bw-ok {{ background:var(--green); }}
.bw-warn {{ background:var(--amber); }}
.bw-err {{ background:var(--red); }}
.mt-result {{ margin-top:14px; }}
.badge-row {{ display:flex; gap:8px; flex-wrap:wrap; margin-bottom:10px; }}
.badge {{ display:inline-block; padding:3px 10px; border-radius:99px; font-size:.74rem; font-weight:600; border:1px solid var(--border); }}
.badge-ok {{ background:rgba(34,197,94,.12); color:#86efac; border-color:rgba(34,197,94,.4); }}
.badge-warn {{ background:rgba(245,158,11,.12); color:#fcd34d; border-color:rgba(245,158,11,.45); }}
.badge-err {{ background:rgba(239,68,68,.12); color:#fca5a5; border-color:rgba(239,68,68,.4); }}
.badge-info {{ background:rgba(96,165,250,.12); color:#93c5fd; border-color:rgba(96,165,250,.4); }}
.btn-row {{ display:flex; gap:6px; flex-wrap:nowrap; }}
.config-warnings:empty {{ display:none; }}
.profile-links-card .grid {{ margin:12px 0 6px; }}
.profile-links-card code {{ background:#27272a; padding:1px 5px; border-radius:4px; font-size:.74rem; }}
.us-idle {{ background:#09090b; border:1px dashed var(--border); border-radius:8px; padding:12px 14px; }}
.us-active-card {{ background:rgba(34,197,94,.08); border:1px solid rgba(34,197,94,.4); border-radius:10px; padding:14px 16px; }}
.us-head {{ display:flex; justify-content:space-between; align-items:center; gap:10px; flex-wrap:wrap; }}
.us-meta {{ font-size:.78rem; color:var(--text2); margin-top:6px; line-height:1.45; }}
.us-subhead {{ font-family:'Plus Jakarta Sans',sans-serif; font-size:.88rem; font-weight:600; color:var(--text); margin-top:20px; padding-top:14px; border-top:1px solid var(--border); }}
.site-footer {{ margin-top:26px; padding-top:16px; border-top:1px solid var(--border); text-align:center; font-size:.78rem; color:var(--text2); }}
.site-footer a {{ color:#c4b5fd; text-decoration:none; }}
.site-footer a:hover {{ text-decoration:underline; }}
.btn:disabled {{ opacity:.6; cursor:wait; }}
</style>
</head>
<body data-mode="{safe_mode}">
<div class="wrap">
{body}
<div class="site-footer">
  Developed by <a href="https://github.com/SunilRoy-dev" target="_blank" rel="noopener noreferrer">SunilRoy-dev</a> &middot; <a href="https://github.com/SunilRoy-dev/stremio-telegram-debrid" target="_blank" rel="noopener noreferrer">GitHub</a> &middot; Licensed under PolyForm NC 1.0.0
</div>
</div>
<script>{script}</script>
</body>
</html>"""


def _check_wizard_enabled():
    if getattr(Config, "DISABLE_WIZARD", False):
        raise HTTPException(status_code=404, detail="Not Found")


def _tg_reconfigure_snapshot() -> dict:
    snap = {}
    for k in _TG_RECONFIGURE_KEYS:
        val = getattr(Config, k, None)
        if val is None:
            snap[k] = ""
        elif k == "API_ID":
            parsed = config_store._parse_strict_int(val)
            snap[k] = str(parsed) if parsed is not None else str(val).strip()
        else:
            snap[k] = str(val).strip()
    return snap


def _restore_config_file(had_file: bool, prev_bytes: Optional[bytes]) -> None:
    import tempfile
    with config_store._file_lock:
        if not had_file:
            try:
                os.unlink(config_store.CONFIG_FILE)
            except FileNotFoundError:
                pass
            except OSError as e:
                logger.error(f"Rollback failed to remove config file: {e}")
            return
        if prev_bytes is None:
            return
        tmp_path = None
        try:
            os.makedirs(config_store.DATA_DIR, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(dir=config_store.DATA_DIR, prefix=".config.", suffix=".tmp")
            try:
                os.chmod(tmp_path, 0o600)
            except OSError:
                pass
            with os.fdopen(fd, "wb") as f:
                f.write(prev_bytes)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, config_store.CONFIG_FILE)
            tmp_path = None
            try:
                os.chmod(config_store.CONFIG_FILE, 0o600)
            except OSError:
                pass
        except Exception as e:
            logger.error(f"Rollback failed to restore config file: {e}")
            if tmp_path:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass


def _channel_label_map() -> dict[str, str]:
    labels: dict[str, str] = {}
    raw = str(getattr(Config, "TELEGRAM_CHANNEL_ID", "") or "")
    for idx, part in enumerate((p.strip() for p in raw.split(",") if p.strip()), start=1):
        labels[part] = f"Channel {idx}"
    return labels


def _normalize_duplicates_result(raw) -> dict:
    label_map = _channel_label_map()
    next_idx = len(label_map) + 1

    def _label_for(chat_id_val, ch_idx_val=None) -> tuple[str, int]:
        nonlocal next_idx
        if ch_idx_val is not None:
            idx = max(1, _safe_int(ch_idx_val, 1))
            return f"Channel {idx}", idx
        key = str(chat_id_val or "").strip()
        if not key:
            return "Channel ?", 0
        if key not in label_map:
            label_map[key] = f"Channel {next_idx}"
            next_idx += 1
        lbl = label_map[key]
        try:
            idx = int(lbl.split()[-1])
        except (ValueError, IndexError):
            idx = 0
        return lbl, idx

    if isinstance(raw, dict):
        raw_groups = raw.get("groups", [])
        dup_count = raw.get("duplicate_count")
        if dup_count is None:
            dup_count = raw.get("total_duplicate_files")
        reclaim_total = raw.get("reclaimable_bytes")
    elif isinstance(raw, list):
        raw_groups = raw
        dup_count = None
        reclaim_total = None
    else:
        raw_groups = []
        dup_count = 0
        reclaim_total = 0

    groups = []
    calc_dups = 0
    calc_reclaim = 0
    for g in raw_groups if isinstance(raw_groups, list) else []:
        if not isinstance(g, dict):
            continue
        raw_copies = g.get("copies") or g.get("items") or g.get("messages") or []
        first_item_name = ""
        copies = []
        for c in raw_copies if isinstance(raw_copies, list) else []:
            if not isinstance(c, dict):
                continue
            if not first_item_name and c.get("file_name"):
                first_item_name = str(c.get("file_name"))
            lbl, cidx = _label_for(c.get("chat_id"), c.get("channel_index"))
            copies.append({
                "chat_label": lbl,
                "channel_index": cidx,
                "msg_id": max(0, _safe_int(c.get("msg_id"), 0)),
                "date": max(0.0, _safe_float(c.get("date"), 0.0)),
            })
        raw_name = g.get("file_name") or first_item_name or g.get("key") or ""
        file_name = _CTRL_RE.sub(" ", str(raw_name)).strip()[:240]
        file_size = max(0, _safe_int(g.get("file_size"), 0))
        count = max(len(copies), _safe_int(g.get("count"), 0))
        extra = max(0, count - 1)
        rec = max(0, _safe_int(g.get("reclaimable_bytes"), file_size * extra))
        calc_dups += extra
        calc_reclaim += rec
        groups.append({
            "file_name": file_name,
            "file_size": file_size,
            "count": count,
            "reason": _CTRL_RE.sub(" ", str(g.get("reason") or "")).strip()[:40],
            "reclaimable_bytes": rec,
            "copies": copies[:25],
        })

    return {
        "ok": True,
        "group_count": len(groups),
        "duplicate_count": calc_dups if dup_count is None else max(0, _safe_int(dup_count, calc_dups)),
        "reclaimable_bytes": calc_reclaim if reclaim_total is None else max(0, _safe_int(reclaim_total, calc_reclaim)),
        "groups": groups,
    }


def _find_duplicates_fallback() -> dict:
    if getattr(cache, "conn", None) is None:
        return {"ok": True, "group_count": 0, "duplicate_count": 0, "reclaimable_bytes": 0, "groups": []}
    with cache._db_lock:
        dup_keys = cache.conn.execute(
            """
            SELECT LOWER(TRIM(file_name)) AS norm_name, file_size, COUNT(*) AS cnt
            FROM channel_messages
            WHERE file_name IS NOT NULL AND TRIM(file_name) != ''
              AND file_size IS NOT NULL AND file_size > 0
            GROUP BY norm_name, file_size
            HAVING cnt > 1
            ORDER BY (file_size * (cnt - 1)) DESC, norm_name ASC
            LIMIT 100
            """
        ).fetchall()
        groups = []
        for norm_name, file_size, cnt in dup_keys:
            rows = cache.conn.execute(
                """
                SELECT chat_id, msg_id, file_name, file_size, date
                FROM channel_messages
                WHERE LOWER(TRIM(file_name)) = ? AND file_size = ?
                ORDER BY date ASC, msg_id ASC
                LIMIT 25
                """,
                (norm_name, int(file_size or 0)),
            ).fetchall()
            if not rows:
                continue
            groups.append({
                "file_name": rows[0][2] or norm_name,
                "file_size": int(file_size or 0),
                "count": int(cnt or len(rows)),
                "reclaimable_bytes": int(file_size or 0) * max(0, int(cnt or len(rows)) - 1),
                "copies": [
                    {"chat_id": str(r[0] or ""), "msg_id": int(r[1] or 0), "date": float(r[4] or 0.0)}
                    for r in rows
                ],
            })
    return _normalize_duplicates_result({"groups": groups})


def _export_user_data_fallback() -> dict:
    if getattr(cache, "conn", None) is None:
        return {"version": 1, "exported_at": time.time(), "media_overrides": [], "watch_sessions": [], "show_map": []}
    with cache._db_lock:
        ov_rows = cache.conn.execute(
            "SELECT match_key, title, imdb_id, year, media_type, notes, updated_at FROM media_overrides ORDER BY match_key ASC"
        ).fetchall()
        ws_rows = cache.conn.execute(
            """
            SELECT file_key, meta_id, display_name, poster, kind, show_meta_id, show_name,
                   show_poster, total_bytes, max_pos, last_pos, play_count, started_at, last_seen, completed
            FROM watch_sessions ORDER BY last_seen DESC
            """
        ).fetchall()
        sm_rows = cache.conn.execute(
            "SELECT chat_id, msg_id, show_meta_id, show_name FROM show_map ORDER BY chat_id ASC, msg_id ASC"
        ).fetchall()
    return {
        "version": 1,
        "exported_at": time.time(),
        "media_overrides": [
            {
                "match_key": r[0], "title": r[1], "imdb_id": r[2],
                "year": r[3], "media_type": r[4], "notes": r[5], "updated_at": r[6],
            }
            for r in ov_rows
        ],
        "watch_sessions": [
            {
                "file_key": r[0], "meta_id": r[1], "display_name": r[2], "poster": r[3],
                "kind": r[4], "show_meta_id": r[5], "show_name": r[6], "show_poster": r[7],
                "total_bytes": r[8], "max_pos": r[9], "last_pos": r[10], "play_count": r[11],
                "started_at": r[12], "last_seen": r[13], "completed": bool(r[14]),
            }
            for r in ws_rows
        ],
        "show_map": [
            {"chat_id": r[0], "msg_id": r[1], "show_meta_id": r[2], "show_name": r[3]}
            for r in sm_rows
        ],
    }


def _clean_backup_str(val, max_len: int = 300) -> str:
    if val is None:
        return ""
    return _CTRL_RE.sub("", str(val)).strip()[:max_len]


def _import_user_data_fallback(body: dict) -> tuple[Optional[dict], Optional[str]]:
    if not isinstance(body, dict):
        return None, "Backup payload must be a JSON object."
    if not any(k in body for k in ("media_overrides", "overrides", "watch_sessions", "show_map")):
        return None, "Backup payload must contain at least one of: media_overrides, watch_sessions, show_map."
    if getattr(cache, "conn", None) is None:
        return None, "Database unavailable."

    ov_raw = body.get("media_overrides", body.get("overrides"))
    ws_raw = body.get("watch_sessions")
    sm_raw = body.get("show_map")

    overrides_to_save = []
    if ov_raw is not None:
        if not isinstance(ov_raw, list) or len(ov_raw) > 5000:
            return None, "media_overrides must be a list of at most 5000 items."
        for item in ov_raw:
            cleaned, errs = _validate_override_payload(item)
            if errs or cleaned is None:
                return None, f"Invalid override entry: {errs[0] if errs else 'invalid'}"
            overrides_to_save.append((cleaned, max(0.0, _safe_float(item.get("updated_at"), time.time()))))

    sessions_to_save = []
    if ws_raw is not None:
        if not isinstance(ws_raw, list) or len(ws_raw) > 5000:
            return None, "watch_sessions must be a list of at most 5000 items."
        for item in ws_raw:
            if not isinstance(item, dict):
                return None, "Each watch_sessions entry must be an object."
            file_key = _clean_backup_str(item.get("file_key"), 300)
            if not file_key:
                return None, "Each watch_sessions entry requires file_key."
            sessions_to_save.append((
                file_key,
                _clean_backup_str(item.get("meta_id"), 160),
                _clean_backup_str(item.get("display_name"), 260),
                _clean_backup_str(item.get("poster"), 500),
                _clean_backup_str(item.get("kind"), 32) or "movie",
                _clean_backup_str(item.get("show_meta_id"), 160),
                _clean_backup_str(item.get("show_name"), 260),
                _clean_backup_str(item.get("show_poster"), 500),
                max(0, _safe_int(item.get("total_bytes"), 0)),
                max(0, _safe_int(item.get("max_pos"), 0)),
                max(0, _safe_int(item.get("last_pos"), 0)),
                max(0, _safe_int(item.get("play_count"), 0)),
                max(0.0, _safe_float(item.get("started_at"), 0.0)),
                max(0.0, _safe_float(item.get("last_seen"), 0.0)),
                1 if item.get("completed") else 0,
            ))

    shows_to_save = []
    if sm_raw is not None:
        if not isinstance(sm_raw, list) or len(sm_raw) > 10000:
            return None, "show_map must be a list of at most 10000 items."
        for item in sm_raw:
            if not isinstance(item, dict):
                return None, "Each show_map entry must be an object."
            chat_id = _clean_backup_str(item.get("chat_id"), 64)
            msg_id = config_store._parse_strict_int(item.get("msg_id"))
            show_meta_id = _clean_backup_str(item.get("show_meta_id"), 160)
            show_name = _clean_backup_str(item.get("show_name"), 260)
            if not chat_id or msg_id is None or msg_id <= 0 or not show_meta_id:
                return None, "Invalid show_map entry (requires chat_id, positive msg_id, show_meta_id)."
            shows_to_save.append((chat_id, msg_id, show_meta_id, show_name))

    with cache._db_lock:
        for cleaned, updated_at in overrides_to_save:
            cache.conn.execute(
                """
                INSERT INTO media_overrides (match_key, title, imdb_id, year, media_type, notes, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(match_key) DO UPDATE SET
                    title=excluded.title, imdb_id=excluded.imdb_id, year=excluded.year,
                    media_type=excluded.media_type, notes=excluded.notes, updated_at=excluded.updated_at
                """,
                (
                    cleaned["match_key"], cleaned["title"], cleaned["imdb_id"],
                    cleaned["year"], cleaned["media_type"], cleaned["notes"], updated_at,
                ),
            )
        for row in sessions_to_save:
            cache.conn.execute(
                """
                INSERT INTO watch_sessions (
                    file_key, meta_id, display_name, poster, kind, show_meta_id, show_name,
                    show_poster, total_bytes, max_pos, last_pos, play_count, started_at, last_seen, completed
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(file_key) DO UPDATE SET
                    meta_id=excluded.meta_id, display_name=excluded.display_name, poster=excluded.poster,
                    kind=excluded.kind, show_meta_id=excluded.show_meta_id, show_name=excluded.show_name,
                    show_poster=excluded.show_poster, total_bytes=excluded.total_bytes,
                    max_pos=excluded.max_pos, last_pos=excluded.last_pos, play_count=excluded.play_count,
                    started_at=excluded.started_at, last_seen=excluded.last_seen, completed=excluded.completed
                """,
                row,
            )
        for row in shows_to_save:
            cache.conn.execute(
                """
                INSERT INTO show_map (chat_id, msg_id, show_meta_id, show_name)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(chat_id, msg_id) DO UPDATE SET
                    show_meta_id=excluded.show_meta_id, show_name=excluded.show_name
                """,
                row,
            )
        cache.conn.commit()

    return {
        "media_overrides": len(overrides_to_save),
        "watch_sessions": len(sessions_to_save),
        "show_map": len(shows_to_save),
    }, None


def _render_wizard_for_request(values: dict, request: Request) -> str:
    has_creds = bool(
        (values.get("API_ID") and values.get("API_HASH"))
        and (values.get("BOT_TOKEN") or values.get("USER_SESSION_STRING"))
        and values.get("TELEGRAM_CHANNEL_ID")
    )
    health = _collect_health_snapshot(request=request)
    return _render_wizard(
        values,
        stats=health.get("cache", {}),
        rate_enabled=bool(getattr(Config, "RATE_LIMIT_ENABLED", False)),
        watch_logs=bool(getattr(Config, "WATCH_LOG_EVENTS", True)),
        trust_proxy=bool(getattr(Config, "TRUST_PROXY_HEADERS", False)),
        enable_channel_catalogs=bool(getattr(Config, "ENABLE_CHANNEL_CATALOGS", True)),
        enable_gap_sync=bool(getattr(Config, "ENABLE_GAP_SYNC", True)),
        enable_anime_kitsu=bool(getattr(Config, "ENABLE_ANIME_KITSU", False)),
        health=health,
        manifest_url=_build_manifest_url(request) if has_creds else "",
        base_url=_build_base_url(request),
        channels=_get_channel_display_items(),
        enable_tvdb=bool(getattr(Config, "ENABLE_TVDB", False)),
    )


@router.get("/configure", response_class=HTMLResponse)
async def configure_page(request: Request):
    _check_wizard_enabled()
    if config_store.is_first_run():
        if _authorized(request):
            values = await _current_values()
            return _apply_security_headers(HTMLResponse(_render_wizard_for_request(values, request)))
        log_setup_token_if_needed()
        return _apply_security_headers(HTMLResponse(_render_password_page(first_run=True)))
    if not _authorized(request):
        return _apply_security_headers(HTMLResponse(_render_password_page()))
    values = await _current_values()
    return _apply_security_headers(HTMLResponse(_render_wizard_for_request(values, request)))


@router.post("/configure/login")
async def configure_login(request: Request):
    _check_wizard_enabled()
    if _is_form_content_type(request):
        return _apply_security_headers(JSONResponse({"detail": "Unsupported content type"}, status_code=415))
    client_ip = _client_ip(request)
    retry_after = _login_retry_after(client_ip, scope="login")
    if retry_after > 0:
        return _apply_security_headers(
            JSONResponse(
                {"detail": "Too many failed attempts. Try again later."},
                status_code=429,
                headers={"Retry-After": str(retry_after)},
            )
        )
    body, err_resp = await _read_json_limited(request, MAX_SMALL_BODY_BYTES)
    if err_resp is not None:
        return err_resp
    if not isinstance(body, dict):
        return _apply_security_headers(JSONResponse({"detail": "Invalid request"}, status_code=400))
    raw_pw = body.get("password", "")
    if not isinstance(raw_pw, str) or len(raw_pw) > config_store.MAX_PASSWORD_LEN:
        _record_failed_login(client_ip, scope="login")
        return _apply_security_headers(JSONResponse({"detail": "Wrong password"}, status_code=403))
    async with _AUTH_SEM:
        verified = await asyncio.to_thread(config_store.verify_wizard_password, raw_pw)
    if not verified:
        _record_failed_login(client_ip, scope="login")
        logger.warning(f"Failed wizard login attempt from {client_ip}")
        return _apply_security_headers(JSONResponse({"detail": "Wrong password"}, status_code=403))
    _clear_failed_logins(client_ip, scope="login")
    token = _issue_session()
    resp = _apply_security_headers(JSONResponse({"ok": True, "token": token}))
    _set_wizard_cookie(resp, request, token)
    return resp


@router.post("/configure/claim")
async def configure_claim(request: Request):
    _check_wizard_enabled()
    if _is_form_content_type(request):
        return _apply_security_headers(JSONResponse({"detail": "Unsupported content type"}, status_code=415))
    client_ip = _client_ip(request)
    retry_after = _login_retry_after(client_ip, scope="claim")
    if retry_after > 0:
        return _apply_security_headers(
            JSONResponse(
                {"detail": "Too many attempts. Try again later."},
                status_code=429,
                headers={"Retry-After": str(retry_after)},
            )
        )
    body, err_resp = await _read_json_limited(request, MAX_SMALL_BODY_BYTES)
    if err_resp is not None:
        return err_resp
    if not isinstance(body, dict):
        return _apply_security_headers(JSONResponse({"detail": "Invalid request"}, status_code=400))
    raw_setup_token = body.get("setup_token", "")
    if not isinstance(raw_setup_token, str):
        raw_setup_token = ""
    password = body.get("password", "")
    if not isinstance(password, str):
        password = ""

    async with _AUTH_SEM:
        ok, reason = await asyncio.to_thread(config_store.claim_wizard, password, raw_setup_token)
    if not ok:
        if reason == "already_claimed":
            _record_failed_login(client_ip, scope="claim")
            logger.warning(f"Rejected wizard claim on already-claimed instance from {client_ip}")
            return _apply_security_headers(JSONResponse({"detail": "Already claimed"}, status_code=403))
        if reason == "invalid_setup_token":
            _record_failed_login(client_ip, scope="claim")
            logger.warning(f"Failed wizard claim attempt from {client_ip}")
            return _apply_security_headers(
                JSONResponse(
                    {
                        "detail": (
                            "Invalid setup token. Check your server logs for the one-time "
                            "Setup Token or set CONFIG_PASSWORD."
                        )
                    },
                    status_code=403,
                )
            )
        if reason == "save_failed":
            return _apply_security_headers(JSONResponse({"detail": "Failed to persist config"}, status_code=500))
        return _apply_security_headers(JSONResponse({"detail": reason}, status_code=400))

    _clear_failed_logins(client_ip, scope="claim")
    Config.apply_file_overrides()
    token = _issue_session()
    resp = _apply_security_headers(JSONResponse({"ok": True, "token": token}))
    _set_wizard_cookie(resp, request, token)
    return resp


@router.post("/configure/logout")
async def configure_logout(request: Request):
    _check_wizard_enabled()
    if _is_form_content_type(request):
        return _apply_security_headers(JSONResponse({"detail": "Unsupported content type"}, status_code=415))
    csrf_err = _check_csrf(request)
    if csrf_err is not None:
        return csrf_err
    _revoke_token(request.cookies.get(WIZARD_COOKIE, ""))
    _revoke_token(_extract_header_token(request))
    resp = _apply_security_headers(JSONResponse({"ok": True}))
    https = _is_https(request)
    resp.delete_cookie(WIZARD_COOKIE, path="/configure", samesite="none" if https else "lax", secure=https)
    return resp


@router.post("/configure/save")
async def configure_save(request: Request):
    global _last_reconfigure_at
    _check_wizard_enabled()
    if _is_form_content_type(request):
        return _apply_security_headers(JSONResponse({"detail": "Unsupported content type"}, status_code=415))
    if not _authorized(request):
        return _apply_security_headers(
            JSONResponse({"detail": "Unauthorized - unlock the wizard first"}, status_code=403)
        )
    csrf_err = _check_csrf(request)
    if csrf_err is not None:
        return csrf_err
    body, err_resp = await _read_json_limited(request, MAX_SAVE_BODY_BYTES)
    if err_resp is not None:
        return err_resp
    if not isinstance(body, dict):
        return _apply_security_headers(JSONResponse({"detail": "Invalid payload"}, status_code=400))

    async with _save_lock:
        existing = config_store.load_file_config()
        file_candidate = dict(existing)
        effective = dict(existing)

        for k, v in body.items():
            if k not in config_store.WIZARD_KEYS or k == "CONFIG_PASSWORD":
                continue
            if isinstance(v, str) and "••••" in v:
                continue
            if k in _BLANK_PRESERVE_KEYS and isinstance(v, str) and v.strip() == "":
                continue
            # Do not copy untouched env-only secrets into data/config.json.
            if k in _ENV_SECRET_KEYS and k not in existing:
                env_raw = os.getenv(k)
                if k == "API_ID":
                    env_int = config_store._parse_strict_int(env_raw)
                    val_int = config_store._parse_strict_int(v)
                    if env_int is not None and val_int == env_int:
                        effective[k] = env_int
                        continue
                elif isinstance(v, str) and env_raw is not None:
                    if v.strip() and v.strip() == env_raw.strip():
                        effective[k] = v.strip()
                        continue
            file_candidate[k] = v
            effective[k] = v

        for k in config_store.WIZARD_KEYS:
            if k == "CONFIG_PASSWORD":
                continue
            if k not in body and k not in file_candidate:
                env_val = getattr(Config, k, None)
                if env_val is None:
                    env_val = os.getenv(k, None)
                if env_val not in (None, ""):
                    effective[k] = env_val

        pw = body.get("CONFIG_PASSWORD")
        pw_changed = isinstance(pw, str) and pw != "" and "••••" not in pw
        if pw_changed:
            file_candidate["CONFIG_PASSWORD"] = pw
            effective["CONFIG_PASSWORD"] = pw
        else:
            # Never copy or let an unchanged env CONFIG_PASSWORD block saving other settings.
            effective.pop("CONFIG_PASSWORD", None)

        errors = config_store.validate_config_dict(effective)
        if errors:
            return _apply_security_headers(JSONResponse({"ok": False, "errors": errors}, status_code=400))

        # Snapshot disk & in-memory state so failed/cooldown restarts roll back cleanly.
        with config_store._file_lock:
            had_cfg_file = os.path.exists(config_store.CONFIG_FILE)
            prev_cfg_bytes = None
            if had_cfg_file:
                try:
                    with open(config_store.CONFIG_FILE, "rb") as f:
                        prev_cfg_bytes = f.read()
                except OSError:
                    prev_cfg_bytes = None
        prev_config_attrs = {k: getattr(Config, k) for k in config_store.WIZARD_KEYS if hasattr(Config, k)}
        old_tg_state = _tg_reconfigure_snapshot()

        saved_ok = await asyncio.to_thread(config_store.save_file_config, file_candidate)
        if not saved_ok:
            return _apply_security_headers(
                JSONResponse(
                    {"ok": False, "errors": ["Failed to write config file (check data/ permissions)"]},
                    status_code=500,
                )
            )

        Config.apply_file_overrides()
        try:
            import gdrive as _gdrive_mod
            _gdrive_mod.gdrive_client.clear_cache()
        except Exception:
            pass
        try:
            import metadata as _metadata_mod
            _metadata_mod.clear_l1_cache()
        except Exception:
            pass
        new_tg_state = _tg_reconfigure_snapshot()
        needs_restart = new_tg_state != old_tg_state

        secret_vals = [
            str(effective.get(k) or "") for k in config_store._SECRET_KEYS if effective.get(k)
        ]

        if needs_restart:
            now_mono = time.monotonic()
            elapsed = now_mono - _last_reconfigure_at
            if _last_reconfigure_at > 0 and elapsed < SAVE_RESTART_COOLDOWN_SEC:
                wait_s = max(1, int(math.ceil(SAVE_RESTART_COOLDOWN_SEC - elapsed)))
                await asyncio.to_thread(_restore_config_file, had_cfg_file, prev_cfg_bytes)
                for k, v in prev_config_attrs.items():
                    setattr(Config, k, v)
                return _apply_security_headers(
                    JSONResponse(
                        {
                            "ok": False,
                            "errors": [f"Telegram restart cooldown active. Wait {wait_s}s and retry."],
                            "detail": f"Telegram restart cooldown active. Wait {wait_s}s and retry.",
                        },
                        status_code=503,
                        headers={"Retry-After": str(wait_s)},
                    )
                )

            try:
                from tg_client import tg_client_manager
                await tg_client_manager.reconfigure()
                _last_reconfigure_at = time.monotonic()
                if _on_reconfigure:
                    _on_reconfigure()
                note = "Config saved. Telegram client restarted with the new settings."
            except Exception as e:
                safe_err = _sanitize_error(e, secret_vals)
                logger.error(f"Client reconfigure failed after wizard save (rolling back): {safe_err}")
                await asyncio.to_thread(_restore_config_file, had_cfg_file, prev_cfg_bytes)
                for k, v in prev_config_attrs.items():
                    setattr(Config, k, v)
                return _apply_security_headers(
                    JSONResponse(
                        {
                            "ok": False,
                            "errors": [f"Client restart failed ({safe_err}); previous config restored."],
                            "detail": f"Client restart failed ({safe_err}); previous config restored.",
                        },
                        status_code=502,
                    )
                )
        else:
            note = "Config saved and applied immediately (Telegram client restart not needed)."

        payload = {
            "ok": True,
            "note": note,
            "base_url": _build_base_url(request),
            "manifest_url": _build_manifest_url(request),
        }
        new_token = None
        if pw_changed:
            _clear_all_sessions()
            new_token = _issue_session()
            payload["token"] = new_token
        resp = JSONResponse(payload)
        if new_token:
            _set_wizard_cookie(resp, request, new_token)
        return _apply_security_headers(resp)


@router.post("/configure/test")
async def configure_test(request: Request):
    global _last_test_at
    _check_wizard_enabled()
    if _is_form_content_type(request):
        return _apply_security_headers(JSONResponse({"detail": "Unsupported content type"}, status_code=415))
    if not _authorized(request):
        return _apply_security_headers(JSONResponse({"detail": "Unauthorized"}, status_code=403))
    csrf_err = _check_csrf(request)
    if csrf_err is not None:
        return csrf_err

    body, err_resp = await _read_json_limited(request, MAX_SAVE_BODY_BYTES, allow_empty=True)
    if err_resp is not None:
        return err_resp
    if not isinstance(body, dict):
        body = {}

    if _test_lock.locked():
        return _apply_security_headers(
            JSONResponse(
                {"ok": False, "detail": "A connection test is already running. Please wait."},
                status_code=429,
                headers={"Retry-After": "5"},
            )
        )

    tg_mgr = None
    try:
        from tg_client import tg_client_manager as _tg_mgr
        tg_mgr = _tg_mgr
    except Exception:
        tg_mgr = None

    if tg_mgr is not None:
        cd_rem = 0.0
        cd_fn = getattr(tg_mgr, "cooldown_remaining", None)
        if callable(cd_fn):
            try:
                cd_rem = max(cd_rem, _safe_float(cd_fn(), 0.0))
            except Exception:
                pass
        if cd_rem <= 0:
            get_st = getattr(tg_mgr, "get_status", None)
            if callable(get_st):
                try:
                    st = get_st()
                    if isinstance(st, dict):
                        cd_rem = max(cd_rem, _safe_float(st.get("flood_wait_remaining_s"), 0.0))
                except Exception:
                    pass
        if cd_rem > 0:
            wait_s = max(1, int(math.ceil(cd_rem)))
            return _apply_security_headers(
                JSONResponse(
                    {"ok": False, "detail": f"Telegram cooldown active. Wait {wait_s}s before testing."},
                    status_code=429,
                    headers={"Retry-After": str(wait_s)},
                )
            )

    now = time.monotonic()
    elapsed = now - _last_test_at
    if _last_test_at > 0 and elapsed < TEST_COOLDOWN_SEC:
        wait_s = max(1, int(TEST_COOLDOWN_SEC - elapsed) + 1)
        return _apply_security_headers(
            JSONResponse(
                {"ok": False, "detail": f"Please wait {wait_s}s before testing again."},
                status_code=429,
                headers={"Retry-After": str(wait_s)},
            )
        )

    def _pick(key: str):
        if key not in body:
            return getattr(Config, key, "")
        val = body.get(key)
        if isinstance(val, str):
            if "••••" in val:
                return getattr(Config, key, "")
            # Respect explicit "" clear from UI (e.g. switching from session string to bot token).
            return val
        if val is None:
            return getattr(Config, key, "")
        return val

    api_id_raw = _pick("API_ID")
    api_hash = str(_pick("API_HASH") or "").strip()
    session = str(_pick("USER_SESSION_STRING") or "").strip()
    bot_token = str(_pick("BOT_TOKEN") or "").strip()
    secrets_list = [api_hash, session, bot_token]

    api_id = config_store._parse_strict_int(api_id_raw)
    if api_id is None or api_id <= 0:
        return _apply_security_headers(JSONResponse({"ok": False, "detail": "API_ID must be a positive integer"}))

    if not api_hash or (not session and not bot_token):
        return _apply_security_headers(
            JSONResponse({"ok": False, "detail": "API_ID, API_HASH and (session string or bot token) are required"})
        )

    def _record_test_wait(exc: BaseException):
        if tg_mgr is not None:
            rec_fn = getattr(tg_mgr, "record_rpc_error", None)
            if callable(rec_fn):
                try:
                    rec_fn(exc, api_id=api_id)
                except Exception:
                    pass

    async with _test_lock:
        _last_test_at = time.monotonic()
        from pyrogram import Client
        try:
            from pyrogram.errors import FloodWait
        except Exception:
            FloodWait = None
        try:
            from pyrogram.errors import SlowmodeWait
        except Exception:
            SlowmodeWait = None
        wait_types = tuple(t for t in (FloodWait, SlowmodeWait) if t is not None)

        auth_cache = None
        before_auth_keys = set()
        live_api_id = config_store._parse_strict_int(getattr(Config, "API_ID", None))
        live_running = bool(getattr(tg_mgr, "is_running", False)) if tg_mgr is not None else False
        try:
            import tg_client as _tg_mod
            maybe_cache = getattr(_tg_mod, "_auth_key_cache", None)
            if isinstance(maybe_cache, dict):
                auth_cache = maybe_cache
                before_auth_keys = set(maybe_cache.keys())
        except Exception:
            auth_cache = None

        temp = None
        try:
            client_kwargs = {
                "name": f"wizard_test_{secrets.token_hex(4)}",
                "api_id": api_id,
                "api_hash": api_hash,
                "in_memory": True,
                "no_updates": True,
                "sleep_threshold": 0,
            }
            if session:
                client_kwargs["session_string"] = session
            else:
                client_kwargs["bot_token"] = bot_token
            temp = Client(**client_kwargs)
            await asyncio.wait_for(temp.start(), timeout=20)
            me = temp.me
            user = getattr(me, "username", None) or getattr(me, "first_name", None) or "connected"

            channels = str(_pick("TELEGRAM_CHANNEL_ID") or "")
            first = channels.split(",")[0].strip() if channels else ""
            if first:
                if not config_store._validate_channel_token(first):
                    return _apply_security_headers(
                        JSONResponse({"ok": False, "detail": f"Login OK ({user}) but channel ID/username looks invalid."})
                    )
                target = int(first) if (first.startswith("-") or first.isdigit()) else first
                try:
                    chat = await asyncio.wait_for(temp.get_chat(target), timeout=10)
                    user += f" · channel OK ({getattr(chat, 'title', first)})"
                except Exception as ce:
                    if wait_types and isinstance(ce, wait_types):
                        _record_test_wait(ce)
                        wait_s = max(1, int(getattr(ce, "value", 30)))
                        return _apply_security_headers(
                            JSONResponse(
                                {"ok": False, "detail": f"Telegram rate limit (FloodWait): wait {wait_s}s before retrying."},
                                status_code=429,
                                headers={"Retry-After": str(wait_s)},
                            )
                        )
                    return _apply_security_headers(
                        JSONResponse(
                            {"ok": False, "detail": f"Login OK ({user}) but channel not reachable: {_sanitize_error(ce, secrets_list)}"}
                        )
                    )
            return _apply_security_headers(JSONResponse({"ok": True, "user": user}))
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError:
            return _apply_security_headers(
                JSONResponse({"ok": False, "detail": "Timed out connecting to Telegram (check credentials/internet)"})
            )
        except Exception as e:
            if wait_types and isinstance(e, wait_types):
                _record_test_wait(e)
                wait_s = max(1, int(getattr(e, "value", 30)))
                return _apply_security_headers(
                    JSONResponse(
                        {"ok": False, "detail": f"Telegram rate limit (FloodWait): wait {wait_s}s before retrying."},
                        status_code=429,
                        headers={"Retry-After": str(wait_s)},
                    )
                )
            return _apply_security_headers(
                JSONResponse({"ok": False, "detail": _sanitize_error(e, secrets_list)})
            )
        finally:
            if temp is not None:
                try:
                    await asyncio.wait_for(temp.stop(), timeout=5)
                except Exception:
                    if getattr(temp, "is_connected", False):
                        try:
                            await asyncio.wait_for(temp.disconnect(), timeout=3)
                        except Exception:
                            pass
            if auth_cache is not None:
                for ck in list(auth_cache.keys()):
                    if ck in before_auth_keys:
                        continue
                    k_api = ck[0] if isinstance(ck, tuple) and ck else None
                    if not live_running or k_api != live_api_id:
                        auth_cache.pop(ck, None)


@router.post("/configure/clear-cache")
async def configure_clear_cache(request: Request):
    _check_wizard_enabled()
    if _is_form_content_type(request):
        return _apply_security_headers(JSONResponse({"detail": "Unsupported content type"}, status_code=415))
    if not _authorized(request):
        return _apply_security_headers(JSONResponse({"detail": "Unauthorized"}, status_code=403))
    csrf_err = _check_csrf(request)
    if csrf_err is not None:
        return csrf_err
    try:
        if getattr(cache, "conn", None) is not None:
            with cache._db_lock:
                # Preserve active wizard login sessions so clearing cache doesn't log out the owner.
                cache.conn.execute("DELETE FROM kv_cache WHERE ns != 'wizard_session'")
                cache.conn.execute("DELETE FROM watch_sessions")
                cache.conn.execute("DELETE FROM show_map")
                cache.conn.commit()
        clear_idx_fn = getattr(cache, "clear_channel_messages_and_fts", None)
        if callable(clear_idx_fn):
            clear_idx_fn()
        elif getattr(cache, "conn", None) is not None:
            with cache._db_lock:
                cache.conn.execute("DELETE FROM channel_messages")
                has_fts = cache.conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='channel_messages_fts'"
                ).fetchone()
                if has_fts is not None:
                    cache.conn.execute("DELETE FROM channel_messages_fts")
                has_cursors = cache.conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='channel_cursors'"
                ).fetchone()
                if has_cursors is not None:
                    cache.conn.execute("DELETE FROM channel_cursors")
                cache.conn.commit()

        from tg_client import tg_client_manager
        try:
            import gdrive as _gdrive_mod
            _gdrive_mod.gdrive_client.clear_cache()
        except Exception:
            pass
        try:
            import metadata as _meta_mod
            _meta_mod.clear_l1_cache()
        except Exception:
            pass
        reset_fn = getattr(tg_client_manager, "reset_index_state", None)
        if callable(reset_fn):
            reset_fn()
        else:
            tasks = getattr(tg_client_manager, "_album_flush_tasks", None)
            if isinstance(tasks, dict):
                for task in list(tasks.values()):
                    cancel = getattr(task, "cancel", None)
                    if callable(cancel):
                        try:
                            cancel()
                        except Exception:
                            pass
                tasks.clear()
            for attr in ("_pending_albums", "_channel_last_msg_id", "_indexed_sigs"):
                d = getattr(tg_client_manager, attr, None)
                if hasattr(d, "clear"):
                    d.clear()
            if hasattr(tg_client_manager, "_index_version"):
                try:
                    tg_client_manager._index_version += 1
                except Exception:
                    pass
            clear_fn = getattr(tg_client_manager, "clear_caches", None)
            if callable(clear_fn):
                clear_fn()
            else:
                for attr in ("_search_cache", "_message_cache", "_live_msg_cache", "_missing_msg_cache", "_log_cache", "_last_refresh_at"):
                    d = getattr(tg_client_manager, attr, None)
                    if hasattr(d, "clear"):
                        d.clear()
                if hasattr(tg_client_manager, "_last_sync_at"):
                    tg_client_manager._last_sync_at = 0.0
        return _apply_security_headers(JSONResponse({"ok": True}))
    except Exception as e:
        logger.error(f"Failed to clear cache: {_sanitize_error(e)}")
        return _apply_security_headers(
            JSONResponse({"ok": False, "detail": "Failed to clear cache"}, status_code=500)
        )


@router.get("/configure/health")
async def configure_health(request: Request):
    _check_wizard_enabled()
    if not _authorized(request):
        return _apply_security_headers(JSONResponse({"detail": "Unauthorized"}, status_code=403))
    return _apply_security_headers(JSONResponse(_collect_health_snapshot(request=request)))


@router.get("/configure/duplicates")
async def configure_duplicates(request: Request):
    _check_wizard_enabled()
    if not _authorized(request):
        return _apply_security_headers(JSONResponse({"detail": "Unauthorized"}, status_code=403))
    try:
        dup_fn = getattr(cache, "find_duplicate_messages", None)
        if callable(dup_fn):
            raw = await asyncio.to_thread(dup_fn)
            return _apply_security_headers(JSONResponse(_normalize_duplicates_result(raw)))
        return _apply_security_headers(JSONResponse(await asyncio.to_thread(_find_duplicates_fallback)))
    except Exception as e:
        logger.error(f"Failed to scan duplicate uploads: {_sanitize_error(e)}")
        return _apply_security_headers(
            JSONResponse({"ok": False, "detail": "Failed to scan duplicate uploads"}, status_code=500)
        )


@router.get("/configure/backup")
async def configure_backup(request: Request):
    _check_wizard_enabled()
    if not _authorized(request):
        return _apply_security_headers(JSONResponse({"detail": "Unauthorized"}, status_code=403))
    try:
        exp_fn = getattr(cache, "export_user_data", None)
        data = await asyncio.to_thread(exp_fn) if callable(exp_fn) else await asyncio.to_thread(_export_user_data_fallback)
        resp = JSONResponse(
            data if isinstance(data, dict) else {},
            headers={"Content-Disposition": 'attachment; filename="addon-user-backup.json"'},
        )
        return _apply_security_headers(resp)
    except Exception as e:
        logger.error(f"Failed to export backup: {_sanitize_error(e)}")
        return _apply_security_headers(
            JSONResponse({"ok": False, "detail": "Failed to export backup"}, status_code=500)
        )


@router.post("/configure/restore")
async def configure_restore(request: Request):
    _check_wizard_enabled()
    if _is_form_content_type(request):
        return _apply_security_headers(JSONResponse({"detail": "Unsupported content type"}, status_code=415))
    if not _authorized(request):
        return _apply_security_headers(JSONResponse({"detail": "Unauthorized"}, status_code=403))
    csrf_err = _check_csrf(request)
    if csrf_err is not None:
        return csrf_err

    body, err_resp = await _read_json_limited(request, MAX_RESTORE_BYTES)
    if err_resp is not None:
        return err_resp
    if not isinstance(body, dict):
        return _apply_security_headers(
            JSONResponse({"ok": False, "detail": "Backup payload must be a JSON object."}, status_code=400)
        )

    try:
        imp_fn = getattr(cache, "import_user_data", None)
        if callable(imp_fn):
            res = await asyncio.to_thread(imp_fn, body)
            if isinstance(res, tuple) and len(res) == 2:
                ok_flag, detail = res
                if not ok_flag:
                    return _apply_security_headers(
                        JSONResponse({"ok": False, "detail": str(detail or "Invalid backup payload.")}, status_code=400)
                    )
                restored = detail if isinstance(detail, dict) else {}
            elif isinstance(res, dict):
                if res.get("ok") is False:
                    return _apply_security_headers(
                        JSONResponse({"ok": False, "detail": str(res.get("detail") or "Invalid backup payload.")}, status_code=400)
                    )
                restored = res.get("restored") if isinstance(res.get("restored"), dict) else res
            else:
                restored = {}
            return _apply_security_headers(JSONResponse({"ok": True, "restored": restored}))

        restored, err_msg = await asyncio.to_thread(_import_user_data_fallback, body)
        if err_msg:
            return _apply_security_headers(JSONResponse({"ok": False, "detail": err_msg}, status_code=400))
        return _apply_security_headers(JSONResponse({"ok": True, "restored": restored}))
    except ValueError as ve:
        return _apply_security_headers(
            JSONResponse({"ok": False, "detail": _sanitize_error(ve)}, status_code=400)
        )
    except Exception as e:
        logger.error(f"Failed to restore backup: {_sanitize_error(e)}")
        return _apply_security_headers(
            JSONResponse({"ok": False, "detail": "Failed to restore backup"}, status_code=500)
        )


@router.post("/configure/clear-search-cache")
async def configure_clear_search_cache(request: Request):
    _check_wizard_enabled()
    if _is_form_content_type(request):
        return _apply_security_headers(JSONResponse({"detail": "Unsupported content type"}, status_code=415))
    if not _authorized(request):
        return _apply_security_headers(JSONResponse({"detail": "Unauthorized"}, status_code=403))
    csrf_err = _check_csrf(request)
    if csrf_err is not None:
        return csrf_err
    try:
        cleared = 0
        from tg_client import tg_client_manager
        clear_search_fn = getattr(tg_client_manager, "clear_search_caches", None)
        if callable(clear_search_fn):
            res = clear_search_fn()
            if isinstance(res, int) and not isinstance(res, bool):
                cleared = res
        else:
            for attr in ("_search_cache", "_missing_msg_cache"):
                d = getattr(tg_client_manager, attr, None)
                if hasattr(d, "clear"):
                    d.clear()
            c_fn = getattr(cache, "clear_search_caches_only", None)
            if callable(c_fn):
                res = c_fn()
                if isinstance(res, int) and not isinstance(res, bool):
                    cleared = res
            elif getattr(cache, "conn", None) is not None:
                with cache._db_lock:
                    cur = cache.conn.execute(
                        "DELETE FROM kv_cache WHERE ns IN ('search', 'neg:search', 'neg:tg_search', 'neg:msg')"
                    )
                    cache.conn.commit()
                    cleared = max(0, int(cur.rowcount or 0))
        return _apply_security_headers(JSONResponse({"ok": True, "cleared": cleared}))
    except Exception as e:
        logger.error(f"Failed to clear search cache: {_sanitize_error(e)}")
        return _apply_security_headers(
            JSONResponse({"ok": False, "detail": "Failed to clear search cache"}, status_code=500)
        )


@router.post("/configure/resync")
async def configure_resync(request: Request):
    _check_wizard_enabled()
    if _is_form_content_type(request):
        return _apply_security_headers(JSONResponse({"detail": "Unsupported content type"}, status_code=415))
    if not _authorized(request):
        return _apply_security_headers(JSONResponse({"detail": "Unauthorized"}, status_code=403))
    csrf_err = _check_csrf(request)
    if csrf_err is not None:
        return csrf_err

    if _resync_lock.locked():
        return _apply_security_headers(
            JSONResponse(
                {"ok": False, "detail": "A channel resync is already running."},
                status_code=429,
                headers={"Retry-After": "5"},
            )
        )

    from tg_client import tg_client_manager

    status = {}
    try:
        get_st = getattr(tg_client_manager, "get_status", None)
        if callable(get_st):
            res = get_st()
            if isinstance(res, dict):
                status = res
    except Exception:
        status = {}

    if status.get("fatal_error"):
        return _apply_security_headers(
            JSONResponse(
                {"ok": False, "detail": "Telegram client halted due to an auth error. Update credentials first."},
                status_code=503,
            )
        )

    flood_rem = max(
        0.0,
        _safe_float(status.get("flood_wait_remaining_s"), 0.0),
        _safe_float(status.get("transient_backoff_remaining_s"), 0.0),
    )
    cd_fn = getattr(tg_client_manager, "cooldown_remaining", None)
    if callable(cd_fn):
        try:
            flood_rem = max(flood_rem, _safe_float(cd_fn(), 0.0))
        except Exception:
            pass
    if flood_rem > 0:
        wait_s = max(1, int(math.ceil(flood_rem)))
        return _apply_security_headers(
            JSONResponse(
                {"ok": False, "detail": f"Telegram cooldown active. Wait {wait_s}s before resyncing.", "retry_after": wait_s},
                status_code=429,
                headers={"Retry-After": str(wait_s)},
            )
        )

    if not getattr(Config, "USER_SESSION_STRING", ""):
        return _apply_security_headers(
            JSONResponse(
                {"ok": False, "detail": "Manual channel resync requires USER_SESSION_STRING (bots rely on live events)."},
                status_code=400,
            )
        )

    is_running = bool(status.get("running", getattr(tg_client_manager, "is_running", False)))
    if not is_running:
        return _apply_security_headers(
            JSONResponse({"ok": False, "detail": "Telegram client is not running."}, status_code=503)
        )

    cooldown = max(30, _safe_int(getattr(Config, "TG_SYNC_COOLDOWN", 120), 120))
    last_sync_at = _safe_float(status.get("last_sync_at", getattr(tg_client_manager, "_last_sync_at", 0.0)), 0.0)
    if last_sync_at > 0:
        rem = cooldown - (time.time() - last_sync_at)
        if rem > 0:
            wait_s = max(1, int(math.ceil(rem)))
            return _apply_security_headers(
                JSONResponse(
                    {"ok": False, "detail": f"Channel resync is on cooldown. Wait {wait_s}s before retrying.", "retry_after": wait_s},
                    status_code=429,
                    headers={"Retry-After": str(wait_s)},
                )
            )

    async with _resync_lock:
        try:
            await tg_client_manager.sync_channels(force=False)
        except Exception as e:
            safe_err = _sanitize_error(
                e,
                [
                    str(getattr(Config, k, "") or "")
                    for k in config_store._SECRET_KEYS
                    if getattr(Config, k, None)
                ],
            )
            logger.warning(f"Wizard resync failed: {safe_err}")
            return _apply_security_headers(
                JSONResponse({"ok": False, "detail": "Channel resync failed."}, status_code=502)
            )

    after_flood = 0.0
    if callable(cd_fn):
        try:
            after_flood = max(0.0, _safe_float(cd_fn(), 0.0))
        except Exception:
            after_flood = 0.0
    if after_flood > 0:
        wait_s = max(1, int(math.ceil(after_flood)))
        return _apply_security_headers(
            JSONResponse(
                {"ok": False, "detail": f"Telegram cooldown triggered during sync. Wait {wait_s}s.", "retry_after": wait_s},
                status_code=429,
                headers={"Retry-After": str(wait_s)},
            )
        )

    c_stats = _safe_stats()
    return _apply_security_headers(
        JSONResponse({
            "ok": True,
            "note": "Channel resync finished.",
            "last_sync_at": _safe_float(getattr(tg_client_manager, "_last_sync_at", 0.0), 0.0),
            "indexed_messages": max(0, _safe_int(c_stats.get("indexed_messages"), 0)),
        })
    )


@router.post("/configure/backfill")
async def configure_backfill(request: Request):
    global _last_backfill_at
    _check_wizard_enabled()
    if _is_form_content_type(request):
        return _apply_security_headers(JSONResponse({"detail": "Unsupported content type"}, status_code=415))
    if not _authorized(request):
        return _apply_security_headers(JSONResponse({"detail": "Unauthorized"}, status_code=403))
    csrf_err = _check_csrf(request)
    if csrf_err is not None:
        return csrf_err

    if _resync_lock.locked() or _backfill_lock.locked():
        return _apply_security_headers(
            JSONResponse(
                {"ok": False, "detail": "A channel sync or backfill is already running."},
                status_code=429,
                headers={"Retry-After": "5"},
            )
        )

    try:
        body = await request.json()
        if not isinstance(body, dict):
            body = {}
    except Exception:
        return _apply_security_headers(JSONResponse({"ok": False, "detail": "Invalid JSON body."}, status_code=400))

    raw_lim = body.get("batch_limit", 100)
    if isinstance(raw_lim, bool):
        return _apply_security_headers(JSONResponse({"ok": False, "detail": "batch_limit must be an integer."}, status_code=400))
    try:
        batch_limit = max(1, min(200, int(raw_lim)))
    except (TypeError, ValueError):
        return _apply_security_headers(JSONResponse({"ok": False, "detail": "batch_limit must be an integer."}, status_code=400))

    target_chat_id = None
    raw_cidx = body.get("channel_index")
    if raw_cidx not in (None, ""):
        if isinstance(raw_cidx, bool):
            return _apply_security_headers(JSONResponse({"ok": False, "detail": "Invalid channel_index."}, status_code=400))
        try:
            cidx = int(raw_cidx)
        except (TypeError, ValueError):
            return _apply_security_headers(JSONResponse({"ok": False, "detail": "Invalid channel_index."}, status_code=400))
        target_chat_id = _resolve_channel_index(cidx)
        if target_chat_id is None:
            return _apply_security_headers(JSONResponse({"ok": False, "detail": "Unknown channel slot."}, status_code=400))

    if not getattr(Config, "USER_SESSION_STRING", ""):
        return _apply_security_headers(
            JSONResponse(
                {
                    "ok": False,
                    "detail": "Archive backfill requires USER_SESSION_STRING. Bots cannot list old channel history; use ID-range import instead.",
                },
                status_code=400,
            )
        )

    from tg_client import tg_client_manager
    now_mono = time.monotonic()
    if _last_backfill_at > 0 and (now_mono - _last_backfill_at) < 15.0:
        wait_s = max(1, int(math.ceil(15.0 - (now_mono - _last_backfill_at))))
        return _apply_security_headers(
            JSONResponse(
                {"ok": False, "detail": f"Backfill cooldown active. Wait {wait_s}s.", "retry_after": wait_s},
                status_code=429,
                headers={"Retry-After": str(wait_s)},
            )
        )

    async with _backfill_lock:
        _last_backfill_at = time.monotonic()
        res = await tg_client_manager.backfill_older_messages(
            target_chat_id=target_chat_id,
            batch_limit=batch_limit,
        )
    cd = _safe_float(res.get("cooldown"), 0.0)
    if not res.get("ok") and cd > 0:
        wait_s = max(1, int(math.ceil(cd)))
        return _apply_security_headers(
            JSONResponse({**res, "retry_after": wait_s}, status_code=429, headers={"Retry-After": str(wait_s)})
        )
    return _apply_security_headers(JSONResponse(res, status_code=(200 if res.get("ok") else 400)))


@router.post("/configure/scan-range")
async def configure_scan_range(request: Request):
    global _last_scan_range_at
    _check_wizard_enabled()
    if _is_form_content_type(request):
        return _apply_security_headers(JSONResponse({"detail": "Unsupported content type"}, status_code=415))
    if not _authorized(request):
        return _apply_security_headers(JSONResponse({"detail": "Unauthorized"}, status_code=403))
    csrf_err = _check_csrf(request)
    if csrf_err is not None:
        return csrf_err

    if _resync_lock.locked() or _backfill_lock.locked():
        return _apply_security_headers(
            JSONResponse(
                {"ok": False, "detail": "A channel sync or scan is already running."},
                status_code=429,
                headers={"Retry-After": "5"},
            )
        )

    try:
        body = await request.json()
        if not isinstance(body, dict):
            return _apply_security_headers(JSONResponse({"ok": False, "detail": "Invalid JSON object."}, status_code=400))
    except Exception:
        return _apply_security_headers(JSONResponse({"ok": False, "detail": "Invalid JSON body."}, status_code=400))

    raw_cidx = body.get("channel_index")
    raw_start = body.get("start_id")
    raw_end = body.get("end_id")
    if any(isinstance(v, bool) for v in (raw_cidx, raw_start, raw_end)):
        return _apply_security_headers(JSONResponse({"ok": False, "detail": "channel_index, start_id, and end_id must be integers."}, status_code=400))
    try:
        cidx = int(raw_cidx)
        start_id = int(raw_start)
        end_id = int(raw_end)
    except (TypeError, ValueError):
        return _apply_security_headers(JSONResponse({"ok": False, "detail": "channel_index, start_id, and end_id must be integers."}, status_code=400))

    chat_id = _resolve_channel_index(cidx)
    if chat_id is None:
        return _apply_security_headers(JSONResponse({"ok": False, "detail": "Unknown channel slot."}, status_code=400))
    if start_id < 1 or end_id < start_id:
        return _apply_security_headers(JSONResponse({"ok": False, "detail": "Invalid range (need 1 <= start_id <= end_id)."}, status_code=400))
    if (end_id - start_id + 1) > 500:
        return _apply_security_headers(JSONResponse({"ok": False, "detail": "Range is capped at 500 message IDs per scan."}, status_code=400))

    now_mono = time.monotonic()
    if _last_scan_range_at > 0 and (now_mono - _last_scan_range_at) < 15.0:
        wait_s = max(1, int(math.ceil(15.0 - (now_mono - _last_scan_range_at))))
        return _apply_security_headers(
            JSONResponse(
                {"ok": False, "detail": f"Range scan cooldown active. Wait {wait_s}s.", "retry_after": wait_s},
                status_code=429,
                headers={"Retry-After": str(wait_s)},
            )
        )

    from tg_client import tg_client_manager
    async with _backfill_lock:
        _last_scan_range_at = time.monotonic()
        res = await tg_client_manager.scan_message_id_range(chat_id, start_id, end_id)
    cd = _safe_float(res.get("cooldown"), 0.0)
    if not res.get("ok") and cd > 0:
        wait_s = max(1, int(math.ceil(cd)))
        return _apply_security_headers(
            JSONResponse({**res, "retry_after": wait_s}, status_code=429, headers={"Retry-After": str(wait_s)})
        )
    return _apply_security_headers(JSONResponse(res, status_code=(200 if res.get("ok") else 400)))


@router.get("/configure/overrides")
async def configure_list_overrides(request: Request):
    _check_wizard_enabled()
    if not _authorized(request):
        return _apply_security_headers(JSONResponse({"detail": "Unauthorized"}, status_code=403))
    try:
        list_fn = getattr(cache, "override_list", None)
        items = list_fn() if callable(list_fn) else []
        if not isinstance(items, list):
            items = []
        return _apply_security_headers(JSONResponse({"ok": True, "overrides": items}))
    except Exception as e:
        logger.error(f"Failed to list overrides: {_sanitize_error(e)}")
        return _apply_security_headers(
            JSONResponse({"ok": False, "detail": "Failed to list overrides"}, status_code=500)
        )


@router.post("/configure/overrides")
async def configure_upsert_override(request: Request):
    _check_wizard_enabled()
    if _is_form_content_type(request):
        return _apply_security_headers(JSONResponse({"detail": "Unsupported content type"}, status_code=415))
    if not _authorized(request):
        return _apply_security_headers(JSONResponse({"detail": "Unauthorized"}, status_code=403))
    csrf_err = _check_csrf(request)
    if csrf_err is not None:
        return csrf_err
    body, err_resp = await _read_json_limited(request, MAX_SMALL_BODY_BYTES)
    if err_resp is not None:
        return err_resp

    cleaned, errors = _validate_override_payload(body)
    if errors or cleaned is None:
        return _apply_security_headers(
            JSONResponse({"ok": False, "errors": errors, "detail": errors[0] if errors else "Invalid override"}, status_code=400)
        )

    set_fn = getattr(cache, "override_set", None)
    if not callable(set_fn):
        return _apply_security_headers(
            JSONResponse({"ok": False, "detail": "Overrides store unavailable"}, status_code=503)
        )
    try:
        kwargs = {
            "title": cleaned["title"],
            "imdb_id": cleaned["imdb_id"],
            "year": cleaned["year"],
            "media_type": cleaned["media_type"],
            "notes": cleaned["notes"],
        }
        opt_kwargs = {
            "poster_url": cleaned["poster_url"],
            "description": cleaned["description"],
            "episode_map": cleaned["episode_map_store"],
            "anime_id": cleaned["anime_id"],
        }
        try:
            sig = inspect.signature(set_fn)
            has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
            for ok_name, ok_val in opt_kwargs.items():
                if has_var_kw or ok_name in sig.parameters:
                    kwargs[ok_name] = ok_val
        except (TypeError, ValueError):
            pass
        saved = set_fn(cleaned["match_key"], **kwargs)
        return _apply_security_headers(JSONResponse({"ok": True, "override": saved}))
    except ValueError as ve:
        return _apply_security_headers(
            JSONResponse({"ok": False, "detail": _sanitize_error(ve)}, status_code=400)
        )
    except Exception as e:
        logger.error(f"Failed to save override: {_sanitize_error(e)}")
        return _apply_security_headers(
            JSONResponse({"ok": False, "detail": "Failed to save override"}, status_code=500)
        )


@router.delete("/configure/overrides/{match_key:path}")
async def configure_delete_override(match_key: str, request: Request):
    _check_wizard_enabled()
    if _is_form_content_type(request):
        return _apply_security_headers(JSONResponse({"detail": "Unsupported content type"}, status_code=415))
    if not _authorized(request):
        return _apply_security_headers(JSONResponse({"detail": "Unauthorized"}, status_code=403))
    csrf_err = _check_csrf(request)
    if csrf_err is not None:
        return csrf_err

    cleaned_key = _CTRL_RE.sub("", str(match_key or "")).strip()
    if not cleaned_key or len(cleaned_key) > 200 or _CTRL_RE.search(str(match_key or "")):
        return _apply_security_headers(
            JSONResponse({"ok": False, "detail": "Invalid match_key"}, status_code=400)
        )

    del_fn = getattr(cache, "override_delete", None)
    if not callable(del_fn):
        return _apply_security_headers(
            JSONResponse({"ok": False, "detail": "Overrides store unavailable"}, status_code=503)
        )
    try:
        deleted = bool(del_fn(cleaned_key))
        if not deleted:
            return _apply_security_headers(
                JSONResponse({"ok": False, "detail": "Override not found"}, status_code=404)
            )
        return _apply_security_headers(JSONResponse({"ok": True, "deleted": True}))
    except Exception as e:
        logger.error(f"Failed to delete override: {_sanitize_error(e)}")
        return _apply_security_headers(
            JSONResponse({"ok": False, "detail": "Failed to delete override"}, status_code=500)
        )


def _strip_fansub_crc_local(text: str) -> str:
    if not text:
        return ""
    s = _FANSUB_HEAD_RE.sub("", text)
    s = _CRC_TAG_RE.sub("", s)
    return re.sub(r"\s+", " ", s).strip()


def _apply_episode_map_fallback(
    ep_map: dict,
    season: Optional[int],
    episode: Optional[int],
    abs_episode: Optional[int] = None,
) -> Optional[str]:
    if not ep_map:
        return None
    if season is not None and episode is not None:
        exact_key = f"{season}:{episode}"
        if exact_key in ep_map:
            return str(ep_map[exact_key])
        wild_key = f"{season}*"
        if wild_key in ep_map:
            target = str(ep_map[wild_key]).strip()
            if target.lower().startswith("abs:"):
                raw_off = target[4:].strip()
                off = config_store._parse_strict_int(raw_off)
                if off is not None:
                    return f"abs:{episode + off}"
                return target
            off = config_store._parse_strict_int(target)
            if off is not None and (target.startswith("+") or target.startswith("-")):
                return f"{season}:{episode + off}"
            return target
    if episode is not None and str(episode) in ep_map:
        return str(ep_map[str(episode)])
    if abs_episode is not None and str(abs_episode) in ep_map:
        return str(ep_map[str(abs_episode)])
    return None


def _run_match_test_local(body: dict) -> tuple[Optional[dict], Optional[str]]:
    import search_utils
    import utils

    if not isinstance(body, dict):
        return None, "Request body must be a JSON object."

    def _clean_str(key: str, max_len: int) -> tuple[str, Optional[str]]:
        raw = body.get(key, "")
        if raw is None:
            return "", None
        if not isinstance(raw, str):
            return "", f"{key} must be a string."
        val = _CTRL_RE.sub(" ", raw).strip()
        if len(val) > max_len:
            return "", f"{key} must be at most {max_len} characters."
        return val, None

    def _clean_opt_int(key: str, lo: int, hi: int) -> tuple[Optional[int], Optional[str]]:
        raw = body.get(key)
        if raw in (None, ""):
            return None, None
        parsed = config_store._parse_strict_int(raw)
        if parsed is None or parsed < lo or parsed > hi:
            return None, f"{key} must be an integer between {lo} and {hi}."
        return parsed, None

    filename, err = _clean_str("filename", 500)
    if err:
        return None, err
    caption, err = _clean_str("caption", 500)
    if err:
        return None, err
    if not filename and not caption:
        return None, "Provide a filename or caption to test."
    target_id, err = _clean_str("target_id", 64)
    if err:
        return None, err
    target_title, err = _clean_str("title", 200)
    if err:
        return None, err
    target_year, err = _clean_opt_int("year", 1900, 2100)
    if err:
        return None, err
    target_season, err = _clean_opt_int("season", 0, 99)
    if err:
        return None, err
    target_episode, err = _clean_opt_int("episode", 0, 9999)
    if err:
        return None, err
    target_abs_ep, err = _clean_opt_int("abs_episode", 0, 9999)
    if err:
        return None, err

    combined = f"{filename} {caption}".strip()
    strip_fn = (
        getattr(utils, "strip_anime_noise", None)
        or getattr(utils, "strip_fansub_tags", None)
        or getattr(search_utils, "strip_fansub_tags", None)
    )
    if callable(strip_fn):
        try:
            cleaned_text = _strip_fansub_crc_local(str(strip_fn(combined) or "").strip())
        except Exception:
            cleaned_text = _strip_fansub_crc_local(combined)
        try:
            cleaned_fn = _strip_fansub_crc_local(str(strip_fn(filename) or "").strip()) if filename else cleaned_text
        except Exception:
            cleaned_fn = _strip_fansub_crc_local(filename) if filename else cleaned_text
    else:
        cleaned_text = _strip_fansub_crc_local(combined)
        cleaned_fn = _strip_fansub_crc_local(filename) if filename else cleaned_text

    # Parse metadata locally
    p_season, p_episode = utils.parse_season_episode(cleaned_fn)
    if p_season is None and p_episode is None:
        se_pair = search_utils.extract_season_episode_pair(cleaned_text)
        if se_pair:
            p_season, p_episode = se_pair

    abs_fn = (
        getattr(utils, "parse_absolute_episode", None)
        or getattr(utils, "parse_abs_episode", None)
        or getattr(search_utils, "extract_absolute_episode", None)
    )
    p_abs = None
    if callable(abs_fn):
        try:
            raw_abs = abs_fn(filename or cleaned_text)
            if isinstance(raw_abs, int) and not isinstance(raw_abs, bool):
                p_abs = raw_abs
        except Exception:
            p_abs = None
    if p_abs is None:
        standalone = search_utils.extract_standalone_episode(cleaned_fn or cleaned_text)
        if standalone is not None:
            p_abs = standalone
        elif p_season == 1 and p_episode is not None and not re.search(r"(?<![a-z0-9])s\s*0*1", cleaned_fn, re.IGNORECASE):
            p_abs = p_episode

    split_base, split_part = utils.parse_split_info(filename or caption)
    split_info = {"base_name": split_base, "part": split_part} if split_base and split_part is not None else None

    year_hits = search_utils.RE_YEAR.findall(cleaned_fn) or search_utils.RE_YEAR.findall(caption)
    p_year = int(year_hits[0]) if year_hits else None

    p_title = utils.get_search_query_from_filename(cleaned_fn) if cleaned_fn else ""
    if p_title:
        p_title = utils.clean_title_prefix(p_title) or p_title
        p_title = p_title.strip(" -_.")

    # Check media classification & badges locally
    guessed_mime = utils.infer_video_mime(filename, telegram_mime="") if filename else ""
    fake_msg = SimpleNamespace(
        id=0,
        document=SimpleNamespace(file_name=filename, mime_type=guessed_mime),
        video=None,
        audio=None,
        caption=caption,
    )
    is_vid = bool(utils.is_video_media(fake_msg, filename=filename))
    resolution = search_utils.parse_video_resolution(combined)
    container = utils.get_container_badge(filename) if filename else ""
    compat_fn = getattr(utils, "is_direct_play_friendly", None)
    if not is_vid:
        direct_play = False
        direct_play_badge = "Not Video"
    elif container == "ZIP":
        direct_play = False
        direct_play_badge = "Archive (No Seek)"
    elif split_info is not None:
        direct_play = False
        direct_play_badge = "Split / HLS"
    elif callable(compat_fn):
        v_guess = "hevc" if re.search(r"(?<![a-z0-9])(?:hevc|x265|h\.?265)(?![a-z0-9])", combined, re.IGNORECASE) else (
            "av1" if re.search(r"(?<![a-z0-9])av0?1(?![a-z0-9])", combined, re.IGNORECASE) else (
                "vp9" if re.search(r"(?<![a-z0-9])vp0?9(?![a-z0-9])", combined, re.IGNORECASE) else (
                    "h264" if re.search(r"(?<![a-z0-9])(?:x264|h\.?264|avc1?)(?![a-z0-9])", combined, re.IGNORECASE) else ""
                )
            )
        )
        a_guess = "dts" if re.search(r"(?<![a-z0-9])(?:dts|truehd)(?![a-z0-9])", combined, re.IGNORECASE) else (
            "aac" if re.search(r"(?<![a-z0-9])(?:aac|mp3|ac[\-_ ]?3)(?![a-z0-9])", combined, re.IGNORECASE) else ""
        )
        hdr_guess = bool(re.search(r"(?<![a-z0-9])(?:hdr10\+?|hdr|dovi|dolby\s*vision)(?![a-z0-9])", combined, re.IGNORECASE))
        try:
            dp_ok, dp_lbl = compat_fn(vcodec=v_guess, acodec=a_guess, hdr=hdr_guess)
        except Exception:
            dp_ok, dp_lbl = True, ""
        if dp_lbl:
            direct_play = bool(dp_ok)
            direct_play_badge = dp_lbl
        elif container in ("MP4", "WEBM", "MOV") and not _INCOMPAT_MEDIA_RE.search(combined):
            direct_play = True
            direct_play_badge = "Direct-Play"
        else:
            direct_play = False
            direct_play_badge = "Remux / Transcode Likely"
    elif container in ("MP4", "WEBM", "MOV") and not _INCOMPAT_MEDIA_RE.search(combined):
        direct_play = True
        direct_play_badge = "Direct-Play"
    else:
        direct_play = False
        direct_play_badge = "Remux / Transcode Likely"

    # Match local override (0 RPCs)
    ov_raw = None
    ov_fn = getattr(cache, "override_match_text", None)
    if callable(ov_fn):
        try:
            ov_raw = ov_fn(combined)
        except Exception:
            ov_raw = None

    ov_info = {"matched": False, "remapped_episode": None}
    remapped_str = None
    if isinstance(ov_raw, dict) and ov_raw.get("match_key"):
        ep_map = _parse_episode_map_loose(ov_raw.get("episode_map"))
        resolve_fn = getattr(cache, "resolve_override_episode", None)
        use_s = p_season if p_season is not None else target_season
        use_e = p_episode if p_episode is not None else target_episode
        use_abs = p_abs if p_abs is not None else target_abs_ep
        if callable(resolve_fn) and ep_map and use_s is not None and use_e is not None:
            try:
                res_map = resolve_fn(ov_raw, use_s, use_e)
                if isinstance(res_map, dict) and res_map.get("mapped"):
                    if res_map.get("target_season") is not None and res_map.get("target_episode") is not None:
                        remapped_str = f"S{int(res_map['target_season']):02d}E{int(res_map['target_episode']):02d}"
                    elif res_map.get("target_abs") is not None:
                        remapped_str = f"abs:{int(res_map['target_abs'])}"
            except Exception:
                remapped_str = _apply_episode_map_fallback(ep_map, use_s, use_e, use_abs)
        else:
            remapped_str = _apply_episode_map_fallback(ep_map, use_s, use_e, use_abs)
        ov_info = {
            "matched": True,
            "match_key": str(ov_raw.get("match_key") or ""),
            "title": str(ov_raw.get("title") or ""),
            "imdb_id": str(ov_raw.get("imdb_id") or ""),
            "anime_id": str(ov_raw.get("anime_id") or ""),
            "year": ov_raw.get("year"),
            "media_type": str(ov_raw.get("media_type") or ""),
            "has_poster_url": bool(ov_raw.get("poster_url")),
            "episode_map": ep_map,
            "remapped_episode": remapped_str,
        }

    # Score with VideoMatcher against threshold 55
    threshold = 55
    score_title = target_title or (ov_info.get("title") if ov_info["matched"] else "")
    score_source = "target" if target_title else ("override" if ov_info["matched"] and ov_info.get("title") else "")
    score = None
    matched = None
    if score_title:
        matcher = search_utils.VideoMatcher(score_threshold=threshold)
        calc_kwargs = {
            "filename": filename,
            "caption": caption,
            "title": score_title,
            "year": target_year,
            "season": target_season,
            "episode": target_episode,
        }
        try:
            sig = inspect.signature(matcher.calculate_match_score)
            if "abs_episode" in sig.parameters:
                calc_kwargs["abs_episode"] = target_abs_ep
        except (TypeError, ValueError):
            pass
        score = int(matcher.calculate_match_score(**calc_kwargs))
        matched = score >= threshold

    # Plain-English verdict
    target_id_match = False
    if target_id and ov_info["matched"]:
        tid_l = target_id.lower()
        target_id_match = tid_l in (
            str(ov_info.get("imdb_id") or "").lower(),
            str(ov_info.get("anime_id") or "").lower(),
        ) and bool(tid_l)

    if not is_vid:
        verdict = "Not recognized as a playable video file (e.g. subtitle, image, or non-video document)."
    elif target_id_match:
        extra = f" and remapped episode to {remapped_str}" if remapped_str else ""
        verdict = f"Matches target ID '{target_id}' via manual override '{ov_info['match_key']}'{extra}."
    elif score is not None and matched:
        extra = f" Override '{ov_info['match_key']}' also matched" + (f" (remapped to {remapped_str})." if remapped_str else ".") if ov_info["matched"] else ""
        verdict = f"Score {score}/100 meets the {threshold} threshold — matches '{score_title}'.{extra}"
    elif score is not None and not matched:
        if score == 0:
            if (
                target_season is not None and target_episode is not None
                and p_season is not None and p_episode is not None
                and (p_season, p_episode) != (target_season, target_episode)
            ):
                verdict = (
                    f"Score 0/100 (below {threshold}): episode mismatch — file looks like "
                    f"S{p_season:02d}E{p_episode:02d}, target is S{target_season:02d}E{target_episode:02d}."
                )
            else:
                verdict = f"Score 0/100 (below {threshold}): target title words for '{score_title}' were not found in the filename or caption."
        elif target_season is None and (p_season is not None and p_episode is not None):
            verdict = f"Score {score}/100 (below {threshold}): file looks like a series episode (S{p_season:02d}E{p_episode:02d}) while target has no season."
        else:
            verdict = f"Score {score}/100 is below the {threshold} threshold for '{score_title}'. Try adding a manual override or checking year/episode."
    elif ov_info["matched"]:
        extra = f" and remapped episode to {remapped_str}" if remapped_str else ""
        verdict = f"Matched manual override '{ov_info['match_key']}'{extra}. Enter a target title to also run VideoMatcher scoring."
    else:
        verdict = "Parsed locally as a video file. Enter a target title (and optional year/season/episode) to see the match score vs 55."

    return {
        "ok": True,
        "input": {
            "filename": filename,
            "caption": caption,
            "target_id": target_id,
            "title": target_title,
            "year": target_year,
            "season": target_season,
            "episode": target_episode,
            "abs_episode": target_abs_ep,
        },
        "cleaned_text": cleaned_text,
        "is_video_media": is_vid,
        "parsed": {
            "title": p_title,
            "year": p_year,
            "season": p_season,
            "episode": p_episode,
            "abs_episode": p_abs,
            "split_info": split_info,
        },
        "media_info": {
            "resolution": resolution,
            "container": container,
            "direct_play": direct_play,
            "direct_play_badge": direct_play_badge,
        },
        "override": ov_info,
        "matcher": {
            "score": score,
            "threshold": threshold,
            "matched": matched,
            "target_title": score_title,
            "target_source": score_source,
        },
        "verdict": verdict,
    }, None


def _suggest_override_from_filename(file_name: str) -> tuple[str, str]:
    import utils

    stripped = _strip_fansub_crc_local(file_name)
    key = utils.get_search_query_from_filename(stripped) or utils.clean_title_prefix(stripped)
    key = re.sub(r"\s+", " ", str(key or "")).strip(" -_.")[:200]
    title = key.title() if key else ""
    return key, title


_GENERIC_FILENAME_RE = re.compile(
    r"^(?:vid(?:eo)?|movie|film|clip|file|img|image|doc(?:ument)?|telegram|tg|untitled|sample|new|temp|part|ep|episode)?[\s._\-0-9a-f]*$",
    re.IGNORECASE,
)
_SPLIT_HINT_RE = re.compile(r"(?:\.(?:00\d|0[1-9]\d)|\.part\s*\d+)\b", re.IGNORECASE)
_BRACKET_GROUP_RE = re.compile(r"\[[^\]]{1,40}\]")
_CRC_HEX_RE = re.compile(r"\[[0-9A-Fa-f]{8}\]")
_SXXEXX_HINT_RE = re.compile(r"\bs\s*\d{1,2}\s*[._\- ]?\s*e\s*\d{1,3}\b|\b\d{1,2}x\d{1,3}\b", re.IGNORECASE)
_LOOSE_EP_HINT_RE = re.compile(r"(?<![a-z0-9])(?:ep(?:isode)?\s*\d{1,4}|-\s*\d{2,4})(?![a-z0-9])", re.IGNORECASE)
_YEAR_HINT_RE = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")


def _explain_unmatched_hint(file_name: str, suggested_key: str = "", media_type: str = "") -> str:
    """Return a short plain-English tip explaining why a file likely missed metadata matching."""
    fn = str(file_name or "").strip()
    stem = re.sub(r"\.[a-z0-9]{2,4}$", "", fn, flags=re.IGNORECASE).strip()
    skey = str(suggested_key or "").strip()
    mtype = str(media_type or "").strip().lower()

    if not skey or len(skey) < 3 or _GENERIC_FILENAME_RE.match(stem):
        return "Generic filename — click Tag File to link the right title."
    if _SPLIT_HINT_RE.search(fn):
        return "Split file part — tag the main title or keep all parts in the same channel."
    if len(_BRACKET_GROUP_RE.findall(fn)) >= 2 or _CRC_HEX_RE.search(fn):
        return "Extra tags or CRC in filename — try Add Override with just the clean title."
    if (mtype == "series" or _LOOSE_EP_HINT_RE.search(stem)) and not _SXXEXX_HINT_RE.search(stem):
        return "No S01E01 tag found — try Add Override with episode remap or Tag File."
    if not _YEAR_HINT_RE.search(stem) and mtype != "series":
        return "No year in filename — try Add Override (with year) or Tag File."
    return "No TMDB/Cinemeta match cached yet — click Add Override or Tag File."


def _normalize_unmatched_items(raw) -> list[dict]:
    label_map = _channel_label_map()
    next_idx = len(label_map) + 1

    def _lbl(chat_id_val, ch_idx_val=None) -> tuple[str, int]:
        nonlocal next_idx
        if ch_idx_val is not None:
            idx = max(1, _safe_int(ch_idx_val, 1))
            return f"Channel {idx}", idx
        ck = str(chat_id_val or "").strip()
        if not ck:
            return "Channel ?", 0
        if ck not in label_map:
            label_map[ck] = f"Channel {next_idx}"
            next_idx += 1
        lbl = label_map[ck]
        try:
            idx = int(lbl.split()[-1])
        except (ValueError, IndexError):
            idx = 0
        return lbl, idx

    rows = raw.get("items", []) if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
    items = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        file_name = _CTRL_RE.sub(" ", str(r.get("file_name") or r.get("filename") or "")).strip()[:240]
        if not file_name:
            continue
        s_key_raw = r.get("suggested_match_key") or r.get("suggested_key") or ""
        s_title_raw = r.get("suggested_title") or ""
        auto_k, auto_t = _suggest_override_from_filename(file_name)
        if not s_key_raw:
            s_key_raw = auto_k
        if not s_title_raw:
            s_title_raw = str(s_key_raw).title() if s_key_raw else auto_t
        lbl, cidx = _lbl(r.get("chat_id"), r.get("channel_index"))
        clean_key = _CTRL_RE.sub(" ", str(s_key_raw)).strip()[:200]
        clean_mtype = _CTRL_RE.sub("", str(r.get("media_type") or "")).strip().lower()[:16]
        raw_hint = str(r.get("hint") or "").strip()
        hint_text = _CTRL_RE.sub(" ", raw_hint).strip()[:160] if raw_hint else _explain_unmatched_hint(
            file_name, suggested_key=clean_key, media_type=clean_mtype
        )
        items.append({
            "channel_label": lbl,
            "channel_index": cidx,
            "msg_id": max(0, _safe_int(r.get("msg_id"), 0)),
            "file_name": file_name,
            "file_size": max(0, _safe_int(r.get("file_size"), 0)),
            "reason": _CTRL_RE.sub(" ", str(r.get("reason") or "unmatched")).strip()[:40],
            "hint": hint_text,
            "suggested_key": clean_key,
            "suggested_match_key": clean_key,
            "suggested_title": _CTRL_RE.sub(" ", str(s_title_raw)).strip()[:200],
            "year": r.get("year") if isinstance(r.get("year"), int) else None,
            "media_type": clean_mtype,
        })
    return items


def _list_unmatched_fallback(limit: int = 100) -> list[dict]:
    if getattr(cache, "conn", None) is None:
        return []
    safe_limit = max(1, min(int(limit or 100), 200))
    with cache._db_lock:
        rows = cache.conn.execute(
            """
            SELECT m.chat_id, m.msg_id, m.file_name, m.file_size
            FROM channel_messages m
            LEFT JOIN show_map s ON s.chat_id = m.chat_id AND s.msg_id = m.msg_id
            WHERE m.file_name IS NOT NULL AND TRIM(m.file_name) != ''
              AND s.msg_id IS NULL
            ORDER BY m.date DESC, m.msg_id DESC
            LIMIT ?
            """,
            (safe_limit,),
        ).fetchall()
    out = []
    ov_fn = getattr(cache, "override_match_text", None)
    for chat_id, msg_id, file_name, file_size in rows:
        fn = str(file_name or "")
        if callable(ov_fn):
            try:
                if ov_fn(fn):
                    continue
            except Exception:
                pass
        out.append({
            "chat_id": str(chat_id or ""),
            "msg_id": int(msg_id or 0),
            "file_name": fn,
            "file_size": int(file_size or 0),
            "reason": "unmatched",
        })
    return out


@router.post("/configure/match-test")
async def configure_match_test(request: Request):
    _check_wizard_enabled()
    if _is_form_content_type(request):
        return _apply_security_headers(JSONResponse({"detail": "Unsupported content type"}, status_code=415))
    if not _authorized(request):
        return _apply_security_headers(JSONResponse({"detail": "Unauthorized"}, status_code=403))
    csrf_err = _check_csrf(request)
    if csrf_err is not None:
        return csrf_err
    body, err_resp = await _read_json_limited(request, MAX_SMALL_BODY_BYTES)
    if err_resp is not None:
        return err_resp
    try:
        result, err_msg = await asyncio.to_thread(_run_match_test_local, body)
        if err_msg or result is None:
            return _apply_security_headers(
                JSONResponse({"ok": False, "detail": err_msg or "Invalid match-test payload."}, status_code=400)
            )
        return _apply_security_headers(JSONResponse(result))
    except Exception as e:
        logger.error(f"Match test failed: {_sanitize_error(e)}")
        return _apply_security_headers(
            JSONResponse({"ok": False, "detail": "Match test failed."}, status_code=500)
        )


@router.get("/configure/unmatched")
async def configure_unmatched(request: Request, limit: int = 100):
    _check_wizard_enabled()
    if not _authorized(request):
        return _apply_security_headers(JSONResponse({"detail": "Unauthorized"}, status_code=403))
    safe_limit = max(1, min(_safe_int(limit, 100), 200))
    try:
        fn = getattr(cache, "list_unmatched_media", None)
        if callable(fn):
            try:
                sig = inspect.signature(fn)
                if "limit" in sig.parameters:
                    raw = await asyncio.to_thread(fn, limit=safe_limit)
                else:
                    raw = await asyncio.to_thread(fn)
            except (TypeError, ValueError):
                raw = await asyncio.to_thread(fn)
        else:
            raw = await asyncio.to_thread(_list_unmatched_fallback, safe_limit)
        items = _normalize_unmatched_items(raw)[:safe_limit]
        return _apply_security_headers(JSONResponse({"ok": True, "count": len(items), "items": items}))
    except Exception as e:
        logger.error(f"Failed to list unmatched media: {_sanitize_error(e)}")
        return _apply_security_headers(
            JSONResponse({"ok": False, "detail": "Failed to list unmatched files."}, status_code=500)
        )


@router.get("/configure/profiles")
async def configure_list_profiles(request: Request):
    _check_wizard_enabled()
    if not _authorized(request):
        return _apply_security_headers(JSONResponse({"detail": "Unauthorized"}, status_code=403))
    fn = getattr(cache, "list_profile_prefs", None)
    items = await asyncio.to_thread(fn) if callable(fn) else []
    return _apply_security_headers(JSONResponse({"ok": True, "profiles": items}))


@router.post("/configure/profiles")
async def configure_save_profile(request: Request):
    _check_wizard_enabled()
    if not _authorized(request):
        return _apply_security_headers(JSONResponse({"detail": "Unauthorized"}, status_code=403))
    csrf_err = _check_csrf(request)
    if csrf_err is not None:
        return csrf_err
    if _is_form_content_type(request):
        return _apply_security_headers(JSONResponse({"detail": "Unsupported content type"}, status_code=415))
    try:
        raw_body = await request.body()
        if len(raw_body) > 4096:
            return _apply_security_headers(JSONResponse({"ok": False, "detail": "Payload too large."}, status_code=413))
        payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}
    except Exception:
        return _apply_security_headers(JSONResponse({"ok": False, "detail": "Invalid JSON body."}, status_code=400))
    if not isinstance(payload, dict):
        return _apply_security_headers(JSONResponse({"ok": False, "detail": "Expected JSON object."}, status_code=400))

    raw_profile = str(payload.get("profile") or "").strip()
    max_quality = str(payload.get("max_quality") or "").strip()
    sort_order = str(payload.get("sort_order") or "best").strip()
    try:
        saved = await asyncio.to_thread(cache.set_profile_prefs, raw_profile, max_quality, sort_order)
        return _apply_security_headers(JSONResponse({"ok": True, "profile": saved}))
    except ValueError as ve:
        return _apply_security_headers(JSONResponse({"ok": False, "detail": str(ve)}, status_code=400))
    except Exception as e:
        logger.error(f"Failed saving profile rule: {_sanitize_error(e)}")
        return _apply_security_headers(
            JSONResponse({"ok": False, "detail": "Failed to save profile rule."}, status_code=500)
        )


@router.delete("/configure/profiles/{profile}")
async def configure_delete_profile(profile: str, request: Request):
    _check_wizard_enabled()
    if _is_form_content_type(request):
        return _apply_security_headers(JSONResponse({"detail": "Unsupported content type"}, status_code=415))
    if not _authorized(request):
        return _apply_security_headers(JSONResponse({"detail": "Unauthorized"}, status_code=403))
    csrf_err = _check_csrf(request)
    if csrf_err is not None:
        return csrf_err
    clean_p = cache.normalize_profile(profile) if callable(getattr(cache, "normalize_profile", None)) else ""
    if not clean_p or clean_p != str(profile or "").strip().lower():
        return _apply_security_headers(JSONResponse({"ok": False, "detail": "Invalid profile name."}, status_code=400))
    try:
        deleted = await asyncio.to_thread(cache.delete_profile_prefs, clean_p)
        return _apply_security_headers(JSONResponse({"ok": True, "deleted": bool(deleted), "profile": clean_p}))
    except Exception as e:
        logger.error(f"Failed deleting profile rule: {_sanitize_error(e)}")
        return _apply_security_headers(
            JSONResponse({"ok": False, "detail": "Failed to delete profile rule."}, status_code=500)
        )


@router.get("/configure/export")
async def configure_export(request: Request):
    _check_wizard_enabled()
    if not _authorized(request):
        return _apply_security_headers(JSONResponse({"detail": "Unauthorized"}, status_code=403))
    data = config_store.export_tuning_settings()
    resp = JSONResponse(
        data,
        headers={"Content-Disposition": 'attachment; filename="addon-tuning-settings.json"'},
    )
    return _apply_security_headers(resp)


@router.post("/configure/import")
async def configure_import(request: Request):
    _check_wizard_enabled()
    if _is_form_content_type(request):
        return _apply_security_headers(JSONResponse({"detail": "Unsupported content type"}, status_code=415))
    if not _authorized(request):
        return _apply_security_headers(JSONResponse({"detail": "Unauthorized"}, status_code=403))
    csrf_err = _check_csrf(request)
    if csrf_err is not None:
        return csrf_err

    body, err_resp = await _read_json_limited(request, MAX_IMPORT_BYTES)
    if err_resp is not None:
        return err_resp
    if not isinstance(body, dict):
        return _apply_security_headers(
            JSONResponse({"ok": False, "detail": "Import payload must be a JSON object."}, status_code=400)
        )

    valid, errors = config_store.validate_import_settings(body)
    if errors:
        first_err = next(iter(errors.values()))
        return _apply_security_headers(
            JSONResponse({"ok": False, "errors": errors, "detail": first_err}, status_code=400)
        )
    if not valid:
        return _apply_security_headers(
            JSONResponse({"ok": False, "detail": "No valid exportable tuning keys found."}, status_code=400)
        )

    ignored_count = sum(1 for k in body.keys() if k not in config_store.EXPORTABLE_KEYS)

    async with _save_lock:
        existing = config_store.load_file_config()
        merged = dict(existing)
        merged.update(valid)
        saved_ok = await asyncio.to_thread(config_store.save_file_config, merged)
        if not saved_ok:
            return _apply_security_headers(
                JSONResponse({"ok": False, "detail": "Failed to write config file"}, status_code=500)
            )
        Config.apply_file_overrides()
        try:
            import gdrive as _gdrive_mod
            _gdrive_mod.gdrive_client.clear_cache()
        except Exception:
            pass
        try:
            import metadata as _meta_mod
            _meta_mod.clear_l1_cache()
        except Exception:
            pass

    return _apply_security_headers(
        JSONResponse({
            "ok": True,
            "applied": sorted(valid.keys()),
            "values": valid,
            "count": len(valid),
            "ignored_count": ignored_count,
        })
    )


@router.post("/configure/test-rclone")
async def configure_test_rclone(request: Request):
    global _last_rclone_test_at
    _check_wizard_enabled()
    if _is_form_content_type(request):
        return _apply_security_headers(JSONResponse({"detail": "Unsupported content type"}, status_code=415))
    if not _authorized(request):
        return _apply_security_headers(JSONResponse({"detail": "Unauthorized"}, status_code=403))
    csrf_err = _check_csrf(request)
    if csrf_err is not None:
        return csrf_err
    if _rclone_test_lock.locked():
        return _apply_security_headers(
            JSONResponse(
                {"ok": False, "detail": "An rclone connection test is already running. Please wait."},
                status_code=429,
                headers={"Retry-After": "5"},
            )
        )
    now = time.monotonic()
    elapsed = now - _last_rclone_test_at
    if _last_rclone_test_at > 0 and elapsed < TEST_COOLDOWN_SEC:
        wait_s = max(1, int(TEST_COOLDOWN_SEC - elapsed) + 1)
        return _apply_security_headers(
            JSONResponse(
                {"ok": False, "detail": f"Please wait {wait_s}s before testing again."},
                status_code=429,
                headers={"Retry-After": str(wait_s)},
            )
        )
    async with _rclone_test_lock:
        _last_rclone_test_at = time.monotonic()
        try:
            import gdrive as _gdrive_mod
            res = await _gdrive_mod.gdrive_client.test_connection()
            return _apply_security_headers(JSONResponse(res, status_code=200 if res.get("ok") else 502))
        except Exception as e:
            return _apply_security_headers(
                JSONResponse({"ok": False, "detail": _sanitize_error(e)}, status_code=500)
            )


def _get_channel_display_items() -> list[dict]:
    """Return neutral channel metadata [{'id': str, 'index': int, 'label': 'Channel N'}]."""
    items: list[dict] = []
    try:
        from tg_client import tg_client_manager
        fn = getattr(tg_client_manager, "get_channel_display_list", None)
        if callable(fn):
            raw = fn()
            if isinstance(raw, list):
                for idx, entry in enumerate(raw, start=1):
                    if isinstance(entry, dict) and entry.get("id") not in (None, ""):
                        cidx = max(1, _safe_int(entry.get("index"), idx))
                        items.append({
                            "id": str(entry["id"]).strip(),
                            "index": cidx,
                            "label": f"Channel {cidx}",
                        })
    except Exception:
        items = []
    if not items:
        raw_cfg = str(getattr(Config, "TELEGRAM_CHANNEL_ID", "") or "")
        for idx, part in enumerate((p.strip() for p in raw_cfg.split(",") if p.strip()), start=1):
            items.append({"id": part, "index": idx, "label": f"Channel {idx}"})
    return items


def _public_channel_list(items: Optional[list[dict]] = None) -> list[dict]:
    src = items if isinstance(items, list) else _get_channel_display_items()
    return [
        {"index": max(1, _safe_int(it.get("index"), idx)), "label": f"Channel {max(1, _safe_int(it.get('index'), idx))}"}
        for idx, it in enumerate(src, start=1)
        if isinstance(it, dict)
    ]


def _resolve_channel_index(channel_index: int) -> Optional[str]:
    if isinstance(channel_index, bool) or not isinstance(channel_index, int) or channel_index <= 0:
        return None
    items = _get_channel_display_items()
    configured_ids = [it["id"] for it in items]
    res_fn = getattr(cache, "resolve_channel_index_to_chat_id", None)
    if callable(res_fn):
        try:
            resolved = res_fn(channel_index, configured_chat_ids=configured_ids)
            return str(resolved).strip() if resolved not in (None, "") else None
        except Exception:
            return None
    for it in items:
        if it["index"] == channel_index:
            return it["id"]
    return None


def _channel_index_for_chat_id(chat_id_raw) -> tuple[int, str]:
    key = str(chat_id_raw or "").strip()
    if not key:
        return 0, "All channels"
    items = _get_channel_display_items()
    for it in items:
        if it["id"] == key:
            return it["index"], it["label"]
    key_l = key.lower()
    for it in items:
        if it["id"].lower() == key_l:
            return it["index"], it["label"]
    return 0, "Selected channel"


def _is_unsafe_channel_label(lbl: str) -> bool:
    s = (lbl or "").strip()
    return not s or s.startswith("-100") or s.lstrip("-").isdigit() or s.startswith("@")


def _mask_tag_dict(tag: Optional[dict]) -> Optional[dict]:
    if not isinstance(tag, dict):
        return None
    out = dict(tag)
    raw_cid = out.pop("chat_id", None)
    raw_cf = out.pop("channel_filter", None)
    raw_cidx = out.get("channel_index")
    cidx = _safe_int(raw_cidx, 0) if raw_cidx not in (None, "") else 0
    lbl = str(out.get("channel_label") or "").strip()
    if cidx > 0:
        lbl = f"Channel {cidx}"
    elif raw_cid not in (None, ""):
        cidx, lbl = _channel_index_for_chat_id(raw_cid)
    elif raw_cf not in (None, ""):
        cidx, lbl = _channel_index_for_chat_id(raw_cf)
    elif _is_unsafe_channel_label(lbl):
        lbl = "Channel ?"
    out["channel_index"] = cidx
    out["channel_label"] = lbl
    return out


def _mask_upload_session(session: Optional[dict]) -> Optional[dict]:
    if not isinstance(session, dict):
        return None
    out = dict(session)
    raw_cf = out.pop("channel_filter", "")
    out.pop("chat_id", None)
    out.pop("last_split_key", None)
    out.pop("undo_stack", None)
    raw_cidx = out.get("channel_index")
    cidx = _safe_int(raw_cidx, 0) if raw_cidx not in (None, "") else 0
    if cidx > 0:
        out["channel_index"] = cidx
        out["channel_label"] = f"Channel {cidx}"
    elif raw_cf not in (None, ""):
        cf_idx, cf_lbl = _channel_index_for_chat_id(raw_cf)
        out["channel_index"] = cf_idx
        out["channel_label"] = cf_lbl
    else:
        out["channel_index"] = 0
        out["channel_label"] = "All channels"
    if isinstance(out.get("last_tag"), dict):
        out["last_tag"] = _mask_tag_dict(out["last_tag"])
    if isinstance(out.get("last_tagged"), dict):
        out["last_tagged"] = _mask_tag_dict(out["last_tagged"])
    if isinstance(out.get("tagged_items"), list):
        out["tagged_items"] = [_mask_tag_dict(t) for t in out["tagged_items"] if isinstance(t, dict)]
    return out


def _validate_upload_meta_fields(body: dict, default_media_type: str = "series") -> tuple[dict, list[str]]:
    errors: list[str] = []

    def _clean_str(key: str, max_len: int, replace_ctrl: str = "") -> str:
        raw = body.get(key, "")
        if raw is None:
            return ""
        if not isinstance(raw, str):
            errors.append(f"{key} must be a string.")
            return ""
        val = _CTRL_RE.sub(replace_ctrl, raw).strip()
        if len(val) > max_len:
            errors.append(f"{key} must be at most {max_len} characters.")
            return ""
        return val

    title = _clean_str("title", 200)
    imdb_id = _clean_str("imdb_id", 16).lower()
    if imdb_id and not _OVERRIDE_IMDB_RE.match(imdb_id):
        errors.append("imdb_id must match tt followed by 4 to 12 digits.")
    anime_id = _clean_str("anime_id", 32).lower()
    if anime_id and not _OVERRIDE_ANIME_ID_RE.match(anime_id):
        errors.append("anime_id must match kitsu:123, anilist:123, or mal:123.")

    raw_year = body.get("year")
    year = None
    if raw_year not in (None, ""):
        parsed_year = config_store._parse_strict_int(raw_year)
        if parsed_year is None or parsed_year < 1900 or parsed_year > 2100:
            errors.append("year must be an integer between 1900 and 2100.")
        else:
            year = parsed_year

    raw_mt = body.get("media_type", default_media_type)
    if raw_mt in (None, ""):
        media_type = default_media_type
    elif not isinstance(raw_mt, str):
        errors.append("media_type must be 'movie' or 'series'.")
        media_type = default_media_type
    else:
        media_type = raw_mt.strip().lower()
        if media_type not in ("movie", "series"):
            errors.append("media_type must be 'movie' or 'series'.")

    raw_season = body.get("season")
    season = None
    if raw_season not in (None, ""):
        parsed_s = config_store._parse_strict_int(raw_season)
        if parsed_s is None or parsed_s < 0 or parsed_s > 99:
            errors.append("season must be an integer between 0 and 99.")
        else:
            season = parsed_s

    raw_poster = body.get("poster_url", "")
    poster_url = ""
    if raw_poster is None:
        poster_url = ""
    elif not isinstance(raw_poster, str):
        errors.append("poster_url must be a string.")
    else:
        poster_url = raw_poster.strip()
        if poster_url:
            if len(poster_url) > 500:
                errors.append("poster_url must be at most 500 characters.")
            elif _CTRL_OR_WS_RE.search(poster_url):
                errors.append("poster_url must not contain whitespace or control characters.")
            else:
                parsed_url = urlparse(poster_url)
                if parsed_url.scheme.lower() != "https" or not parsed_url.netloc:
                    errors.append("poster_url must start with https:// and include a valid host.")

    description = _clean_str("description", 1000, replace_ctrl=" ")
    notes = _clean_str("notes", 200, replace_ctrl=" ")

    return {
        "title": title,
        "imdb_id": imdb_id,
        "anime_id": anime_id,
        "year": year,
        "media_type": media_type,
        "season": season,
        "poster_url": poster_url,
        "description": description,
        "notes": notes,
    }, errors


def _validate_upload_session_payload(body) -> tuple[Optional[dict], list[str]]:
    if not isinstance(body, dict):
        return None, ["Invalid JSON object."]
    meta, errors = _validate_upload_meta_fields(body, default_media_type="series")

    raw_next_ep = body.get("next_episode")
    next_episode = None
    if raw_next_ep not in (None, ""):
        parsed_ep = config_store._parse_strict_int(raw_next_ep)
        if parsed_ep is None or parsed_ep < 0 or parsed_ep > 9999:
            errors.append("next_episode must be an integer between 0 and 9999.")
        else:
            next_episode = parsed_ep

    raw_auto = body.get("auto_increment", True)
    if raw_auto is None:
        auto_increment = True
    elif isinstance(raw_auto, bool):
        auto_increment = raw_auto
    elif isinstance(raw_auto, str) and raw_auto.strip().lower() in ("true", "false", "1", "0"):
        auto_increment = raw_auto.strip().lower() in ("true", "1")
    else:
        errors.append("auto_increment must be a boolean.")
        auto_increment = True

    raw_ch = body.get("channel_index")
    channel_index = 0
    if raw_ch not in (None, "", 0, "0"):
        parsed_ch = config_store._parse_strict_int(raw_ch)
        if parsed_ch is None or parsed_ch < 0:
            errors.append("channel_index must be a non-negative integer.")
        else:
            channel_index = parsed_ch

    raw_dur = body.get("duration_minutes")
    duration_minutes = 30
    if raw_dur not in (None, ""):
        parsed_dur = config_store._parse_strict_int(raw_dur)
        if parsed_dur is None or parsed_dur < 1 or parsed_dur > 1440:
            errors.append("duration_minutes must be an integer between 1 and 1440.")
        else:
            duration_minutes = parsed_dur

    if errors:
        return None, errors
    meta["next_episode"] = next_episode
    meta["auto_increment"] = auto_increment
    meta["channel_index"] = channel_index
    meta["duration_minutes"] = duration_minutes
    return meta, []


def _validate_quick_tag_payload(body) -> tuple[Optional[dict], list[str]]:
    if not isinstance(body, dict):
        return None, ["Invalid JSON object."]
    meta, errors = _validate_upload_meta_fields(body, default_media_type="movie")

    parsed_ch = config_store._parse_strict_int(body.get("channel_index"))
    if parsed_ch is None or parsed_ch <= 0:
        errors.append("channel_index must be a positive integer.")
        channel_index = 0
    else:
        channel_index = parsed_ch

    parsed_msg = config_store._parse_strict_int(body.get("msg_id"))
    if parsed_msg is None or parsed_msg <= 0:
        errors.append("msg_id must be a positive integer.")
        msg_id = 0
    else:
        msg_id = parsed_msg

    raw_ep = body.get("episode")
    episode = None
    if raw_ep not in (None, ""):
        parsed_ep = config_store._parse_strict_int(raw_ep)
        if parsed_ep is None or parsed_ep < 0 or parsed_ep > 9999:
            errors.append("episode must be an integer between 0 and 9999.")
        else:
            episode = parsed_ep

    raw_sid = body.get("session_id", "")
    session_id = ""
    if raw_sid is None:
        session_id = ""
    elif not isinstance(raw_sid, str):
        errors.append("session_id must be a string.")
    else:
        session_id = _CTRL_RE.sub("", raw_sid).strip()[:100]

    if not meta["title"] and not meta["imdb_id"] and not meta["anime_id"]:
        errors.append("Provide a title, imdb_id, or anime_id.")

    if errors:
        return None, errors
    meta["channel_index"] = channel_index
    meta["msg_id"] = msg_id
    meta["episode"] = episode
    meta["session_id"] = session_id
    return meta, []


@router.get("/configure/upload-session")
async def configure_get_upload_session(request: Request):
    _check_wizard_enabled()
    if not _authorized(request):
        return _apply_security_headers(JSONResponse({"detail": "Unauthorized"}, status_code=403))
    try:
        get_fn = getattr(cache, "upload_session_get", None)
        raw = get_fn() if callable(get_fn) else None
        return _apply_security_headers(
            JSONResponse({
                "ok": True,
                "session": _mask_upload_session(raw),
                "channels": _public_channel_list(),
            })
        )
    except Exception as e:
        logger.error(f"Failed to read upload session: {_sanitize_error(e)}")
        return _apply_security_headers(
            JSONResponse({"ok": False, "detail": "Failed to read upload session"}, status_code=500)
        )


@router.post("/configure/upload-session/start")
async def configure_start_upload_session(request: Request):
    _check_wizard_enabled()
    if _is_form_content_type(request):
        return _apply_security_headers(JSONResponse({"detail": "Unsupported content type"}, status_code=415))
    if not _authorized(request):
        return _apply_security_headers(JSONResponse({"detail": "Unauthorized"}, status_code=403))
    csrf_err = _check_csrf(request)
    if csrf_err is not None:
        return csrf_err
    body, err_resp = await _read_json_limited(request, MAX_SMALL_BODY_BYTES)
    if err_resp is not None:
        return err_resp

    cleaned, errors = _validate_upload_session_payload(body)
    if errors or cleaned is None:
        return _apply_security_headers(
            JSONResponse({"ok": False, "errors": errors, "detail": errors[0] if errors else "Invalid session"}, status_code=400)
        )

    channel_filter = ""
    if cleaned["channel_index"] > 0:
        resolved = _resolve_channel_index(cleaned["channel_index"])
        if not resolved:
            return _apply_security_headers(
                JSONResponse({"ok": False, "detail": "Unknown channel index."}, status_code=400)
            )
        channel_filter = resolved

    start_fn = getattr(cache, "upload_session_start", None)
    if not callable(start_fn):
        return _apply_security_headers(
            JSONResponse({"ok": False, "detail": "Upload tagging store unavailable"}, status_code=503)
        )
    try:
        sess = start_fn(
            title=cleaned["title"],
            imdb_id=cleaned["imdb_id"],
            anime_id=cleaned["anime_id"],
            year=cleaned["year"],
            media_type=cleaned["media_type"],
            season=cleaned["season"],
            next_episode=cleaned["next_episode"],
            auto_increment=cleaned["auto_increment"],
            channel_filter=channel_filter,
            poster_url=cleaned["poster_url"],
            description=cleaned["description"],
            notes=cleaned["notes"],
            duration_minutes=cleaned["duration_minutes"],
        )
        return _apply_security_headers(
            JSONResponse({"ok": True, "session": _mask_upload_session(sess)})
        )
    except ValueError as ve:
        return _apply_security_headers(
            JSONResponse({"ok": False, "detail": _sanitize_error(ve)}, status_code=400)
        )
    except Exception as e:
        logger.error(f"Failed to start upload session: {_sanitize_error(e)}")
        return _apply_security_headers(
            JSONResponse({"ok": False, "detail": "Failed to start upload session"}, status_code=500)
        )


@router.post("/configure/upload-session/stop")
async def configure_stop_upload_session(request: Request):
    _check_wizard_enabled()
    if _is_form_content_type(request):
        return _apply_security_headers(JSONResponse({"detail": "Unsupported content type"}, status_code=415))
    if not _authorized(request):
        return _apply_security_headers(JSONResponse({"detail": "Unauthorized"}, status_code=403))
    csrf_err = _check_csrf(request)
    if csrf_err is not None:
        return csrf_err
    _, err_resp = await _read_json_limited(request, MAX_SMALL_BODY_BYTES, allow_empty=True)
    if err_resp is not None:
        return err_resp

    stop_fn = getattr(cache, "upload_session_stop", None)
    if not callable(stop_fn):
        return _apply_security_headers(
            JSONResponse({"ok": False, "detail": "Upload tagging store unavailable"}, status_code=503)
        )
    try:
        stopped = bool(stop_fn())
        return _apply_security_headers(JSONResponse({"ok": True, "stopped": stopped}))
    except Exception as e:
        logger.error(f"Failed to stop upload session: {_sanitize_error(e)}")
        return _apply_security_headers(
            JSONResponse({"ok": False, "detail": "Failed to stop upload session"}, status_code=500)
        )


@router.post("/configure/upload-session/undo")
async def configure_undo_upload_session(request: Request):
    _check_wizard_enabled()
    if _is_form_content_type(request):
        return _apply_security_headers(JSONResponse({"detail": "Unsupported content type"}, status_code=415))
    if not _authorized(request):
        return _apply_security_headers(JSONResponse({"detail": "Unauthorized"}, status_code=403))
    csrf_err = _check_csrf(request)
    if csrf_err is not None:
        return csrf_err
    _, err_resp = await _read_json_limited(request, MAX_SMALL_BODY_BYTES, allow_empty=True)
    if err_resp is not None:
        return err_resp

    undo_fn = getattr(cache, "upload_session_undo_last", None)
    if not callable(undo_fn):
        return _apply_security_headers(
            JSONResponse({"ok": False, "detail": "Upload tagging store unavailable"}, status_code=503)
        )
    try:
        undone = undo_fn()
        get_fn = getattr(cache, "upload_session_get", None)
        sess = get_fn() if callable(get_fn) else None
        return _apply_security_headers(
            JSONResponse({
                "ok": True,
                "undone": _mask_tag_dict(undone),
                "session": _mask_upload_session(sess),
            })
        )
    except Exception as e:
        logger.error(f"Failed to undo last upload tag: {_sanitize_error(e)}")
        return _apply_security_headers(
            JSONResponse({"ok": False, "detail": "Failed to undo last upload tag"}, status_code=500)
        )


@router.get("/configure/upload-tags")
async def configure_list_upload_tags(request: Request, limit: int = 200):
    _check_wizard_enabled()
    if not _authorized(request):
        return _apply_security_headers(JSONResponse({"detail": "Unauthorized"}, status_code=403))
    safe_limit = max(1, min(_safe_int(limit, 200), 200))
    try:
        list_fn = getattr(cache, "upload_tag_list", None)
        raw = list_fn(limit=safe_limit, mask_channels=True) if callable(list_fn) else []
        if not isinstance(raw, list):
            raw = []
        tags = [_mask_tag_dict(t) for t in raw if isinstance(t, dict)]
        return _apply_security_headers(JSONResponse({"ok": True, "tags": tags}))
    except Exception as e:
        logger.error(f"Failed to list upload tags: {_sanitize_error(e)}")
        return _apply_security_headers(
            JSONResponse({"ok": False, "detail": "Failed to list upload tags"}, status_code=500)
        )


@router.post("/configure/upload-tags")
async def configure_set_upload_tag(request: Request):
    _check_wizard_enabled()
    if _is_form_content_type(request):
        return _apply_security_headers(JSONResponse({"detail": "Unsupported content type"}, status_code=415))
    if not _authorized(request):
        return _apply_security_headers(JSONResponse({"detail": "Unauthorized"}, status_code=403))
    csrf_err = _check_csrf(request)
    if csrf_err is not None:
        return csrf_err
    body, err_resp = await _read_json_limited(request, MAX_SMALL_BODY_BYTES)
    if err_resp is not None:
        return err_resp

    cleaned, errors = _validate_quick_tag_payload(body)
    if errors or cleaned is None:
        return _apply_security_headers(
            JSONResponse({"ok": False, "errors": errors, "detail": errors[0] if errors else "Invalid tag"}, status_code=400)
        )

    chat_id = _resolve_channel_index(cleaned["channel_index"])
    if not chat_id:
        return _apply_security_headers(
            JSONResponse({"ok": False, "detail": "Unknown channel index."}, status_code=404)
        )

    set_fn = getattr(cache, "upload_tag_set", None)
    if not callable(set_fn):
        return _apply_security_headers(
            JSONResponse({"ok": False, "detail": "Upload tagging store unavailable"}, status_code=503)
        )
    try:
        saved = set_fn(
            chat_id,
            cleaned["msg_id"],
            title=cleaned["title"],
            imdb_id=cleaned["imdb_id"],
            anime_id=cleaned["anime_id"],
            year=cleaned["year"],
            media_type=cleaned["media_type"],
            season=cleaned["season"],
            episode=cleaned["episode"],
            poster_url=cleaned["poster_url"],
            description=cleaned["description"],
            notes=cleaned["notes"],
            session_id=cleaned["session_id"],
        )
        return _apply_security_headers(JSONResponse({"ok": True, "tag": _mask_tag_dict(saved)}))
    except ValueError as ve:
        return _apply_security_headers(
            JSONResponse({"ok": False, "detail": _sanitize_error(ve)}, status_code=400)
        )
    except Exception as e:
        logger.error(f"Failed to save upload tag: {_sanitize_error(e)}")
        return _apply_security_headers(
            JSONResponse({"ok": False, "detail": "Failed to save upload tag"}, status_code=500)
        )


@router.delete("/configure/upload-tags/{channel_index}/{msg_id}")
async def configure_delete_upload_tag(channel_index: str, msg_id: str, request: Request):
    _check_wizard_enabled()
    if _is_form_content_type(request):
        return _apply_security_headers(JSONResponse({"detail": "Unsupported content type"}, status_code=415))
    if not _authorized(request):
        return _apply_security_headers(JSONResponse({"detail": "Unauthorized"}, status_code=403))
    csrf_err = _check_csrf(request)
    if csrf_err is not None:
        return csrf_err

    cidx = config_store._parse_strict_int(channel_index)
    mid = config_store._parse_strict_int(msg_id)
    if cidx is None or cidx <= 0 or mid is None or mid <= 0:
        return _apply_security_headers(
            JSONResponse({"ok": False, "detail": "Invalid channel_index or msg_id."}, status_code=400)
        )

    chat_id = _resolve_channel_index(cidx)
    if not chat_id:
        return _apply_security_headers(
            JSONResponse({"ok": False, "detail": "Unknown channel index."}, status_code=404)
        )

    del_fn = getattr(cache, "upload_tag_delete", None)
    if not callable(del_fn):
        return _apply_security_headers(
            JSONResponse({"ok": False, "detail": "Upload tagging store unavailable"}, status_code=503)
        )
    try:
        deleted = bool(del_fn(chat_id, mid))
        if not deleted:
            return _apply_security_headers(
                JSONResponse({"ok": False, "detail": "Upload tag not found."}, status_code=404)
            )
        return _apply_security_headers(JSONResponse({"ok": True, "deleted": True}))
    except Exception as e:
        logger.error(f"Failed to delete upload tag: {_sanitize_error(e)}")
        return _apply_security_headers(
            JSONResponse({"ok": False, "detail": "Failed to delete upload tag"}, status_code=500)
        )


