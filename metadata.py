"""
Metadata enrichment for the Telegram Stremio addon.

- If TMDB_API_KEY is set: uses TMDB with `language=` localization for posters,
  titles, and descriptions while keeping canonical English genre labels.
- Otherwise: falls back to Stremio's Cinemeta (no key required, English only).
- All lookups are cached in the persistent SQLite cache (7 days TTL) so Telegram
  and metadata APIs are not hammered on repeated catalog loads.
"""

import re
import html
import math
import time
import random
import asyncio
import hashlib
import logging
import weakref
import unicodedata
from collections import OrderedDict
from email.utils import parsedate_to_datetime
from typing import Optional
from urllib.parse import quote

import httpx

import cache
from config import Config
from utils import IMDB_ID_RE, clean_title_prefix, is_ascii_digits, parse_split_info

logger = logging.getLogger("metadata")

META_TTL = 7 * 24 * 3600               # 7 days for positive results
NEGATIVE_TTL = 6 * 3600                # 6 hours for confirmed 404 / no-match
TRANSIENT_NEGATIVE_TTL = 60.0          # 60s L1 pause after 429 / network / 5xx
GENRE_LIST_TTL = 7 * 24 * 3600
_TVDB_BASE = "https://api4.thetvdb.com/v4"
_TVDB_TOKEN_TTL = 20 * 3600            # 20 hours RAM cache for TVDB bearer tokens
_L1_CACHE_MAX = 512
_MAX_RETRIES = 2
_MAX_FRESH_PER_BATCH = 40
_TRANSIENT_ERR_THRESHOLD = 4
_TRANSIENT_COOLDOWN_S = 15.0
_AUTH_COOLDOWN_S = 300.0
_MAX_RETRY_AFTER_COOLDOWN_S = 120.0
_INLINE_RETRY_AFTER_MAX_S = 5.0

_ANIME_PROVIDERS = ("kitsu", "anilist", "mal")
_ALL_PROVIDERS = ("tmdb", "cinemeta", "tvdb") + _ANIME_PROVIDERS
_VALID_META_PROVIDERS = ("auto",) + _ALL_PROVIDERS
_VALID_FALLBACK_PROVIDERS = ("none",) + _ALL_PROVIDERS

_PROVIDER_LIMITS = {
    "tmdb": {"concurrency": 3, "min_gap": 0.25},
    "cinemeta": {"concurrency": 2, "min_gap": 0.35},
    "tvdb": {"concurrency": 2, "min_gap": 0.50},
    "kitsu": {"concurrency": 2, "min_gap": 0.40},
    "anilist": {"concurrency": 1, "min_gap": 0.70},
    "mal": {"concurrency": 1, "min_gap": 0.80},
}

_RETRYABLE_STATUSES = {500, 502, 503, 504}
_API_KEY_REDACT_RE = re.compile(r"(api_?key=)[^&\s]+", re.IGNORECASE)
_BEARER_REDACT_RE = re.compile(r"(Bearer\s+)\S+", re.IGNORECASE)
_PIN_REDACT_RE = re.compile(r'("(?:apikey|api_key|pin)"\s*:\s*")[^"]+(")', re.IGNORECASE)
_UNAMBIGUOUS_SPLIT_RE = re.compile(
    r"(?:\.0\d{2,3}$|[._\- ]0\d{2,3}\.[a-z0-9]{2,5}$|"
    r"(?:[\(\[\s._\-]+)(?:cd|dis[ck])[._\- ]*\d{1,3}|"
    r"(?:[\s._\-]+of[._\- ]*\d{1,2})|[\(\[]\s*\d{1,2}\s*(?:of|/)\s*\d{1,2}\s*[\)\]]|"
    r"(?:[\s._\-]+\d{1,2}[._\- ]*of[._\- ]*\d{1,2}))",
    re.IGNORECASE,
)

_http_client: Optional[httpx.AsyncClient] = None
_http_client_loop = None

_loop_sems: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()
_loop_locks: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()
_loop_inflight: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()
_loop_clients: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()
_loop_client_locks: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()
_bg_close_tasks: set = set()

_provider_last_call = {p: 0.0 for p in _ALL_PROVIDERS}
_provider_cooldown_until = {p: 0.0 for p in _ALL_PROVIDERS}
_provider_cooldown_kind = {p: "" for p in _ALL_PROVIDERS}
_provider_consec_errors = {p: 0 for p in _ALL_PROVIDERS}
_tvdb_token_cache = {"cred_hash": "", "token": "", "expires": 0.0}

_l1_cache: "OrderedDict[str, tuple]" = OrderedDict()  # key -> (expires_monotonic, value)

_stats = {
    "hits": 0,
    "misses": 0,
    "negative_hits": 0,
    "rate_limited": 0,
    "errors": 0,
}

# Static TMDB movie + TV genre IDs -> English manifest-compatible labels
TMDB_GENRE_MAP = {
    28: "Action", 12: "Adventure", 16: "Animation", 35: "Comedy", 80: "Crime",
    99: "Documentary", 18: "Drama", 10751: "Family", 14: "Fantasy", 36: "History",
    27: "Horror", 10402: "Music", 9648: "Mystery", 10749: "Romance",
    878: "Sci-Fi", 10770: "TV Movie", 53: "Thriller", 10752: "War", 37: "Western",
    10759: "Action", 10762: "Kids", 10763: "News", 10764: "Reality",
    10765: "Sci-Fi", 10766: "Soap", 10767: "Talk", 10768: "War & Politics",
}

# Genre options exposed in the manifest (drives Stremio home genre rows)
GENRE_OPTIONS = [
    "Action", "Adventure", "Animation", "Comedy", "Crime", "Documentary",
    "Drama", "Family", "Fantasy", "History", "Horror", "Music", "Mystery",
    "Romance", "Science Fiction", "Thriller", "War", "Western",
]

# Local smart filter/sort options derived strictly from indexed file metadata
SMART_FILTER_OPTIONS = [
    "4K", "1080p", "720p", "480p", "MKV", "MP4", "Split/HLS", "Newest", "By Size",
]

CATALOG_GENRE_OPTIONS = SMART_FILTER_OPTIONS + GENRE_OPTIONS

_YEAR_RE = re.compile(r"(?<![A-Za-z0-9])(19\d{2}|20[0-3]\d)(?![A-Za-z0-9])")


def _redact(text: str) -> str:
    redacted = _API_KEY_REDACT_RE.sub(r"\1***", str(text or ""))
    redacted = _BEARER_REDACT_RE.sub(r"\1***", redacted)
    return _PIN_REDACT_RE.sub(r"\1***\2", redacted)


def clear_l1_cache() -> None:
    """Clear in-memory metadata L1 cache (called on cache clear or config change)."""
    _l1_cache.clear()
    _tvdb_token_cache["cred_hash"] = ""
    _tvdb_token_cache["token"] = ""
    _tvdb_token_cache["expires"] = 0.0


def _get_loop_sem(provider: str) -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    per_loop = _loop_sems.setdefault(loop, {})
    sem = per_loop.get(provider)
    if sem is None:
        cfg = _PROVIDER_LIMITS.get(provider, {"concurrency": 2})
        sem = asyncio.Semaphore(cfg["concurrency"])
        per_loop[provider] = sem
    return sem


def _get_loop_lock(provider: str) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    per_loop = _loop_locks.setdefault(loop, {})
    lock = per_loop.get(provider)
    if lock is None:
        lock = asyncio.Lock()
        per_loop[provider] = lock
    return lock


def _get_loop_inflight() -> dict:
    loop = asyncio.get_running_loop()
    return _loop_inflight.setdefault(loop, {})


def _l1_get(key: str):
    item = _l1_cache.get(key)
    if item is None:
        return False, None
    expires, value = item
    if time.monotonic() > expires:
        _l1_cache.pop(key, None)
        return False, None
    _l1_cache.move_to_end(key)
    return True, value


def _l1_set(key: str, value, ttl: float):
    if ttl <= 0:
        return
    if key in _l1_cache:
        _l1_cache.pop(key, None)
    _l1_cache[key] = (time.monotonic() + ttl, value)
    while len(_l1_cache) > _L1_CACHE_MAX:
        _l1_cache.popitem(last=False)


def _parse_retry_after(header_val: str) -> float:
    if not header_val:
        return 0.0
    raw = str(header_val).strip()
    try:
        return max(0.0, float(raw))
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            return 0.0
        return max(0.0, dt.timestamp() - time.time())
    except Exception:
        return 0.0


def _provider_cooldown_remaining(provider: str) -> float:
    rem = max(0.0, _provider_cooldown_until.get(provider, 0.0) - time.monotonic())
    if rem <= 0.0 and _provider_cooldown_kind.get(provider):
        _provider_cooldown_kind[provider] = ""
    return rem


def _set_provider_cooldown(provider: str, seconds: float, reason: str = "", kind: str = "transient"):
    seconds = max(0.0, float(seconds))
    until = time.monotonic() + seconds
    if until > _provider_cooldown_until.get(provider, 0.0):
        _provider_cooldown_until[provider] = until
        _provider_cooldown_kind[provider] = kind
        logger.warning(f"Metadata provider '{provider}' cooling down for {seconds:.1f}s ({reason})")


async def _pace_provider(provider: str):
    min_gap = _PROVIDER_LIMITS.get(provider, {}).get("min_gap", 0.3)
    lock = _get_loop_lock(provider)
    async with lock:
        now = time.monotonic()
        jitter = random.uniform(0.0, 0.12)
        wait = _provider_last_call.get(provider, 0.0) + min_gap + jitter - now
        if wait > 0:
            await asyncio.sleep(wait)
        _provider_last_call[provider] = time.monotonic()


