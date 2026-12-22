"""
Metadata enrichment for the Telegram Stremio addon.

- If TMDB_API_KEY is set: uses TMDB with `language=` localization for posters,
  titles, descriptions and genres.
- Otherwise: falls back to Stremio's Cinemeta (no key required, English only).
- All lookups are cached in the persistent SQLite cache (7 days TTL) so Telegram
  and metadata APIs are not hammered on repeated catalog loads.
"""

import re
import math
import time
import random
import asyncio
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
from utils import clean_title_prefix, parse_split_info

logger = logging.getLogger("metadata")

META_TTL = 7 * 24 * 3600               # 7 days for positive results
NEGATIVE_TTL = 6 * 3600                # 6 hours for confirmed 404 / no-match
TRANSIENT_NEGATIVE_TTL = 60.0          # 60s L1 pause after 429 / network / 5xx
GENRE_LIST_TTL = 7 * 24 * 3600
_L1_CACHE_MAX = 512
_MAX_RETRIES = 2
_MAX_FRESH_PER_BATCH = 40
_TRANSIENT_ERR_THRESHOLD = 4
_TRANSIENT_COOLDOWN_S = 15.0
_AUTH_COOLDOWN_S = 300.0
_MAX_RETRY_AFTER_COOLDOWN_S = 120.0
_INLINE_RETRY_AFTER_MAX_S = 5.0

_PROVIDER_LIMITS = {
    "tmdb": {"concurrency": 3, "min_gap": 0.25},
    "cinemeta": {"concurrency": 2, "min_gap": 0.35},
}

_RETRYABLE_STATUSES = {500, 502, 503, 504}
_IMDB_ID_RE = re.compile(r"^tt\d{4,12}$")
_API_KEY_REDACT_RE = re.compile(r"(api_key=)[^&\s]+", re.IGNORECASE)

_http_client: httpx.AsyncClient = None
_http_client_loop = None

_loop_sems: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()
_loop_locks: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()
_loop_inflight: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()

_provider_last_call = {"tmdb": 0.0, "cinemeta": 0.0}
_provider_cooldown_until = {"tmdb": 0.0, "cinemeta": 0.0}
_provider_consec_errors = {"tmdb": 0, "cinemeta": 0}

_l1_cache: "OrderedDict[str, tuple]" = OrderedDict()  # key -> (expires_monotonic, value)

_stats = {
    "hits": 0,
    "misses": 0,
    "negative_hits": 0,
    "rate_limited": 0,
    "errors": 0,
}

