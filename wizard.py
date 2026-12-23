"""
Web configuration wizard (/configure) for setting up credentials and options
from a browser without editing environment variables.
"""

import asyncio
import hashlib
import json
import logging
import math
import os
import re
import secrets
import shutil
import threading
import time
from typing import Callable, Optional
from urllib.parse import quote, urlparse

import markupsafe
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse

import cache
import config_store
from config import Config

logger = logging.getLogger("wizard")

router = APIRouter()

WIZARD_COOKIE = "tg_wizard_session"
SESSION_TTL = 12 * 3600
MAX_SESSIONS = 50
LOGIN_WINDOW_SEC = 300
LOGIN_MAX_PER_IP = 5
LOGIN_MAX_GLOBAL = 25
MAX_FAILED_IPS = 1024
TEST_COOLDOWN_SEC = 5.0
MAX_IMPORT_BYTES = 65_536
_FORM_CONTENT_TYPES = (
    "application/x-www-form-urlencoded",
    "multipart/form-data",
    "text/plain",
)

# Maps sha256(token) -> expiry epoch seconds (never stores raw session tokens).
_sessions: dict[str, float] = {}
_failed_logins: dict[str, list[float]] = {}
_global_failed_logins: list[float] = []
_on_reconfigure: Optional[Callable] = None
_save_lock = asyncio.Lock()
_test_lock = asyncio.Lock()
_resync_lock = asyncio.Lock()
_last_test_at = 0.0
_setup_token_log_lock = threading.Lock()
_logged_setup_token_id: Optional[tuple[str, str]] = None

_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")
_OVERRIDE_IMDB_RE = re.compile(r"^tt\d{4,12}$")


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


def _client_ip(request: Request) -> str:
    if getattr(Config, "TRUST_PROXY_HEADERS", False):
        xff = request.headers.get("x-forwarded-for", "")
        if xff:
            parts = [p.strip() for p in xff.split(",") if p.strip()]
            if parts:
                try:
                    hops = max(1, int(getattr(Config, "TRUST_PROXY_HOPS", 1)))
                except (TypeError, ValueError):
                    hops = 1
                idx = max(0, len(parts) - hops)
                ip = _CTRL_RE.sub("", parts[idx])[:64]
                if ip:
                    return ip
    if request.client and request.client.host:
        return _CTRL_RE.sub("", request.client.host)[:64]
    return "?"


def _prune_failed_logins(now: float):
    global _global_failed_logins
    cutoff = now - LOGIN_WINDOW_SEC
    _global_failed_logins = [t for t in _global_failed_logins if t > cutoff]
    stale = []
    for ip, attempts in _failed_logins.items():
        kept = [t for t in attempts if t > cutoff]
        if kept:
            _failed_logins[ip] = kept
        else:
            stale.append(ip)
    for ip in stale:
        _failed_logins.pop(ip, None)
    if len(_failed_logins) > MAX_FAILED_IPS:
        overflow = len(_failed_logins) - MAX_FAILED_IPS
        oldest = sorted(_failed_logins.items(), key=lambda kv: kv[1][-1])[:overflow]
        for ip, _ in oldest:
            _failed_logins.pop(ip, None)


def _login_retry_after(ip: str) -> int:
    now = time.time()
    _prune_failed_logins(now)
    ip_attempts = _failed_logins.get(ip, [])
    if len(ip_attempts) >= LOGIN_MAX_PER_IP:
        return max(1, int(ip_attempts[0] + LOGIN_WINDOW_SEC - now) + 1)
    if len(_global_failed_logins) >= LOGIN_MAX_GLOBAL:
        return max(1, int(_global_failed_logins[0] + LOGIN_WINDOW_SEC - now) + 1)
    return 0


def _is_login_throttled(ip: str) -> bool:
    return _login_retry_after(ip) > 0


def _record_failed_login(ip: str):
    now = time.time()
    _prune_failed_logins(now)
    _failed_logins.setdefault(ip, []).append(now)
    _global_failed_logins.append(now)