def _schedule_close_old_client(old_client: httpx.AsyncClient, old_loop) -> None:
    if old_client is None or old_client.is_closed:
        return
    try:
        if old_loop is not None and not old_loop.is_closed() and old_loop.is_running():
            def _spawn(c=old_client, lp=old_loop):
                t = lp.create_task(c.aclose())
                _bg_close_tasks.add(t)
                t.add_done_callback(lambda done: (_bg_close_tasks.discard(done), _consume_task_exc(done)))
            old_loop.call_soon_threadsafe(_spawn)
            return
    except Exception:
        pass


async def _get_client() -> httpx.AsyncClient:
    loop = asyncio.get_running_loop()
    client = _loop_clients.get(loop)
    if client is not None and not client.is_closed:
        return client
    lock = _loop_client_locks.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _loop_client_locks[loop] = lock
    async with lock:
        client = _loop_clients.get(loop)
        if client is not None and not client.is_closed:
            return client
        client = httpx.AsyncClient(
            timeout=httpx.Timeout(connect=4.0, read=6.0, write=4.0, pool=4.0),
            limits=httpx.Limits(max_connections=10, max_keepalive_connections=5),
            follow_redirects=True,
            headers={"User-Agent": "stremio-telegram-debrid/1.0"},
        )
        _loop_clients[loop] = client
        return client


async def close_client():
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    if running is not None:
        client = _loop_clients.pop(running, None)
        if client is not None and not client.is_closed:
            try:
                await client.aclose()
            except Exception:
                pass
    for lp, c in list(_loop_clients.items()):
        if lp is not running:
            _loop_clients.pop(lp, None)
            _schedule_close_old_client(c, lp)


async def _http_request_json(
    provider: str,
    method: str,
    url: str,
    params: dict = None,
    json_body: dict = None,
    headers: dict = None,
    cooldown_on_401: bool = True,
) -> tuple:
    """
    Protected GET/POST returning (status_code, json_or_none).
    status_code == 0 indicates local cooldown or transport error.
    """
    if _provider_cooldown_remaining(provider) > 0:
        return 0, None

    sem = _get_loop_sem(provider)
    async with sem:
        client = await _get_client()
        for attempt in range(_MAX_RETRIES + 1):
            if _provider_cooldown_remaining(provider) > 0:
                return 0, None

            await _pace_provider(provider)
            try:
                if method == "POST":
                    kwargs = {"json": json_body}
                    if headers:
                        kwargs["headers"] = headers
                    resp = await client.post(url, **kwargs)
                else:
                    kwargs = {"params": params}
                    if headers:
                        kwargs["headers"] = headers
                    resp = await client.get(url, **kwargs)
            except (httpx.TimeoutException, httpx.TransportError) as e:
                _stats["errors"] += 1
                _provider_consec_errors[provider] = _provider_consec_errors.get(provider, 0) + 1
                if _provider_consec_errors[provider] >= _TRANSIENT_ERR_THRESHOLD:
                    _set_provider_cooldown(provider, _TRANSIENT_COOLDOWN_S, "repeated transport errors", kind="transient")
                    _provider_consec_errors[provider] = 0
                    return 0, None
                if attempt < _MAX_RETRIES:
                    backoff = min(4.0, 0.4 * (2 ** attempt)) + random.uniform(0.05, 0.35)
                    await asyncio.sleep(backoff)
                    continue
                logger.debug(f"{provider} request failed after retries: {_redact(e)}")
                return 0, None
            except Exception as e:
                _stats["errors"] += 1
                logger.debug(f"{provider} unexpected error: {_redact(e)}")
                return 0, None

            status = resp.status_code
            if status == 200:
                _provider_consec_errors[provider] = 0
                try:
                    return 200, resp.json()
                except Exception as e:
                    _stats["errors"] += 1
                    logger.debug(f"{provider} invalid JSON: {_redact(e)}")
                    return 200, None

            if status == 404:
                _provider_consec_errors[provider] = 0
                return 404, None

            if status == 429:
                _stats["rate_limited"] += 1
                ra = _parse_retry_after(resp.headers.get("Retry-After", ""))
                if ra > _INLINE_RETRY_AFTER_MAX_S or attempt >= _MAX_RETRIES:
                    cooldown = min(_MAX_RETRY_AFTER_COOLDOWN_S, ra if ra > 0 else 30.0)
                    _set_provider_cooldown(provider, cooldown, "HTTP 429", kind="transient")
                    return 429, None
                wait_s = max(0.5, ra) + random.uniform(0.1, 0.5)
                await asyncio.sleep(wait_s)
                continue

            if status == 401 and not cooldown_on_401:
                return status, None

            if status in (401, 403):
                _stats["errors"] += 1
                cooldown = _AUTH_COOLDOWN_S if status == 401 else 60.0
                _set_provider_cooldown(provider, cooldown, f"HTTP {status}", kind="auth" if status == 401 else "transient")
                return status, None

            if status in _RETRYABLE_STATUSES:
                _stats["errors"] += 1
                _provider_consec_errors[provider] = _provider_consec_errors.get(provider, 0) + 1
                if _provider_consec_errors[provider] >= _TRANSIENT_ERR_THRESHOLD:
                    _set_provider_cooldown(provider, _TRANSIENT_COOLDOWN_S, f"repeated HTTP {status}", kind="transient")
                    _provider_consec_errors[provider] = 0
                    return status, None
                if attempt < _MAX_RETRIES:
                    backoff = min(4.0, 0.4 * (2 ** attempt)) + random.uniform(0.05, 0.35)
                    await asyncio.sleep(backoff)
                    continue
                return status, None

            return status, None

    return 0, None


async def _http_get_json(
    provider: str,
    url: str,
    params: dict = None,
    headers: dict = None,
    cooldown_on_401: bool = True,
) -> tuple:
    """
    Protected GET returning (status_code, json_or_none).
    status_code == 0 indicates local cooldown or transport error.
    """
    return await _http_request_json(
        provider,
        "GET",
        url,
        params=params,
        headers=headers,
        cooldown_on_401=cooldown_on_401,
    )


async def _http_post_json(
    provider: str,
    url: str,
    json_body: dict = None,
    headers: dict = None,
) -> tuple:
    """
    Protected POST returning (status_code, json_or_none).
    status_code == 0 indicates local cooldown or transport error.
    """
    return await _http_request_json(provider, "POST", url, json_body=json_body, headers=headers)


def _consume_task_exc(task: asyncio.Task) -> None:
    if not task.cancelled():
        try:
            task.exception()
        except Exception:
            pass


async def _singleflight(key: str, coro_factory):
    """
    Coalesce concurrent identical async requests and cancel the shared task
    if all waiters cancel (prevents orphaned background fetches piling up).
    """
    inflight = _get_loop_inflight()
    entry = inflight.get(key)
    if entry is None:
        task = asyncio.create_task(coro_factory())
        entry = {"task": task, "waiters": 0}
        inflight[key] = entry

        def _cleanup(t, k=key, table=inflight, ent=entry):
            if table.get(k) is ent:
                table.pop(k, None)
            _consume_task_exc(t)

        task.add_done_callback(_cleanup)

    entry["waiters"] += 1
    try:
        return await asyncio.shield(entry["task"])
    finally:
        entry["waiters"] -= 1
        if entry["waiters"] <= 0 and not entry["task"].done():
            if inflight.get(key) is entry:
                inflight.pop(key, None)
            entry["task"].add_done_callback(_consume_task_exc)
            entry["task"].cancel()


def _norm_compare(text: str) -> str:
    if not text:
        return ""
    decomposed = unicodedata.normalize("NFKD", text)
    cleaned = "".join(c for c in decomposed if unicodedata.category(c) != "Mn").lower()
    # Keep Unicode alphanumerics and Indic spacing vowel marks (Mc) so CJK/Hindi/Cyrillic/Arabic titles match
    return "".join(c for c in cleaned if c.isalnum() or unicodedata.category(c) == "Mc")


def _norm_tokens(text: str) -> list:
    if not text:
        return []
    decomposed = unicodedata.normalize("NFKD", text)
    cleaned = "".join(c for c in decomposed if unicodedata.category(c) != "Mn").lower()
    spaced = "".join(c if (c.isalnum() or unicodedata.category(c) == "Mc" or c.isspace()) else " " for c in cleaned)
    return [tok for tok in spaced.split() if tok]


_SEQUEL_TOKEN_RE = re.compile(r"^(?:[1-9]\d*|ii|iii|iv|v|vi|vii|viii|ix|x)$")


def _extract_sequel_marker(tokens: list) -> str:
    """Return trailing sequel number/roman marker when part of 'Part 2' / 'Title 2', else ''."""
    if not tokens:
        return ""
    last = tokens[-1]
    if last in {"ii", "iii", "iv", "vi", "vii", "viii", "ix"}:
        return {"ii": "2", "iii": "3", "iv": "4", "vi": "6", "vii": "7", "viii": "8", "ix": "9"}[last]
    if last.isdigit() and len(last) <= 2 and int(last) >= 1:
        if len(tokens) >= 2 and (tokens[-2] in {"part", "pt", "vol", "volume", "chapter"} or int(last) <= 9):
            return str(int(last))
    return ""


