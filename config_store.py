"""
File-backed configuration store for /configure overrides.
Env vars act as defaults; values saved in data/config.json take precedence.
"""

import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import math
import os
import re
import secrets
import socket
import tempfile
import threading
from urllib.parse import unquote, urlparse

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
    "FAST_SEARCH_BUDGET_S", "ENABLE_CHANNEL_CATALOGS", "ALBUM_DEBOUNCE_S", "ENABLE_GAP_SYNC",
    "MEMORY_MODE",
    "ENABLE_ANIME_KITSU", "PREFERRED_SUB_LANG",
    "META_PROVIDER", "META_FALLBACK_PROVIDER",
    "ENABLE_TVDB", "TVDB_API_KEY", "TVDB_PIN",
    "DEPLOYMENT_MODE", "CF_TUNNEL_URL",
    "CF_STREAM_MODE", "CF_STREAM_URL", "CF_STREAM_SECRET", "CF_STREAM_TTL_HOURS",
    "HLS_SEGMENT_TYPE",
    "GDRIVE_RCLONE_ENABLED", "GDRIVE_RCLONE_URL", "GDRIVE_RCLONE_USER", "GDRIVE_RCLONE_PASS", "GDRIVE_RCLONE_ROOT", "GDRIVE_RCLONE_TTL",
    "MONTHLY_BANDWIDTH_WARN_GB", "MONTHLY_BANDWIDTH_CAP_GB",
    "WATCH_LOG_EVENTS", "CONFIG_PASSWORD",
]

# Non-secret tuning keys safe for JSON export/import. Never include credentials,
# tokens, passwords, channel IDs, hostnames, or DISABLE_WIZARD.
EXPORTABLE_KEYS = (
    "TIMEZONE",
    "TMDB_LANGUAGE",
    "CACHE_TTL",
    "NEGATIVE_CACHE_TTL",
    "RATE_LIMIT_ENABLED",
    "RATE_LIMIT_REQUESTS",
    "RATE_LIMIT_WINDOW",
    "RATE_LIMIT_STREAM_REQUESTS",
    "TRUST_PROXY_HEADERS",
    "TG_MIN_RPC_GAP",
    "TG_MAX_CONCURRENT_MEDIA",
    "TG_SYNC_COOLDOWN",
    "FAST_SEARCH_BUDGET_S",
    "ENABLE_CHANNEL_CATALOGS",
    "ALBUM_DEBOUNCE_S",
    "ENABLE_GAP_SYNC",
    "MEMORY_MODE",
    "ENABLE_ANIME_KITSU",
    "PREFERRED_SUB_LANG",
    "META_PROVIDER",
    "META_FALLBACK_PROVIDER",
    "ENABLE_TVDB",
    "DEPLOYMENT_MODE",
    "CF_STREAM_MODE",
    "CF_STREAM_TTL_HOURS",
    "HLS_SEGMENT_TYPE",
    "GDRIVE_RCLONE_ENABLED",
    "GDRIVE_RCLONE_ROOT",
    "GDRIVE_RCLONE_TTL",
    "MONTHLY_BANDWIDTH_WARN_GB",
    "MONTHLY_BANDWIDTH_CAP_GB",
    "WATCH_LOG_EVENTS",
)

MEMORY_MODES = ("auto", "low", "standard")
_MEMORY_MODE_SET = set(MEMORY_MODES)

META_PROVIDERS = ("auto", "tmdb", "cinemeta", "tvdb", "kitsu", "anilist", "mal")
_META_PROVIDER_SET = set(META_PROVIDERS)
META_FALLBACK_PROVIDERS = ("cinemeta", "tmdb", "tvdb", "kitsu", "anilist", "mal", "none")
_META_FALLBACK_PROVIDER_SET = set(META_FALLBACK_PROVIDERS)
CF_STREAM_MODES = ("off", "cloudflare", "both")
_CF_STREAM_MODE_SET = set(CF_STREAM_MODES)
DEPLOYMENT_MODES = ("auto", "local_tunnel", "cloud_vps", "cloud_worker", "cloud_worker_mtproto")
_DEPLOYMENT_MODE_SET = set(DEPLOYMENT_MODES)
HLS_SEGMENT_TYPES = ("ts", "fmp4")
_HLS_SEGMENT_TYPE_SET = set(HLS_SEGMENT_TYPES)
_BLOCKED_METADATA_HOSTS = frozenset({
    "metadata.google.internal",
    "metadata.goog",
    "metadata",
})
_BLOCKED_SSRF_NETS = (
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("100.100.100.200/32"),
    ipaddress.ip_network("fd00:ec2::254/128"),
)
_NAT64_WELL_KNOWN_NET = ipaddress.ip_network("64:ff9b::/96")
_NONCANONICAL_IPV4_PART_RE = re.compile(r"^(?:0x[0-9a-f]+|[0-9]+)$")