def _clear_failed_logins(ip: str):
    _failed_logins.pop(ip, None)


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


def _issue_session() -> str:
    now = time.time()
    _prune_sessions(now)
    token = secrets.token_urlsafe(32)
    tok_hash = _hash_token(token)
    _sessions[tok_hash] = now + SESSION_TTL
    _prune_sessions(now)
    try:
        cache.cache_set("wizard_session", tok_hash, True, ttl=SESSION_TTL)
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
        if cache.cache_get("wizard_session", tok_hash):
            _prune_sessions(now)
            _sessions[tok_hash] = now + SESSION_TTL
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
        if host and origin_host and origin_host != host:
            return _apply_security_headers(
                JSONResponse({"detail": "Cross-site request blocked"}, status_code=403)
            )
    else:
        referer = request.headers.get("referer", "").strip()
        if referer:
            ref_host = urlparse(referer).netloc.lower()
            if host and ref_host and ref_host != host:
                return _apply_security_headers(
                    JSONResponse({"detail": "Cross-site request blocked"}, status_code=403)
                )
    return None


def _is_form_content_type(request: Request) -> bool:
    ctype = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    return ctype in _FORM_CONTENT_TYPES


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


def _format_bytes(num_bytes: int) -> str:
    try:
        n = max(0, int(num_bytes or 0))
    except (TypeError, ValueError):
        n = 0
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    if n < 1024 * 1024 * 1024:
        return f"{n / (1024 * 1024):.1f} MB"
    return f"{n / (1024 * 1024 * 1024):.2f} GB"


def _build_manifest_url(request: Optional[Request] = None) -> str:
    base = str(getattr(Config, "ADDON_URL", "") or "").strip().rstrip("/")
    if not base and request is not None:
        scheme = "https" if _is_https(request) else request.url.scheme
        host = (request.headers.get("host") or request.url.netloc or "").strip()
        if host:
            base = f"{scheme}://{host}"
    if not base:
        base = f"http://localhost:{getattr(Config, 'PORT', 7860)}"
    api_key = str(getattr(Config, "API_KEY", "") or "").strip()
    if api_key:
        return f"{base}/{quote(api_key, safe='')}/manifest.json"
    return f"{base}/manifest.json"


def _safe_float(val, default: float = 0.0) -> float:
    try:
        n = float(val)
        return n if math.isfinite(n) else default
    except (TypeError, ValueError):
        return default