def _candidate_relevance(query_title: str, cand_title: str, query_year, cand_year) -> Optional[tuple]:
    """
    Return a ranking tuple when cand_title meets minimum relevance for query_title,
    or None when unrelated (prevents poisoning the 7-day cache with bad matches).
    """
    qnorm = _norm_compare(query_title)
    cnorm = _norm_compare(cand_title)
    if not qnorm or not cnorm:
        return None

    exact = 1 if qnorm == cnorm else 0
    if len(qnorm) <= 2 and not exact:
        return None

    q_tok_list = _norm_tokens(query_title)
    c_tok_list = _norm_tokens(cand_title)
    q_seq = _extract_sequel_marker(q_tok_list)
    c_seq = _extract_sequel_marker(c_tok_list)
    if not exact and q_seq and c_seq and q_seq != c_seq:
        return None

    q_tokens = set(q_tok_list)
    c_tokens = set(c_tok_list)
    overlap = len(q_tokens & c_tokens) / max(1, len(q_tokens))
    jaccard = len(q_tokens & c_tokens) / max(1, len(q_tokens | c_tokens))
    len_ratio = min(len(qnorm), len(cnorm)) / max(len(qnorm), len(cnorm))
    substr_ok = len(qnorm) >= 4 and (qnorm in cnorm or cnorm in qnorm) and len_ratio >= 0.45

    if not exact and overlap < 0.5 and not substr_ok:
        return None

    year_score = 0
    if query_year and cand_year:
        diff = abs(int(cand_year) - int(query_year))
        if diff > 5:
            return None
        if diff > 3 and not exact:
            return None
        year_score = 2 if diff == 0 else (1 if diff == 1 else -1)

    return (exact, 1 if overlap >= 0.8 else 0, year_score, round(jaccard, 3), round(overlap, 3))


def derive_title_year(filename: str, strip_split: bool = False) -> tuple:
    """Extract a clean search title + optional year from a media filename."""
    if not filename:
        return "", None
    base, part = parse_split_info(filename)
    use_base = False
    if base and part is not None:
        use_base = strip_split or bool(_UNAMBIGUOUS_SPLIT_RE.search(filename))
    work = base if use_base else filename

    year = None
    matches = list(_YEAR_RE.finditer(work))
    if matches:
        # Prefer the last match (handles titles starting with a year like "2025 Demo (2026).mkv")
        chosen = matches[-1]
        try:
            year = int(chosen.group(1))
        except ValueError:
            year = None

    title = clean_title_prefix(work)
    title = re.sub(
        r"\.(?:mp4|mkv|avi|mov|wmv|flv|webm|ts|m2ts|m4v|zip|rar|7z)(?:\.0\d{2,3})?$",
        "",
        title,
        flags=re.IGNORECASE,
    )
    title = re.sub(r"[\(\[\{].*?[\)\]\}]", " ", title)
    title = re.sub(
        r"(?<![A-Za-z0-9])(2160p|1440p|1080p|720p|576p|480p|360p|4k|8k|uhd|fhd|hdr|hdr10\+?|dv|10bit|8bit|"
        r"x264|x265|h\.?264|h\.?265|hevc|avc|av1|xvid|divx|aac|aac5\.1|ac3|eac3|dts|ddp?5\.1|ddp|dd\+|opus|atmos|truehd|flac|"
        r"hdrip|bluray|bdrip|brrip|remux|hdtv|dvdrip|repack|proper|imax|multi|web[- ]?dl|web[- ]?rip|dual[- ]?audio|e-?subs?|m-?subs?|subbed|dubbed|extended|remastered)(?![A-Za-z0-9])",
        " ",
        title,
        flags=re.IGNORECASE,
    )
    title = title.replace(".", " ").replace("_", " ")
    title = re.sub(r"\s+", " ", title).strip(" -–—.,([{)]}")
    return title, year


def _meta_provider_settings() -> tuple:
    primary = str(getattr(Config, "META_PROVIDER", "auto") or "auto").strip().lower()
    if primary not in _VALID_META_PROVIDERS:
        primary = "auto"
    fallback = str(getattr(Config, "META_FALLBACK_PROVIDER", "cinemeta") or "cinemeta").strip().lower()
    if fallback not in _VALID_FALLBACK_PROVIDERS:
        fallback = "cinemeta"
    return primary, fallback


def tvdb_enabled() -> bool:
    """Return True only when ENABLE_TVDB is truthy and TVDB_API_KEY is non-empty."""
    enabled = bool(getattr(Config, "ENABLE_TVDB", False))
    api_key = str(getattr(Config, "TVDB_API_KEY", "") or "").strip()
    return enabled and bool(api_key)


def _is_provider_usable(provider: str) -> bool:
    if provider == "cinemeta":
        return True
    if provider == "tmdb":
        return bool(str(getattr(Config, "TMDB_API_KEY", "") or "").strip())
    if provider == "tvdb":
        return tvdb_enabled()
    if provider in _ANIME_PROVIDERS:
        return bool(getattr(Config, "ENABLE_ANIME_KITSU", False))
    return False


def resolve_provider_order() -> list[str]:
    """
    Resolve ordered, usable metadata providers from META_PROVIDER and META_FALLBACK_PROVIDER.
    Default ('auto', 'cinemeta') preserves exact TMDB -> Cinemeta (or Cinemeta-only) behavior.
    """
    primary, fallback = _meta_provider_settings()
    candidates = []
    if primary == "auto":
        candidates.extend(["tmdb", "cinemeta"] if _is_provider_usable("tmdb") else ["cinemeta"])
        if fallback == "none":
            candidates = ["tmdb"] if _is_provider_usable("tmdb") else ["cinemeta"]
        elif fallback not in candidates:
            candidates.append(fallback)
    else:
        candidates.append(primary)
        if fallback != "none" and fallback != primary:
            candidates.append(fallback)

    order = []
    seen = set()
    for p in candidates:
        if p in seen:
            continue
        if _is_provider_usable(p):
            seen.add(p)
            order.append(p)
    if not order and fallback != "none":
        return ["cinemeta"]
    return order


def cache_key_for(title: str, mtype: str, year, language: str) -> str:
    y = year or ""
    norm_lang = (language or "en-US").strip().lower()
    order = resolve_provider_order()
    tag = ",".join(order) if order else "none"
    base = f"{mtype}:{norm_lang}:{y}:{(title or '').strip().lower()}"
    if tag == "cinemeta":
        return base
    return f"{base}|{tag}"


async def _tmdb_genres(language: str) -> dict:
    """Localized genre id -> name map (cached 7 days, singleflight, English fallback)."""
    ns_key = f"tmdbgenres:{language}"
    l1_key = f"meta:{ns_key}"
    hit, val = _l1_get(l1_key)
    if hit and val:
        return val
    cached = cache.cache_get("meta", ns_key)
    if cached:
        _l1_set(l1_key, cached, 3600)
        return cached
    if not Config.TMDB_API_KEY:
        return dict(TMDB_GENRE_MAP)

    async def _fetch_genres():
        status, data = await _http_get_json(
            "tmdb",
            "https://api.themoviedb.org/3/genre/movie/list",
            params={"api_key": Config.TMDB_API_KEY, "language": language},
        )
        if status == 200 and data:
            mapping = {g["id"]: g["name"] for g in data.get("genres", []) if "id" in g and "name" in g}
            tv_status, tv_data = await _http_get_json(
                "tmdb",
                "https://api.themoviedb.org/3/genre/tv/list",
                params={"api_key": Config.TMDB_API_KEY, "language": language},
            )
            if tv_status == 200 and tv_data:
                mapping.update({g["id"]: g["name"] for g in tv_data.get("genres", []) if "id" in g and "name" in g})
            if mapping:
                cache.cache_set("meta", ns_key, mapping, GENRE_LIST_TTL)
                _l1_set(l1_key, mapping, 3600)
                return mapping

        fallback = dict(TMDB_GENRE_MAP)
        _l1_set(l1_key, fallback, TRANSIENT_NEGATIVE_TTL)
        return fallback

    try:
        return await _singleflight(l1_key, _fetch_genres)
    except Exception:
        return dict(TMDB_GENRE_MAP)


def _map_tmdb_genre_ids(genre_ids) -> list:
    out = []
    seen = set()
    for gid in genre_ids or []:
        label = TMDB_GENRE_MAP.get(gid)
        if label and label not in seen:
            seen.add(label)
            out.append(label)
    return out