_INT_BOUNDS = {
    "CACHE_TTL": (60, 604_800),
    "NEGATIVE_CACHE_TTL": (15, 86_400),
    "RATE_LIMIT_REQUESTS": (1, 100_000),
    "RATE_LIMIT_WINDOW": (1, 86_400),
    "RATE_LIMIT_STREAM_REQUESTS": (1, 200_000),
    "TG_MAX_CONCURRENT_MEDIA": (1, 4),
    "TG_SYNC_COOLDOWN": (30, 86_400),
    "CF_STREAM_TTL_HOURS": (1, 168),
    "GDRIVE_RCLONE_TTL": (30, 86_400),
}
_FLOAT_BOUNDS = {
    "TG_MIN_RPC_GAP": (0.25, 30.0),
    "FAST_SEARCH_BUDGET_S": (0.2, 15.0),
    "ALBUM_DEBOUNCE_S": (0.0, 5.0),
    "MONTHLY_BANDWIDTH_WARN_GB": (0.0, 100_000.0),
    "MONTHLY_BANDWIDTH_CAP_GB": (0.0, 100_000.0),
}

_INT_KEYS = {"API_ID", *_INT_BOUNDS.keys()}
_FLOAT_KEYS = set(_FLOAT_BOUNDS.keys())
_BOOL_KEYS = {
    "RATE_LIMIT_ENABLED",
    "WATCH_LOG_EVENTS",
    "TRUST_PROXY_HEADERS",
    "ENABLE_CHANNEL_CATALOGS",
    "ENABLE_GAP_SYNC",
    "ENABLE_ANIME_KITSU",
    "ENABLE_TVDB",
    "GDRIVE_RCLONE_ENABLED",
}
_SECRET_KEYS = {
    "API_HASH", "BOT_TOKEN", "USER_SESSION_STRING", "API_KEY", "TMDB_API_KEY",
    "TVDB_API_KEY", "TVDB_PIN", "CF_STREAM_SECRET", "GDRIVE_RCLONE_PASS",
    "CONFIG_PASSWORD", "SETUP_TOKEN",
}

PBKDF2_PREFIX = "pbkdf2$"
PBKDF2_ITERATIONS = 210_000
MIN_PASSWORD_LEN = 6
MAX_PASSWORD_LEN = 256
SETUP_TOKEN_ENV = "SETUP_TOKEN"
SETUP_TOKEN_FILENAME = ".setup_token"
MIN_ENV_SETUP_TOKEN_LEN = 8
MIN_STORED_SETUP_TOKEN_LEN = 16
MAX_SETUP_TOKEN_LEN = 256

_VERSIONED_HASH_RE = re.compile(r"^pbkdf2\$(\d+)\$([A-Za-z0-9+/=]{12,64})\$([A-Za-z0-9+/=]{43,44})$")
_LEGACY_HASH_RE = re.compile(r"^([A-Za-z0-9+/]{22}==)\$([A-Za-z0-9+/]{43}=)$")
_BOT_TOKEN_RE = re.compile(r"^\d+:[A-Za-z0-9_-]+$")
_CHANNEL_RE = re.compile(r"^(?:-?\d+|@?[A-Za-z][A-Za-z0-9_]{3,63})$")
_SUB_LANG_RE = re.compile(r"^[a-z]{2,3}$")
_CTRL_OR_WS_RE = re.compile(r"[\s\x00-\x1f\x7f]")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")


def _is_valid_cf_stream_url(url: str) -> bool:
    """Validate an https:// Cloudflare Worker URL without userinfo, query, or fragment."""
    if len(url) > 300 or _CTRL_OR_WS_RE.search(url):
        return False
    if "@" in url or "?" in url or "#" in url:
        return False
    try:
        parsed = urlparse(url)
        _ = parsed.port
    except ValueError:
        return False
    return (
        parsed.scheme.lower() == "https"
        and bool(parsed.hostname)
        and parsed.username is None
        and parsed.password is None
        and not parsed.query
        and not parsed.fragment
    )


def is_blocked_ssrf_ip(ip_obj) -> bool:
    """Block cloud-metadata, link-local, unspecified, and multicast targets.

    Loopback (127.0.0.1 / ::1) and private RFC1918 hosts remain allowed so
    local self-hosted `rclone serve http` endpoints work out of the box.
    """
    try:
        if isinstance(ip_obj, ipaddress.IPv6Address):
            if ip_obj.ipv4_mapped is not None:
                return is_blocked_ssrf_ip(ip_obj.ipv4_mapped)
            if ip_obj in _NAT64_WELL_KNOWN_NET:
                return is_blocked_ssrf_ip(ipaddress.IPv4Address(ip_obj.packed[-4:]))
        if any(ip_obj.version == net.version and ip_obj in net for net in _BLOCKED_SSRF_NETS):
            return True
        return bool(ip_obj.is_link_local or ip_obj.is_unspecified or ip_obj.is_multicast)
    except Exception:
        return True


def _is_noncanonical_ipv4_host(host: str) -> bool:
    """Return True for decimal, hex, octal, or short dotted numeric IPv4 host literals."""
    cleaned = (host or "").strip().lower().rstrip(".")
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    if not cleaned:
        return False
    parts = cleaned.split(".")
    if len(parts) > 4 or not all(_NONCANONICAL_IPV4_PART_RE.match(p) for p in parts):
        return False
    try:
        canonical = ipaddress.IPv4Address(cleaned)
        return str(canonical) != cleaned
    except ValueError:
        return True


