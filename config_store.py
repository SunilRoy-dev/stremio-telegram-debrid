"""
File-backed configuration store for /configure overrides.
Env vars act as defaults; values saved in data/config.json take precedence.
"""

import base64
import hashlib
import hmac
import json
import logging
import math
import os
import re
import tempfile
import threading
from urllib.parse import urlparse

logger = logging.getLogger("config_store")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.getenv("DATA_DIR") or os.path.join(BASE_DIR, "data")
CONFIG_FILE = os.path.join(DATA_DIR, "config.json")

WIZARD_KEYS = [
    "API_ID", "API_HASH", "BOT_TOKEN", "USER_SESSION_STRING",
    "TELEGRAM_CHANNEL_ID", "LOG_CHANNEL_ID",
    "API_KEY", "ADDON_URL", "TIMEZONE",
    "TMDB_API_KEY", "TMDB_LANGUAGE",
    "CACHE_TTL", "NEGATIVE_CACHE_TTL",
    "RATE_LIMIT_ENABLED", "RATE_LIMIT_REQUESTS", "RATE_LIMIT_WINDOW", "RATE_LIMIT_STREAM_REQUESTS",
    "TRUST_PROXY_HEADERS",
    "TG_MIN_RPC_GAP", "TG_MAX_CONCURRENT_MEDIA", "TG_SYNC_COOLDOWN",
    "WATCH_LOG_EVENTS", "CONFIG_PASSWORD",
]

_INT_KEYS = {
    "API_ID", "CACHE_TTL", "NEGATIVE_CACHE_TTL",
    "RATE_LIMIT_REQUESTS", "RATE_LIMIT_WINDOW", "RATE_LIMIT_STREAM_REQUESTS",
    "TG_MAX_CONCURRENT_MEDIA", "TG_SYNC_COOLDOWN",
}
_FLOAT_KEYS = {"TG_MIN_RPC_GAP"}
_BOOL_KEYS = {"RATE_LIMIT_ENABLED", "WATCH_LOG_EVENTS", "TRUST_PROXY_HEADERS"}
_SECRET_KEYS = {"API_HASH", "BOT_TOKEN", "USER_SESSION_STRING", "API_KEY", "TMDB_API_KEY", "CONFIG_PASSWORD"}

PBKDF2_PREFIX = "pbkdf2$"
PBKDF2_ITERATIONS = 120_000
MIN_PASSWORD_LEN = 6
MAX_PASSWORD_LEN = 256

_VERSIONED_HASH_RE = re.compile(r"^pbkdf2\$(\d+)\$([A-Za-z0-9+/=]{12,64})\$([A-Za-z0-9+/=]{43,44})$")
_LEGACY_HASH_RE = re.compile(r"^([A-Za-z0-9+/]{22}==)\$([A-Za-z0-9+/]{43}=)$")
_BOT_TOKEN_RE = re.compile(r"^\d+:[A-Za-z0-9_-]+$")
_CHANNEL_RE = re.compile(r"^(?:-?\d+|@?[A-Za-z][A-Za-z0-9_]{3,63})$")
_CTRL_OR_WS_RE = re.compile(r"[\s\x00-\x1f\x7f]")

_file_lock = threading.RLock()


def _safe_compare(a: str, b: str) -> bool:
    try:
        return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))
    except Exception:
        return False


def _hash_password(password: str, salt: bytes = None, iterations: int = PBKDF2_ITERATIONS) -> str:
    if salt is None:
        salt = os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return f"{PBKDF2_PREFIX}{iterations}${base64.b64encode(salt).decode()}${base64.b64encode(digest).decode()}"


def _is_hashed_password(value: str) -> bool:
    if not isinstance(value, str):
        return False
    m = _VERSIONED_HASH_RE.match(value)
    if m:
        try:
            iters = int(m.group(1))
            salt = base64.b64decode(m.group(2), validate=True)
            digest = base64.b64decode(m.group(3), validate=True)
            return 10_000 <= iters <= 1_000_000 and len(salt) >= 8 and len(digest) == 32
        except Exception:
            return False
    m = _LEGACY_HASH_RE.match(value)
    if m:
        try:
            salt = base64.b64decode(m.group(1), validate=True)
            digest = base64.b64decode(m.group(2), validate=True)
            return len(salt) == 16 and len(digest) == 32
        except Exception:
            return False
    return False


