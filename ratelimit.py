"""
Optional per-IP (and optional global) rate limiting for the Telegram Stremio addon.

- Disabled by default. The instance owner enables it (env or /configure wizard)
  when sharing the addon publicly.
- Two buckets:
    * "api"    -> JSON endpoints (manifest excluded): catalog / meta / stream resolve / subtitles / configure
    * "stream" -> media range / HLS endpoints (/stream/file, /stream/split, /stream/zip, /stream/hls)
  Media players fire many small range requests, so the stream bucket has a much
  higher default allowance so normal playback is never interrupted.
- Sliding window implemented in memory (per worker process) using a monotonic
  clock, thread-safe lock, and bounded LRU eviction.
- Reverse-proxy headers (X-Forwarded-For / X-Real-IP) are ONLY trusted when
  Config.TRUST_PROXY_HEADERS is explicitly enabled.
"""

from array import array
from bisect import bisect_right
import ipaddress
import logging
import math
import re
import threading
import time
from collections import OrderedDict

from config import Config

logger = logging.getLogger("ratelimit")

_hits: OrderedDict = OrderedDict()
_global_hits: dict = {}
_last_cleanup = time.monotonic()
_lock = threading.Lock()
_CLEANUP_INTERVAL = 30.0
_MIN_FORCED_CLEANUP_GAP = 1.0
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")


def _parse_ip_candidate(value: str) -> str:
    cleaned = _CTRL_RE.sub("", (value or "").strip())
    if not cleaned:
        return ""
    try:
        return str(ipaddress.ip_address(cleaned))
    except ValueError:
        pass
    # Handle bracketed IPv6 "[::1]:8080" and IPv4 "203.0.113.1:8080"
    if cleaned.startswith("[") and "]:" in cleaned:
        host, port = cleaned[1:].rsplit("]:", 1)
        if port.isdigit():
            try:
                return str(ipaddress.ip_address(host))
            except ValueError:
                return ""
    if cleaned.count(":") == 1:
        host, port = cleaned.split(":", 1)
        if port.isdigit():
            try:
                return str(ipaddress.ip_address(host))
            except ValueError:
                return ""
    return ""


def _safe_ip_str(value: str) -> str:
    parsed = _parse_ip_candidate(value)
    if parsed:
        return parsed
    cleaned = _CTRL_RE.sub("", (value or "").strip())
    return cleaned[:64] if cleaned else ""


def _client_ip(request) -> str:
    if getattr(Config, "TRUST_PROXY_HEADERS", False):
        getlist = getattr(request.headers, "getlist", None)
        if callable(getlist):
            xff_list = getlist("x-forwarded-for")
            xff = ",".join(str(v) for v in xff_list if v) if xff_list else ""
        else:
            xff = request.headers.get("x-forwarded-for")
        if xff:
            parts = [p.strip() for p in xff.split(",") if p.strip()]
            if parts:
                try:
                    hops = max(1, int(getattr(Config, "TRUST_PROXY_HOPS", 1) or 1))
                except (TypeError, ValueError):
                    hops = 1
                # Pick from the right so client-prepended entries cannot spoof the IP
                idx = max(0, len(parts) - hops)
                parsed = _parse_ip_candidate(parts[idx])
                if parsed:
                    return parsed
        else:
            real_ip = request.headers.get("x-real-ip")
            if real_ip:
                parsed = _parse_ip_candidate(real_ip)
                if parsed:
                    return parsed
    client = getattr(request, "client", None)
    host = getattr(client, "host", None) if client else None
    return _safe_ip_str(host) or "unknown"


def _max_tracked_keys() -> int:
    fn = getattr(Config, "effective_rate_limit_max_keys", None)
    if callable(fn):
        try:
            return max(100, int(fn()))
        except (TypeError, ValueError):
            pass
    try:
        return max(100, int(getattr(Config, "RATE_LIMIT_MAX_KEYS", 10000) or 10000))
    except (TypeError, ValueError):
        return 10000


def _bucket_limit(bucket: str) -> int:
    raw = Config.RATE_LIMIT_STREAM_REQUESTS if bucket == "stream" else Config.RATE_LIMIT_REQUESTS
    try:
        return max(1, int(raw))
    except (TypeError, ValueError):
        return 600 if bucket == "stream" else 120