def is_safe_rclone_host(hostname: str, port: int = None, resolve_dns: bool = False) -> bool:
    """Validate an rclone target host against cloud-metadata/link-local SSRF."""
    host = (hostname or "").strip().lower().rstrip(".")
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    if not host or host in _BLOCKED_METADATA_HOSTS or _is_noncanonical_ipv4_host(host):
        return False
    try:
        return not is_blocked_ssrf_ip(ipaddress.ip_address(host))
    except ValueError:
        pass
    if resolve_dns:
        try:
            infos = socket.getaddrinfo(host, port or 80, type=socket.SOCK_STREAM)
        except OSError:
            return False
        if not infos:
            return False
        for info in infos:
            sockaddr = info[4]
            if not sockaddr:
                continue
            try:
                ip_obj = ipaddress.ip_address(sockaddr[0])
            except ValueError:
                return False
            if is_blocked_ssrf_ip(ip_obj):
                return False
    return True


def is_safe_rclone_root(root: str) -> bool:
    """Allow normal folder names (even 'My..Folder') while blocking traversal segments."""
    if not isinstance(root, str):
        return False
    stripped = root.strip()
    if len(stripped) > 300 or _CTRL_RE.search(stripped):
        return False
    if "\\" in stripped or "%5c" in stripped.lower() or "%00" in stripped.lower():
        return False
    candidate = stripped
    for _ in range(10):
        if "\\" in candidate or _CTRL_RE.search(candidate):
            return False
        if any(seg in (".", "..") for seg in candidate.split("/") if seg):
            return False
        decoded = unquote(candidate)
        if decoded == candidate:
            return True
        candidate = decoded
    if "\\" in candidate or _CTRL_RE.search(candidate):
        return False
    if any(seg in (".", "..") for seg in candidate.split("/") if seg):
        return False
    return unquote(candidate) == candidate


def _is_valid_rclone_url(url: str) -> bool:
    """Validate an http(s):// rclone serve URL without userinfo, query, fragment, or metadata/link-local host."""
    if len(url) > 300 or _CTRL_OR_WS_RE.search(url):
        return False
    if "@" in url or "?" in url or "#" in url:
        return False
    try:
        parsed = urlparse(url)
        _ = parsed.port
    except ValueError:
        return False
    return (
        parsed.scheme.lower() in ("http", "https")
        and bool(parsed.hostname)
        and parsed.username is None
        and parsed.password is None
        and not parsed.query
        and not parsed.fragment
        and not _is_noncanonical_ipv4_host(parsed.hostname)
        and is_safe_rclone_host(parsed.hostname, resolve_dns=False)
    )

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
    if isinstance(val, float):
        if not math.isfinite(val) or not val.is_integer():
            return None
        try:
            return int(val)
        except (TypeError, ValueError, OverflowError):
            return None
    if isinstance(val, int):
        return val
    if isinstance(val, str):
        val = val.strip()
        if not val:
            return None
        try:
            return int(val)
        except (TypeError, ValueError, OverflowError):
            return None
    return None


def _parse_strict_float(val):
    if isinstance(val, bool) or val is None:
        return None
    if not isinstance(val, (int, float, str)):
        return None
    if isinstance(val, str):
        val = val.strip()
        if not val:
            return None
    try:
        num = float(val)
        return num if math.isfinite(num) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _parse_strict_bool(val):
    if isinstance(val, bool):
        return val
    if isinstance(val, int) and val in (0, 1):
        return bool(val)
    if isinstance(val, str):
        s = val.strip().lower()
        if s in ("1", "true", "yes", "on"):
            return True
        if s in ("0", "false", "no", "off"):
            return False
    return None