def _verify_password(password: str, stored: str) -> bool:
    if not password or not stored or len(password) > MAX_PASSWORD_LEN:
        return False
    try:
        m = _VERSIONED_HASH_RE.match(stored)
        if m:
            iters = int(m.group(1))
            if not (10_000 <= iters <= 1_000_000):
                return False
            salt = base64.b64decode(m.group(2), validate=True)
            expected = m.group(3)
            digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iters)
            candidate = base64.b64encode(digest).decode()
            return _safe_compare(candidate, expected)
        m = _LEGACY_HASH_RE.match(stored)
        if m:
            salt = base64.b64decode(m.group(1), validate=True)
            expected = m.group(2)
            digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
            candidate = base64.b64encode(digest).decode()
            return _safe_compare(candidate, expected)
        return False
    except Exception:
        return False


def _parse_strict_int(val):
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, str):
        val = val.strip()
        if not val:
            return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _parse_strict_float(val):
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, str):
        val = val.strip()
        if not val:
            return None
    try:
        num = float(val)
        return num if math.isfinite(num) else None
    except (TypeError, ValueError):
        return None


def _config_file_state() -> str:
    if not os.path.exists(CONFIG_FILE):
        return "missing"
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return "error"
        return "populated" if data else "empty_dict"
    except Exception:
        return "error"


def load_file_config() -> dict:
    with _file_lock:
        try:
            if os.path.exists(CONFIG_FILE):
                with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    return data
        except Exception as e:
            logger.error(f"Failed to load config file: {e}")
        return {}


def sanitize_file_config(data: dict) -> dict:
    clean = {}
    for k in WIZARD_KEYS:
        if k not in data:
            continue
        v = data[k]
        if v is None:
            continue
        if k in _INT_KEYS:
            parsed = _parse_strict_int(v)
            if parsed is None:
                continue
            v = parsed
        elif k in _FLOAT_KEYS:
            parsed = _parse_strict_float(v)
            if parsed is None:
                continue
            v = parsed
        elif k in _BOOL_KEYS:
            v = bool(v) if isinstance(v, bool) else str(v).strip().lower() in ("1", "true", "yes", "on")
        else:
            v = str(v).strip()
            if k == "CONFIG_PASSWORD":
                if not v:
                    continue
                if not _is_hashed_password(v):
                    v = _hash_password(v)
        clean[k] = v
    return clean