async def _enrich_tmdb(title: str, mtype: str, year, language: str, include_imdb: bool = False) -> tuple:
    """Returns (result_dict, status_kind) where status_kind is 'ok' | 'miss' | 'transient' | 'auth'."""
    endpoint = "tv" if mtype == "series" else "movie"
    params = {
        "api_key": Config.TMDB_API_KEY,
        "query": title,
        "language": language,
        "include_adult": "false",
        "page": 1,
    }
    if year and mtype != "series":
        params["year"] = year

    status, data = await _http_get_json(
        "tmdb",
        f"https://api.themoviedb.org/3/search/{endpoint}",
        params=params,
    )
    if status in (401, 403):
        return {}, "auth"
    if status == 0 and _provider_cooldown_remaining("tmdb") > 0 and _provider_cooldown_kind.get("tmdb") == "auth":
        return {}, "auth"
    if status == 404:
        return {}, "miss"
    if status != 200 or data is None:
        return {}, "transient"

    results = data.get("results") or []
    if not results and "year" in params:
        retry_params = {k: v for k, v in params.items() if k != "year"}
        r_status, r_data = await _http_get_json(
            "tmdb",
            f"https://api.themoviedb.org/3/search/{endpoint}",
            params=retry_params,
        )
        if r_status in (401, 403):
            return {}, "auth"
        if r_status == 0 and _provider_cooldown_remaining("tmdb") > 0 and _provider_cooldown_kind.get("tmdb") == "auth":
            return {}, "auth"
        if r_status != 404 and (r_status != 200 or r_data is None):
            return {}, "transient"
        if r_status == 200 and r_data:
            results = r_data.get("results") or []
    if not results:
        return {}, "miss"

    best = None
    best_score = None
    for r in results:
        rdate = r.get("release_date") or r.get("first_air_date") or ""
        ryear = _parse_year_value(rdate)
        cand_names = [
            r.get("title") or r.get("name") or "",
            r.get("original_title") or r.get("original_name") or "",
        ]
        cand_best = None
        for cname in cand_names:
            rel = _candidate_relevance(title, cname, year, ryear)
            if rel is not None and (cand_best is None or rel > cand_best):
                cand_best = rel
        if cand_best is not None and (best_score is None or cand_best > best_score):
            best_score = cand_best
            best = r

    if best is None:
        return {}, "miss"

    date = best.get("release_date") or best.get("first_air_date") or ""
    out_year = _parse_year_value(date) or year

    result = {
        "name": best.get("title") or best.get("name") or title,
        "poster": f"https://image.tmdb.org/t/p/w500{best['poster_path']}" if best.get("poster_path") else None,
        "background": f"https://image.tmdb.org/t/p/w1280{best['backdrop_path']}" if best.get("backdrop_path") else None,
        "description": best.get("overview") or "",
        "genres": _map_tmdb_genre_ids(best.get("genre_ids", [])),
        "year": out_year,
        "imdb_id": None,
        "source": "tmdb",
    }

    # Skip external_ids by default (cuts TMDB traffic in half during catalog enrichment)
    if include_imdb and best.get("id"):
        ext_status, ext_data = await _http_get_json(
            "tmdb",
            f"https://api.themoviedb.org/3/{endpoint}/{best['id']}/external_ids",
            params={"api_key": Config.TMDB_API_KEY},
        )
        if ext_status == 200 and ext_data:
            result["imdb_id"] = ext_data.get("imdb_id")
    return result, "ok"


async def _enrich_cinemeta_search(title: str, mtype: str, year) -> tuple:
    """Returns (result_dict, status_kind) where status_kind is 'ok' | 'miss' | 'transient'."""
    if mtype not in ("movie", "series"):
        return {}, "miss"
    url = f"https://v3-cinemeta.strem.io/catalog/{mtype}/top/search={quote(title, safe='')}.json"
    status, data = await _http_get_json("cinemeta", url)
    if status == 404:
        return {}, "miss"
    if status != 200 or data is None:
        return {}, "transient"

    metas = data.get("metas") or []
    if not metas:
        return {}, "miss"

    best = None
    best_score = None
    best_year = None
    for m in metas:
        mname = m.get("name") or ""
        ym = _YEAR_RE.search(str(m.get("releaseInfo", "")))
        my = int(ym.group(1)) if ym else None
        rel = _candidate_relevance(title, mname, year, my)
        if rel is not None and (best_score is None or rel > best_score):
            best_score = rel
            best = m
            best_year = my

    if best is None:
        return {}, "miss"

    genres = best.get("genres") or []
    cand_id = str(best.get("id") or "")
    if not genres and IMDB_ID_RE.match(cand_id):
        detail = await get_cinemeta_meta(mtype, cand_id)
        if detail:
            genres = detail.get("genres") or []
            if detail.get("description") and not best.get("description"):
                best = dict(best)
                best["description"] = detail["description"]

    return {
        "name": best.get("name") or title,
        "poster": best.get("poster"),
        "background": best.get("background") or best.get("poster"),
        "description": best.get("description") or "",
        "genres": genres,
        "year": best_year or year,
        "imdb_id": cand_id or None,
        "source": "cinemeta",
    }, "ok"


async def get_cinemeta_meta(meta_type: str, imdb_id: str) -> dict:
    """
    Fetch Cinemeta metadata for a validated IMDb ID with L1+SQLite caching,
    negative caching, singleflight coalescing, pacing, and Retry-After handling.
    """
    if meta_type not in ("movie", "series") or not IMDB_ID_RE.match(str(imdb_id or "")):
        return {}

    ns_key = f"cinemeta_meta:{meta_type}:{imdb_id}"
    l1_key = f"meta:{ns_key}"
    hit, val = _l1_get(l1_key)
    if hit:
        if val:
            _stats["hits"] += 1
        else:
            _stats["negative_hits"] += 1
        return val if isinstance(val, dict) else {}

    cached = cache.cache_get("meta", ns_key)
    if cached is not None:
        if cached:
            _stats["hits"] += 1
            _l1_set(l1_key, cached, 3600)
            return cached
        _stats["negative_hits"] += 1
        _l1_set(l1_key, {}, 600)
        return {}

    async def _fetch():
        _stats["misses"] += 1
        url = f"https://v3-cinemeta.strem.io/meta/{meta_type}/{imdb_id}.json"
        status, data = await _http_get_json("cinemeta", url)
        if status == 200 and data:
            meta = data.get("meta") or {}
            if meta:
                result = {
                    "name": meta.get("name"),
                    "year": meta.get("year") or meta.get("releaseInfo"),
                    "genres": meta.get("genres") or [],
                    "poster": meta.get("poster"),
                    "description": meta.get("description") or "",
                }
                cache.cache_set("meta", ns_key, result, META_TTL)
                _l1_set(l1_key, result, 3600)
                return result
            cache.cache_set("meta", ns_key, {}, NEGATIVE_TTL)
            _l1_set(l1_key, {}, NEGATIVE_TTL)
            return {}
        if status == 404:
            cache.cache_set("meta", ns_key, {}, NEGATIVE_TTL)
            _l1_set(l1_key, {}, NEGATIVE_TTL)
            return {}
        # Transient error / 429 cooldown: short L1 pause only, retry later
        _l1_set(l1_key, {}, TRANSIENT_NEGATIVE_TTL)
        return {}

    try:
        return await _singleflight(l1_key, _fetch)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.debug(f"get_cinemeta_meta({meta_type}, {imdb_id}) failed: {_redact(e)}")
        return {}


async def _enrich_one(title: str, mtype: str, year, language: str) -> tuple:
    """Try configured metadata providers in order. Returns (result_dict, status_kind)."""
    providers = resolve_provider_order()
    if not providers:
        return {}, "miss"
    primary, _ = _meta_provider_settings()
    saw_transient = False
    for idx, prov in enumerate(providers):
        result = {}
        state = "miss"
        try:
            if prov == "tmdb":
                result, state = await _enrich_tmdb(title, mtype, year, language)
            elif prov == "cinemeta":
                result, state = await _enrich_cinemeta_search(title, mtype, year)
            elif prov == "tvdb":
                result, state = await _enrich_tvdb_search(title, mtype, year)
            elif prov == "kitsu":
                result, state = await _enrich_kitsu_search(title, mtype, year)
            elif prov == "anilist":
                result, state = await _enrich_anilist_search(title, mtype, year)
            elif prov == "mal":
                result, state = await _enrich_mal_search(title, mtype, year)
            else:
                continue
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.debug(f"_enrich_one({prov}, '{title}') failed: {_redact(e)}")
            result, state = {}, "transient"

        if result:
            return result, "ok"
        if state == "transient":
            saw_transient = True
            # Do NOT cascade TMDB 429/transient errors onto Cinemeta in auto mode.
            if primary == "auto" and prov == "tmdb":
                return {}, "transient"
        elif state == "auth":
            if idx + 1 >= len(providers):
                return {}, "transient"

    return {}, ("transient" if saw_transient else "miss")


async def enrich(title: str, mtype: str = "movie", year=None, language: str = None) -> dict:
    """
    Look up rich metadata (poster / description / genres / year) for a title.
    Cached in L1 RAM + SQLite (7 days positive, 6 hours confirmed miss, 60s transient).
    """
    title = (title or "").strip()
    if not title or (len(title) == 1 and not title.isalnum()):
        return {}
    if mtype not in ("movie", "series"):
        return {}
    language = language or getattr(Config, "TMDB_LANGUAGE", "en-US") or "en-US"
    key = cache_key_for(title, mtype, year, language)
    l1_key = f"meta:{key}"

    hit, val = _l1_get(l1_key)
    if hit:
        if val:
            _stats["hits"] += 1
        else:
            _stats["negative_hits"] += 1
        return val if isinstance(val, dict) else {}

    cached = cache.cache_get("meta", key)
    if cached is not None:
        if cached:
            _stats["hits"] += 1
            _l1_set(l1_key, cached, 3600)
            return cached
        _stats["negative_hits"] += 1
        _l1_set(l1_key, {}, 600)
        return {}

    async def _fetch():
        _stats["misses"] += 1
        try:
            result, state = await _enrich_one(title, mtype, year, language)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.debug(f"enrich('{title}') failed: {_redact(e)}")
            result, state = {}, "transient"

        if result:
            cache.cache_set("meta", key, result, META_TTL)
            _l1_set(l1_key, result, 3600)
        elif state == "miss":
            cache.cache_set("meta", key, {}, NEGATIVE_TTL)
            _l1_set(l1_key, {}, NEGATIVE_TTL)
        else:
            _l1_set(l1_key, {}, TRANSIENT_NEGATIVE_TTL)
        return result

    try:
        return await _singleflight(l1_key, _fetch)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.debug(f"enrich singleflight('{title}') failed: {_redact(e)}")
        return {}


