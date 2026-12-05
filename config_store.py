"""
File-backed configuration store for /configure overrides.
Env vars act as defaults; values saved in data/config.json take precedence.
"""

import os
import json
import base64
import hashlib
import hmac
import logging
import tempfile

logger = logging.getLogger("config_store")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.getenv("DATA_DIR", os.path.join(BASE_DIR, "data"))
CONFIG_FILE = os.path.join(DATA_DIR, "config.json")

WIZARD_KEYS = [
    "API_ID", "API_HASH", "BOT_TOKEN", "USER_SESSION_STRING",
    "TELEGRAM_CHANNEL_ID", "LOG_CHANNEL_ID",
    "API_KEY", "ADDON_URL", "TIMEZONE",
    "TMDB_API_KEY", "TMDB_LANGUAGE",
    "CACHE_TTL",
    "RATE_LIMIT_ENABLED", "RATE_LIMIT_REQUESTS", "RATE_LIMIT_WINDOW", "RATE_LIMIT_STREAM_REQUESTS",
    "WATCH_LOG_EVENTS", "CONFIG_PASSWORD",
]

_INT_KEYS = {"API_ID", "CACHE_TTL", "RATE_LIMIT_REQUESTS", "RATE_LIMIT_WINDOW", "RATE_LIMIT_STREAM_REQUESTS"}
_BOOL_KEYS = {"RATE_LIMIT_ENABLED", "WATCH_LOG_EVENTS"}
_SECRET_KEYS = {"API_HASH", "BOT_TOKEN", "USER_SESSION_STRING", "API_KEY", "TMDB_API_KEY", "CONFIG_PASSWORD"}


def _hash_password(password: str, salt: bytes = None) -> str:
    if salt is None:
        salt = os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 120_000)
    return f"{base64.b64encode(salt).decode()}${base64.b64encode(digest).decode()}"


def _verify_password(password: str, stored: str) -> bool:
    try:
        salt_b64, _ = stored.split("$", 1)
        salt = base64.b64decode(salt_b64)
        candidate = _hash_password(password, salt)
        return hmac.compare_digest(candidate, stored)
    except Exception:
        return False


def load_file_config() -> dict:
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
            try:
                v = int(v)
            except (TypeError, ValueError):
                continue
        elif k in _BOOL_KEYS:
            v = bool(v) if isinstance(v, bool) else str(v).strip().lower() in ("1", "true", "yes", "on")
        else:
            v = str(v).strip()
            if k == "CONFIG_PASSWORD":
                if not v:
                    continue
                if "$" not in v:
                    v = _hash_password(v)
        clean[k] = v
    return clean


def save_file_config(data: dict) -> bool:
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        clean = sanitize_file_config(data)
        fd, tmp_path = tempfile.mkstemp(dir=DATA_DIR, suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(clean, f, indent=2, ensure_ascii=False)
        os.replace(tmp_path, CONFIG_FILE)
        return True
    except Exception as e:
        logger.error(f"Failed to save config file: {e}")
        return False


def verify_wizard_password(password: str) -> bool:
    if not password:
        return False
    file_cfg = load_file_config()
    stored = file_cfg.get("CONFIG_PASSWORD")
    if stored:
        return _verify_password(password, stored)
    env_pass = os.getenv("CONFIG_PASSWORD", "").strip()
    if env_pass:
        return hmac.compare_digest(password, env_pass)
    api_key = os.getenv("API_KEY", "").strip()
    if api_key:
        return hmac.compare_digest(password, api_key)
    return False


def can_unlock_wizard() -> bool:
    file_cfg = load_file_config()
    if file_cfg.get("CONFIG_PASSWORD"):
        return True
    if os.getenv("CONFIG_PASSWORD", "").strip():
        return True
    if os.getenv("API_KEY", "").strip():
        return True
    return False


def is_first_run() -> bool:
    """Allow open claim only on a brand-new instance with no config or credentials."""
    if load_file_config():
        return False
    if os.getenv("CONFIG_PASSWORD", "").strip():
        return False
    if os.getenv("API_ID") or os.getenv("API_KEY") or os.getenv("BOT_TOKEN") or os.getenv("USER_SESSION_STRING"):
        return False
    return True


def wizard_locked() -> bool:
    return not is_first_run()


def mask_value(key: str, value) -> str:
    if value is None or value == "":
        return ""
    s = str(value)
    if key in _SECRET_KEYS:
        if len(s) <= 6:
            return "••••••"
        return s[:3] + "••••••••••" + s[-3:]
    return s


def validate_config_dict(data: dict) -> list:
    errors = []
    api_id = data.get("API_ID")
    try:
        if int(api_id) <= 0:
            raise ValueError
    except (TypeError, ValueError):
        errors.append("API_ID must be a positive integer.")

    if not data.get("API_HASH"):
        errors.append("API_HASH is required (get it from my.telegram.org).")

    if not data.get("BOT_TOKEN") and not data.get("USER_SESSION_STRING"):
        errors.append("Either BOT_TOKEN or USER_SESSION_STRING is required.")

    if not data.get("TELEGRAM_CHANNEL_ID"):
        errors.append("TELEGRAM_CHANNEL_ID is required (comma-separated channel IDs).")

    if data.get("ADDON_URL"):
        url = str(data["ADDON_URL"]).strip()
        if not url.startswith(("http://", "https://")):
            errors.append("ADDON_URL must start with http:// or https://")

    if data.get("BOT_TOKEN") and str(data["BOT_TOKEN"]).count(":") != 1:
        errors.append("BOT_TOKEN format looks invalid (expected '123456:ABC-DEF...').")

    return errors
