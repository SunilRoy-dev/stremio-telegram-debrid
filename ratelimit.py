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

import ipaddress
import logging
import math
import re
import threading
import time
from collections import OrderedDict, deque

from config import Config

logger = logging.getLogger("ratelimit")

_hits: OrderedDict = OrderedDict()
_global_hits: dict = {}
_last_cleanup = time.monotonic()
_lock = threading.Lock()
_CLEANUP_INTERVAL = 30.0
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")


def _safe_ip_str(value: str) -> str:
    cleaned = _CTRL_RE.sub("", (value or "").strip())
    if not cleaned:
        return ""
    try:
        return str(ipaddress.ip_address(cleaned))
    except ValueError:
        return cleaned[:64]


def _client_ip(request) -> str:
    if getattr(Config, "TRUST_PROXY_HEADERS", False):
        xff = request.headers.get("x-forwarded-for")
        if xff:
            parts = [p.strip() for p in xff.split(",") if p.strip()]
            if parts:
                hops = max(1, int(getattr(Config, "TRUST_PROXY_HOPS", 1) or 1))
                # Pick from the right so client-prepended entries cannot spoof the IP
                idx = max(0, len(parts) - hops)
                candidate = parts[idx]
                try:
                    return str(ipaddress.ip_address(candidate))
                except ValueError:
                    pass
        real_ip = request.headers.get("x-real-ip")
        if real_ip:
            try:
                return str(ipaddress.ip_address(real_ip.strip()))
            except ValueError:
                pass
    client = getattr(request, "client", None)
    host = getattr(client, "host", None) if client else None
    return _safe_ip_str(host) or "unknown"


def _max_tracked_keys() -> int:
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


def _cleanup(now: float, window: int, force: bool = False):
    global _last_cleanup
    if not force and (now - _last_cleanup) < _CLEANUP_INTERVAL:
        return
    _last_cleanup = now
    cutoff = now - window
    stale = []
    for key, dq in _hits.items():
        while dq and dq[0] <= cutoff:
            dq.popleft()
        if not dq:
            stale.append(key)
    for key in stale:
        _hits.pop(key, None)


def _check_deque(dq: deque, now: float, window: int, limit: int) -> tuple:
    cutoff = now - window
    while dq and dq[0] <= cutoff:
        dq.popleft()
    if len(dq) >= limit:
        retry_after = max(1, int(math.ceil(dq[0] + window - now)))
        return False, retry_after, 0, retry_after
    dq.append(now)
    reset_in = max(1, int(math.ceil(dq[0] + window - now)))
    return True, 0, max(0, limit - len(dq)), reset_in


def _limit_status(ip: str, bucket: str) -> tuple:
    """Returns (allowed: bool, retry_after: int, remaining: int, reset_in: int, limit: int, scope: str)."""
    norm_bucket = "stream" if bucket == "stream" else "api"
    limit = _bucket_limit(norm_bucket)
    window = _window_seconds()
    now = time.monotonic()

    _cleanup(now, window, force=False)

    # Optional global ceiling protects Telegram even across many distributed IPs
    g_limit = _global_limit(norm_bucket)
    if g_limit > 0:
        gdq = _global_hits.get(norm_bucket)
        if gdq is None:
            gdq = deque()
            _global_hits[norm_bucket] = gdq
        cutoff = now - window
        while gdq and gdq[0] <= cutoff:
            gdq.popleft()
        if len(gdq) >= g_limit:
            retry_after = max(1, int(math.ceil(gdq[0] + window - now)))
            return False, retry_after, 0, retry_after, g_limit, "global"

    key = (ip, norm_bucket)
    dq = _hits.get(key)
    if dq is None:
        max_keys = _max_tracked_keys()
        if len(_hits) >= max_keys:
            _cleanup(now, window, force=True)
        while len(_hits) >= max_keys:
            _hits.popitem(last=False)
        dq = deque()
        _hits[key] = dq
    else:
        _hits.move_to_end(key)

    allowed, retry_after, remaining, reset_in = _check_deque(dq, now, window, limit)
    if allowed and g_limit > 0:
        _global_hits[norm_bucket].append(now)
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


def enabled() -> bool:
    return bool(Config.RATE_LIMIT_ENABLED)