def _get_cached_meta(title: str, mtype: str, year, language: str) -> tuple:
    """Return (hit, value_dict) from L1 RAM or SQLite cache without network I/O."""
    key = cache_key_for(title, mtype, year, language)
    l1_key = f"meta:{key}"
    hit, val = _l1_get(l1_key)
    if hit:
        if val:
            _stats["hits"] += 1
            return True, val if isinstance(val, dict) else {}
        _stats["negative_hits"] += 1
        return True, {}
    cached = cache.cache_get("meta", key)
    if cached is not None:
        if cached:
            _stats["hits"] += 1
            _l1_set(l1_key, cached, 3600)
            return True, cached if isinstance(cached, dict) else {}
        _stats["negative_hits"] += 1
        _l1_set(l1_key, {}, 600)
        return True, {}
    return False, {}


def _normalize_budget(budget_s: Optional[float]) -> Optional[float]:
    if budget_s is None:
        return None
    try:
        val = float(budget_s)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(val):
        return None
    return max(0.0, val)


async def _await_cold_tasks(cold_tasks: dict, out: dict, budget: Optional[float], mtype: str) -> None:
    if not cold_tasks:
        return
    if budget is None:
        for k, task in cold_tasks.items():
            try:
                out[k] = await task
            except Exception:
                out[k] = {}
        return

    task_to_key = {task: k for k, task in cold_tasks.items()}
    done, pending = await asyncio.wait(list(cold_tasks.values()), timeout=budget)
    for task in done:
        k = task_to_key[task]
        try:
            out[k] = task.result()
        except Exception:
            out[k] = {}
    if pending:
        for task in pending:
            k = task_to_key[task]
            out[k] = {}
            task.add_done_callback(_consume_task_exc)
            task.cancel()
        logger.debug(f"Metadata fast budget ({budget:.2f}s) deferred {len(pending)} cold {mtype} lookup(s)")


async def enrich_batch_with_years(
    items: list,
    mtype: str = "movie",
    language: str = None,
    max_fresh: int = _MAX_FRESH_PER_BATCH,
    budget_s: Optional[float] = None,
) -> dict:
    """
    Enrich [(title, year), ...] pairs with deduplication, fresh-lookup cap,
    and an optional wall-clock budget for cold network lookups.
    Returns {(title_lower, year): info}. Cached hits return immediately.
    """
    language = language or getattr(Config, "TMDB_LANGUAGE", "en-US") or "en-US"
    budget = _normalize_budget(budget_s)
    unique = {}
    for title, year in items or []:
        clean = (title or "").strip()
        if clean and (len(clean) >= 2 or clean.isalnum()):
            unique.setdefault((clean.lower(), year), (clean, year))

    out = {}
    cold_tasks = {}
    fresh_budget = max(0, int(max_fresh))
    skipped = 0

    for pair_key, (clean_title, year) in unique.items():
        hit, val = _get_cached_meta(clean_title, mtype, year, language)
        if hit:
            out[pair_key] = val
        elif budget is not None and budget <= 0:
            out[pair_key] = {}
            skipped += 1
        elif fresh_budget > 0:
            fresh_budget -= 1
            cold_tasks[pair_key] = asyncio.create_task(enrich(clean_title, mtype, year, language))
        else:
            out[pair_key] = {}
            skipped += 1

    if skipped:
        logger.info(f"Metadata batch capped: deferred {skipped} uncached {mtype} lookup(s)")

    await _await_cold_tasks(cold_tasks, out, budget, mtype)
    return out


async def enrich_batch(
    titles: list,
    mtype: str = "movie",
    language: str = None,
    max_fresh: int = _MAX_FRESH_PER_BATCH,
    budget_s: Optional[float] = None,
) -> dict:
    """
    Enrich multiple titles (delegating to enrich_batch_with_years).
    Cached hits return immediately; timed-out or deferred lookups return {}.
    """
    pairs = [(t, None) for t in (titles or [])]
    paired = await enrich_batch_with_years(
        pairs,
        mtype=mtype,
        language=language,
        max_fresh=max_fresh,
        budget_s=budget_s,
    )
    return {title_lower: info for (title_lower, _), info in paired.items()}


_HTML_BR_RE = re.compile(r"<br\s*/?>", re.IGNORECASE)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_ANILIST_MEDIA_QUERY = (
    "query ($id: Int) { "
    "Media(id: $id, type: ANIME) { "
    "id format title { romaji english native } synonyms seasonYear startDate { year } episodes coverImage { large } description "
    "} }"
)
_ANILIST_SEARCH_QUERY = (
    "query ($search: String, $type: MediaType) { "
    "Page(perPage: 8) { media(search: $search, type: $type) { "
    "id format title { romaji english native } synonyms seasonYear startDate { year } episodes coverImage { large } description "
    "} } }"
)


def parse_anime_id(raw_id: str) -> tuple[str, str, Optional[int], Optional[int]]:
    """
    Parse provider-prefixed anime IDs into (provider, ext_id, season, episode).
    Supports kitsu:123, kitsu:123:25, kitsu:123:2:5, anilist:456:12, mal:789:3 (ASCII digits only).
    """
    if not isinstance(raw_id, str):
        return "", "", None, None
    parts = raw_id.strip().split(":")
    if len(parts) not in (2, 3, 4):
        return "", "", None, None
    provider = parts[0].lower()
    ext_id = parts[1]
    if provider not in _ANIME_PROVIDERS or not is_ascii_digits(ext_id) or int(ext_id) <= 0:
        return "", "", None, None
    if len(parts) == 2:
        return provider, ext_id, None, None
    if len(parts) == 3:
        ep_str = parts[2]
        if not is_ascii_digits(ep_str) or int(ep_str) <= 0:
            return "", "", None, None
        return provider, ext_id, 1, int(ep_str)
    s_str, ep_str = parts[2], parts[3]
    if not is_ascii_digits(s_str) or not is_ascii_digits(ep_str) or int(ep_str) <= 0:
        return "", "", None, None
    return provider, ext_id, int(s_str), int(ep_str)


def _clean_anime_description(text: str) -> str:
    if not text:
        return ""
    cleaned = _HTML_BR_RE.sub("\n", str(text))
    cleaned = html.unescape(cleaned)
    cleaned = _HTML_TAG_RE.sub("", cleaned)
    return re.sub(r"[ \t]+", " ", cleaned).strip()


def _dedupe_alt_titles(primary: str, candidates: list) -> list:
    out = []
    seen = set()
    p_low = (primary or "").strip().lower()
    if p_low:
        seen.add(p_low)
    for item in candidates or []:
        if not item:
            continue
        s = str(item).strip()
        if not s:
            continue
        key = s.lower()
        if key not in seen:
            seen.add(key)
            out.append(s)
    return out


def _parse_positive_int(val) -> Optional[int]:
    if isinstance(val, bool) or val is None:
        return None
    try:
        n = int(val)
        return n if n > 0 else None
    except (TypeError, ValueError):
        return None


def _parse_year_value(raw) -> Optional[int]:
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int):
        return raw if 1800 <= raw <= 2100 else None
    s = str(raw).strip()
    if len(s) >= 4 and s[:4].isascii() and s[:4].isdigit():
        val = int(s[:4])
        return val if 1800 <= val <= 2100 else None
    return None


async def _fetch_kitsu_meta(ext_id: str) -> tuple:
    url = f"https://kitsu.io/api/edge/anime/{ext_id}"
    status, data = await _http_get_json("kitsu", url, headers={"Accept": "application/vnd.api+json"})
    if status == 404:
        return {}, "miss"
    if status != 200 or not isinstance(data, dict):
        return {}, "transient"
    node = data.get("data")
    if not isinstance(node, dict) or not node:
        return {}, "miss"
    attrs = node.get("attributes") if isinstance(node.get("attributes"), dict) else {}
    titles_map = attrs.get("titles") if isinstance(attrs.get("titles"), dict) else {}
    primary = (
        attrs.get("canonicalTitle")
        or titles_map.get("en")
        or titles_map.get("en_jp")
        or titles_map.get("ja_jp")
        or ""
    ).strip()
    alt_candidates = list(titles_map.values()) + list(attrs.get("abbreviatedTitles") or []) + [attrs.get("canonicalTitle")]
    poster_obj = attrs.get("posterImage") if isinstance(attrs.get("posterImage"), dict) else {}
    poster = poster_obj.get("large") or poster_obj.get("medium") or poster_obj.get("original") or None
    media_type = "movie" if str(attrs.get("subtype") or "").strip().lower() == "movie" else "series"
    return {
        "id": f"kitsu:{ext_id}",
        "provider": "kitsu",
        "title": primary,
        "alt_titles": _dedupe_alt_titles(primary, alt_candidates),
        "year": _parse_year_value(attrs.get("startDate")),
        "poster": poster,
        "description": _clean_anime_description(attrs.get("synopsis") or attrs.get("description") or ""),
        "episode_count": _parse_positive_int(attrs.get("episodeCount")),
        "media_type": media_type,
    }, "ok"