def _global_limit(bucket: str) -> int:
    raw = (
        getattr(Config, "RATE_LIMIT_GLOBAL_STREAM", 0)
        if bucket == "stream"
        else getattr(Config, "RATE_LIMIT_GLOBAL_API", 0)
    )
    try:
        return max(0, int(raw or 0))
    except (TypeError, ValueError):
        return 0


def _window_seconds() -> int:
    try:
        return max(1, int(Config.RATE_LIMIT_WINDOW))
    except (TypeError, ValueError):
        return 60


def _prune_array(arr: array, cutoff: float):
    if arr and arr[0] <= cutoff:
        cut = bisect_right(arr, cutoff)
        if cut:
            del arr[:cut]


def _cleanup(now: float, window: int, force: bool = False):
    global _last_cleanup
    elapsed = now - _last_cleanup
    if force:
        if elapsed < _MIN_FORCED_CLEANUP_GAP:
            return
    elif elapsed < _CLEANUP_INTERVAL:
        return
    _last_cleanup = now
    cutoff = now - window
    stale = []
    for key, arr in _hits.items():
        _prune_array(arr, cutoff)
        if not arr:
            stale.append(key)
    for key in stale:
        _hits.pop(key, None)


def _check_window(arr: array, now: float, window: int, limit: int, record: bool = True) -> tuple:
    _prune_array(arr, now - window)
    if len(arr) >= limit:
        retry_after = max(1, int(math.ceil(arr[0] + window - now)))
        return False, retry_after, 0, retry_after
    if record:
        arr.append(now)
    reset_in = max(1, int(math.ceil((arr[0] + window - now) if arr else window)))
    return True, 0, max(0, limit - len(arr)), reset_in


def _limit_status(ip: str, bucket: str) -> tuple:
    """Returns (allowed: bool, retry_after: int, remaining: int, reset_in: int, limit: int, scope: str)."""
    norm_bucket = "stream" if bucket == "stream" else "api"
    limit = _bucket_limit(norm_bucket)
    window = _window_seconds()
    now = time.monotonic()

    _cleanup(now, window, force=False)

    # Optional global ceiling protects Telegram even across many distributed IPs
    g_limit = _global_limit(norm_bucket)
    g_arr = None
    if g_limit > 0:
        g_arr = _global_hits.get(norm_bucket)
        if g_arr is None:
            g_arr = array("d")
            _global_hits[norm_bucket] = g_arr
        g_ok, g_retry, _, _ = _check_window(g_arr, now, window, g_limit, record=False)
        if not g_ok:
            return False, g_retry, 0, g_retry, g_limit, "global"

    key = (ip, norm_bucket)
    arr = _hits.get(key)
    if arr is None:
        max_keys = _max_tracked_keys()
        if len(_hits) >= max_keys:
            _cleanup(now, window, force=True)
        while len(_hits) >= max_keys:
            _hits.popitem(last=False)
        arr = array("d")
        _hits[key] = arr
    else:
        _hits.move_to_end(key)

    allowed, retry_after, remaining, reset_in = _check_window(arr, now, window, limit, record=True)
    if allowed and g_arr is not None:
        g_arr.append(now)
    return allowed, retry_after, remaining, reset_in, limit, "ip"


async def check_rate_limit(request, bucket: str = "api") -> tuple:
    """
    Returns (allowed, retry_after, headers).
    When rate limiting is disabled this always returns (True, 0, {}).
    """
    if not Config.RATE_LIMIT_ENABLED:
        return True, 0, {}

    ip = _client_ip(request)
    with _lock:
        allowed, retry_after, remaining, reset_in, limit, scope = _limit_status(ip, bucket)

    headers = {
        "X-RateLimit-Limit": str(limit),
        "X-RateLimit-Remaining": str(max(0, remaining)),
        "X-RateLimit-Reset": str(reset_in),
    }
    if not allowed:
        headers["Retry-After"] = str(retry_after)
        logger.warning(
            f"Rate limit exceeded ({scope}) for {ip} on bucket '{bucket}' (retry after {retry_after}s)"
        )
    return allowed, retry_after, headers


def reset():
    """Clear in-memory rate-limit state (useful for tests or admin resets)."""
    global _last_cleanup
    with _lock:
        _hits.clear()
        _global_hits.clear()
        _last_cleanup = time.monotonic()