def save_file_config(data: dict) -> bool:
    tmp_path = None
    with _file_lock:
        try:
            os.makedirs(DATA_DIR, exist_ok=True)
            clean = sanitize_file_config(data)
            fd, tmp_path = tempfile.mkstemp(dir=DATA_DIR, prefix=".config.", suffix=".tmp")
            try:
                os.chmod(tmp_path, 0o600)
            except OSError:
                pass
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(clean, f, indent=2, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, CONFIG_FILE)
            tmp_path = None
            try:
                os.chmod(CONFIG_FILE, 0o600)
            except OSError:
                pass
            try:
                dir_fd = os.open(DATA_DIR, os.O_RDONLY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
            except OSError:
                pass
            return True
        except Exception as e:
            logger.error(f"Failed to save config file: {e}")
            if tmp_path:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
            return False


def verify_wizard_password(password: str) -> bool:
    if not isinstance(password, str) or not password or len(password) > MAX_PASSWORD_LEN:
        return False
    file_cfg = load_file_config()
    stored = file_cfg.get("CONFIG_PASSWORD")
    if stored:
        return _verify_password(password, str(stored))
    env_pass = os.getenv("CONFIG_PASSWORD", "").strip()
    if env_pass:
        return _safe_compare(password, env_pass)
    # Fail closed to env API_KEY only if config.json isn't corrupt/unreadable.
    if _config_file_state() != "error":
        api_key = os.getenv("API_KEY", "").strip()
        if api_key:
            return _safe_compare(password, api_key)
    return False


def can_unlock_wizard() -> bool:
    file_cfg = load_file_config()
    if file_cfg.get("CONFIG_PASSWORD"):
        return True
    if os.getenv("CONFIG_PASSWORD", "").strip():
        return True
    if _config_file_state() != "error" and os.getenv("API_KEY", "").strip():
        return True
    return False


def is_first_run() -> bool:
    """Allow open claim only on a brand-new instance with no config file or credentials."""
    with _file_lock:
        # Fail closed if config.json exists (even if corrupt or empty) to prevent takeover.
        if _config_file_state() != "missing":
            return False
        for env_key in (
            "CONFIG_PASSWORD",
            "API_ID",
            "API_HASH",
            "API_KEY",
            "BOT_TOKEN",
            "USER_SESSION_STRING",
            "TELEGRAM_CHANNEL_ID",
        ):
            if os.getenv(env_key, "").strip():
                return False
        return True


def wizard_locked() -> bool:
    return not is_first_run()


def claim_wizard(password: str) -> tuple[bool, str]:
    """Atomically claim an unclaimed first-run instance with an owner password."""
    if not isinstance(password, str) or len(password.strip()) < MIN_PASSWORD_LEN:
        return False, f"Password must be at least {MIN_PASSWORD_LEN} characters."
    if len(password) > MAX_PASSWORD_LEN:
        return False, f"Password must be at most {MAX_PASSWORD_LEN} characters."
    with _file_lock:
        if not is_first_run():
            return False, "already_claimed"
        cfg = {"CONFIG_PASSWORD": password}
        if not save_file_config(cfg):
            return False, "save_failed"
        return True, ""


def mask_value(key: str, value) -> str:
    if value is None or value == "":
        return ""
    s = str(value)
    if key in _SECRET_KEYS:
        if key == "CONFIG_PASSWORD" or len(s) <= 12:
            return "••••••••••"
        return "••••••••" + s[-3:]
    return s


def _validate_channel_token(token: str) -> bool:
    return bool(_CHANNEL_RE.match(token.strip()))


def validate_config_dict(data: dict) -> list:
    errors = []

    api_id = _parse_strict_int(data.get("API_ID"))
    if api_id is None or api_id <= 0:
        errors.append("API_ID must be a positive integer.")

    api_hash = str(data.get("API_HASH") or "").strip()
    if not api_hash:
        errors.append("API_HASH is required (get it from my.telegram.org).")
    elif _CTRL_OR_WS_RE.search(api_hash):
        errors.append("API_HASH must not contain whitespace or control characters.")

    bot_token = str(data.get("BOT_TOKEN") or "").strip()
    session_str = str(data.get("USER_SESSION_STRING") or "").strip()
    if not bot_token and not session_str:
        errors.append("Either BOT_TOKEN or USER_SESSION_STRING is required.")

    if bot_token and not _BOT_TOKEN_RE.match(bot_token):
        errors.append("BOT_TOKEN format looks invalid (expected '123456:ABC-DEF...').")

    if session_str and _CTRL_OR_WS_RE.search(session_str):
        errors.append("USER_SESSION_STRING must not contain whitespace or control characters.")

    channels_raw = str(data.get("TELEGRAM_CHANNEL_ID") or "").strip()
    if not channels_raw:
        errors.append("TELEGRAM_CHANNEL_ID is required (comma-separated channel IDs).")
    else:
        parts = [p.strip() for p in channels_raw.split(",") if p.strip()]
        if not parts or any(not _validate_channel_token(p) for p in parts):
            errors.append("TELEGRAM_CHANNEL_ID contains an invalid channel ID or username.")

    log_ch = str(data.get("LOG_CHANNEL_ID") or "").strip()
    if log_ch and not _validate_channel_token(log_ch):
        errors.append("LOG_CHANNEL_ID must be a valid channel ID or username.")

    addon_url = str(data.get("ADDON_URL") or "").strip()
    if addon_url:
        if _CTRL_OR_WS_RE.search(addon_url):
            errors.append("ADDON_URL must not contain whitespace or control characters.")
        else:
            parsed = urlparse(addon_url)
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                errors.append("ADDON_URL must start with http:// or https:// and include a valid host.")

    api_key = str(data.get("API_KEY") or "").strip()
    if api_key and (
        _CTRL_OR_WS_RE.search(api_key) or any(ch in api_key for ch in ("/", "?", "#", "&", "="))
    ):
        errors.append("API_KEY must not contain whitespace or URL delimiter characters (/, ?, #, &, =).")

    cache_ttl_raw = data.get("CACHE_TTL")
    if cache_ttl_raw not in (None, ""):
        cache_ttl = _parse_strict_int(cache_ttl_raw)
        if cache_ttl is None or cache_ttl < 60 or cache_ttl > 604_800:
            errors.append("CACHE_TTL must be an integer between 60 and 604800 seconds.")

    neg_ttl_raw = data.get("NEGATIVE_CACHE_TTL")
    if neg_ttl_raw not in (None, ""):
        neg_ttl = _parse_strict_int(neg_ttl_raw)
        if neg_ttl is None or neg_ttl < 15 or neg_ttl > 86_400:
            errors.append("NEGATIVE_CACHE_TTL must be an integer between 15 and 86400 seconds.")

    rpc_gap_raw = data.get("TG_MIN_RPC_GAP")
    if rpc_gap_raw not in (None, ""):
        rpc_gap = _parse_strict_float(rpc_gap_raw)
        if rpc_gap is None or rpc_gap < 0.25 or rpc_gap > 30.0:
            errors.append("TG_MIN_RPC_GAP must be a number between 0.25 and 30.0 seconds.")

    max_media_raw = data.get("TG_MAX_CONCURRENT_MEDIA")
    if max_media_raw not in (None, ""):
        max_media = _parse_strict_int(max_media_raw)
        if max_media is None or max_media < 1 or max_media > 4:
            errors.append("TG_MAX_CONCURRENT_MEDIA must be an integer between 1 and 4.")

    sync_cd_raw = data.get("TG_SYNC_COOLDOWN")
    if sync_cd_raw not in (None, ""):
        sync_cd = _parse_strict_int(sync_cd_raw)
        if sync_cd is None or sync_cd < 30 or sync_cd > 86_400:
            errors.append("TG_SYNC_COOLDOWN must be an integer between 30 and 86400 seconds.")

    for key, label, max_v in (
        ("RATE_LIMIT_REQUESTS", "RATE_LIMIT_REQUESTS", 100_000),
        ("RATE_LIMIT_WINDOW", "RATE_LIMIT_WINDOW", 86_400),
        ("RATE_LIMIT_STREAM_REQUESTS", "RATE_LIMIT_STREAM_REQUESTS", 200_000),
    ):
        raw_val = data.get(key)
        if raw_val not in (None, ""):
            parsed = _parse_strict_int(raw_val)
            if parsed is None or parsed < 1 or parsed > max_v:
                errors.append(f"{label} must be an integer between 1 and {max_v}.")

    tmdb_lang = str(data.get("TMDB_LANGUAGE") or "").strip()
    if tmdb_lang and (len(tmdb_lang) > 20 or _CTRL_OR_WS_RE.search(tmdb_lang)):
        errors.append("TMDB_LANGUAGE must be a valid short language tag (e.g. en-US).")

    pw_raw = data.get("CONFIG_PASSWORD")
    if isinstance(pw_raw, str) and pw_raw != "" and not _is_hashed_password(pw_raw.strip()):
        if len(pw_raw.strip()) < MIN_PASSWORD_LEN:
            errors.append(f"CONFIG_PASSWORD must be at least {MIN_PASSWORD_LEN} characters.")
        elif len(pw_raw) > MAX_PASSWORD_LEN:
            errors.append(f"CONFIG_PASSWORD must be at most {MAX_PASSWORD_LEN} characters.")

    return errors