async def _fetch_anilist_meta(ext_id: str) -> tuple:
    body = {"query": _ANILIST_MEDIA_QUERY, "variables": {"id": int(ext_id)}}
    status, data = await _http_post_json(
        "anilist",
        "https://graphql.anilist.co",
        json_body=body,
        headers={"Accept": "application/json"},
    )
    if status == 404:
        return {}, "miss"
    if status != 200 or not isinstance(data, dict):
        return {}, "transient"
    data_obj = data.get("data")
    media = data_obj.get("Media") if isinstance(data_obj, dict) else None
    if not isinstance(media, dict) or not media:
        errors = data.get("errors") or []
        for err in errors:
            if isinstance(err, dict):
                err_status = err.get("status")
                err_msg = str(err.get("message") or "").lower()
                if err_status == 404 or "not found" in err_msg:
                    continue
                return {}, "transient"
        return {}, "miss"
    t = media.get("title") if isinstance(media.get("title"), dict) else {}
    primary = (t.get("english") or t.get("romaji") or t.get("native") or "").strip()
    alt_candidates = [t.get("romaji"), t.get("english"), t.get("native")] + list(media.get("synonyms") or [])
    cover = media.get("coverImage") if isinstance(media.get("coverImage"), dict) else {}
    start_date = media.get("startDate") if isinstance(media.get("startDate"), dict) else {}
    media_type = "movie" if str(media.get("format") or "").strip().upper() == "MOVIE" else "series"
    return {
        "id": f"anilist:{ext_id}",
        "provider": "anilist",
        "title": primary,
        "alt_titles": _dedupe_alt_titles(primary, alt_candidates),
        "year": _parse_year_value(media.get("seasonYear")) or _parse_year_value(start_date.get("year")),
        "poster": cover.get("large") or None,
        "description": _clean_anime_description(media.get("description") or ""),
        "episode_count": _parse_positive_int(media.get("episodes")),
        "media_type": media_type,
    }, "ok"


async def _fetch_mal_meta(ext_id: str) -> tuple:
    url = f"https://api.jikan.moe/v4/anime/{ext_id}"
    status, data = await _http_get_json("mal", url)
    if status == 404:
        return {}, "miss"
    if status != 200 or not isinstance(data, dict):
        return {}, "transient"
    item = data.get("data")
    if not isinstance(item, dict) or not item:
        return {}, "miss"
    primary = (item.get("title_english") or item.get("title") or "").strip()
    extra_titles = [
        entry.get("title")
        for entry in (item.get("titles") or [])
        if isinstance(entry, dict)
    ]
    alt_candidates = (
        [item.get("title"), item.get("title_english"), item.get("title_japanese")]
        + list(item.get("title_synonyms") or [])
        + extra_titles
    )
    aired = item.get("aired") if isinstance(item.get("aired"), dict) else {}
    year = _parse_year_value(item.get("year")) or _parse_year_value(aired.get("from"))
    images = item.get("images") if isinstance(item.get("images"), dict) else {}
    jpg = images.get("jpg") if isinstance(images.get("jpg"), dict) else {}
    webp = images.get("webp") if isinstance(images.get("webp"), dict) else {}
    poster = jpg.get("large_image_url") or jpg.get("image_url") or webp.get("large_image_url") or webp.get("image_url") or None
    media_type = "movie" if str(item.get("type") or "").strip().lower() == "movie" else "series"
    return {
        "id": f"mal:{ext_id}",
        "provider": "mal",
        "title": primary,
        "alt_titles": _dedupe_alt_titles(primary, alt_candidates),
        "year": year,
        "poster": poster,
        "description": _clean_anime_description(item.get("synopsis") or ""),
        "episode_count": _parse_positive_int(item.get("episodes")),
        "media_type": media_type,
    }, "ok"


_ANIME_FETCHERS = {
    "kitsu": _fetch_kitsu_meta,
    "anilist": _fetch_anilist_meta,
    "mal": _fetch_mal_meta,
}


def _pick_best_anime_candidate(title: str, year, candidates: list[dict]) -> Optional[dict]:
    best = None
    best_score = None
    for cand in candidates:
        names = [cand.get("name") or ""] + list(cand.get("alt_titles") or [])
        cand_best = None
        for nm in names:
            rel = _candidate_relevance(title, nm, year, cand.get("year"))
            if rel is not None and (cand_best is None or rel > cand_best):
                cand_best = rel
        if cand_best is not None and (best_score is None or cand_best > best_score):
            best_score = cand_best
            best = cand
    return best


async def _enrich_kitsu_search(title: str, mtype: str, year) -> tuple:
    if not getattr(Config, "ENABLE_ANIME_KITSU", False):
        return {}, "miss"
    params = {"filter[text]": title, "page[limit]": 8}
    status, data = await _http_get_json(
        "kitsu",
        "https://kitsu.io/api/edge/anime",
        params=params,
        headers={"Accept": "application/vnd.api+json"},
    )
    if status == 404:
        return {}, "miss"
    if status != 200 or not isinstance(data, dict):
        return {}, "transient"
    items = data.get("data") or []
    if not isinstance(items, list) or not items:
        return {}, "miss"
    cands = []
    for node in items:
        if not isinstance(node, dict):
            continue
        eid = str(node.get("id") or "").strip()
        attrs = node.get("attributes") if isinstance(node.get("attributes"), dict) else {}
        titles_map = attrs.get("titles") if isinstance(attrs.get("titles"), dict) else {}
        primary = (
            attrs.get("canonicalTitle")
            or titles_map.get("en")
            or titles_map.get("en_jp")
            or titles_map.get("ja_jp")
            or ""
        ).strip()
        poster_obj = attrs.get("posterImage") if isinstance(attrs.get("posterImage"), dict) else {}
        poster = poster_obj.get("large") or poster_obj.get("medium") or poster_obj.get("original") or None
        cands.append({
            "name": primary,
            "alt_titles": _dedupe_alt_titles(primary, list(titles_map.values()) + list(attrs.get("abbreviatedTitles") or [])),
            "poster": poster,
            "background": poster,
            "description": _clean_anime_description(attrs.get("synopsis") or attrs.get("description") or ""),
            "genres": ["Animation"],
            "year": _parse_year_value(attrs.get("startDate")),
            "imdb_id": f"kitsu:{eid}" if eid else None,
            "source": "kitsu",
        })
    best = _pick_best_anime_candidate(title, year, cands)
    if not best:
        return {}, "miss"
    best.pop("alt_titles", None)
    return best, "ok"


async def _enrich_anilist_search(title: str, mtype: str, year) -> tuple:
    if not getattr(Config, "ENABLE_ANIME_KITSU", False):
        return {}, "miss"
    body = {"query": _ANILIST_SEARCH_QUERY, "variables": {"search": title, "type": "ANIME"}}
    status, data = await _http_post_json(
        "anilist",
        "https://graphql.anilist.co",
        json_body=body,
        headers={"Accept": "application/json"},
    )
    if status == 404:
        return {}, "miss"
    if status != 200 or not isinstance(data, dict):
        return {}, "transient"
    page = (data.get("data") or {}).get("Page") if isinstance(data.get("data"), dict) else None
    items = page.get("media") if isinstance(page, dict) else None
    if not isinstance(items, list) or not items:
        if data.get("errors"):
            return {}, "transient"
        return {}, "miss"
    cands = []
    for media in items:
        if not isinstance(media, dict):
            continue
        t = media.get("title") if isinstance(media.get("title"), dict) else {}
        primary = (t.get("english") or t.get("romaji") or t.get("native") or "").strip()
        cover = media.get("coverImage") if isinstance(media.get("coverImage"), dict) else {}
        sd = media.get("startDate") if isinstance(media.get("startDate"), dict) else {}
        eid = media.get("id")
        cands.append({
            "name": primary,
            "alt_titles": _dedupe_alt_titles(primary, [t.get("romaji"), t.get("english"), t.get("native")] + list(media.get("synonyms") or [])),
            "poster": cover.get("extraLarge") or cover.get("large") or None,
            "background": cover.get("extraLarge") or cover.get("large") or None,
            "description": _clean_anime_description(media.get("description") or ""),
            "genres": ["Animation"],
            "year": _parse_year_value(media.get("seasonYear")) or _parse_year_value(sd.get("year")),
            "imdb_id": f"anilist:{eid}" if eid else None,
            "source": "anilist",
        })
    best = _pick_best_anime_candidate(title, year, cands)
    if not best:
        return {}, "miss"
    best.pop("alt_titles", None)
    return best, "ok"


async def _enrich_mal_search(title: str, mtype: str, year) -> tuple:
    if not getattr(Config, "ENABLE_ANIME_KITSU", False):
        return {}, "miss"
    status, data = await _http_get_json("mal", "https://api.jikan.moe/v4/anime", params={"q": title, "limit": 8})
    if status == 404:
        return {}, "miss"
    if status != 200 or not isinstance(data, dict):
        return {}, "transient"
    items = data.get("data") or []
    if not isinstance(items, list) or not items:
        return {}, "miss"
    cands = []
    for item in items:
        if not isinstance(item, dict):
            continue
        primary = (item.get("title_english") or item.get("title") or "").strip()
        aired = item.get("aired") if isinstance(item.get("aired"), dict) else {}
        images = item.get("images") if isinstance(item.get("images"), dict) else {}
        jpg = images.get("jpg") if isinstance(images.get("jpg"), dict) else {}
        poster = jpg.get("large_image_url") or jpg.get("image_url") or None
        eid = item.get("mal_id")
        cands.append({
            "name": primary,
            "alt_titles": _dedupe_alt_titles(primary, [item.get("title"), item.get("title_english"), item.get("title_japanese")] + list(item.get("title_synonyms") or [])),
            "poster": poster,
            "background": poster,
            "description": _clean_anime_description(item.get("synopsis") or ""),
            "genres": ["Animation"],
            "year": _parse_year_value(item.get("year")) or _parse_year_value(aired.get("from")),
            "imdb_id": f"mal:{eid}" if eid else None,
            "source": "mal",
        })
    best = _pick_best_anime_candidate(title, year, cands)
    if not best:
        return {}, "miss"
    best.pop("alt_titles", None)
    return best, "ok"


