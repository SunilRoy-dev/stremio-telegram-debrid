import math
import os
import re
import secrets
from urllib.parse import urlparse, urlsplit

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

import config_store


def _to_bool(val, default: bool = False) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return bool(val)
    if val is None:
        return default
    s = str(val).strip().lower()
    if s in ("1", "true", "yes", "on"):
        return True
    if s in ("0", "false", "no", "off"):
        return False
    return default


def _to_int(val, default: int, min_val: int = None, max_val: int = None) -> int:
    if isinstance(val, bool) or val is None:
        parsed = default
    else:
        try:
            s = str(val).strip()
            parsed = int(s) if s != "" else default
        except (ValueError, TypeError):
            parsed = default
    if min_val is not None:
        parsed = max(min_val, parsed)
    if max_val is not None:
        parsed = min(max_val, parsed)
    return parsed


def _to_float(val, default: float, min_val: float = None, max_val: float = None) -> float:
    if isinstance(val, bool) or val is None:
        parsed = default
    else:
        try:
            s = str(val).strip()
            parsed = float(s) if s != "" else default
            if not math.isfinite(parsed):
                parsed = default
        except (ValueError, TypeError):
            parsed = default
    if min_val is not None:
        parsed = max(min_val, parsed)
    if max_val is not None:
        parsed = min(max_val, parsed)
    return parsed


def _env_bool(name: str, default: str = "false") -> bool:
    return _to_bool(os.getenv(name, default), _to_bool(default, False))


def _env_int(name: str, default: int, min_val: int = None, max_val: int = None) -> int:
    return _to_int(os.getenv(name), default, min_val=min_val, max_val=max_val)


def _env_float(name: str, default: float, min_val: float = None, max_val: float = None) -> float:
    return _to_float(os.getenv(name), default, min_val=min_val, max_val=max_val)


_LANG_CODE_RE = re.compile(r"^[a-z]{2,3}$")


def _normalize_lang_code(val) -> str:
    """Return a normalized lowercase 2-3 letter language code, or '' if invalid."""
    if not isinstance(val, str):
        return ""
    code = val.strip().lower()
    return code if _LANG_CODE_RE.match(code) else ""


_ALLOWED_MEMORY_MODES = frozenset({"auto", "low", "standard"})
_ALLOWED_META_PROVIDERS = ("auto", "tmdb", "cinemeta", "tvdb", "kitsu", "anilist", "mal")
_ALLOWED_META_FALLBACK_PROVIDERS = ("cinemeta", "tmdb", "tvdb", "kitsu", "anilist", "mal", "none")
_ALLOWED_CF_STREAM_MODES = ("off", "cloudflare", "both")
_ALLOWED_DEPLOYMENT_MODES = ("auto", "local_tunnel", "cloud_vps", "cloud_worker", "cloud_worker_mtproto")
_ALLOWED_HLS_SEGMENT_TYPES = ("ts", "fmp4")
_CTRL_OR_WS_RE = re.compile(r"[\s\x00-\x1f\x7f]")
_INTERNAL_REQUEST_TOKEN = secrets.token_hex(16)

is_blocked_ssrf_ip = config_store.is_blocked_ssrf_ip
is_safe_rclone_host = config_store.is_safe_rclone_host
is_safe_rclone_root = config_store.is_safe_rclone_root


def get_internal_request_token() -> str:
    """Return this process's unguessable token for internal loopback HLS->stream fetches."""
    return _INTERNAL_REQUEST_TOKEN