def _config_file_state() -> str:
    with _file_lock:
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
            bounds = _INT_BOUNDS.get(k)
            if bounds and not (bounds[0] <= parsed <= bounds[1]):
                continue
            v = parsed
        elif k in _FLOAT_KEYS:
            parsed = _parse_strict_float(v)
            if parsed is None:
                continue
            bounds = _FLOAT_BOUNDS.get(k)
            if bounds and not (bounds[0] <= parsed <= bounds[1]):
                continue
            v = parsed
        elif k in _BOOL_KEYS:
            parsed = _parse_strict_bool(v)
            if parsed is None:
                continue
            v = parsed
        elif k == "MEMORY_MODE":
            mode = str(v).strip().lower()
            if mode not in _MEMORY_MODE_SET:
                continue
            v = mode
        elif k == "META_PROVIDER":
            if not isinstance(v, str):
                continue
            prov = v.strip().lower()
            if prov not in _META_PROVIDER_SET:
                continue
            v = prov
        elif k == "META_FALLBACK_PROVIDER":
            if not isinstance(v, str):
                continue
            prov = v.strip().lower()
            if prov not in _META_FALLBACK_PROVIDER_SET:
                continue
            v = prov
        elif k == "DEPLOYMENT_MODE":
            if not isinstance(v, str):
                continue
            mode = v.strip().lower()
            if mode not in _DEPLOYMENT_MODE_SET:
                continue
            v = mode
        elif k == "CF_TUNNEL_URL":
            if not isinstance(v, str):
                continue
            url = v.strip().rstrip("/")
            if url and not _is_valid_cf_stream_url(url):
                continue
            v = url
        elif k == "CF_STREAM_MODE":
            if not isinstance(v, str):
                continue
            mode = v.strip().lower()
            if mode not in _CF_STREAM_MODE_SET:
                continue
            v = mode
        elif k == "HLS_SEGMENT_TYPE":
            if not isinstance(v, str):
                continue
            seg_type = v.strip().lower()
            if seg_type not in _HLS_SEGMENT_TYPE_SET:
                continue
            v = seg_type
        elif k == "CF_STREAM_URL":
            if not isinstance(v, str):
                continue
            url = v.strip().rstrip("/")
            if url and not _is_valid_cf_stream_url(url):
                continue
            v = url
        elif k == "GDRIVE_RCLONE_URL":
            if not isinstance(v, str):
                continue
            url = v.strip().rstrip("/")
            if url and not _is_valid_rclone_url(url):
                continue
            v = url
        elif k == "GDRIVE_RCLONE_ROOT":
            if not isinstance(v, str):
                continue
            root = v.strip() or "/"
            if not is_safe_rclone_root(root):
                continue
            v = root
        elif k == "GDRIVE_RCLONE_USER":
            if not isinstance(v, str):
                continue
            val = v.strip()
            if val and (len(val) > 128 or _CTRL_RE.search(val)):
                continue
            v = val
        elif k == "TMDB_API_KEY":
            if not isinstance(v, str):
                continue
            val = v.strip()
            if val and (len(val) > 256 or _CTRL_OR_WS_RE.search(val)):
                continue
            v = val
        elif k in ("CF_STREAM_SECRET", "TVDB_API_KEY", "TVDB_PIN", "GDRIVE_RCLONE_PASS"):
            if not isinstance(v, str):
                continue
            val = v.strip()
            if val and (len(val) > 256 or _CTRL_OR_WS_RE.search(val)):
                continue
            v = val
        elif k == "PREFERRED_SUB_LANG":
            if not isinstance(v, str):
                continue
            lang = v.strip()
            if lang and not _SUB_LANG_RE.match(lang):
                continue
            v = lang
        elif k == "CONFIG_PASSWORD":
            # Preserve exact password characters (no silent .strip() lockout).
            pw = v if isinstance(v, str) else str(v)
            if not pw or not pw.strip():
                continue
            stripped = pw.strip()
            v = stripped if _is_hashed_password(stripped) else _hash_password(pw)
        else:
            v = str(v).strip()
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
    env_pass = os.getenv("CONFIG_PASSWORD", "")
    if env_pass and env_pass.strip():
        return _safe_compare(password, env_pass)
    return False


def can_unlock_wizard() -> bool:
    file_cfg = load_file_config()
    if file_cfg.get("CONFIG_PASSWORD"):
        return True
    if os.getenv("CONFIG_PASSWORD", "").strip():
        return True
    return False


def _setup_token_file() -> str:
    return os.path.join(DATA_DIR, SETUP_TOKEN_FILENAME)


def _read_env_setup_token() -> tuple[str, bool]:
    """Return (valid_env_token, had_invalid_env_value)."""
    raw = os.getenv(SETUP_TOKEN_ENV, "").strip()
    if not raw:
        return "", False
    if MIN_ENV_SETUP_TOKEN_LEN <= len(raw) <= MAX_SETUP_TOKEN_LEN and not _CTRL_RE.search(raw):
        return raw, False
    return "", True


def _read_setup_token_file() -> str:
    path = _setup_token_file()
    if not os.path.exists(path):
        return ""
    try:
        with open(path, "r", encoding="utf-8") as f:
            tok = f.read().strip()
        if MIN_STORED_SETUP_TOKEN_LEN <= len(tok) <= MAX_SETUP_TOKEN_LEN and not _CTRL_RE.search(tok):
            return tok
    except Exception as e:
        logger.error(
            "Failed to read setup token file %s in DATA_DIR (%s): %s. "
            "Check directory permissions (e.g. chown 1000:1000 for Docker) "
            "or set CONFIG_PASSWORD in your environment variables.",
            path,
            DATA_DIR,
            e,
        )
    return ""