async def get_anime_meta(provider: str, ext_id: str) -> dict:
    """
    Fetch normalized anime metadata from Kitsu, AniList, or MAL (Jikan) with
    L1+SQLite 7-day caching, 6-hour negative caching, singleflight, pacing, and cooldowns.
    Immediately returns {} when Config.ENABLE_ANIME_KITSU is False.
    """
    if not getattr(Config, "ENABLE_ANIME_KITSU", False):
        return {}
    prov = str(provider or "").strip().lower()
    eid = str(ext_id or "").strip()
    if prov not in _ANIME_FETCHERS or not is_ascii_digits(eid) or int(eid) <= 0:
        return {}

    ns_key = f"anime_meta:{prov}:{eid}"
    l1_key = f"meta:{ns_key}"
    hit, val = _l1_get(l1_key)
    if hit:
        if val:
            _stats["hits"] += 1
        else:
            _stats["negative_hits"] += 1
        return val if isinstance(val, dict) else {}

    cached = cache.cache_get("meta", ns_key)
    if cached is not None:
        if cached:
            _stats["hits"] += 1
            _l1_set(l1_key, cached, 3600)
            return cached
        _stats["negative_hits"] += 1
        _l1_set(l1_key, {}, 600)
        return {}

    async def _fetch():
        if not getattr(Config, "ENABLE_ANIME_KITSU", False):
            return {}
        _stats["misses"] += 1
        try:
            result, state = await _ANIME_FETCHERS[prov](eid)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.debug(f"get_anime_meta({prov}, {eid}) failed: {_redact(e)}")
            result, state = {}, "transient"

        if result:
            cache.cache_set("meta", ns_key, result, META_TTL)
            _l1_set(l1_key, result, 3600)
            return result
        if state == "miss":
            cache.cache_set("meta", ns_key, {}, NEGATIVE_TTL)
            _l1_set(l1_key, {}, NEGATIVE_TTL)
            return {}
        _l1_set(l1_key, {}, TRANSIENT_NEGATIVE_TTL)
        return {}

    try:
        return await _singleflight(l1_key, _fetch)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.debug(f"get_anime_meta singleflight({prov}, {eid}) failed: {_redact(e)}")
        return {}


def parse_tvdb_id(raw_id: str) -> tuple[str, Optional[int], Optional[int]]:
    """
    Parse TVDB IDs into (tvdb_id, season, episode).
    Supports tvdb:12345, tvdb:12345:12 (season=1, ep=12), and tvdb:12345:2:5 (ASCII digits only).
    """
    if not isinstance(raw_id, str):
        return "", None, None
    parts = raw_id.strip().split(":")
    if len(parts) not in (2, 3, 4):
        return "", None, None
    if parts[0].lower() != "tvdb":
        return "", None, None
    ext_id = parts[1]
    if not is_ascii_digits(ext_id) or int(ext_id) <= 0:
        return "", None, None
    if len(parts) == 2:
        return ext_id, None, None
    if len(parts) == 3:
        ep_str = parts[2]
        if not is_ascii_digits(ep_str) or int(ep_str) <= 0:
            return "", None, None
        return ext_id, 1, int(ep_str)
    s_str, ep_str = parts[2], parts[3]
    if not is_ascii_digits(s_str) or not is_ascii_digits(ep_str) or int(ep_str) <= 0:
        return "", None, None
    return ext_id, int(s_str), int(ep_str)


def _tvdb_cred_hash(api_key: str, pin: str) -> str:
    return hashlib.sha256(f"{api_key}\x00{pin}".encode("utf-8")).hexdigest()


async def _get_tvdb_token(force_refresh: bool = False, failed_token: str = "") -> str:
    """
    Obtain and cache a TVDB v4 bearer token in RAM for 20h, keyed by SHA-256(apikey, pin).
    Never logs the API key, PIN, or returned bearer token.
    """
    if not tvdb_enabled():
        return ""
    api_key = str(getattr(Config, "TVDB_API_KEY", "") or "").strip()
    pin = str(getattr(Config, "TVDB_PIN", "") or "").strip()
    cred_hash = _tvdb_cred_hash(api_key, pin)

    now = time.monotonic()
    if (
        not force_refresh
        and _tvdb_token_cache["cred_hash"] == cred_hash
        and _tvdb_token_cache["token"]
        and now < _tvdb_token_cache["expires"]
    ):
        return _tvdb_token_cache["token"]

    if (
        force_refresh
        and failed_token
        and _tvdb_token_cache["cred_hash"] == cred_hash
        and _tvdb_token_cache["token"]
        and _tvdb_token_cache["token"] != failed_token
        and now < _tvdb_token_cache["expires"]
    ):
        # Another concurrent request already refreshed the token.
        return _tvdb_token_cache["token"]

    if force_refresh and _tvdb_token_cache["cred_hash"] == cred_hash:
        if not failed_token or _tvdb_token_cache["token"] == failed_token:
            _tvdb_token_cache["token"] = ""
            _tvdb_token_cache["expires"] = 0.0

    sf_key = f"tvdb_token:{cred_hash}"

    async def _fetch_token() -> str:
        if not tvdb_enabled():
            return ""
        payload = {"apikey": api_key}
        if pin:
            payload["pin"] = pin
        status, data = await _http_request_json(
            "tvdb",
            "POST",
            f"{_TVDB_BASE}/login",
            json_body=payload,
            headers={"Accept": "application/json"},
            cooldown_on_401=True,
        )
        if status != 200 or not isinstance(data, dict):
            return ""
        data_node = data.get("data")
        token = data_node.get("token") if isinstance(data_node, dict) else ""
        if not isinstance(token, str) or not token.strip():
            return ""
        clean_token = token.strip()
        _tvdb_token_cache["cred_hash"] = cred_hash
        _tvdb_token_cache["token"] = clean_token
        _tvdb_token_cache["expires"] = time.monotonic() + _TVDB_TOKEN_TTL
        return clean_token

    try:
        return await _singleflight(sf_key, _fetch_token)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.debug(f"TVDB login failed: {_redact(e)}")
        return ""


async def _tvdb_get_json(path: str, params: dict = None) -> tuple:
    """Authorized GET against TVDB v4 with single bearer-token refresh on HTTP 401."""
    if not tvdb_enabled():
        return 0, None
    token = await _get_tvdb_token()
    if not token:
        return 0, None
    url = f"{_TVDB_BASE}{path}"
    status, data = await _http_request_json(
        "tvdb",
        "GET",
        url,
        params=params,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        cooldown_on_401=False,
    )
    if status == 401:
        new_token = await _get_tvdb_token(force_refresh=True, failed_token=token)
        if not new_token:
            return 401, None
        status, data = await _http_request_json(
            "tvdb",
            "GET",
            url,
            params=params,
            headers={"Authorization": f"Bearer {new_token}", "Accept": "application/json"},
            cooldown_on_401=True,
        )
    return status, data


def _extract_tvdb_imdb_id(node: dict) -> Optional[str]:
    direct = str(node.get("imdb_id") or "").strip()
    if IMDB_ID_RE.match(direct):
        return direct
    for key in ("remoteIds", "remote_ids"):
        for entry in (node.get(key) or []):
            if not isinstance(entry, dict):
                continue
            src = str(entry.get("sourceName") or "").strip().lower()
            rid = str(entry.get("id") or "").strip()
            if (src == "imdb" or "imdb" in src or entry.get("type") == 2) and IMDB_ID_RE.match(rid):
                return rid
    return None


def _extract_tvdb_aliases(node: dict) -> list:
    raw = []
    orig_name = node.get("originalName") or node.get("original_name")
    if isinstance(orig_name, str) and orig_name.strip():
        raw.append(orig_name.strip())
    trans = node.get("translations")
    if isinstance(trans, dict):
        for lang_key in ("eng", "en"):
            tval = trans.get(lang_key)
            if isinstance(tval, str) and tval.strip():
                raw.append(tval.strip())
    for item in (node.get("aliases") or []):
        if isinstance(item, str) and item.strip():
            raw.append(item.strip())
        elif isinstance(item, dict):
            aname = item.get("name")
            if isinstance(aname, str) and aname.strip():
                raw.append(aname.strip())
    return raw


def _extract_tvdb_genres(node: dict) -> list:
    out = []
    seen = set()
    for g in (node.get("genres") or []):
        label = g.get("name") if isinstance(g, dict) else (g if isinstance(g, str) else "")
        clean = str(label or "").strip()
        if clean and clean.lower() not in seen:
            seen.add(clean.lower())
            out.append(clean)
    return out