def get_effective_addon_url(cfg=None) -> str:
    """Return CF_TUNNEL_URL when tunnel mode is active and ADDON_URL is empty/loopback."""
    c = cfg if cfg is not None else Config
    dep_mode = str(getattr(c, "DEPLOYMENT_MODE", "auto") or "auto").strip().lower()
    tunnel_url = _normalize_cf_stream_url(getattr(c, "CF_TUNNEL_URL", "") or "")
    base = str(getattr(c, "ADDON_URL", "") or "").strip().rstrip("/")
    if dep_mode in ("local_tunnel", "cloud_vps") and tunnel_url:
        host = ""
        if base:
            try:
                host = (urlsplit(base).hostname or "").strip().lower()
            except ValueError:
                host = ""
        if host in ("", "localhost", "127.0.0.1", "::1", "0.0.0.0"):
            return tunnel_url
    return base


def _normalize_choice(val, allowed, default: str) -> str:
    """Return a normalized lowercase choice if present in allowed, otherwise default."""
    if val is None:
        return default
    s = str(val).strip().lower()
    return s if s in allowed else default


def _normalize_cf_stream_url(val) -> str:
    """Return a normalized https:// URL without userinfo, query, or fragment, or '' if invalid."""
    if not isinstance(val, str):
        return ""
    s = val.strip().rstrip("/")
    if not s or len(s) > 300 or _CTRL_OR_WS_RE.search(s):
        return ""
    if "@" in s or "?" in s or "#" in s:
        return ""
    try:
        parsed = urlparse(s)
        _ = parsed.port
    except ValueError:
        return ""
    if (
        parsed.scheme.lower() != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        return ""
    return s


def _normalize_rclone_url(val) -> str:
    """Return a normalized http(s):// URL without userinfo, query, or fragment, or '' if invalid."""
    if not isinstance(val, str):
        return ""
    s = val.strip().rstrip("/")
    if not s or len(s) > 300 or _CTRL_OR_WS_RE.search(s):
        return ""
    if "@" in s or "?" in s or "#" in s:
        return ""
    try:
        parsed = urlparse(s)
        _ = parsed.port
    except ValueError:
        return ""
    if (
        parsed.scheme.lower() not in ("http", "https")
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        return ""
    if config_store._is_noncanonical_ipv4_host(parsed.hostname):
        return ""
    if not is_safe_rclone_host(parsed.hostname, resolve_dns=False):
        return ""
    return s
_LOW_MEMORY_THRESHOLD_BYTES = 768 * 1024 * 1024
_HUGE_CGROUP_LIMIT_SENTINEL = 1 << 50
_CGROUP_MEMORY_PATHS = (
    "/sys/fs/cgroup/memory.max",
    "/sys/fs/cgroup/memory/memory.limit_in_bytes",
)
_UNSET = object()
_cgroup_limit_cache = _UNSET


def _detect_cgroup_memory_limit_bytes(paths=None):
    """Return container memory limit in bytes from cgroup v2/v1, or None if unbounded/unavailable."""
    target_paths = paths if paths is not None else _CGROUP_MEMORY_PATHS
    limits = []
    for path in target_paths:
        try:
            with open(path, "r", encoding="utf-8") as fh:
                raw = fh.read().strip().lower()
        except OSError:
            continue
        if not raw or raw == "max":
            continue
        try:
            val = int(raw)
        except ValueError:
            continue
        if 0 < val < _HUGE_CGROUP_LIMIT_SENTINEL:
            limits.append(val)
    return min(limits) if limits else None


class Config:
    PORT = _env_int("PORT", 7860, min_val=1, max_val=65535)
    ADDON_URL = (os.getenv("ADDON_URL") or f"http://localhost:{PORT}").strip().rstrip("/")
    API_KEY = (os.getenv("API_KEY") or "").strip()
    CACHE_TTL = _env_int("CACHE_TTL", 1800, min_val=60, max_val=7 * 86400)
    NEGATIVE_CACHE_TTL = _env_int("NEGATIVE_CACHE_TTL", 300, min_val=15, max_val=86400)
    CACHE_MAX_ENTRIES = _env_int("CACHE_MAX_ENTRIES", 5000, min_val=200, max_val=200000)
    TIMEZONE = (os.getenv("TIMEZONE") or "UTC").strip() or "UTC"
    MEMORY_MODE = (os.getenv("MEMORY_MODE") or "auto").strip().lower()

    API_ID = os.getenv("API_ID")
    API_HASH = (os.getenv("API_HASH") or "").strip() or None
    BOT_TOKEN = (os.getenv("BOT_TOKEN") or "").strip() or None
    USER_SESSION_STRING = (os.getenv("USER_SESSION_STRING") or "").strip()

    TELEGRAM_CHANNEL_ID = os.getenv("TELEGRAM_CHANNEL_ID")
    LOG_CHANNEL_ID = os.getenv("LOG_CHANNEL_ID")

    TMDB_API_KEY = (os.getenv("TMDB_API_KEY") or "").strip()
    TMDB_LANGUAGE = (os.getenv("TMDB_LANGUAGE") or "en-US").strip() or "en-US"

    RATE_LIMIT_ENABLED = _env_bool("RATE_LIMIT_ENABLED", "false")
    RATE_LIMIT_REQUESTS = _env_int("RATE_LIMIT_REQUESTS", 120, min_val=1, max_val=100000)
    RATE_LIMIT_WINDOW = _env_int("RATE_LIMIT_WINDOW", 60, min_val=1, max_val=86400)
    RATE_LIMIT_STREAM_REQUESTS = _env_int("RATE_LIMIT_STREAM_REQUESTS", 600, min_val=1, max_val=200000)
    RATE_LIMIT_MAX_KEYS = _env_int("RATE_LIMIT_MAX_KEYS", 10000, min_val=100, max_val=500000)
    RATE_LIMIT_GLOBAL_API = _env_int("RATE_LIMIT_GLOBAL_API", 0, min_val=0, max_val=1000000)
    RATE_LIMIT_GLOBAL_STREAM = _env_int("RATE_LIMIT_GLOBAL_STREAM", 0, min_val=0, max_val=1000000)

    TRUST_PROXY_HEADERS = _env_bool("TRUST_PROXY_HEADERS", "false")
    TRUST_PROXY_HOPS = _env_int("TRUST_PROXY_HOPS", 1, min_val=1, max_val=10)

    # Anti-ban Telegram client pacing & concurrency defaults
    TG_MIN_RPC_GAP = _env_float("TG_MIN_RPC_GAP", 1.0, min_val=0.25, max_val=30.0)
    TG_MAX_CONCURRENT_MEDIA = _env_int("TG_MAX_CONCURRENT_MEDIA", 2, min_val=1, max_val=4)
    TG_MIN_CHUNK_GAP = _env_float("TG_MIN_CHUNK_GAP", 0.05, min_val=0.0, max_val=5.0)
    TG_MAX_STREAM_MBPS = _env_float("TG_MAX_STREAM_MBPS", 0.0, min_val=0.0, max_val=1000.0)
    TG_FILE_REF_REFRESH_COOLDOWN = _env_int("TG_FILE_REF_REFRESH_COOLDOWN", 30, min_val=5, max_val=3600)
    # Retained for env/README compatibility; FloodWait waits are coordinated by the circuit breaker
    TG_MAX_FLOOD_WAIT_SLEEP = _env_int("TG_MAX_FLOOD_WAIT_SLEEP", 60, min_val=5, max_val=300)
    TG_SYNC_COOLDOWN = _env_int("TG_SYNC_COOLDOWN", 120, min_val=30, max_val=86400)
    TG_INITIAL_SYNC_LIMIT = _env_int("TG_INITIAL_SYNC_LIMIT", 200, min_val=1, max_val=500)
    TG_INCREMENTAL_SYNC_LIMIT = _env_int("TG_INCREMENTAL_SYNC_LIMIT", 40, min_val=1, max_val=200)

    WATCH_LOG_EVENTS = _env_bool("WATCH_LOG_EVENTS", "true")
    FAST_SEARCH_BUDGET_S = _env_float("FAST_SEARCH_BUDGET_S", 1.5, min_val=0.2, max_val=15.0)
    ENABLE_CHANNEL_CATALOGS = _env_bool("ENABLE_CHANNEL_CATALOGS", "true")
    ALBUM_DEBOUNCE_S = _env_float("ALBUM_DEBOUNCE_S", 0.75, min_val=0.0, max_val=5.0)
    ENABLE_GAP_SYNC = _env_bool("ENABLE_GAP_SYNC", "true")
    ENABLE_ANIME_KITSU = _env_bool("ENABLE_ANIME_KITSU", "false")
    PREFERRED_SUB_LANG = _normalize_lang_code(os.getenv("PREFERRED_SUB_LANG") or "")
    META_PROVIDER = _normalize_choice(os.getenv("META_PROVIDER"), _ALLOWED_META_PROVIDERS, "auto")
    META_FALLBACK_PROVIDER = _normalize_choice(
        os.getenv("META_FALLBACK_PROVIDER"), _ALLOWED_META_FALLBACK_PROVIDERS, "cinemeta"
    )
    ENABLE_TVDB = _env_bool("ENABLE_TVDB", "false")
    TVDB_API_KEY = (os.getenv("TVDB_API_KEY") or "").strip()
    TVDB_PIN = (os.getenv("TVDB_PIN") or "").strip()
    DEPLOYMENT_MODE = _normalize_choice(os.getenv("DEPLOYMENT_MODE"), _ALLOWED_DEPLOYMENT_MODES, "auto")
    CF_TUNNEL_URL = _normalize_cf_stream_url(os.getenv("CF_TUNNEL_URL") or "")
    CF_STREAM_MODE = _normalize_choice(os.getenv("CF_STREAM_MODE"), _ALLOWED_CF_STREAM_MODES, "off")
    CF_STREAM_URL = _normalize_cf_stream_url(os.getenv("CF_STREAM_URL") or "")
    CF_STREAM_SECRET = (os.getenv("CF_STREAM_SECRET") or "").strip()
    CF_STREAM_TTL_HOURS = _env_int("CF_STREAM_TTL_HOURS", 24, min_val=1, max_val=168)
    HLS_SEGMENT_TYPE = _normalize_choice(os.getenv("HLS_SEGMENT_TYPE"), _ALLOWED_HLS_SEGMENT_TYPES, "ts")
    GDRIVE_RCLONE_ENABLED = _env_bool("GDRIVE_RCLONE_ENABLED", "false")
    GDRIVE_RCLONE_URL = _normalize_rclone_url(os.getenv("GDRIVE_RCLONE_URL") or "")
    GDRIVE_RCLONE_USER = (os.getenv("GDRIVE_RCLONE_USER") or "").strip()
    GDRIVE_RCLONE_PASS = (os.getenv("GDRIVE_RCLONE_PASS") or "").strip()
    GDRIVE_RCLONE_ROOT = (os.getenv("GDRIVE_RCLONE_ROOT") or "/").strip() or "/"
    GDRIVE_RCLONE_TTL = _env_int("GDRIVE_RCLONE_TTL", 300, min_val=30, max_val=86400)
    MONTHLY_BANDWIDTH_WARN_GB = _env_float("MONTHLY_BANDWIDTH_WARN_GB", 0.0, min_val=0.0, max_val=100000.0)
    MONTHLY_BANDWIDTH_CAP_GB = _env_float("MONTHLY_BANDWIDTH_CAP_GB", 0.0, min_val=0.0, max_val=100000.0)

    CONFIG_PASSWORD = os.getenv("CONFIG_PASSWORD", "")
    DISABLE_WIZARD = _env_bool("DISABLE_WIZARD", "false")

    @classmethod
    def effective_addon_url(cls) -> str:
        return get_effective_addon_url(cls)

    @classmethod
    def is_low_memory(cls) -> bool:
        """Return True when MEMORY_MODE is 'low' or auto-detected cgroup limit <= 768 MB."""
        global _cgroup_limit_cache
        mode = str(cls.MEMORY_MODE or "auto").strip().lower()
        if mode == "low":
            return True
        if mode == "standard":
            return False
        if _cgroup_limit_cache is _UNSET:
            _cgroup_limit_cache = _detect_cgroup_memory_limit_bytes()
        return _cgroup_limit_cache is not None and _cgroup_limit_cache <= _LOW_MEMORY_THRESHOLD_BYTES

    @classmethod
    def block_cache_max_bytes(cls) -> int:
        return (16 if cls.is_low_memory() else 32) * 1024 * 1024

    @classmethod
    def seg_cache_max_bytes(cls) -> int:
        return (12 if cls.is_low_memory() else 32) * 1024 * 1024

    @classmethod
    def sub_cache_max_bytes(cls) -> int:
        return (4 if cls.is_low_memory() else 8) * 1024 * 1024

    @classmethod
    def hls_session_disk_bytes(cls) -> int:
        return (48 if cls.is_low_memory() else 128) * 1024 * 1024

    @classmethod
    def hls_max_sessions(cls) -> int:
        return 1 if cls.is_low_memory() else 2

    @classmethod
    def hls_idle_ttl_s(cls) -> float:
        return 15.0 if cls.is_low_memory() else 25.0

    @classmethod
    def effective_rate_limit_max_keys(cls) -> int:
        base = _to_int(cls.RATE_LIMIT_MAX_KEYS, 10000, min_val=100, max_val=500000)
        return min(base, 2000) if cls.is_low_memory() else base

    @classmethod
    def apply_file_overrides(cls):
        """Overlay settings saved from /configure on top of env defaults."""
        saved = config_store.load_file_config()
        for key, value in saved.items():
            if key == "CONFIG_PASSWORD":
                if value:
                    cls.CONFIG_PASSWORD = value
                continue
            if hasattr(cls, key):
                setattr(cls, key, value)
        cls.normalize()

    @classmethod
    def normalize(cls):
        cls.PORT = _to_int(cls.PORT, 7860, min_val=1, max_val=65535)
        cls.CACHE_TTL = _to_int(cls.CACHE_TTL, 1800, min_val=60, max_val=7 * 86400)
        cls.NEGATIVE_CACHE_TTL = _to_int(cls.NEGATIVE_CACHE_TTL, 300, min_val=15, max_val=86400)
        cls.CACHE_MAX_ENTRIES = _to_int(cls.CACHE_MAX_ENTRIES, 5000, min_val=200, max_val=200000)
        mode = str(cls.MEMORY_MODE or "auto").strip().lower()
        cls.MEMORY_MODE = mode if mode in _ALLOWED_MEMORY_MODES else "auto"

        cls.RATE_LIMIT_REQUESTS = _to_int(cls.RATE_LIMIT_REQUESTS, 120, min_val=1, max_val=100000)
        cls.RATE_LIMIT_WINDOW = _to_int(cls.RATE_LIMIT_WINDOW, 60, min_val=1, max_val=86400)
        cls.RATE_LIMIT_STREAM_REQUESTS = _to_int(cls.RATE_LIMIT_STREAM_REQUESTS, 600, min_val=1, max_val=200000)
        cls.RATE_LIMIT_MAX_KEYS = _to_int(cls.RATE_LIMIT_MAX_KEYS, 10000, min_val=100, max_val=500000)
        cls.RATE_LIMIT_GLOBAL_API = _to_int(cls.RATE_LIMIT_GLOBAL_API, 0, min_val=0, max_val=1000000)
        cls.RATE_LIMIT_GLOBAL_STREAM = _to_int(cls.RATE_LIMIT_GLOBAL_STREAM, 0, min_val=0, max_val=1000000)
        cls.TRUST_PROXY_HOPS = _to_int(cls.TRUST_PROXY_HOPS, 1, min_val=1, max_val=10)

        cls.TG_MIN_RPC_GAP = _to_float(cls.TG_MIN_RPC_GAP, 1.0, min_val=0.25, max_val=30.0)
        cls.TG_MAX_CONCURRENT_MEDIA = _to_int(cls.TG_MAX_CONCURRENT_MEDIA, 2, min_val=1, max_val=4)
        cls.TG_MIN_CHUNK_GAP = _to_float(cls.TG_MIN_CHUNK_GAP, 0.05, min_val=0.0, max_val=5.0)
        cls.TG_MAX_STREAM_MBPS = _to_float(cls.TG_MAX_STREAM_MBPS, 0.0, min_val=0.0, max_val=1000.0)
        cls.TG_FILE_REF_REFRESH_COOLDOWN = _to_int(cls.TG_FILE_REF_REFRESH_COOLDOWN, 30, min_val=5, max_val=3600)
        cls.TG_MAX_FLOOD_WAIT_SLEEP = _to_int(cls.TG_MAX_FLOOD_WAIT_SLEEP, 60, min_val=5, max_val=300)
        cls.TG_SYNC_COOLDOWN = _to_int(cls.TG_SYNC_COOLDOWN, 120, min_val=30, max_val=86400)
        cls.TG_INITIAL_SYNC_LIMIT = _to_int(cls.TG_INITIAL_SYNC_LIMIT, 200, min_val=1, max_val=500)
        cls.TG_INCREMENTAL_SYNC_LIMIT = _to_int(cls.TG_INCREMENTAL_SYNC_LIMIT, 40, min_val=1, max_val=200)
        cls.FAST_SEARCH_BUDGET_S = _to_float(cls.FAST_SEARCH_BUDGET_S, 1.5, min_val=0.2, max_val=15.0)
        cls.ALBUM_DEBOUNCE_S = _to_float(cls.ALBUM_DEBOUNCE_S, 0.75, min_val=0.0, max_val=5.0)

        if not isinstance(cls.API_ID, bool):
            try:
                if cls.API_ID is not None and str(cls.API_ID).strip() != "":
                    cls.API_ID = int(str(cls.API_ID).strip())
            except (ValueError, TypeError):
                pass

        for attr in (
            "ADDON_URL", "API_KEY", "API_HASH", "BOT_TOKEN", "USER_SESSION_STRING",
            "TMDB_API_KEY", "TMDB_LANGUAGE", "TIMEZONE",
            "TVDB_API_KEY", "TVDB_PIN", "CF_STREAM_SECRET",
            "GDRIVE_RCLONE_USER", "GDRIVE_RCLONE_PASS", "GDRIVE_RCLONE_ROOT",
        ):
            val = getattr(cls, attr, None)
            if isinstance(val, str):
                stripped = val.strip()
                if attr == "ADDON_URL":
                    stripped = stripped.rstrip("/")
                elif attr == "TIMEZONE" and not stripped:
                    stripped = "UTC"
                elif attr == "TMDB_LANGUAGE" and not stripped:
                    stripped = "en-US"
                elif attr == "GDRIVE_RCLONE_ROOT" and not stripped:
                    stripped = "/"
                setattr(cls, attr, stripped)

        for attr in ("TELEGRAM_CHANNEL_ID", "LOG_CHANNEL_ID"):
            val = getattr(cls, attr, None)
            if val and isinstance(val, str):
                stripped = val.strip()
                if stripped.startswith("-") or stripped.isdigit():
                    try:
                        setattr(cls, attr, int(stripped))
                    except ValueError:
                        setattr(cls, attr, stripped)
                else:
                    setattr(cls, attr, stripped)

        cls.RATE_LIMIT_ENABLED = _to_bool(cls.RATE_LIMIT_ENABLED, False)
        cls.TRUST_PROXY_HEADERS = _to_bool(cls.TRUST_PROXY_HEADERS, False)
        cls.WATCH_LOG_EVENTS = _to_bool(cls.WATCH_LOG_EVENTS, True)
        cls.ENABLE_CHANNEL_CATALOGS = _to_bool(cls.ENABLE_CHANNEL_CATALOGS, True)
        cls.ENABLE_GAP_SYNC = _to_bool(cls.ENABLE_GAP_SYNC, True)
        cls.ENABLE_ANIME_KITSU = _to_bool(cls.ENABLE_ANIME_KITSU, False)
        cls.PREFERRED_SUB_LANG = _normalize_lang_code(cls.PREFERRED_SUB_LANG)
        cls.META_PROVIDER = _normalize_choice(cls.META_PROVIDER, _ALLOWED_META_PROVIDERS, "auto")
        cls.META_FALLBACK_PROVIDER = _normalize_choice(
            cls.META_FALLBACK_PROVIDER, _ALLOWED_META_FALLBACK_PROVIDERS, "cinemeta"
        )
        cls.ENABLE_TVDB = _to_bool(cls.ENABLE_TVDB, False)
        cls.DEPLOYMENT_MODE = _normalize_choice(cls.DEPLOYMENT_MODE, _ALLOWED_DEPLOYMENT_MODES, "auto")
        cls.CF_TUNNEL_URL = _normalize_cf_stream_url(cls.CF_TUNNEL_URL)
        cls.CF_STREAM_MODE = _normalize_choice(cls.CF_STREAM_MODE, _ALLOWED_CF_STREAM_MODES, "off")
        cls.CF_STREAM_URL = _normalize_cf_stream_url(cls.CF_STREAM_URL)
        cls.CF_STREAM_TTL_HOURS = _to_int(cls.CF_STREAM_TTL_HOURS, 24, min_val=1, max_val=168)
        cls.HLS_SEGMENT_TYPE = _normalize_choice(cls.HLS_SEGMENT_TYPE, _ALLOWED_HLS_SEGMENT_TYPES, "ts")
        cls.GDRIVE_RCLONE_ENABLED = _to_bool(cls.GDRIVE_RCLONE_ENABLED, False)
        cls.GDRIVE_RCLONE_URL = _normalize_rclone_url(cls.GDRIVE_RCLONE_URL)
        cls.GDRIVE_RCLONE_TTL = _to_int(cls.GDRIVE_RCLONE_TTL, 300, min_val=30, max_val=86400)
        cls.MONTHLY_BANDWIDTH_WARN_GB = _to_float(cls.MONTHLY_BANDWIDTH_WARN_GB, 0.0, min_val=0.0, max_val=100000.0)
        cls.MONTHLY_BANDWIDTH_CAP_GB = _to_float(cls.MONTHLY_BANDWIDTH_CAP_GB, 0.0, min_val=0.0, max_val=100000.0)
        cls.DISABLE_WIZARD = _to_bool(cls.DISABLE_WIZARD, False)

    @classmethod
    def validate(cls):
        missing = []
        if not cls.API_ID:
            missing.append("API_ID")
        if not cls.API_HASH:
            missing.append("API_HASH")
        if not cls.BOT_TOKEN and not cls.USER_SESSION_STRING:
            missing.append("BOT_TOKEN or USER_SESSION_STRING")
        if not cls.TELEGRAM_CHANNEL_ID:
            missing.append("TELEGRAM_CHANNEL_ID")

        if missing:
            raise ValueError(
                f"Missing configuration: {', '.join(missing)}. "
                "Complete setup at /configure or set environment variables."
            )

        if isinstance(cls.API_ID, bool):
            raise ValueError("API_ID must be a positive integer.")
        try:
            cls.API_ID = int(cls.API_ID)
        except (ValueError, TypeError):
            raise ValueError("API_ID must be a valid integer.")
        if cls.API_ID <= 0:
            raise ValueError("API_ID must be a positive integer.")

        cls.normalize()