def _write_setup_token_file(token: str) -> bool:
    tmp_path = None
    path = _setup_token_file()
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(dir=DATA_DIR, prefix=".setup_token.", suffix=".tmp")
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(token + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
        try:
            os.chmod(path, 0o600)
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
        logger.error(
            "DATA_DIR (%s) is not writable while saving %s: %s. "
            "Fix volume ownership/permissions (e.g. chown 1000:1000 for Docker UID 1000) "
            "or set CONFIG_PASSWORD in your environment variables.",
            DATA_DIR,
            path,
            e,
        )
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        return False


def get_or_create_setup_token() -> str:
    """Return the active first-run setup token, creating .setup_token only on first run."""
    with _file_lock:
        if not is_first_run():
            return ""
        env_tok, env_invalid = _read_env_setup_token()
        if env_tok:
            return env_tok
        if env_invalid:
            logger.warning(
                "SETUP_TOKEN env var must be %d-%d characters without control characters; "
                "generating a random one-time setup token instead.",
                MIN_ENV_SETUP_TOKEN_LEN,
                MAX_SETUP_TOKEN_LEN,
            )
        existing = _read_setup_token_file()
        if existing:
            return existing
        token = secrets.token_urlsafe(24)
        if not _write_setup_token_file(token):
            return ""
        return token


def verify_setup_token(candidate: str) -> bool:
    """Fail-closed constant-time check against the active first-run setup token."""
    if not isinstance(candidate, str) or not candidate or len(candidate) > MAX_SETUP_TOKEN_LEN:
        return False
    cand = candidate.strip()
    if not cand:
        return False
    with _file_lock:
        if not is_first_run():
            return False
        env_tok, _ = _read_env_setup_token()
        expected = env_tok or _read_setup_token_file()
        if not expected:
            return False
        return _safe_compare(cand, expected)


def clear_setup_token() -> None:
    """Remove the persisted .setup_token file if present."""
    with _file_lock:
        path = _setup_token_file()
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        except OSError as e:
            logger.warning(f"Failed to remove setup token file: {e}")


def is_first_run() -> bool:
    """True only on a brand-new instance with no config file or credentials."""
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


def claim_wizard(password: str, setup_token: str = "") -> tuple[bool, str]:
    """Atomically claim a first-run instance after verifying the one-time setup token."""
    with _file_lock:
        if not is_first_run():
            return False, "already_claimed"
        if not verify_setup_token(setup_token):
            return False, "invalid_setup_token"
        if not isinstance(password, str) or len(password.strip()) < MIN_PASSWORD_LEN:
            return False, f"Password must be at least {MIN_PASSWORD_LEN} characters."
        if len(password) > MAX_PASSWORD_LEN:
            return False, f"Password must be at most {MAX_PASSWORD_LEN} characters."
        cfg = {"CONFIG_PASSWORD": password}
        if not save_file_config(cfg):
            return False, "save_failed"
        clear_setup_token()
        return True, ""


def mask_value(key: str, value) -> str:
    if value is None or value == "":
        return ""
    s = str(value)
    if key in _SECRET_KEYS:
        if key in ("CONFIG_PASSWORD", "SETUP_TOKEN") or len(s) <= 12:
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

    for key, (min_v, max_v) in _INT_BOUNDS.items():
        raw_val = data.get(key)
        if raw_val not in (None, ""):
            parsed = _parse_strict_int(raw_val)
            if parsed is None or parsed < min_v or parsed > max_v:
                errors.append(f"{key} must be an integer between {min_v} and {max_v}.")

    for key, (min_v, max_v) in _FLOAT_BOUNDS.items():
        raw_val = data.get(key)
        if raw_val not in (None, ""):
            parsed = _parse_strict_float(raw_val)
            if parsed is None or parsed < min_v or parsed > max_v:
                errors.append(f"{key} must be a number between {min_v} and {max_v}.")

    tz = str(data.get("TIMEZONE") or "").strip()
    if tz and (len(tz) > 64 or _CTRL_OR_WS_RE.search(tz)):
        errors.append("TIMEZONE must be a valid short timezone name (e.g. UTC or Asia/Kolkata).")

    tmdb_lang = str(data.get("TMDB_LANGUAGE") or "").strip()
    if tmdb_lang and (len(tmdb_lang) > 20 or _CTRL_OR_WS_RE.search(tmdb_lang)):
        errors.append("TMDB_LANGUAGE must be a valid short language tag (e.g. en-US).")

    raw_mem = data.get("MEMORY_MODE")
    if raw_mem not in (None, ""):
        mem_mode = str(raw_mem).strip().lower()
        if mem_mode not in _MEMORY_MODE_SET:
            errors.append("MEMORY_MODE must be one of: auto, low, standard.")

    raw_meta = data.get("META_PROVIDER")
    if raw_meta not in (None, ""):
        if not isinstance(raw_meta, str) or raw_meta.strip().lower() not in _META_PROVIDER_SET:
            errors.append(f"META_PROVIDER must be one of: {', '.join(META_PROVIDERS)}.")

    raw_meta_fb = data.get("META_FALLBACK_PROVIDER")
    if raw_meta_fb not in (None, ""):
        if not isinstance(raw_meta_fb, str) or raw_meta_fb.strip().lower() not in _META_FALLBACK_PROVIDER_SET:
            errors.append(f"META_FALLBACK_PROVIDER must be one of: {', '.join(META_FALLBACK_PROVIDERS)}.")

    cf_mode = "off"
    raw_cf_mode = data.get("CF_STREAM_MODE")
    if raw_cf_mode not in (None, ""):
        if not isinstance(raw_cf_mode, str) or raw_cf_mode.strip().lower() not in _CF_STREAM_MODE_SET:
            errors.append(f"CF_STREAM_MODE must be one of: {', '.join(CF_STREAM_MODES)}.")
        else:
            cf_mode = raw_cf_mode.strip().lower()

    cf_url = ""
    raw_cf_url = data.get("CF_STREAM_URL")
    if raw_cf_url not in (None, ""):
        if not isinstance(raw_cf_url, str):
            errors.append("CF_STREAM_URL must be an https:// URL without query, fragment, or credentials.")
        else:
            candidate_url = raw_cf_url.strip().rstrip("/")
            if candidate_url:
                if not _is_valid_cf_stream_url(candidate_url):
                    errors.append(
                        "CF_STREAM_URL must be an https:// URL (max 300 chars) without whitespace, credentials, query, or fragment."
                    )
                else:
                    cf_url = candidate_url

    cf_secret = ""
    raw_cf_secret = data.get("CF_STREAM_SECRET")
    if raw_cf_secret not in (None, ""):
        if not isinstance(raw_cf_secret, str):
            errors.append("CF_STREAM_SECRET must be a string without whitespace or control characters.")
        else:
            candidate_secret = raw_cf_secret.strip()
            if candidate_secret and (len(candidate_secret) > 256 or _CTRL_OR_WS_RE.search(candidate_secret)):
                errors.append(
                    "CF_STREAM_SECRET must be at most 256 characters without whitespace or control characters."
                )
            else:
                cf_secret = candidate_secret

    if cf_mode in ("cloudflare", "both") and cf_url and len(cf_secret) < 16:
        errors.append("CF_STREAM_SECRET must be at least 16 characters when CF_STREAM_MODE is enabled with CF_STREAM_URL.")

    raw_hls_seg = data.get("HLS_SEGMENT_TYPE")
    if raw_hls_seg not in (None, ""):
        if not isinstance(raw_hls_seg, str) or raw_hls_seg.strip().lower() not in _HLS_SEGMENT_TYPE_SET:
            errors.append(f"HLS_SEGMENT_TYPE must be one of: {', '.join(HLS_SEGMENT_TYPES)}.")
    raw_dep_mode = data.get("DEPLOYMENT_MODE")
    if raw_dep_mode not in (None, ""):
        if not isinstance(raw_dep_mode, str) or raw_dep_mode.strip().lower() not in _DEPLOYMENT_MODE_SET:
            errors.append(f"DEPLOYMENT_MODE must be one of: {', '.join(DEPLOYMENT_MODES)}.")
    raw_tunnel_url = data.get("CF_TUNNEL_URL")
    if raw_tunnel_url not in (None, ""):
        if not isinstance(raw_tunnel_url, str):
            errors.append(
                "CF_TUNNEL_URL must be an https:// URL (max 300 chars) without whitespace, credentials, query, or fragment."
            )
        else:
            cand_tunnel = raw_tunnel_url.strip().rstrip("/")
            if cand_tunnel and not _is_valid_cf_stream_url(cand_tunnel):
                errors.append(
                    "CF_TUNNEL_URL must be an https:// URL (max 300 chars) without whitespace, credentials, query, or fragment."
                )

    raw_gd_url = data.get("GDRIVE_RCLONE_URL")
    if raw_gd_url not in (None, ""):
        if not isinstance(raw_gd_url, str):
            errors.append(
                "GDRIVE_RCLONE_URL must be an http:// or https:// URL (max 300 chars) without whitespace, credentials, query, fragment, or metadata/link-local host."
            )
        else:
            cand_gd = raw_gd_url.strip().rstrip("/")
            if cand_gd and not _is_valid_rclone_url(cand_gd):
                errors.append(
                    "GDRIVE_RCLONE_URL must be an http:// or https:// URL (max 300 chars) without whitespace, credentials, query, fragment, or metadata/link-local host."
                )
    raw_gd_root = data.get("GDRIVE_RCLONE_ROOT")
    if raw_gd_root not in (None, ""):
        if not isinstance(raw_gd_root, str) or not is_safe_rclone_root(raw_gd_root):
            errors.append("GDRIVE_RCLONE_ROOT must be a valid folder path without traversal segments or control characters.")
    raw_gd_user = data.get("GDRIVE_RCLONE_USER")
    if raw_gd_user not in (None, ""):
        if not isinstance(raw_gd_user, str) or len(raw_gd_user.strip()) > 128 or _CTRL_RE.search(raw_gd_user.strip()):
            errors.append("GDRIVE_RCLONE_USER must be at most 128 characters without control characters.")
    raw_gd_pass = data.get("GDRIVE_RCLONE_PASS")
    if raw_gd_pass not in (None, ""):
        if not isinstance(raw_gd_pass, str) or len(raw_gd_pass.strip()) > 256 or _CTRL_OR_WS_RE.search(raw_gd_pass.strip()):
            errors.append("GDRIVE_RCLONE_PASS must be at most 256 characters without whitespace or control characters.")
    raw_tmdb_key = data.get("TMDB_API_KEY")
    if raw_tmdb_key not in (None, ""):
        if not isinstance(raw_tmdb_key, str) or len(raw_tmdb_key.strip()) > 256 or _CTRL_OR_WS_RE.search(raw_tmdb_key.strip()):
            errors.append("TMDB_API_KEY must be at most 256 characters without whitespace or control characters.")

    for tvdb_key in ("TVDB_API_KEY", "TVDB_PIN"):
        raw_tvdb = data.get(tvdb_key)
        if raw_tvdb not in (None, ""):
            if not isinstance(raw_tvdb, str):
                errors.append(f"{tvdb_key} must be a string without whitespace or control characters.")
            else:
                tvdb_val = raw_tvdb.strip()
                if tvdb_val and (len(tvdb_val) > 256 or _CTRL_OR_WS_RE.search(tvdb_val)):
                    errors.append(
                        f"{tvdb_key} must be at most 256 characters without whitespace or control characters."
                    )

    sub_lang_raw = data.get("PREFERRED_SUB_LANG")
    if sub_lang_raw not in (None, ""):
        if not isinstance(sub_lang_raw, str):
            errors.append("PREFERRED_SUB_LANG must be empty or 2-3 lowercase letters (e.g. en, hi, jpn).")
        else:
            sub_lang = sub_lang_raw.strip()
            if sub_lang and not _SUB_LANG_RE.match(sub_lang):
                errors.append("PREFERRED_SUB_LANG must be empty or 2-3 lowercase letters (e.g. en, hi, jpn).")

    pw_raw = data.get("CONFIG_PASSWORD")
    if isinstance(pw_raw, str) and pw_raw != "" and not _is_hashed_password(pw_raw.strip()):
        if len(pw_raw.strip()) < MIN_PASSWORD_LEN:
            errors.append(f"CONFIG_PASSWORD must be at least {MIN_PASSWORD_LEN} characters.")
        elif len(pw_raw) > MAX_PASSWORD_LEN:
            errors.append(f"CONFIG_PASSWORD must be at most {MAX_PASSWORD_LEN} characters.")

    return errors


def export_tuning_settings() -> dict:
    """Export strictly non-secret tuning settings allowed by EXPORTABLE_KEYS."""
    saved = load_file_config()
    cfg_cls = None
    try:
        from config import Config as _Config
        cfg_cls = _Config
    except Exception:
        cfg_cls = None

    exported = {}
    for key in EXPORTABLE_KEYS:
        if key in saved and saved[key] is not None:
            raw = saved[key]
        elif cfg_cls is not None and hasattr(cfg_cls, key):
            raw = getattr(cfg_cls, key)
        else:
            continue
        if raw is None:
            continue
        if key in _INT_BOUNDS:
            parsed = _parse_strict_int(raw)
            if parsed is not None:
                min_v, max_v = _INT_BOUNDS[key]
                if min_v <= parsed <= max_v:
                    exported[key] = parsed
        elif key in _FLOAT_BOUNDS:
            parsed = _parse_strict_float(raw)
            if parsed is not None:
                min_v, max_v = _FLOAT_BOUNDS[key]
                if min_v <= parsed <= max_v:
                    exported[key] = round(parsed, 4)
        elif key in _BOOL_KEYS:
            parsed = _parse_strict_bool(raw)
            if parsed is not None:
                exported[key] = parsed
        elif key == "MEMORY_MODE":
            val = str(raw).strip().lower()
            if val in _MEMORY_MODE_SET:
                exported[key] = val
        elif key == "META_PROVIDER":
            val = str(raw).strip().lower()
            if val in _META_PROVIDER_SET:
                exported[key] = val
        elif key == "META_FALLBACK_PROVIDER":
            val = str(raw).strip().lower()
            if val in _META_FALLBACK_PROVIDER_SET:
                exported[key] = val
        elif key == "CF_STREAM_MODE":
            val = str(raw).strip().lower()
            if val in _CF_STREAM_MODE_SET:
                exported[key] = val
        elif key == "DEPLOYMENT_MODE":
            val = str(raw).strip().lower()
            if val in _DEPLOYMENT_MODE_SET:
                exported[key] = val
        elif key == "HLS_SEGMENT_TYPE":
            val = str(raw).strip().lower()
            if val in _HLS_SEGMENT_TYPE_SET:
                exported[key] = val
        elif key == "GDRIVE_RCLONE_ROOT":
            if isinstance(raw, str):
                val = raw.strip() or "/"
                if is_safe_rclone_root(val):
                    exported[key] = val
        elif key == "PREFERRED_SUB_LANG":
            if isinstance(raw, str):
                val = raw.strip()
                if val and _SUB_LANG_RE.match(val):
                    exported[key] = val
        else:
            val = str(raw).strip()
            if val:
                exported[key] = val
    return exported


def validate_import_settings(payload: dict) -> tuple[dict, dict]:
    """Validate an imported JSON tuning dict.

    Unknown keys and secret/credential/channel keys are silently dropped.
    Returns (valid_settings, errors_by_key).
    """
    if not isinstance(payload, dict):
        return {}, {"_payload": "Import payload must be a JSON object."}

    clean = {}
    errors = {}
    for key in EXPORTABLE_KEYS:
        if key not in payload:
            continue
        raw = payload[key]
        if key in _INT_BOUNDS:
            min_v, max_v = _INT_BOUNDS[key]
            parsed = _parse_strict_int(raw)
            if parsed is None or parsed < min_v or parsed > max_v:
                errors[key] = f"{key} must be an integer between {min_v} and {max_v}."
            else:
                clean[key] = parsed
        elif key in _FLOAT_BOUNDS:
            min_v, max_v = _FLOAT_BOUNDS[key]
            parsed = _parse_strict_float(raw)
            if parsed is None or parsed < min_v or parsed > max_v:
                errors[key] = f"{key} must be a number between {min_v} and {max_v}."
            else:
                clean[key] = parsed
        elif key in _BOOL_KEYS:
            parsed = _parse_strict_bool(raw)
            if parsed is None:
                errors[key] = f"{key} must be a boolean."
            else:
                clean[key] = parsed
        elif key == "MEMORY_MODE":
            if not isinstance(raw, str):
                errors[key] = "MEMORY_MODE must be one of: auto, low, standard."
                continue
            val = raw.strip().lower()
            if val not in _MEMORY_MODE_SET:
                errors[key] = "MEMORY_MODE must be one of: auto, low, standard."
            else:
                clean[key] = val
        elif key == "META_PROVIDER":
            if not isinstance(raw, str):
                errors[key] = f"META_PROVIDER must be one of: {', '.join(META_PROVIDERS)}."
                continue
            val = raw.strip().lower()
            if val not in _META_PROVIDER_SET:
                errors[key] = f"META_PROVIDER must be one of: {', '.join(META_PROVIDERS)}."
            else:
                clean[key] = val
        elif key == "META_FALLBACK_PROVIDER":
            if not isinstance(raw, str):
                errors[key] = f"META_FALLBACK_PROVIDER must be one of: {', '.join(META_FALLBACK_PROVIDERS)}."
                continue
            val = raw.strip().lower()
            if val not in _META_FALLBACK_PROVIDER_SET:
                errors[key] = f"META_FALLBACK_PROVIDER must be one of: {', '.join(META_FALLBACK_PROVIDERS)}."
            else:
                clean[key] = val
        elif key == "CF_STREAM_MODE":
            if not isinstance(raw, str):
                errors[key] = f"CF_STREAM_MODE must be one of: {', '.join(CF_STREAM_MODES)}."
                continue
            val = raw.strip().lower()
            if val not in _CF_STREAM_MODE_SET:
                errors[key] = f"CF_STREAM_MODE must be one of: {', '.join(CF_STREAM_MODES)}."
            else:
                clean[key] = val
        elif key == "DEPLOYMENT_MODE":
            if not isinstance(raw, str):
                errors[key] = f"DEPLOYMENT_MODE must be one of: {', '.join(DEPLOYMENT_MODES)}."
                continue
            val = raw.strip().lower()
            if val not in _DEPLOYMENT_MODE_SET:
                errors[key] = f"DEPLOYMENT_MODE must be one of: {', '.join(DEPLOYMENT_MODES)}."
            else:
                clean[key] = val
        elif key == "HLS_SEGMENT_TYPE":
            if not isinstance(raw, str):
                errors[key] = f"HLS_SEGMENT_TYPE must be one of: {', '.join(HLS_SEGMENT_TYPES)}."
                continue
            val = raw.strip().lower()
            if val not in _HLS_SEGMENT_TYPE_SET:
                errors[key] = f"HLS_SEGMENT_TYPE must be one of: {', '.join(HLS_SEGMENT_TYPES)}."
            else:
                clean[key] = val
        elif key == "GDRIVE_RCLONE_ROOT":
            if not isinstance(raw, str):
                errors[key] = "GDRIVE_RCLONE_ROOT must be a valid folder path without traversal segments or control characters."
                continue
            val = raw.strip() or "/"
            if not is_safe_rclone_root(val):
                errors[key] = "GDRIVE_RCLONE_ROOT must be a valid folder path without traversal segments or control characters."
            else:
                clean[key] = val
        elif key == "PREFERRED_SUB_LANG":
            if not isinstance(raw, str):
                errors[key] = "PREFERRED_SUB_LANG must be empty or 2-3 lowercase letters (e.g. en, hi, jpn)."
                continue
            val = raw.strip()
            if val and not _SUB_LANG_RE.match(val):
                errors[key] = "PREFERRED_SUB_LANG must be empty or 2-3 lowercase letters (e.g. en, hi, jpn)."
            else:
                clean[key] = val
        elif key == "TIMEZONE":
            if not isinstance(raw, str):
                errors[key] = "TIMEZONE must be a valid short timezone name (e.g. UTC or Asia/Kolkata)."
                continue
            val = raw.strip()
            if not val or len(val) > 64 or _CTRL_OR_WS_RE.search(val):
                errors[key] = "TIMEZONE must be a valid short timezone name (e.g. UTC or Asia/Kolkata)."
            else:
                clean[key] = val
        elif key == "TMDB_LANGUAGE":
            if not isinstance(raw, str):
                errors[key] = "TMDB_LANGUAGE must be a valid short language tag (e.g. en-US)."
                continue
            val = raw.strip()
            if not val or len(val) > 20 or _CTRL_OR_WS_RE.search(val):
                errors[key] = "TMDB_LANGUAGE must be a valid short language tag (e.g. en-US)."
            else:
                clean[key] = val
    return clean, errors