def _normalize_tvdb_item(node: dict, fallback_name: str = "") -> dict:
    trans = node.get("translations") if isinstance(node.get("translations"), dict) else {}
    overviews = node.get("overviews") if isinstance(node.get("overviews"), dict) else {}
    primary = str(
        trans.get("eng")
        or trans.get("en")
        or node.get("name")
        or fallback_name
        or ""
    ).strip()
    year = _parse_year_value(
        node.get("year")
        or node.get("firstAired")
        or node.get("first_air_time")
        or node.get("releaseDate")
    )
    poster = node.get("image") or node.get("image_url") or None
    background = None
    for art in (node.get("artworks") or []):
        if not isinstance(art, dict):
            continue
        img = art.get("image")
        if img and art.get("type") in (3, 15):
            background = img
            break
    if not background:
        background = node.get("background") or poster
    raw_desc = node.get("overview") or overviews.get("eng") or overviews.get("en") or ""
    return {
        "name": primary,
        "year": year,
        "poster": poster,
        "background": background,
        "description": _clean_anime_description(raw_desc),
        "genres": _extract_tvdb_genres(node),
        "alt_titles": _dedupe_alt_titles(primary, _extract_tvdb_aliases(node)),
        "imdb_id": _extract_tvdb_imdb_id(node),
        "provider": "tvdb",
    }


async def get_tvdb_meta(tvdb_id: str, media_type: str = "series") -> dict:
    """
    Fetch normalized TVDB v4 metadata with 7d L1/SQLite cache and 6h negative cache.
    Returns {} with zero network calls when tvdb_enabled() is False.
    """
    if not tvdb_enabled():
        return {}
    raw = str(tvdb_id or "").strip()
    if raw.lower().startswith("tvdb:"):
        eid, _, _ = parse_tvdb_id(raw)
    else:
        eid = raw if (is_ascii_digits(raw) and int(raw) > 0) else ""
    if not eid:
        return {}
    mtype = str(media_type or "series").strip().lower()
    if mtype not in ("movie", "series"):
        return {}

    ns_key = f"tvdb_meta:{mtype}:{eid}"
    l1_key = f"meta:{ns_key}"
    hit, val = _l1_get(l1_key)
    if hit:
        if val:
            _stats["hits"] += 1
        else:
            _stats["negative_hits"] += 1
        return val if isinstance(val, dict) else {}

    cached = cache.cache_get("meta", ns_key)
    if cached is not None:
        if cached:
            _stats["hits"] += 1
            _l1_set(l1_key, cached, 3600)
            return cached
        _stats["negative_hits"] += 1
        _l1_set(l1_key, {}, 600)
        return {}

    endpoint = "movies" if mtype == "movie" else "series"

    async def _fetch():
        if not tvdb_enabled():
            return {}
        _stats["misses"] += 1
        try:
            status, data = await _tvdb_get_json(f"/{endpoint}/{eid}/extended")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.debug(f"get_tvdb_meta({eid}, {mtype}) failed: {_redact(e)}")
            status, data = 0, None

        if status == 200 and isinstance(data, dict):
            node = data.get("data")
            if isinstance(node, dict) and node:
                result = _normalize_tvdb_item(node)
                cache.cache_set("meta", ns_key, result, META_TTL)
                _l1_set(l1_key, result, 3600)
                return result
            cache.cache_set("meta", ns_key, {}, NEGATIVE_TTL)
            _l1_set(l1_key, {}, NEGATIVE_TTL)
            return {}
        if status == 404:
            cache.cache_set("meta", ns_key, {}, NEGATIVE_TTL)
            _l1_set(l1_key, {}, NEGATIVE_TTL)
            return {}
        _l1_set(l1_key, {}, TRANSIENT_NEGATIVE_TTL)
        return {}

    try:
        return await _singleflight(l1_key, _fetch)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.debug(f"get_tvdb_meta singleflight({eid}, {mtype}) failed: {_redact(e)}")
        return {}


async def _enrich_tvdb_search(query: str, media_type: str = "series", year=None) -> tuple:
    """Returns (result_dict, status_kind) where status_kind is 'ok' | 'miss' | 'transient' | 'auth'."""
    if not tvdb_enabled():
        return {}, "miss"
    clean_q = (query or "").strip()
    if not clean_q or (len(clean_q) == 1 and not clean_q.isalnum()):
        return {}, "miss"
    mtype = str(media_type or "series").strip().lower()
    if mtype not in ("movie", "series"):
        return {}, "miss"
    params = {"query": clean_q, "type": "movie" if mtype == "movie" else "series"}
    parsed_year = _parse_year_value(year)
    if parsed_year is not None:
        params["year"] = str(parsed_year)

    status, data = await _tvdb_get_json("/search", params=params)
    if status in (401, 403):
        return {}, "auth"
    if status == 0 and _provider_cooldown_remaining("tvdb") > 0 and _provider_cooldown_kind.get("tvdb") == "auth":
        return {}, "auth"
    if status == 404:
        return {}, "miss"
    if status != 200 or not isinstance(data, dict):
        return {}, "transient"

    results = data.get("data") or []
    if (not isinstance(results, list) or not results) and "year" in params:
        retry_params = {k: v for k, v in params.items() if k != "year"}
        r_status, r_data = await _tvdb_get_json("/search", params=retry_params)
        if r_status in (401, 403):
            return {}, "auth"
        if r_status == 0 and _provider_cooldown_remaining("tvdb") > 0 and _provider_cooldown_kind.get("tvdb") == "auth":
            return {}, "auth"
        if r_status != 404 and (r_status != 200 or not isinstance(r_data, dict)):
            return {}, "transient"
        if r_status == 200 and isinstance(r_data, dict):
            results = r_data.get("data") or []
    if not isinstance(results, list) or not results:
        return {}, "miss"

    best = None
    best_score = None
    for item in results:
        if not isinstance(item, dict):
            continue
        cand_year = _parse_year_value(item.get("year") or item.get("first_air_time") or item.get("firstAired"))
        cand_names = []
        if item.get("name"):
            cand_names.append(str(item["name"]))
        cand_names.extend(_extract_tvdb_aliases(item))
        cand_best = None
        for cname in cand_names:
            rel = _candidate_relevance(clean_q, cname, parsed_year, cand_year)
            if rel is not None and (cand_best is None or rel > cand_best):
                cand_best = rel
        if cand_best is not None and (best_score is None or cand_best > best_score):
            best_score = cand_best
            best = item

    if best is None:
        return {}, "miss"
    return _normalize_tvdb_item(best, fallback_name=clean_q), "ok"


async def search_tvdb_title(query: str, media_type: str = "series", year=None) -> dict:
    """
    Search TVDB v4 by title and optional year, returning a normalized metadata dict.
    Cached in L1+SQLite (7d positive, 6h miss, 60s transient). Zero network calls when disabled.
    """
    if not tvdb_enabled():
        return {}
    clean_q = (query or "").strip()
    if not clean_q or (len(clean_q) == 1 and not clean_q.isalnum()):
        return {}
    mtype = str(media_type or "series").strip().lower()
    if mtype not in ("movie", "series"):
        return {}
    parsed_year = _parse_year_value(year)
    y_key = parsed_year if parsed_year is not None else ""
    ns_key = f"tvdb_search:{mtype}:{y_key}:{clean_q.lower()}"
    l1_key = f"meta:{ns_key}"

    hit, val = _l1_get(l1_key)
    if hit:
        if val:
            _stats["hits"] += 1
        else:
            _stats["negative_hits"] += 1
        return val if isinstance(val, dict) else {}

    cached = cache.cache_get("meta", ns_key)
    if cached is not None:
        if cached:
            _stats["hits"] += 1
            _l1_set(l1_key, cached, 3600)
            return cached
        _stats["negative_hits"] += 1
        _l1_set(l1_key, {}, 600)
        return {}

    async def _fetch():
        if not tvdb_enabled():
            return {}
        _stats["misses"] += 1
        try:
            result, state = await _enrich_tvdb_search(clean_q, mtype, parsed_year)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.debug(f"search_tvdb_title('{clean_q}') failed: {_redact(e)}")
            result, state = {}, "transient"

        if result:
            cache.cache_set("meta", ns_key, result, META_TTL)
            _l1_set(l1_key, result, 3600)
            return result
        if state == "miss":
            cache.cache_set("meta", ns_key, {}, NEGATIVE_TTL)
            _l1_set(l1_key, {}, NEGATIVE_TTL)
            return {}
        _l1_set(l1_key, {}, TRANSIENT_NEGATIVE_TTL)
        return {}

    try:
        return await _singleflight(l1_key, _fetch)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.debug(f"search_tvdb_title singleflight('{clean_q}') failed: {_redact(e)}")
        return {}


def get_stats() -> dict:
    """Return safe, non-secret metadata provider health/cache telemetry."""
    primary, fallback = _meta_provider_settings()
    tvdb_on = tvdb_enabled()
    cooldowns = {
        p: round(_provider_cooldown_remaining(p), 1)
        for p in _ALL_PROVIDERS
        if p != "tvdb" or tvdb_on or _provider_cooldown_remaining(p) > 0
    }
    return {
        "tmdb_configured": bool(str(getattr(Config, "TMDB_API_KEY", "") or "").strip()),
        "anime_enabled": bool(getattr(Config, "ENABLE_ANIME_KITSU", False)),
        "tvdb_enabled": tvdb_on,
        "meta_provider": primary,
        "meta_fallback_provider": fallback,
        "provider_cooldown_s": cooldowns,
        "l1_cache_entries": len(_l1_cache),
        "hits": _stats["hits"],
        "misses": _stats["misses"],
        "negative_hits": _stats["negative_hits"],
        "rate_limited": _stats["rate_limited"],
        "errors": _stats["errors"],
    }