def _safe_int(val, default: int = 0) -> int:
    if isinstance(val, bool):
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _collect_health_snapshot() -> dict:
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
    if isinstance(raw_bw, str) and raw_bw.strip():
        backoff_warning = True
        backoff_warning_msg = _CTRL_RE.sub(" ", raw_bw.strip())[:160]
    else:
        backoff_warning = bool(raw_bw) or flood_streak >= 2 or eff_gap > base_gap * 1.05
        if isinstance(raw_bm, str) and raw_bm.strip():
            backoff_warning_msg = _CTRL_RE.sub(" ", raw_bm.strip())[:160]
        else:
            backoff_warning_msg = (
                f"Adaptive backoff active (effective RPC gap {round(eff_gap, 2)}s vs base {round(base_gap, 2)}s)."
                if backoff_warning
                else ""
            )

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
        "telegram": telegram_info,
        "cache": cache_info,
        "metadata": metadata_info,
        "hls": hls_info,
        "streaming": streaming_info,
    }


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
        imdb_id = raw_imdb.strip()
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

    if errors:
        return None, errors
    return {
        "match_key": match_key,
        "title": title,
        "imdb_id": imdb_id,
        "year": year,
        "media_type": media_type,
        "notes": notes,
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
) -> str:
    v = values.get(key, "")
    shown = markupsafe.escape(config_store.mask_value(key, v) if secret else v)
    had_value = "1" if v else "0"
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
    <div class="field" data-key="{esc_key}">
        <label for="f_{fid}">{esc_label}</label>
        <input id="f_{fid}" data-key="{esc_key}" data-had-value="{had_value}" type="{esc_type}" value="{shown}" placeholder="{markupsafe.escape(placeholder)}" autocomplete="off" spellcheck="false"{extra_attrs}>
        {hint_html}
    </div>"""


def _render_password_page(error: str = "", first_run: bool = False) -> str:
    err = f'<div class="alert error">{markupsafe.escape(error)}</div>' if error else ""
    if first_run:
        notice = """
        <div class="alert info">
            <strong>First-run setup:</strong> For your safety, only the owner can claim this server.
            Paste the one-time Setup Token from your hosting platform logs, or set
            <code>CONFIG_PASSWORD</code> in your environment variables and restart.
        </div>
        <form id="claimForm" class="login-box">
            <h2>Claim this addon</h2>
            <div class="field"><label for="setupToken">Setup Token</label>
            <input id="setupToken" type="password" placeholder="Paste the one-time Setup Token from logs" autocomplete="off" spellcheck="false" required></div>
            <div class="field"><label for="newPass">Set owner password</label>
            <input id="newPass" type="password" placeholder="Choose a strong password (min 6 chars)" autocomplete="new-password" required></div>
            <div class="field"><label for="newPass2">Repeat password</label>
            <input id="newPass2" type="password" placeholder="Repeat the password" autocomplete="new-password" required></div>
            <button type="submit" class="btn primary">Claim &amp; open wizard</button>
        </form>"""
        return _wrap_page("Setup", notice, page_mode="claim")

    if not config_store.can_unlock_wizard():
        locked_msg = """
        <div class="login-box">
            <h2>Wizard Locked</h2>
            <div class="alert info" style="margin-top: 14px; text-align: left;">
                This instance has credentials or a config file already present. To access the web wizard,
                please add <code>CONFIG_PASSWORD</code> or <code>API_KEY</code> to your environment variables / secrets
                (or repair a corrupted <code>data/config.json</code>).
            </div>
        </div>"""
        return _wrap_page("Locked", locked_msg, page_mode="locked")

    has_api_key = bool(os.getenv("API_KEY", "").strip()) and config_store._config_file_state() != "error"
    sub_text = (
        "This configuration wizard is protected. Enter your owner password or API key to unlock it."
        if has_api_key
        else "This configuration wizard is protected. Only the owner who deployed this addon can unlock it."
    )
    placeholder = "Enter owner password or API key" if has_api_key else "Enter the owner password"

    return _wrap_page(
        "Locked",
        f"""
    <form id="loginForm" class="login-box">
        <h2>Owner access</h2>
        <p class="sub">{sub_text}</p>
        {err}
        <div class="field"><label for="pass">Password</label>
        <input id="pass" type="password" placeholder="{placeholder}" autocomplete="current-password"></div>
        <button type="submit" class="btn primary">Unlock</button>
    </form>""",
        page_mode="login",
    )


def _render_wizard(
    values: dict,
    stats: dict,
    rate_enabled: bool,
    watch_logs: bool,
    trust_proxy: bool,
    enable_channel_catalogs: bool = True,
    enable_gap_sync: bool = True,
    health: Optional[dict] = None,
    manifest_url: str = "",
) -> str:
    lang_options = "".join(
        f'<option value="{markupsafe.escape(code)}" {"selected" if values.get("TMDB_LANGUAGE", "en-US") == code else ""}>{markupsafe.escape(name)}</option>'
        for code, name in LANGUAGES
    )
    h = health if isinstance(health, dict) else _collect_health_snapshot()
    c_info = h.get("cache", {}) if isinstance(h.get("cache"), dict) else {}
    t_info = h.get("telegram", {}) if isinstance(h.get("telegram"), dict) else {}
    hl_info = h.get("hls", {}) if isinstance(h.get("hls"), dict) else {}
    st_info = h.get("streaming", {}) if isinstance(h.get("streaming"), dict) else {}

    cached_entries = int(stats.get("cached_entries", c_info.get("cached_entries", 0)) or 0)
    watch_sessions = int(stats.get("watch_sessions", c_info.get("watch_sessions", 0)) or 0)
    tracked_shows = int(stats.get("tracked_shows", c_info.get("tracked_shows", 0)) or 0)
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

    esc_manifest = markupsafe.escape(manifest_url)
    manifest_display = "" if manifest_url else "display:none;"

    html = f"""
    <div class="wizard-header">
        <h1>Configuration Wizard</h1>
        <p>Set up your Telegram Stremio addon without touching env files. Changes are validated and applied instantly.</p>
        <div class="stats-row">
            <div class="stat"><span class="stat-num" id="statCache">{cached_entries}</span><span class="stat-label">cached entries</span></div>
            <div class="stat"><span class="stat-num" id="statSessions">{watch_sessions}</span><span class="stat-label">watch sessions</span></div>
            <div class="stat"><span class="stat-num" id="statShows">{tracked_shows}</span><span class="stat-label">tracked shows</span></div>
        </div>
    </div>

    <div id="alerts"></div>

    <div id="manifestBox" class="manifest-card" style="{manifest_display}">
        <div class="manifest-title">Addon Manifest URL</div>
        <div class="copy-row">
            <input id="savedManifestUrl" type="text" readonly value="{esc_manifest}">
            <button type="button" class="btn secondary" id="btnCopyManifest">Copy URL</button>
        </div>
        <div class="hint">Paste this URL into Stremio &rarr; Add-ons to install your addon. Keep API-keyed URLs private.</div>
    </div>

    <div class="health-card" id="healthCard">
        <div class="health-head">
            <div class="health-title">Live Index, Cooldown &amp; Health</div>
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
            <div class="h-item"><span class="h-label">Cache / Temp bytes</span><span class="h-val" id="hBytes">{markupsafe.escape(_format_bytes(cache_bytes))} / {markupsafe.escape(_format_bytes(temp_bytes))}</span></div>
            <div class="h-item"><span class="h-label">ffmpeg</span><span class="h-val" id="hFfmpeg">{ffmpeg_label}</span></div>
        </div>
        <div id="hChannels" class="h-channels"></div>
    </div>

    <details class="sec" open>
        <summary>1. Telegram credentials <span class="tag">required</span></summary>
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
        <summary>2. Addon URL &amp; access</summary>
        <div class="grid">
            {_field("ADDON_URL", "Public Addon URL", values, "https://your-app.onrender.com",
                    hint="Where this addon is reachable (used to build stream URLs)")}
            {_field("API_KEY", "Manifest API Key (optional)", values, "", secret=True,
                    hint="If set, the manifest is only served at /&lt;key&gt;/manifest.json")}
        </div>
        <div class="grid">
            {_field("TIMEZONE", "Timezone for logs", values, "Asia/Kolkata",
                    hint="IANA name or UTC+05:30 offset")}
            {_field("CONFIG_PASSWORD", "Wizard password", values, "", secret=True, input_type="password",
                    hint="Leave empty to keep the current password (changing logs out other sessions)")}
        </div>
    </details>

    <details class="sec">
        <summary>3. Posters, genres &amp; language (TMDB)</summary>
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
        <summary>6. Advanced &amp; anti-ban safety</summary>
        <div class="grid">
            {_field("TG_MIN_RPC_GAP", "Min gap between Telegram RPCs (seconds)", values, "1.0", input_type="number", min_val="0.25", max_val="30", step="0.05",
                    hint="Minimum pacing delay between Telegram API requests (0.25–30.0)")}
            {_field("TG_MAX_CONCURRENT_MEDIA", "Max concurrent media streams", values, "2", input_type="number", min_val="1", max_val="4",
                    hint="Hard cap on simultaneous Telegram DC media downloads (1–4)")}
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
    </details>

    <details class="sec">
        <summary>7. Manual title &amp; IMDb overrides</summary>
        <p class="hint" style="margin-top:10px;">Map ambiguous personal filenames or caption keywords to a clean title, year, or IMDb ID (applied locally with zero Telegram RPCs).</p>
        <div class="grid">
            <div class="field">
                <label for="ov_key">Match key (required)</label>
                <input id="ov_key" type="text" maxlength="200" placeholder="e.g. demo clip 2025">
            </div>
            <div class="field">
                <label for="ov_title">Display title</label>
                <input id="ov_title" type="text" maxlength="200" placeholder="e.g. Sample Archive Video">
            </div>
        </div>
        <div class="grid">
            <div class="field">
                <label for="ov_imdb">IMDb ID (optional)</label>
                <input id="ov_imdb" type="text" maxlength="16" placeholder="tt1234567">
            </div>
            <div class="field">
                <label for="ov_year">Year (optional)</label>
                <input id="ov_year" type="number" min="1900" max="2100" placeholder="2025">
            </div>
        </div>
        <div class="grid">
            <div class="field">
                <label for="ov_type">Media type (optional)</label>
                <select id="ov_type">
                    <option value="">Auto</option>
                    <option value="movie">Movie</option>
                    <option value="series">Series</option>
                </select>
            </div>
            <div class="field">
                <label for="ov_notes">Notes (optional)</label>
                <input id="ov_notes" type="text" maxlength="200" placeholder="Short note">
            </div>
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
        ['Match Key', 'Title', 'IMDb', 'Year', 'Type', 'Action'].forEach(lbl => {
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
            const cols = [
                key,
                String(ov.title || ''),
                String(ov.imdb_id || ''),
                ov.year ? String(ov.year) : '',
                String(ov.media_type || ''),
            ];
            cols.forEach(v => {
                const td = document.createElement('td');
                td.textContent = v;
                tr.appendChild(td);
            });
            const act = document.createElement('td');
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
            act.appendChild(delBtn);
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
    function collect() {
        const data = {};
        document.querySelectorAll('[data-key]').forEach(el => {
            const k = el.dataset.key;
            if (!k || !el.tagName || (el.tagName !== 'INPUT' && el.tagName !== 'SELECT')) return;
            if (el.type === 'checkbox') { data[k] = el.checked; return; }
            const v = el.value.trim();
            if (v.includes('••••')) return;
            if (v === '') {
                if (k !== 'CONFIG_PASSWORD' && el.dataset.hadValue === '1') {
                    data[k] = '';
                }
                return;
            }
            data[k] = v;
        });
        return data;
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
                    if (j.manifest_url) showManifestUrl(j.manifest_url);
                    alertBox('Saved & applied! ' + (j.note || ''), true);
                    refreshHealth();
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
        document.getElementById('btnClearSearchCache')?.addEventListener('click', async () => {
            const res = await fetch('/configure/clear-search-cache', {method:'POST', headers: authHeaders(), body: '{}'});
            const j = await res.json().catch(() => ({}));
            alertBox(res.ok ? 'Search caches cleared (history, overrides, and index preserved).' : (j.detail || 'Failed to clear search cache.'), res.ok);
            if (res.ok) refreshHealth();
        });
        document.getElementById('btnClearCache')?.addEventListener('click', async () => {
            if (!confirm('Delete all cached search results, watch history, and indexed messages?')) return;
            const res = await fetch('/configure/clear-cache', {method:'POST', headers: authHeaders(), body: '{}'});
            alertBox(res.ok ? 'Persistent cache cleared.' : 'Failed to clear cache.', res.ok);
            if (res.ok) refreshHealth();
        });
        document.getElementById('btnAddOverride')?.addEventListener('click', async () => {
            const payload = {
                match_key: (document.getElementById('ov_key')?.value || '').trim(),
                title: (document.getElementById('ov_title')?.value || '').trim(),
                imdb_id: (document.getElementById('ov_imdb')?.value || '').trim(),
                year: (document.getElementById('ov_year')?.value || '').trim(),
                media_type: (document.getElementById('ov_type')?.value || '').trim(),
                notes: (document.getElementById('ov_notes')?.value || '').trim(),
            };
            const res = await fetch('/configure/overrides', {method:'POST', headers: authHeaders(), body: JSON.stringify(payload)});
            const j = await res.json().catch(() => ({}));
            if (res.ok && j.ok) {
                alertBox('Override saved.', true);
                ['ov_key', 'ov_title', 'ov_imdb', 'ov_year', 'ov_notes'].forEach(id => {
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
                const blob = new Blob([txt], {type: 'application/json'});
                const a = document.createElement('a');
                a.href = URL.createObjectURL(blob);
                a.download = 'addon-tuning-settings.json';
                document.body.appendChild(a);
                a.click();
                setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 200);
                alertBox('Exported secret-free tuning JSON.', true);
            } catch (err) { alertBox('Export failed: ' + err, false); }
        });
        document.getElementById('importFileInput')?.addEventListener('change', async (e) => {
            const file = e.target?.files?.[0];
            if (!file) return;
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
                alertBox('Imported ' + (j.count || 0) + ' tuning setting(s).', true);
                const ok = await loadWizardWithToken(getTok());
                if (!ok) refreshHealth();
            } else {
                const msg = j.errors ? Object.values(j.errors).join(' | ') : (j.detail || 'Import failed');
                alertBox('Import error: ' + msg, false);
            }
        });
        document.getElementById('btnLogout')?.addEventListener('click', async () => {
            try {
                await fetch('/configure/logout', {method:'POST', headers: authHeaders(), body: '{}'});
            } catch(e) {}
            setTok('');
            window.location.replace('/configure');
        });
        refreshHealth();
        loadOverrides();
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
.grid {{ display:grid; grid-template-columns:1fr; gap:14px; margin:18px 0 6px; }}
@media(min-width:640px) {{ .grid {{ grid-template-columns:1fr 1fr; }} }}
.field label, .login-box label {{ display:block; font-size:.78rem; font-weight:600; color:var(--text2); margin-bottom:6px; text-transform:uppercase; letter-spacing:.04em; }}
.field input, .login-box input, .field select, .field textarea {{
  width:100%; background:#09090b; border:1px solid var(--border); color:var(--text);
  padding:11px 14px; border-radius:8px; font-size:.88rem; font-family:'Inter',sans-serif; outline:none; transition:border-color .2s;
}}
.field textarea {{ font-family:monospace; font-size:.82rem; resize:vertical; }}
.field input:focus, .field select:focus, .field textarea:focus, .login-box input:focus {{ border-color:var(--primary); }}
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


def _render_wizard_for_request(values: dict, request: Request) -> str:
    has_creds = bool(
        (values.get("API_ID") and values.get("API_HASH"))
        and (values.get("BOT_TOKEN") or values.get("USER_SESSION_STRING"))
        and values.get("TELEGRAM_CHANNEL_ID")
    )
    return _render_wizard(
        values,
        _safe_stats(),
        rate_enabled=bool(getattr(Config, "RATE_LIMIT_ENABLED", False)),
        watch_logs=bool(getattr(Config, "WATCH_LOG_EVENTS", True)),
        trust_proxy=bool(getattr(Config, "TRUST_PROXY_HEADERS", False)),
        enable_channel_catalogs=bool(getattr(Config, "ENABLE_CHANNEL_CATALOGS", True)),
        enable_gap_sync=bool(getattr(Config, "ENABLE_GAP_SYNC", True)),
        health=_collect_health_snapshot(),
        manifest_url=_build_manifest_url(request) if has_creds else "",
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
    retry_after = _login_retry_after(client_ip)
    if retry_after > 0:
        return _apply_security_headers(
            JSONResponse(
                {"detail": "Too many failed attempts. Try again later."},
                status_code=429,
                headers={"Retry-After": str(retry_after)},
            )
        )
    try:
        body = await request.json()
    except Exception:
        return _apply_security_headers(JSONResponse({"detail": "Invalid request"}, status_code=400))
    if not isinstance(body, dict):
        return _apply_security_headers(JSONResponse({"detail": "Invalid request"}, status_code=400))
    raw_pw = body.get("password", "")
    if not isinstance(raw_pw, str) or len(raw_pw) > config_store.MAX_PASSWORD_LEN:
        _record_failed_login(client_ip)
        return _apply_security_headers(JSONResponse({"detail": "Wrong password"}, status_code=403))
    if not config_store.verify_wizard_password(raw_pw):
        _record_failed_login(client_ip)
        logger.warning(f"Failed wizard login attempt from {client_ip}")
        return _apply_security_headers(JSONResponse({"detail": "Wrong password"}, status_code=403))
    _clear_failed_logins(client_ip)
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
    retry_after = _login_retry_after(client_ip)
    if retry_after > 0:
        return _apply_security_headers(
            JSONResponse(
                {"detail": "Too many attempts. Try again later."},
                status_code=429,
                headers={"Retry-After": str(retry_after)},
            )
        )
    try:
        body = await request.json()
    except Exception:
        return _apply_security_headers(JSONResponse({"detail": "Invalid request"}, status_code=400))
    if not isinstance(body, dict):
        return _apply_security_headers(JSONResponse({"detail": "Invalid request"}, status_code=400))
    raw_setup_token = body.get("setup_token", "")
    if not isinstance(raw_setup_token, str):
        raw_setup_token = ""
    password = body.get("password", "")
    if not isinstance(password, str):
        password = ""

    ok, reason = config_store.claim_wizard(password, setup_token=raw_setup_token)
    if not ok:
        if reason == "already_claimed":
            _record_failed_login(client_ip)
            logger.warning(f"Rejected wizard claim on already-claimed instance from {client_ip}")
            return _apply_security_headers(JSONResponse({"detail": "Already claimed"}, status_code=403))
        if reason == "invalid_setup_token":
            _record_failed_login(client_ip)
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

    _clear_failed_logins(client_ip)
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
    try:
        body = await request.json()
    except Exception:
        return _apply_security_headers(JSONResponse({"detail": "Invalid request"}, status_code=400))
    if not isinstance(body, dict):
        return _apply_security_headers(JSONResponse({"detail": "Invalid payload"}, status_code=400))

    async with _save_lock:
        existing = config_store.load_file_config()
        candidate = dict(existing)
        for k, v in body.items():
            if k in config_store.WIZARD_KEYS:
                if isinstance(v, str) and "••••" in v:
                    continue
                candidate[k] = v

        for k in config_store.WIZARD_KEYS:
            if k == "CONFIG_PASSWORD":
                continue
            if k not in body and candidate.get(k) in (None, ""):
                env_val = getattr(Config, k, None)
                if env_val is None:
                    env_val = os.getenv(k, None)
                if env_val is not None and env_val != "":
                    candidate[k] = env_val

        pw = body.get("CONFIG_PASSWORD", "")
        pw_str = pw.strip() if isinstance(pw, str) else ""
        pw_changed = bool(pw_str) and "••••" not in pw_str
        if not pw_changed:
            candidate["CONFIG_PASSWORD"] = (
                existing.get("CONFIG_PASSWORD", "") or getattr(Config, "CONFIG_PASSWORD", "")
            )
        else:
            candidate["CONFIG_PASSWORD"] = pw

        errors = config_store.validate_config_dict(candidate)
        if errors:
            return _apply_security_headers(JSONResponse({"ok": False, "errors": errors}, status_code=400))

        if not config_store.save_file_config(candidate):
            return _apply_security_headers(
                JSONResponse(
                    {"ok": False, "errors": ["Failed to write config file (check data/ permissions)"]},
                    status_code=500,
                )
            )

        Config.apply_file_overrides()

        secret_vals = [
            str(candidate.get(k) or "") for k in config_store._SECRET_KEYS if candidate.get(k)
        ]
        note = "Config saved."
        try:
            from tg_client import tg_client_manager
            await tg_client_manager.reconfigure()
            if _on_reconfigure:
                _on_reconfigure()
            note += " Telegram client restarted with the new credentials."
        except Exception as e:
            safe_err = _sanitize_error(e, secret_vals)
            note += f" Warning: client restart failed ({safe_err}) - check your credentials."
            logger.error(f"Client reconfigure failed after wizard save: {safe_err}")

        payload = {"ok": True, "note": note, "manifest_url": _build_manifest_url(request)}
        resp = JSONResponse(payload)
        if pw_changed:
            _clear_all_sessions()
            new_token = _issue_session()
            payload["token"] = new_token
            resp = JSONResponse(payload)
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

    try:
        body = await request.json()
    except Exception:
        body = {}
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
        val = body.get(key)
        if isinstance(val, str) and "••••" in val:
            val = None
        return val if val not in (None, "") else getattr(Config, key, "")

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

    async with _test_lock:
        _last_test_at = time.monotonic()
        from pyrogram import Client
        try:
            from pyrogram.errors import FloodWait
        except Exception:
            FloodWait = None

        temp = None
        try:
            if session:
                temp = Client(
                    name=f"wizard_test_{secrets.token_hex(4)}",
                    api_id=api_id,
                    api_hash=api_hash,
                    session_string=session,
                    in_memory=True,
                    no_updates=True,
                )
            else:
                temp = Client(
                    name=f"wizard_test_{secrets.token_hex(4)}",
                    api_id=api_id,
                    api_hash=api_hash,
                    bot_token=bot_token,
                    in_memory=True,
                    no_updates=True,
                )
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
                    if FloodWait is not None and isinstance(ce, FloodWait):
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
            if FloodWait is not None and isinstance(e, FloodWait):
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
                # Preserve active wizard login sessions so clearing cache doesn't desync DB state.
                cache.conn.execute("DELETE FROM kv_cache WHERE ns != 'wizard_session'")
                cache.conn.execute("DELETE FROM watch_sessions")
                cache.conn.execute("DELETE FROM show_map")
                cache.conn.execute("DELETE FROM channel_messages")
                cache.conn.commit()
        from tg_client import tg_client_manager
        clear_fn = getattr(tg_client_manager, "clear_caches", None)
        if callable(clear_fn):
            clear_fn()
        else:
            for attr in ("_search_cache", "_message_cache", "_live_msg_cache"):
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
    return _apply_security_headers(JSONResponse(_collect_health_snapshot()))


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
    try:
        body = await request.json()
    except Exception:
        return _apply_security_headers(JSONResponse({"ok": False, "detail": "Invalid JSON body"}, status_code=400))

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
        saved = set_fn(
            cleaned["match_key"],
            title=cleaned["title"],
            imdb_id=cleaned["imdb_id"],
            year=cleaned["year"],
            media_type=cleaned["media_type"],
            notes=cleaned["notes"],
        )
        return _apply_security_headers(JSONResponse({"ok": True, "override": saved}))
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

    raw_bytes = await request.body()
    if len(raw_bytes) > MAX_IMPORT_BYTES:
        return _apply_security_headers(
            JSONResponse({"ok": False, "detail": "Import payload is too large."}, status_code=413)
        )
    try:
        body = json.loads(raw_bytes.decode("utf-8"))
    except Exception:
        return _apply_security_headers(JSONResponse({"ok": False, "detail": "Invalid JSON body"}, status_code=400))
    if not isinstance(body, dict):
        return _apply_security_headers(JSONResponse({"ok": False, "detail": "Import payload must be a JSON object."}, status_code=400))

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
        if not config_store.save_file_config(merged):
            return _apply_security_headers(
                JSONResponse({"ok": False, "detail": "Failed to write config file"}, status_code=500)
            )
        Config.apply_file_overrides()

    return _apply_security_headers(
        JSONResponse({
            "ok": True,
            "applied": sorted(valid.keys()),
            "count": len(valid),
            "ignored_count": ignored_count,
        })
    )