# Standard TMDB genre ids -> English names (fallback when the localized list fails)
TMDB_GENRE_MAP = {
    28: "Action", 12: "Adventure", 16: "Animation", 35: "Comedy", 80: "Crime",
    99: "Documentary", 18: "Drama", 10751: "Family", 14: "Fantasy", 36: "History",
    27: "Horror", 10402: "Music", 9648: "Mystery", 10749: "Romance",
    878: "Science Fiction", 10770: "TV Movie", 53: "Thriller", 10752: "War", 37: "Western",
    10759: "Action & Adventure", 10762: "Kids", 10763: "News", 10764: "Reality",
    10765: "Sci-Fi & Fantasy", 10766: "Soap", 10767: "Talk", 10768: "War & Politics",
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
    return _API_KEY_REDACT_RE.sub(r"\1***", str(text or ""))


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
    return max(0.0, _provider_cooldown_until.get(provider, 0.0) - time.monotonic())


def _set_provider_cooldown(provider: str, seconds: float, reason: str = ""):
    seconds = max(0.0, float(seconds))
    until = time.monotonic() + seconds
    if until > _provider_cooldown_until.get(provider, 0.0):
        _provider_cooldown_until[provider] = until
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


async def _get_client() -> httpx.AsyncClient:
    global _http_client, _http_client_loop
    loop = asyncio.get_running_loop()
    if _http_client is None or _http_client.is_closed or _http_client_loop is not loop:
        if _http_client is not None and not _http_client.is_closed and _http_client_loop is loop:
            await _http_client.aclose()
        _http_client = httpx.AsyncClient(
            timeout=httpx.Timeout(connect=4.0, read=6.0, write=4.0, pool=4.0),
            limits=httpx.Limits(max_connections=10, max_keepalive_connections=5),
            follow_redirects=True,
            headers={"User-Agent": "stremio-telegram-debrid/1.0"},
        )
        _http_client_loop = loop
    return _http_client


async def close_client():
    global _http_client, _http_client_loop
    client = _http_client
    client_loop = _http_client_loop
    _http_client = None
    _http_client_loop = None
    if client is not None and not client.is_closed:
        try:
            running = asyncio.get_running_loop()
            if client_loop is None or client_loop is running:
                await client.aclose()
        except Exception:
            pass


async def _http_get_json(provider: str, url: str, params: dict = None) -> tuple:
    """
    Protected GET returning (status_code, json_or_none).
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
                resp = await client.get(url, params=params)
            except (httpx.TimeoutException, httpx.TransportError) as e:
                _stats["errors"] += 1
                _provider_consec_errors[provider] = _provider_consec_errors.get(provider, 0) + 1
                if _provider_consec_errors[provider] >= _TRANSIENT_ERR_THRESHOLD:
                    _set_provider_cooldown(provider, _TRANSIENT_COOLDOWN_S, "repeated transport errors")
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
                    _set_provider_cooldown(provider, cooldown, "HTTP 429")
                    return 429, None
                wait_s = max(0.5, ra) + random.uniform(0.1, 0.5)
                await asyncio.sleep(wait_s)
                continue

            if status in (401, 403):
                _stats["errors"] += 1
                _set_provider_cooldown(provider, _AUTH_COOLDOWN_S, f"HTTP {status}")
                return status, None

            if status in _RETRYABLE_STATUSES:
                _stats["errors"] += 1
                _provider_consec_errors[provider] = _provider_consec_errors.get(provider, 0) + 1
                if _provider_consec_errors[provider] >= _TRANSIENT_ERR_THRESHOLD:
                    _set_provider_cooldown(provider, _TRANSIENT_COOLDOWN_S, f"repeated HTTP {status}")
                    _provider_consec_errors[provider] = 0
                    return status, None
                if attempt < _MAX_RETRIES:
                    backoff = min(4.0, 0.4 * (2 ** attempt)) + random.uniform(0.05, 0.35)
                    await asyncio.sleep(backoff)
                    continue
                return status, None

            return status, None

    return 0, None


async def _singleflight(key: str, coro_factory):
    """Coalesce concurrent identical async requests; shield shared task from single-waiter cancellation."""
    inflight = _get_loop_inflight()
    task = inflight.get(key)
    if task is None:
        task = asyncio.create_task(coro_factory())
        inflight[key] = task

        def _cleanup(t, k=key, table=inflight):
            if table.get(k) is t:
                table.pop(k, None)

        task.add_done_callback(_cleanup)
    return await asyncio.shield(task)


def _norm_compare(text: str) -> str:
    if not text:
        return ""
    decomposed = unicodedata.normalize("NFKD", text)
    ascii_ish = "".join(c for c in decomposed if unicodedata.category(c) != "Mn")
    return re.sub(r"[^a-z0-9]", "", ascii_ish.lower())


def derive_title_year(filename: str) -> tuple:
    """Extract a clean search title + optional year from a media filename."""
    if not filename:
        return "", None
    base, part = parse_split_info(filename)
    work = base if (base and part is not None) else filename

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
    title = re.sub(r"[\(\[\{].*?[\)\]\}]", " ", title)
    title = re.sub(
        r"(?<![A-Za-z0-9])(2160p|1080p|720p|480p|360p|4k|uhd|hdr|hdr10|dv|10bit|8bit|"
        r"x264|x265|h\.?264|h\.?265|hevc|av1|xvid|aac|aac5\.1|dts|ddp?5\.1|dd\+|atmos|truehd|flac|"
        r"bluray|bdrip|brrip|dvdrip|hdrip|web[- ]?dl|web[- ]?rip|remux|cam|hdts|"
        r"amzn|nf|dsnp|atvp|hmax|dual[- ]?audio|esub?s?|m-sub?s?|subbed|dubbed|hd)(?![A-Za-z0-9])",
        " ",
        title,
        flags=re.IGNORECASE,
    )
    title = title.replace(".", " ").replace("_", " ")
    title = re.sub(r"\s+", " ", title).strip(" -–—.,([{)]}")
    return title, year


def cache_key_for(title: str, mtype: str, year, language: str) -> str:
    y = year or ""
    return f"{mtype}:{language}:{y}:{(title or '').strip().lower()}"


async def _tmdb_genres(language: str) -> dict:
    """Localized genre id -> name map (cached 7 days, short negative cache on failure)."""
    ns_key = f"tmdbgenres:{language}"
    hit, val = _l1_get(f"meta:{ns_key}")
    if hit and val:
        return val
    cached = cache.cache_get("meta", ns_key)
    if cached:
        _l1_set(f"meta:{ns_key}", cached, 3600)
        return cached
    if not Config.TMDB_API_KEY:
        return dict(TMDB_GENRE_MAP)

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
            _l1_set(f"meta:{ns_key}", mapping, 3600)
            return mapping

    fallback = dict(TMDB_GENRE_MAP)
    _l1_set(f"meta:{ns_key}", fallback, TRANSIENT_NEGATIVE_TTL)
    return fallback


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
    if status == 404:
        return {}, "miss"
    if status != 200 or data is None:
        return {}, "transient"

    results = data.get("results") or []
    if not results:
        return {}, "miss"

    tnorm = _norm_compare(title)
    best = results[0]
    best_score = (-1, -1)
    for r in results:
        rname = r.get("title") or r.get("name") or ""
        exact = 1 if _norm_compare(rname) == tnorm else 0
        rdate = r.get("release_date") or r.get("first_air_date") or ""
        ryear = int(rdate[:4]) if rdate[:4].isdigit() else None
        year_score = 0
        if year and ryear:
            diff = abs(ryear - year)
            year_score = 2 if diff == 0 else (1 if diff == 1 else -1)
        cand_score = (exact, year_score)
        if cand_score > best_score:
            best_score = cand_score
            best = r

    genre_map = await _tmdb_genres(language)
    date = best.get("release_date") or best.get("first_air_date") or ""
    out_year = int(date[:4]) if date[:4].isdigit() else year

    result = {
        "name": best.get("title") or best.get("name") or title,
        "poster": f"https://image.tmdb.org/t/p/w500{best['poster_path']}" if best.get("poster_path") else None,
        "background": f"https://image.tmdb.org/t/p/w1280{best['backdrop_path']}" if best.get("backdrop_path") else None,
        "description": best.get("overview") or "",
        "genres": [genre_map.get(gid, TMDB_GENRE_MAP.get(gid, "")) for gid in best.get("genre_ids", [])],
        "year": out_year,
        "imdb_id": None,
        "source": "tmdb",
    }
    result["genres"] = [g for g in result["genres"] if g]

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
    url = f"https://v3-cinemeta.strem.io/catalog/{mtype}/top/search/{quote(title, safe='')}.json"
    status, data = await _http_get_json("cinemeta", url)
    if status == 404:
        return {}, "miss"
    if status != 200 or data is None:
        return {}, "transient"

    metas = data.get("metas") or []
    if not metas:
        return {}, "miss"

    tnorm = _norm_compare(title)
    best = metas[0]
    best_score = (-1, -1)
    best_year = None
    for m in metas:
        mname = m.get("name") or ""
        exact = 1 if _norm_compare(mname) == tnorm else 0
        ym = _YEAR_RE.search(str(m.get("releaseInfo", "")))
        my = int(ym.group(1)) if ym else None
        year_score = 0
        if year and my:
            diff = abs(my - year)
            year_score = 2 if diff == 0 else (1 if diff <= 1 else -1)
        cand_score = (exact, year_score)
        if cand_score > best_score:
            best_score = cand_score
            best = m
            best_year = my

    genres = best.get("genres") or []
    cand_id = str(best.get("id") or "")
    if not genres and _IMDB_ID_RE.match(cand_id):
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
    if meta_type not in ("movie", "series") or not _IMDB_ID_RE.match(str(imdb_id or "")):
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
    except Exception as e:
        logger.debug(f"get_cinemeta_meta({meta_type}, {imdb_id}) failed: {_redact(e)}")
        return {}


async def enrich(title: str, mtype: str = "movie", year=None, language: str = None) -> dict:
    """
    Look up rich metadata (poster / description / genres / year) for a title.
    Cached in L1 RAM + SQLite (7 days positive, 6 hours confirmed miss, 60s transient).
    """
    title = (title or "").strip()
    if not title or len(title) < 2:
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
        result = {}
        state = "miss"
        try:
            if Config.TMDB_API_KEY:
                result, state = await _enrich_tmdb(title, mtype, year, language)
                # Do NOT cascade TMDB 429/transient errors onto Cinemeta
                if not result and state in ("miss", "auth"):
                    result, state = await _enrich_cinemeta_search(title, mtype, year)
            else:
                result, state = await _enrich_cinemeta_search(title, mtype, year)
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


def _consume_task_exc(task: asyncio.Task) -> None:
    if not task.cancelled():
        try:
            task.exception()
        except Exception:
            pass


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


async def enrich_batch(
    titles: list,
    mtype: str = "movie",
    language: str = None,
    max_fresh: int = _MAX_FRESH_PER_BATCH,
    budget_s: Optional[float] = None,
) -> dict:
    """
    Enrich multiple titles with deduplication, a per-batch fresh lookup cap,
    and an optional wall-clock budget for cold network lookups.
    Cached hits return immediately; timed-out or deferred lookups return {}.
    """
    language = language or getattr(Config, "TMDB_LANGUAGE", "en-US") or "en-US"
    budget = _normalize_budget(budget_s)
    unique = {}
    for t in titles or []:
        clean = (t or "").strip()
        if clean:
            unique.setdefault(clean.lower(), clean)

    out = {}
    cold_tasks = {}
    fresh_budget = max(0, int(max_fresh))
    skipped = 0

    for key_lower, clean_title in unique.items():
        hit, val = _get_cached_meta(clean_title, mtype, None, language)
        if hit:
            out[key_lower] = val
        elif budget is not None and budget <= 0:
            out[key_lower] = {}
            skipped += 1
        elif fresh_budget > 0:
            fresh_budget -= 1
            cold_tasks[key_lower] = asyncio.create_task(enrich(clean_title, mtype, None, language))
        else:
            out[key_lower] = {}
            skipped += 1

    if skipped:
        logger.info(f"Metadata batch capped: deferred {skipped} uncached {mtype} lookup(s)")

    await _await_cold_tasks(cold_tasks, out, budget, mtype)
    return out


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
        if clean and len(clean) >= 2:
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


def get_stats() -> dict:
    """Return safe, non-secret metadata provider health/cache telemetry."""
    return {
        "tmdb_configured": bool(Config.TMDB_API_KEY),
        "provider_cooldown_s": {
            p: round(_provider_cooldown_remaining(p), 1)
            for p in ("tmdb", "cinemeta")
        },
        "l1_cache_entries": len(_l1_cache),
        "hits": _stats["hits"],
        "misses": _stats["misses"],
        "negative_hits": _stats["negative_hits"],
        "rate_limited": _stats["rate_limited"],
        "errors": _stats["errors"],
    }
