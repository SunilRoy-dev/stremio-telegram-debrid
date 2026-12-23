import asyncio
import hmac
import json
import logging
import math
import os
import re
import time
import urllib.parse
from contextlib import asynccontextmanager
from string import Template

# Pyrogram expects an event loop at import time on Python 3.12+
try:
    asyncio.get_event_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())

import markupsafe
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

import cache
import config_store
import metadata as meta_enricher
import streaming
import wizard
from catalog import (
    build_continue_metas,
    build_show_groups,
    build_streams_for_split,
    coerce_to_message,
    fetch_messages_by_ids,
    filter_and_sort_smart,
    find_subtitles_for_video,
    format_hls_plan_summary,
    genre_matches,
    get_cached_hls_plan,
    get_media_override,
    group_tg_messages,
    is_smart_filter,
    list_media_overrides_for_imdb,
    msg_date_epoch,
    parse_catalog_extra,
    parse_media_id,
    stream_qs,
    to_int_chat,
)
from config import Config
from metadata import CATALOG_GENRE_OPTIONS, GENRE_OPTIONS
from ratelimit import check_rate_limit
from search_utils import (
    VideoMatcher,
    _normalize_compact_apostrophes,
    get_resolution_score,
    normalize_text,
    parse_video_resolution,
)
from streaming import router as streaming_router
import hls
from tg_client import tg_client_manager
from utils import (
    format_size,
    get_container_badge,
    get_message_filename,
    get_metadata_from_cinemeta,
    is_subtitle_file,
    is_video_file,
    matches_episode,
    parse_season_episode,
    parse_split_info,
)
from zip_helper import list_zip_files

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] [%(levelname)s] (%(name)s) - %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("stremio_addon")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LANDING_TEMPLATE_PATH = os.path.join(BASE_DIR, "templates", "landing.html")
PAGE_SIZE = 100
ADDON_VERSION = "1.0.0"

_IMDB_ID_RE = re.compile(r"^tt\d{4,12}$")
_YEAR_ANY_RE = re.compile(r"(19\d{2}|20\d{2})")
_VALID_CATALOG_IDS = {"tg-movies", "tg-series", "tg-recent", "tg-continue-movie", "tg-continue-series"}
_CHANNEL_CATALOG_ID_RE = re.compile(r"^tg-ch-(\d+)$")
_RAW_CHAT_ID_IN_LABEL_RE = re.compile(r"-?\d{6,}")

_background_tasks = set()
_finalizer_task = None


def _keys_equal(provided: str, expected: str) -> bool:
    if not expected:
        return True
    if not provided:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


def _is_tg_cooldown_error(exc: Exception) -> bool:
    return type(exc).__name__ == "TelegramCooldownError"


def _is_tg_fatal_error(exc: Exception) -> bool:
    return type(exc).__name__ == "TelegramFatalAuthError"


def _tg_cooldown_seconds() -> int:
    fn = getattr(tg_client_manager, "cooldown_remaining", None)
    if callable(fn):
        try:
            rem = float(fn() or 0.0)
            return max(0, int(math.ceil(rem))) if rem > 0 else 0
        except Exception:
            pass
    until = float(getattr(tg_client_manager, "_flood_wait_until", 0.0) or 0.0)
    rem = until - time.time()
    return max(0, int(math.ceil(rem))) if rem > 0 else 0


def _tg_status_safe() -> dict:
    fn = getattr(tg_client_manager, "get_status", None)
    if callable(fn):
        try:
            raw = fn()
            if isinstance(raw, dict):
                return raw
        except Exception:
            pass
    wait_s = _tg_cooldown_seconds()
    return {
        "running": bool(getattr(tg_client_manager, "is_running", False)),
        "fatal_error": None,
        "flood_wait_active": wait_s > 0,
        "flood_wait_remaining_s": wait_s,
    }


def _safe_backoff_fields(tg: dict) -> dict:
    base_default = float(getattr(Config, "TG_MIN_RPC_GAP", 1.0) or 1.0)
    try:
        base_gap = float(tg.get("base_rpc_gap") if tg.get("base_rpc_gap") is not None else base_default)
    except (TypeError, ValueError):
        base_gap = base_default
    try:
        eff_gap = float(tg.get("effective_rpc_gap") if tg.get("effective_rpc_gap") is not None else base_gap)
    except (TypeError, ValueError):
        eff_gap = base_gap
    try:
        flood_streak = int(tg.get("flood_streak") or 0)
    except (TypeError, ValueError):
        flood_streak = 0
    raw_warn = tg.get("backoff_warning")
    warn_bool = flood_streak >= 2 or bool(raw_warn)
    warn_msg = ""
    if warn_bool:
        if isinstance(raw_warn, str) and raw_warn.strip():
            # Keep warning strictly free of paths/IDs/filenames
            cleaned = re.sub(r"[/\\]\S+|-?\d{6,}", "", raw_warn.strip())
            warn_msg = (cleaned[:120] or f"Adaptive RPC backoff active (streak {flood_streak}).").strip()
        else:
            warn_msg = f"Adaptive RPC backoff active (streak {flood_streak})."
    return {
        "base_rpc_gap": round(base_gap, 2),
        "effective_rpc_gap": round(eff_gap, 2),
        "flood_streak": flood_streak,
        "backoff_warning": warn_bool,
        "backoff_message": warn_msg,
    }


def _safe_channel_summaries(tg: dict) -> list:
    raw = tg.get("channels")
    if not isinstance(raw, list):
        return []
    safe = []
    for i, entry in enumerate(raw, start=1):
        if not isinstance(entry, dict):
            continue
        safe.append({
            "index": int(entry.get("index") or i),
            "indexed_count": int(entry.get("indexed_count") or 0),
            "last_event_at": entry.get("last_event_at") or 0,
            "last_sync_at": entry.get("last_sync_at") or 0,
        })
    return safe


def _safe_hls_stats() -> dict:
    fn = getattr(hls, "get_stats", None)
    if callable(fn):
        try:
            raw = fn()
            if isinstance(raw, dict):
                return raw
        except Exception:
            pass
    return {"ffmpeg_available": bool(hls.is_available())}


def _safe_streaming_stats() -> dict:
    fn = getattr(streaming, "get_stats", None)
    if callable(fn):
        try:
            raw = fn()
            if isinstance(raw, dict):
                return raw
        except Exception:
            pass
    return {}


def _safe_meta_stats() -> dict:
    fn = getattr(meta_enricher, "get_stats", None)
    if callable(fn):
        try:
            raw = fn()
            if isinstance(raw, dict):
                return raw
        except Exception:
            pass
    return {}


def _configured_chat_ids_safe() -> list:
    resolved = getattr(tg_client_manager, "_resolved_chat_ids", None)
    if resolved:
        return list(resolved)
    fn = getattr(tg_client_manager, "get_channel_ids", None)
    if callable(fn):
        try:
            ids = fn()
            if ids:
                return list(ids)
        except Exception:
            pass
    raw = str(getattr(Config, "TELEGRAM_CHANNEL_ID", "") or "")
    out = []
    for part in raw.split(","):
        p = part.strip()
        if p:
            out.append(to_int_chat(p))
    return out


def _channel_display_list_safe() -> list:
    fn = getattr(tg_client_manager, "get_channel_display_list", None)
    if not callable(fn):
        return []
    try:
        raw = fn() or []
    except Exception:
        return []
    out = []
    for i, entry in enumerate(raw, start=1):
        if not isinstance(entry, dict) or entry.get("id") is None:
            continue
        idx = int(entry.get("index") or i)
        label = str(entry.get("label") or f"Channel {idx}").strip()
        if not label or _RAW_CHAT_ID_IN_LABEL_RE.search(label):
            label = f"Channel {idx}"
        out.append({"id": entry["id"], "index": idx, "label": label})
    return out


def _resolve_channel_catalog_id(catalog_id: str):
    m = _CHANNEL_CATALOG_ID_RE.match(catalog_id or "")
    if not m:
        return None, ""
    want_idx = int(m.group(1))
    for entry in _channel_display_list_safe():
        if entry["index"] == want_idx:
            return entry["id"], entry["label"]
    return None, ""


def _flush_albums_safe() -> None:
    fn = getattr(tg_client_manager, "flush_pending_albums", None)
    if callable(fn):
        try:
            fn()
        except Exception:
            pass


def _local_display_title(raw_name: str) -> tuple:
    tg_title, tg_year = meta_enricher.derive_title_year(raw_name)
    if tg_title and len(tg_title) >= 2:
        return tg_title, tg_year
    return raw_name, None


def _fast_search_budget(catalog_id: str, query: str, genre: str):
    if catalog_id == "tg-recent":
        return 0.0
    if query or is_smart_filter(genre):
        try:
            return max(0.0, float(getattr(Config, "FAST_SEARCH_BUDGET_S", 1.5)))
        except (TypeError, ValueError):
            return 1.5
    return None


async def _call_enrich_batch(titles: list, mtype: str, budget_s=None) -> dict:
    if not titles:
        return {}
    if budget_s is None:
        return await meta_enricher.enrich_batch(titles, mtype)
    try:
        return await meta_enricher.enrich_batch(titles, mtype, budget_s=budget_s)
    except TypeError:
        return await meta_enricher.enrich_batch(titles, mtype)


async def _call_enrich_batch_with_years(pairs: list, mtype: str, budget_s=None) -> dict:
    if not pairs:
        return {}
    if budget_s is None:
        return await meta_enricher.enrich_batch_with_years(pairs, mtype)
    try:
        return await meta_enricher.enrich_batch_with_years(pairs, mtype, budget_s=budget_s)
    except TypeError:
        return await meta_enricher.enrich_batch_with_years(pairs, mtype)


def _format_badges(
    res: str = "",
    container: str = "",
    is_split: bool = False,
    part_count: int = 1,
    hls_ready: bool = False,
    hls_summary: str = "",
) -> str:
    bits = []
    if res and res != "Unknown":
        bits.append(res)
    if container:
        bits.append(container)
    if is_split and part_count > 1:
        bits.append(f"HLS · {part_count} Parts" if hls_ready else f"Split · {part_count} Parts")
    if hls_summary:
        bits.append(hls_summary)
    return " · ".join(bits)


def _is_configured() -> bool:
    return bool(
        Config.API_ID
        and Config.API_HASH
        and (Config.BOT_TOKEN or Config.USER_SESSION_STRING)
        and Config.TELEGRAM_CHANNEL_ID
    )


def _cooldown_response(wait_s: int, extra_body: dict = None, detail: str = None) -> JSONResponse:
    retry = max(1, int(wait_s or 1))
    body = {"detail": detail or f"Telegram cooldown active. Retry in {retry}s."}
    if extra_body:
        body.update(extra_body)
    return JSONResponse(
        body,
        status_code=503,
        headers={
            "Retry-After": str(retry),
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Expose-Headers": "Retry-After",
        },
    )


def _parse_imdb_request(raw_id: str, media_type: str) -> tuple:
    """Validate IMDb ID and optional :season:episode suffix. Returns (imdb_id, season, episode) or (None, None, None)."""
    if media_type not in ("movie", "series") or not raw_id:
        return None, None, None
    parts = raw_id.split(":")
    imdb_id = parts[0]
    if not _IMDB_ID_RE.match(imdb_id):
        return None, None, None
    if len(parts) == 1:
        return imdb_id, None, None
    if len(parts) == 3 and parts[1].isdigit() and parts[2].isdigit():
        return imdb_id, int(parts[1]), int(parts[2])
    return None, None, None


def _res_tag(label: str) -> str:
    if not label or label == "Unknown":
        return ""
    return f" [{label}]"


def _behavior_hints(filename: str = "", video_size: int = 0) -> dict:
    hints = {"notWebReady": True}
    if filename:
        hints["filename"] = filename
    try:
        sz = int(video_size or 0)
        if sz > 0:
            hints["videoSize"] = sz
    except (TypeError, ValueError):
        pass
    return hints


def _media_size(msg) -> int:
    media = getattr(msg, "video", None) or getattr(msg, "document", None) or getattr(msg, "audio", None)
    return int(getattr(media, "file_size", 0) or 0) if media else 0


def _strip_internal_stream_keys(stream_dict: dict) -> dict:
    for k in ("_res_score", "_file_size", "_group_size", "_part_idx"):
        stream_dict.pop(k, None)
    return stream_dict


def _order_messages_if_split(messages: list) -> list:
    if len(messages) <= 1:
        return messages
    parsed = []
    seen_parts = set()
    for m in messages:
        _, pnum = parse_split_info(get_message_filename(m))
        if pnum is None or pnum in seen_parts:
            return messages
        seen_parts.add(pnum)
        parsed.append((pnum, getattr(m, "id", 0) or 0, m))
    parsed.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in parsed]


def _matches_search_tokens(search_tokens: list, *texts: str) -> bool:
    if not search_tokens:
        return True
    hay = " ".join(normalize_text(t) for t in texts if t)
    if not hay:
        return False
    if all(tok in hay for tok in search_tokens):
        return True
    compact_hay = " ".join(_normalize_compact_apostrophes(t) for t in texts if t)
    return all(tok in compact_hay for tok in search_tokens)


def _ensure_video_ext_if_video_msg(msg, name: str) -> str:
    if name and (is_video_file(name) or name.lower().endswith(".zip")):
        return name
    media = getattr(msg, "video", None) or getattr(msg, "document", None)
    mime = (getattr(media, "mime_type", None) or "").lower()
    is_vid = bool(getattr(msg, "video", None)) or mime.startswith("video/")
    if not is_vid:
        return name
    ext = ".mkv" if "matroska" in mime else (".webm" if "webm" in mime else ".mp4")
    return f"{name}{ext}" if name else f"video{ext}"


def start_watch_finalizer():
    global _finalizer_task
    if _finalizer_task is None or _finalizer_task.done():
        _finalizer_task = asyncio.create_task(_watch_session_finalizer())
        _background_tasks.add(_finalizer_task)
        _finalizer_task.add_done_callback(_background_tasks.discard)


async def _watch_session_finalizer():
    while True:
        await asyncio.sleep(60)
        try:
            finalized = cache.finalize_stale_sessions()
        except Exception as e:
            logger.debug(f"Watch finalizer error: {e}")
            finalized = []
        if not finalized:
            continue
        for item in finalized:
            try:
                if not Config.LOG_CHANNEL_ID or not Config.WATCH_LOG_EVENTS:
                    break
                when = cache.friendly_ts(item.get("last_seen") or 0)
                await tg_client_manager.send_watch_log(
                    "finish" if item.get("finished") else "stop",
                    item.get("display_name") or "Unknown file",
                    None,
                    None,
                    item.get("play_count", 1),
                    progress=f"{item.get('progress', 0)}%",
                    extra=f"Session ended around {when}",
                )
            except Exception as e:
                logger.debug(f"Stop log failed: {e}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    try:
        print("\n" + "=" * 60)
        print("   TELEGRAM ADDON BY SUNILROY-DEV")
        print("   GitHub: https://github.com/SunilRoy-dev/stremio-telegram-debrid")
        print("   Personal private media streaming proxy.")
        print("   Always follow your local laws.")
        print("=" * 60 + "\n")

        Config.apply_file_overrides()
        cache.init(os.path.join(config_store.DATA_DIR, "addon_cache.db"))
        wizard.set_on_reconfigure(start_watch_finalizer)

        try:
            Config.validate()
            await tg_client_manager.start()
            start_watch_finalizer()
        except ValueError as e:
            logger.warning("=" * 60)
            logger.warning(f"CONFIG INCOMPLETE: {e}")
            logger.warning("Open /configure in your browser to set up the addon.")
            logger.warning("=" * 60)
            wizard.log_setup_token_if_needed()
        yield
    finally:
        global _finalizer_task
        if _finalizer_task and not _finalizer_task.done():
            _finalizer_task.cancel()
            _finalizer_task = None
        for task in list(_background_tasks):
            if not task.done():
                task.cancel()
        await meta_enricher.close_client()
        await tg_client_manager.stop()
        cache.close()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.include_router(wizard.router)
app.include_router(streaming_router)
app.include_router(hls.router)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Retry-After", "Content-Range", "Content-Length", "Accept-Ranges", "X-RateLimit-Limit", "X-RateLimit-Remaining"],
)


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    logger.exception(f"Unhandled error on {request.method} {request.url.path}")
    return JSONResponse(
        {"detail": "Internal server error"},
        status_code=500,
        headers={
            "Access-Control-Allow-Origin": "*",
            "X-Robots-Tag": "noindex, nofollow",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.middleware("http")
async def addon_middleware(request: Request, call_next):
    # Only honor ?internal=1 for genuine direct loopback requests (no reverse-proxy headers)
    is_internal = (
        request.query_params.get("internal") == "1"
        and request.client is not None
        and request.client.host in ("127.0.0.1", "::1")
        and not request.headers.get("x-forwarded-for")
        and not request.headers.get("x-real-ip")
    )
    path = request.url.path
    if Config.RATE_LIMIT_ENABLED and not is_internal:
        bucket = None
        if (
            "/stream/file/" in path
            or "/stream/split/" in path
            or "/stream/zip/" in path
            or "/stream/subtitle/" in path
            or "/stream/hls/" in path
        ):
            bucket = "stream"
        elif path.endswith(".json") and (
            "/catalog/" in path
            or "/meta/" in path
            or "/subtitles/" in path
            or "/stream/" in path
        ):
            bucket = "api"
        if bucket:
            allowed, _, headers = await check_rate_limit(request, bucket)
            if not allowed:
                headers = dict(headers or {})
                headers.setdefault("Access-Control-Allow-Origin", "*")
                headers.setdefault(
                    "Access-Control-Expose-Headers",
                    "Retry-After, X-RateLimit-Limit, X-RateLimit-Remaining",
                )
                return JSONResponse(
                    {"detail": "Rate limit exceeded. Please slow down."},
                    status_code=429,
                    headers=headers,
                )

    response = await call_next(request)
    response.headers.setdefault("X-Robots-Tag", "noindex, nofollow")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    if "/stream/" in path:
        response.headers["X-Accel-Buffering"] = "no"
        if path.endswith((".m3u8", ".vtt")) or path.endswith("/chapters.json"):
            response.headers.setdefault("Cache-Control", "no-cache")
            response.headers.setdefault("Access-Control-Allow-Origin", "*")
    if path.endswith(".json") and (
        path.endswith("/manifest.json")
        or "/catalog/" in path
        or "/meta/" in path
        or "/subtitles/" in path
        or "/stream/" in path
    ):
        response.headers.setdefault("Cache-Control", "no-store")
    return response


def verify_api_key(request: Request):
    if Config.API_KEY:
        api_key = request.query_params.get("api_key", "") or request.path_params.get("api_key", "")
        if not _keys_equal(api_key, Config.API_KEY):
            raise HTTPException(status_code=403, detail="Unauthorized: Invalid API Key")


def get_manifest(api_key: str = ""):
    catalogs = [
        {
            "id": "tg-movies",
            "type": "movie",
            "name": "Telegram Videos",
            "genres": CATALOG_GENRE_OPTIONS,
            "extra": [{"name": "genre", "options": CATALOG_GENRE_OPTIONS}, {"name": "search"}, {"name": "skip"}],
        },
        {
            "id": "tg-series",
            "type": "series",
            "name": "Telegram Series",
            "genres": CATALOG_GENRE_OPTIONS,
            "extra": [{"name": "genre", "options": CATALOG_GENRE_OPTIONS}, {"name": "search"}, {"name": "skip"}],
        },
        {
            "id": "tg-recent",
            "type": "movie",
            "name": "Recently Added",
            "genres": CATALOG_GENRE_OPTIONS,
            "extra": [{"name": "genre", "options": CATALOG_GENRE_OPTIONS}, {"name": "search"}, {"name": "skip"}],
        },
        {
            "id": "tg-continue-movie",
            "type": "movie",
            "name": "Continue Watching",
            "extra": [{"name": "skip"}],
        },
        {
            "id": "tg-continue-series",
            "type": "series",
            "name": "Continue Watching",
            "extra": [{"name": "skip"}],
        },
    ]
    if bool(getattr(Config, "ENABLE_CHANNEL_CATALOGS", True)):
        ch_list = _channel_display_list_safe()
        if len(ch_list) > 1:
            for entry in ch_list:
                catalogs.append({
                    "id": f"tg-ch-{entry['index']}",
                    "type": "movie",
                    "name": entry["label"],
                    "genres": CATALOG_GENRE_OPTIONS,
                    "extra": [{"name": "genre", "options": CATALOG_GENRE_OPTIONS}, {"name": "search"}, {"name": "skip"}],
                })

    return {
        "id": "community.telegram.stremio.addon",
        "version": ADDON_VERSION,
        "name": "Telegram Addon by SunilRoy-dev",
        "description": (
            "Personal Telegram streaming proxy with catalogs, TMDB posters, genre rows, "
            "Continue Watching and split-file stitching. For educational & personal testing only."
        ),
        "logo": "https://upload.wikimedia.org/wikipedia/commons/8/82/Telegram_logo.svg",
        "background": f"{Config.ADDON_URL}/stremio_telegram_banner.png",
        "resources": ["catalog", "meta", "stream", "subtitles"],
        "types": ["movie", "series"],
        "idPrefixes": ["tgfile_", "tgshow_", "tt"],
        "catalogs": catalogs,
        "behaviorHints": {
            "configurable": True,
            "configurationRequired": False,
        },
    }


@app.get("/health")
async def health_check():
    """Lightweight unauthenticated health probe exposing no secrets, paths, or channel contents."""
    tg = _tg_status_safe()
    configured = _is_configured()
    wait_s = int(math.ceil(float(tg.get("flood_wait_remaining_s") or 0)))
    connected = bool(tg.get("running"))
    fatal = bool(tg.get("fatal_error"))
    degraded = (configured and (not connected or fatal)) or wait_s > 0
    backoff = _safe_backoff_fields(tg)
    hls_stats = _safe_hls_stats()
    ffmpeg_avail = bool(hls_stats.get("ffmpeg_available", hls.is_available()))
    payload = {
        "status": "degraded" if degraded else "ok",
        "configured": configured,
        "telegram_connected": connected,
        "telegram_flood_wait_seconds": wait_s,
        "hls_available": hls.is_available(),
        "ffmpeg_available": ffmpeg_avail,
        "effective_rpc_gap": backoff["effective_rpc_gap"],
        "backoff_warning": backoff["backoff_warning"],
        "version": ADDON_VERSION,
    }
    if backoff["backoff_warning"]:
        payload["backoff_message"] = backoff["backoff_message"]
    headers = {"Cache-Control": "no-store"}
    if wait_s > 0:
        headers["Retry-After"] = str(wait_s)
    return JSONResponse(payload, status_code=200, headers=headers)


@app.get("/status", dependencies=[Depends(verify_api_key)])
@app.get("/{api_key}/status", dependencies=[Depends(verify_api_key)])
async def status_endpoint(api_key: str = ""):
    """Safe aggregate diagnostics (protected by API_KEY when set); omits secrets, paths, and channel data."""
    tg = _tg_status_safe()
    configured = _is_configured()
    wait_s = int(math.ceil(float(tg.get("flood_wait_remaining_s") or 0)))
    connected = bool(tg.get("running"))
    fatal = bool(tg.get("fatal_error"))
    degraded = (configured and (not connected or fatal)) or wait_s > 0

    raw_cache = {}
    try:
        raw_cache = cache.get_stats() or {}
    except Exception:
        raw_cache = {}
    safe_cache = {k: v for k, v in raw_cache.items() if k != "db_path"}

    backoff = _safe_backoff_fields(tg)
    meta_stats = _safe_meta_stats()
    hls_stats = _safe_hls_stats()
    stream_stats = _safe_streaming_stats()
    channels = _safe_channel_summaries(tg)

    telegram_info = {
        "running": connected,
        "flood_wait_active": bool(tg.get("flood_wait_active") or wait_s > 0),
        "flood_wait_remaining_s": wait_s,
        "fatal_auth_error": fatal,
        "base_rpc_gap": backoff["base_rpc_gap"],
        "effective_rpc_gap": backoff["effective_rpc_gap"],
        "flood_streak": backoff["flood_streak"],
        "backoff_warning": backoff["backoff_warning"],
    }
    if backoff["backoff_warning"]:
        telegram_info["backoff_message"] = backoff["backoff_message"]

    payload = {
        "status": "degraded" if degraded else "ok",
        "version": ADDON_VERSION,
        "configured": configured,
        "hls_available": hls.is_available(),
        "ffmpeg_available": bool(hls_stats.get("ffmpeg_available", hls.is_available())),
        "rate_limit_enabled": bool(Config.RATE_LIMIT_ENABLED),
        "fts_enabled": bool(safe_cache.get("fts_enabled", False)),
        "overrides_count": int(safe_cache.get("overrides_count", 0) or 0),
        "telegram": telegram_info,
        "channels": channels,
        "hls": hls_stats,
        "streaming": stream_stats,
        "metadata": meta_stats,
        "cache": safe_cache,
    }
    headers = {"Cache-Control": "no-store"}
    if wait_s > 0:
        headers["Retry-After"] = str(wait_s)
    return JSONResponse(payload, status_code=200, headers=headers)


@app.api_route("/", methods=["GET", "HEAD"], response_class=HTMLResponse)
async def landing(request: Request):
    api_key = request.query_params.get("api_key", "")
    if api_key:
        manifest_url = f"{Config.ADDON_URL}/{urllib.parse.quote(api_key, safe='')}/manifest.json"
    else:
        manifest_url = f"{Config.ADDON_URL}/manifest.json"

    web_stremio_url = f"https://web.stremio.com/#/addons?addon={urllib.parse.quote(manifest_url, safe='')}"

    api_key_section = ""
    if Config.API_KEY:
        escaped_api_key = markupsafe.escape(api_key)
        api_key_section = f"""
        <div class="url-section" style="margin-bottom: 16px;">
            <div class="section-title">Enter API Key</div>
            <div class="input-group">
                <input class="url-box" id="apiKeyInput" type="text" placeholder="Enter your API Key..." value="{escaped_api_key}" oninput="updateManifestUrl()">
            </div>
        </div>
        """

    if not os.path.exists(LANDING_TEMPLATE_PATH):
        return HTMLResponse("<h1>Telegram Addon</h1>", status_code=200)

    with open(LANDING_TEMPLATE_PATH, "r", encoding="utf-8") as f:
        tpl = Template(f.read())

    addon_url_js = json.dumps(Config.ADDON_URL).replace("<", "\\u003c").replace(">", "\\u003e")
    html = tpl.safe_substitute(
        api_key_section=api_key_section,
        escaped_manifest_url=markupsafe.escape(manifest_url),
        escaped_stremio_url=markupsafe.escape(manifest_url.replace("http://", "").replace("https://", "")),
        escaped_web_stremio_url=markupsafe.escape(web_stremio_url),
        addon_url_js=addon_url_js,
    )
    return HTMLResponse(content=html)


@app.api_route("/manifest.json", methods=["GET", "HEAD"])
@app.api_route("/{api_key}/manifest.json", methods=["GET", "HEAD"])
async def manifest_endpoint(request: Request, api_key: str = ""):
    actual_key = api_key or request.query_params.get("api_key", "")
    if Config.API_KEY and not _keys_equal(actual_key, Config.API_KEY):
        return JSONResponse({"detail": "Unauthorized: Invalid API Key"}, status_code=403)
    return get_manifest(actual_key)


@app.get("/catalog/{type}/{catalog_id}.json", dependencies=[Depends(verify_api_key)])
@app.get("/catalog/{type}/{catalog_id}/{extra:path}.json", dependencies=[Depends(verify_api_key)])
@app.get("/{api_key}/catalog/{type}/{catalog_id}.json", dependencies=[Depends(verify_api_key)])
@app.get("/{api_key}/catalog/{type}/{catalog_id}/{extra:path}.json", dependencies=[Depends(verify_api_key)])
async def catalog_handler(type: str, catalog_id: str, extra: str = None, api_key: str = ""):
    is_ch_cat = bool(_CHANNEL_CATALOG_ID_RE.match(catalog_id))
    if type not in ("movie", "series") or (catalog_id not in _VALID_CATALOG_IDS and not is_ch_cat):
        return {"metas": []}

    extras = parse_catalog_extra(extra)
    query = extras.get("search", "")
    genre = extras.get("genre")
    skip = extras.get("skip", 0)
    logo_url = f"{Config.ADDON_URL}/stremio_telegram_logo.png" if getattr(Config, "ADDON_URL", None) else None

    if catalog_id.startswith("tg-continue"):
        kind = "series" if catalog_id.endswith("series") else "movie"
        metas = build_continue_metas(kind, logo_url)
        return {"metas": metas[skip:skip + PAGE_SIZE], "cacheMaxAge": 0}

    is_recent = catalog_id == "tg-recent"
    if (is_recent or is_ch_cat) and type != "movie":
        return {"metas": [], "cacheMaxAge": 0}

    search_limit = 150 if query else min(500, max(150, skip + PAGE_SIZE + 50))
    already_offset = 0
    try:
        if is_recent:
            _flush_albums_safe()
            recent_offset = 0
            recent_limit = 500 if (query or genre) else min(500, max(150, skip + PAGE_SIZE + 50))
            if not query and not genre and skip > 350:
                recent_offset = skip
                recent_limit = PAGE_SIZE + 50
                already_offset = skip
            recent_fn = getattr(tg_client_manager, "get_recent_messages", None)
            if callable(recent_fn):
                raw_msgs = recent_fn(limit=recent_limit, offset=recent_offset)
                if asyncio.iscoroutine(raw_msgs):
                    raw_msgs = await raw_msgs
            else:
                fb_fn = getattr(cache, "channel_recent_messages", None)
                raw_msgs = fb_fn(limit=recent_limit, offset=recent_offset) if callable(fb_fn) else []
            messages = [m for m in (coerce_to_message(x) for x in (raw_msgs or [])) if m is not None]
        elif is_ch_cat:
            target_chat_id, _ = _resolve_channel_catalog_id(catalog_id)
            if target_chat_id is None:
                return {"metas": [], "cacheMaxAge": 0}
            _flush_albums_safe()
            local_count = 0
            try:
                local_count = int(cache.channel_count(target_chat_id) or 0)
            except Exception:
                local_count = 0
            if local_count > 0:
                raw_msgs = cache.channel_query_messages([target_chat_id], query, limit=search_limit)
                messages = [m for m in (coerce_to_message(x) for x in (raw_msgs or [])) if m is not None]
            else:
                all_msgs = await tg_client_manager.search_messages(query=query, limit=search_limit)
                messages = [
                    m for m in (all_msgs or [])
                    if str(getattr(getattr(m, "chat", None), "id", "")) == str(target_chat_id)
                ]
        else:
            messages = await tg_client_manager.search_messages(query=query, limit=search_limit)
    except Exception as e:
        if _is_tg_cooldown_error(e):
            return _cooldown_response(getattr(e, "retry_after", _tg_cooldown_seconds()), {"metas": []})
        if _is_tg_fatal_error(e):
            return _cooldown_response(300, {"metas": []}, detail="Telegram authentication error.")
        logger.error(f"Catalog search failed: {e}")
        return {"metas": [], "cacheMaxAge": 0}

    if not messages and not is_recent and not is_ch_cat:
        wait_s = _tg_cooldown_seconds()
        if wait_s > 0:
            return _cooldown_response(wait_s, {"metas": []})

    search_tokens = _normalize_compact_apostrophes(query).split() if query else []
    smart_mode = is_smart_filter(genre)
    budget_s = _fast_search_budget(catalog_id, query, genre)
    eff_skip = max(0, skip - already_offset)

    if type == "series":
        shows = build_show_groups(messages)
        for s in shows:
            ov = get_media_override(s["name"])
            if not ov and s["episodes_list"]:
                ov = get_media_override(s["episodes_list"][0]["filename"])
            s["_override"] = ov

        if search_tokens:
            shows = [
                s for s in shows
                if _matches_search_tokens(
                    search_tokens,
                    s["name"],
                    (s["_override"] or {}).get("title", ""),
                    " ".join(e["filename"] for e in s["episodes_list"]),
                )
            ]

        if smart_mode:
            shows = filter_and_sort_smart(shows, genre)
            shows_to_render = shows[eff_skip:eff_skip + PAGE_SIZE]
            lookup_shows = shows_to_render
        elif genre:
            shows_to_render = shows
            lookup_shows = shows[:150]
        else:
            shows_to_render = shows[eff_skip:eff_skip + PAGE_SIZE]
            lookup_shows = shows_to_render

        titles = []
        lookup_key_by_meta = {}
        for s in lookup_shows:
            ov = s.get("_override") or {}
            ltitle = (ov.get("title") or "").strip() or s["name"]
            lookup_key_by_meta[s["meta_id"]] = ltitle.lower()
            titles.append(ltitle)

        try:
            enriched = await _call_enrich_batch(titles, "series", budget_s=budget_s) if titles else {}
        except Exception as e:
            logger.error(f"Series catalog enrichment failed: {e}")
            enriched = {}

        metas = []
        for show in shows_to_render:
            ov = show.get("_override") or {}
            lkey = lookup_key_by_meta.get(show["meta_id"], show["name"].lower())
            info = enriched.get(lkey) or {}
            genres = info.get("genres") or []
            if genre and not smart_mode and not genre_matches(genres, genre):
                continue

            try:
                cache.show_map_put(show["chat_id"], show["msg_ids_ints"], show["meta_id"], show["name"])
            except Exception:
                pass

            seasons = sorted({e["season"] for e in show["episodes_list"]})
            total_eps = len(show["episodes_list"])
            display_name = (ov.get("title") or "").strip() or info.get("name") or show["name"]
            display_year = ov.get("year") or info.get("year")

            desc = f"📺 Series · {total_eps} episode(s) · Season: {', '.join(map(str, seasons))}"
            if display_year:
                desc += f" · {display_year}"
            res_set = show.get("res_set") or set()
            c_set = show.get("container_set") or set()
            badge_bits = []
            if res_set:
                best_res = max(res_set, key=get_resolution_score)
                badge_bits.append(best_res)
            if c_set:
                badge_bits.extend(sorted(c_set)[:2])
            if show.get("is_split"):
                badge_bits.append("Split/HLS")
            if badge_bits:
                desc += f"\n🏷 {' · '.join(badge_bits)}"
            if genres:
                desc += f"\n\n🎭 {', '.join(genres[:6])}"
            if info.get("description"):
                desc += f"\n\n{info['description'][:400]}"

            meta = {
                "id": show["meta_id"],
                "type": "series",
                "name": display_name,
                "poster": info.get("poster") or logo_url,
                "background": info.get("background") or None,
                "description": desc,
                "genres": genres,
            }
            if display_year:
                meta["releaseInfo"] = str(display_year)
            metas.append(meta)

        if genre and not smart_mode:
            return {"metas": metas[eff_skip:eff_skip + PAGE_SIZE], "cacheMaxAge": 0}
        return {"metas": metas, "cacheMaxAge": 0}

    grouped_items = group_tg_messages(messages)
    pending = []
    seen_tg_ids = set()
    hls_ready = hls.is_available()

    def _add_pending(
        tg_id: str,
        name: str,
        desc: str,
        res: str = "",
        container: str = "",
        is_split: bool = False,
        part_count: int = 1,
        size: int = 0,
        date_val: float = 0.0,
        sort_id: int = 0,
        hls_summary: str = "",
        override=None,
    ):
        if tg_id not in seen_tg_ids:
            seen_tg_ids.add(tg_id)
            pending.append({
                "tg_id": tg_id,
                "name": name,
                "desc": desc,
                "res": res,
                "container": container,
                "is_split": is_split,
                "part_count": part_count,
                "size": int(size or 0),
                "date": float(date_val or 0.0),
                "sort_id": int(sort_id or 0),
                "hls_summary": hls_summary,
                "override": override,
            })

    for item in grouped_items:
        if isinstance(item, tuple):
            base_name, parts = item
            total_size = sum(_media_size(x) for x in parts)
            first_msg = parts[0]
            chat_id = first_msg.chat.id
            msg_ids = ",".join(str(x.id) for x in parts)
            first_cap = first_msg.caption or ""
            newest_dt = max(msg_date_epoch(x) for x in parts)
            max_mid = max(int(getattr(x, "id", 0) or 0) for x in parts)
            first_media = getattr(first_msg, "video", None) or getattr(first_msg, "document", None) or getattr(first_msg, "audio", None)
            first_mime = (getattr(first_media, "mime_type", None) or "") if first_media else ""

            if not is_recent and parse_season_episode(base_name)[0] is not None:
                continue

            is_zip = False
            if base_name.lower().endswith(".zip") and tg_client_manager.client is not None:
                try:
                    entries = await list_zip_files(tg_client_manager.client, parts)
                    video_entries = [e for e in entries if is_video_file(e.filename)]
                    if video_entries:
                        is_zip = True
                        for entry in video_entries:
                            ov = get_media_override(entry.filename) or get_media_override(f"{base_name} {first_cap}")
                            if not _matches_search_tokens(search_tokens, entry.filename, base_name, first_cap, (ov or {}).get("title", "")):
                                continue
                            tg_id = f"tgfile_splitzip_{chat_id}_{msg_ids}//{entry.filename}"
                            _add_pending(
                                tg_id,
                                entry.filename,
                                f"💾 Telegram ZIP Entry\n📦 Size: {format_size(entry.file_size)}\n📂 ZIP Archive: {base_name}",
                                res=parse_video_resolution(entry.filename),
                                container=get_container_badge(entry.filename),
                                is_split=True,
                                part_count=len(parts),
                                size=int(getattr(entry, "file_size", 0) or 0),
                                date_val=newest_dt,
                                sort_id=max_mid,
                                override=ov,
                            )
                except Exception as e:
                    logger.error(f"Error reading split ZIP archive: {e}")

            if not is_zip:
                ov = get_media_override(f"{base_name} {first_cap}") or get_media_override(base_name)
                if not _matches_search_tokens(search_tokens, base_name, first_cap, (ov or {}).get("title", "")):
                    continue
                tg_id = f"tgfile_split_{chat_id}_{msg_ids}"
                split_badge = f"Split Parts: {len(parts)}" + (" · HLS Ready" if hls_ready else "")
                hls_sum = format_hls_plan_summary(get_cached_hls_plan(chat_id, msg_ids))
                _add_pending(
                    tg_id,
                    base_name,
                    f"💾 Telegram File ({split_badge})\n📦 Total Size: {format_size(total_size)}",
                    res=parse_video_resolution(f"{base_name} {first_cap}"),
                    container=get_container_badge(base_name, first_mime),
                    is_split=True,
                    part_count=len(parts),
                    size=total_size,
                    date_val=newest_dt,
                    sort_id=max_mid,
                    hls_summary=hls_sum,
                    override=ov,
                )
        else:
            msg = item
            file_name = get_message_filename(msg)
            file_size = _media_size(msg)
            caption = msg.caption or ""
            msg_dt = msg_date_epoch(msg)
            mid_int = int(getattr(msg, "id", 0) or 0)
            media = getattr(msg, "video", None) or getattr(msg, "document", None) or getattr(msg, "audio", None)
            mime_type = (getattr(media, "mime_type", None) or "") if media else ""

            if is_subtitle_file(file_name) or msg.audio:
                continue
            if not is_recent and parse_season_episode(file_name)[0] is not None:
                continue

            is_zip = False
            if file_name.lower().endswith(".zip") and tg_client_manager.client is not None:
                try:
                    entries = await list_zip_files(tg_client_manager.client, msg)
                    video_entries = [e for e in entries if is_video_file(e.filename)]
                    if video_entries:
                        is_zip = True
                        for entry in video_entries:
                            ov = get_media_override(entry.filename) or get_media_override(f"{file_name} {caption}")
                            if not _matches_search_tokens(search_tokens, entry.filename, file_name, caption, (ov or {}).get("title", "")):
                                continue
                            tg_id = f"tgfile_zip_{msg.chat.id}_{msg.id}//{entry.filename}"
                            _add_pending(
                                tg_id,
                                entry.filename,
                                f"💾 Telegram ZIP Entry\n📦 Size: {format_size(entry.file_size)}\n📂 ZIP Archive: {file_name}",
                                res=parse_video_resolution(entry.filename),
                                container=get_container_badge(entry.filename),
                                is_split=False,
                                part_count=1,
                                size=int(getattr(entry, "file_size", 0) or 0),
                                date_val=msg_dt,
                                sort_id=mid_int,
                                override=ov,
                            )
                except Exception as e:
                    logger.error(f"Error reading standalone ZIP archive: {e}")

            if not is_zip:
                ov = get_media_override(f"{file_name} {caption}") or get_media_override(file_name)
                if not _matches_search_tokens(search_tokens, file_name, caption, (ov or {}).get("title", "")):
                    continue
                tg_id = f"tgfile_{msg.chat.id}_{msg.id}"
                desc = f"💾 Telegram File\n📦 Size: {format_size(file_size)}"
                if caption and caption != file_name:
                    desc += f"\n💬 {caption}"
                hls_sum = format_hls_plan_summary(get_cached_hls_plan(msg.chat.id, str(msg.id)))
                _add_pending(
                    tg_id,
                    file_name,
                    desc,
                    res=parse_video_resolution(f"{file_name} {caption}"),
                    container=get_container_badge(file_name, mime_type),
                    is_split=False,
                    part_count=1,
                    size=file_size,
                    date_val=msg_dt,
                    sort_id=mid_int,
                    hls_summary=hls_sum,
                    override=ov,
                )

    if smart_mode:
        pending = filter_and_sort_smart(pending, genre)
        entries_to_render = pending[eff_skip:eff_skip + PAGE_SIZE]
        lookup_pool = entries_to_render
    else:
        if is_recent:
            pending.sort(key=lambda it: (it["date"], it["sort_id"]), reverse=True)
        if genre:
            entries_to_render = pending
            lookup_pool = pending[:150]
        else:
            entries_to_render = pending[eff_skip:eff_skip + PAGE_SIZE]
            lookup_pool = entries_to_render

    key_by_id = {}
    local_by_id = {}
    pairs = []
    for entry in lookup_pool:
        ov = entry.get("override") or {}
        clean_title, tg_year = _local_display_title(entry["name"])
        local_by_id[entry["tg_id"]] = (clean_title, tg_year)
        lookup_title = (ov.get("title") or "").strip() or clean_title
        lookup_year = ov.get("year") if ov.get("year") else tg_year
        pair = (lookup_title.lower(), lookup_year)
        key_by_id[entry["tg_id"]] = pair
        pairs.append((lookup_title, lookup_year))

    try:
        enriched = await _call_enrich_batch_with_years(pairs, "movie", budget_s=budget_s) if pairs else {}
    except Exception as e:
        logger.error(f"Catalog enrichment failed: {e}")
        enriched = {}

    metas = []
    for entry in entries_to_render:
        tg_id = entry["tg_id"]
        ov = entry.get("override") or {}
        pair = key_by_id.get(tg_id)
        info = (enriched.get(pair) if pair else None) or {}
        genres = info.get("genres") or []
        if genre and not smart_mode and not genre_matches(genres, genre):
            continue

        clean_title, tg_year = local_by_id.get(tg_id) or _local_display_title(entry["name"])
        display_name = (ov.get("title") or "").strip() or info.get("name") or clean_title
        display_year = ov.get("year") or info.get("year") or tg_year

        final_desc = entry["desc"]
        badge_line = _format_badges(
            res=entry["res"],
            container=entry["container"],
            is_split=entry["is_split"],
            part_count=entry["part_count"],
            hls_ready=hls_ready,
            hls_summary=entry["hls_summary"],
        )
        if badge_line:
            final_desc += f"\n🏷 {badge_line}"
        if display_year:
            final_desc += f"\n📆 {display_year}"
        if genres:
            final_desc += f"\n🎭 {', '.join(genres[:6])}"
        if info.get("description"):
            final_desc += f"\n\n{info['description'][:300]}"

        meta = {
            "id": tg_id,
            "type": "movie",
            "name": display_name,
            "description": final_desc,
            "poster": info.get("poster") or logo_url,
        }
        if info.get("background"):
            meta["background"] = info["background"]
        if display_year:
            meta["releaseInfo"] = str(display_year)
        if genres:
            meta["genres"] = genres
        metas.append(meta)

    if genre and not smart_mode:
        return {"metas": metas[eff_skip:eff_skip + PAGE_SIZE], "cacheMaxAge": 0}
    return {"metas": metas, "cacheMaxAge": 0}


@app.get("/stremio_telegram_logo.png")
async def get_logo():
    path = os.path.join(BASE_DIR, "stremio_telegram_logo.png")
    return FileResponse(path, headers={"Cache-Control": "public, max-age=86400"}) if os.path.exists(path) else Response(status_code=404)


@app.get("/stremio_telegram_banner.png")
async def get_banner():
    path = os.path.join(BASE_DIR, "stremio_telegram_banner.png")
    return FileResponse(path, headers={"Cache-Control": "public, max-age=86400"}) if os.path.exists(path) else Response(status_code=404)


@app.get("/meta/{type}/{meta_id}.json", dependencies=[Depends(verify_api_key)])
@app.get("/{api_key}/meta/{type}/{meta_id}.json", dependencies=[Depends(verify_api_key)])
async def meta_handler(type: str, meta_id: str, api_key: str = ""):
    if type not in ("movie", "series") or not (meta_id.startswith("tgfile_") or meta_id.startswith("tgshow_")):
        return {"meta": {}}

    try:
        is_zip_entry = "//" in meta_id
        base_meta_id, zip_entry_filename = meta_id.split("//", 1) if is_zip_entry else (meta_id, "")

        logo_url = f"{Config.ADDON_URL}/stremio_telegram_logo.png" if getattr(Config, "ADDON_URL", None) else None
        banner_url = f"{Config.ADDON_URL}/stremio_telegram_banner.png" if getattr(Config, "ADDON_URL", None) else None

        if base_meta_id.startswith("tgshow_"):
            chat_id, msg_ids_str, _ = parse_media_id(base_meta_id)
            messages = await fetch_messages_by_ids(chat_id, msg_ids_str)
            if not messages:
                return {"meta": {}}

            shows = build_show_groups(messages)
            show = next((s for s in shows if s["meta_id"] == base_meta_id), shows[0] if shows else None)
            if not show:
                return {"meta": {}}

            ov = get_media_override(show["name"])
            if not ov and show["episodes_list"]:
                ov = get_media_override(show["episodes_list"][0]["filename"])
            ov = ov or {}
            lookup_title = (ov.get("title") or "").strip() or show["name"]

            try:
                info = await meta_enricher.enrich(lookup_title, "series")
            except Exception as e:
                logger.debug(f"Series meta enrichment failed for {meta_id}: {e}")
                info = {}

            videos = []
            for e in show["episodes_list"]:
                part_count = len([x for x in (e.get("msg_ids") or "").split(",") if x])
                suffix = f" · {part_count} parts" if part_count > 1 else ""
                videos.append({
                    "id": e["id"],
                    "title": f"S{e['season']:02d}E{e['episode']:02d} · {e['filename']}{suffix}",
                    "name": e["filename"],
                    "season": e["season"],
                    "episode": e["episode"],
                })
            seasons = sorted({e["season"] for e in show["episodes_list"]})
            display_name = (ov.get("title") or "").strip() or info.get("name") or show["name"]
            display_year = ov.get("year") or info.get("year")

            desc = f"📺 Series · {len(videos)} episode(s) · Season: {', '.join(map(str, seasons))}"
            if display_year:
                desc += f" · {display_year}"
            res_set = show.get("res_set") or set()
            c_set = show.get("container_set") or set()
            badge_bits = []
            if res_set:
                badge_bits.append(max(res_set, key=get_resolution_score))
            if c_set:
                badge_bits.extend(sorted(c_set)[:2])
            if show.get("is_split"):
                badge_bits.append("Split/HLS")
            if badge_bits:
                desc += f"\n🏷 {' · '.join(badge_bits)}"
            if info.get("description"):
                desc += f"\n\n{info['description'][:500]}"

            return {
                "meta": {
                    "id": meta_id,
                    "type": "series",
                    "name": display_name,
                    "description": desc,
                    "poster": info.get("poster") or logo_url,
                    "background": info.get("background") or banner_url,
                    "logo": logo_url,
                    "genres": info.get("genres") or [],
                    "releaseInfo": str(display_year or ""),
                    "videos": videos,
                },
                "cacheMaxAge": 0,
            }

        chat_id, msg_ids_str, is_split = parse_media_id(base_meta_id)
        messages = await fetch_messages_by_ids(chat_id, msg_ids_str)
        if not messages:
            return {"meta": {}}

        if is_split:
            messages = _order_messages_if_split(messages)

        first_msg = messages[0]
        first_fn = get_message_filename(first_msg)
        first_cap = first_msg.caption or ""
        first_media = getattr(first_msg, "video", None) or getattr(first_msg, "document", None) or getattr(first_msg, "audio", None)
        first_mime = (getattr(first_media, "mime_type", None) or "") if first_media else ""
        hls_ready = hls.is_available()

        if is_zip_entry and zip_entry_filename:
            file_name = zip_entry_filename
            zip_entries = await list_zip_files(tg_client_manager.client, messages)
            file_size = next((int(e.file_size or 0) for e in zip_entries if e.filename == zip_entry_filename), 0)
            description = f"💾 Telegram ZIP Entry\n📦 Size: {format_size(file_size)}\n📂 ZIP Archive: {first_fn}"
            badge_line = _format_badges(
                res=parse_video_resolution(file_name),
                container=get_container_badge(file_name),
                is_split=is_split,
                part_count=len(messages),
                hls_ready=hls_ready,
            )
            ov = get_media_override(file_name) or get_media_override(f"{first_fn} {first_cap}") or {}
        elif is_split:
            base_name, _ = parse_split_info(first_fn)
            file_name = base_name or first_fn
            total_size = sum(_media_size(x) for x in messages)
            hls_tag = " · HLS Ready" if hls_ready else ""
            description = (
                f"💾 Telegram File (Split Parts: {len(messages)}{hls_tag})\n"
                f"📦 Total Size: {format_size(total_size)}"
            )
            badge_line = _format_badges(
                res=parse_video_resolution(f"{file_name} {first_cap}"),
                container=get_container_badge(file_name, first_mime),
                is_split=True,
                part_count=len(messages),
                hls_ready=hls_ready,
                hls_summary=format_hls_plan_summary(get_cached_hls_plan(chat_id, msg_ids_str)),
            )
            ov = get_media_override(f"{file_name} {first_cap}") or get_media_override(file_name) or {}
        else:
            file_name = first_fn
            total_size = _media_size(first_msg)
            description = (
                f"💾 Telegram File\n📦 Size: {format_size(total_size)}\n💬 {first_cap}"
                if first_cap and first_cap != file_name
                else f"💾 Telegram File\n📦 Size: {format_size(total_size)}"
            )
            badge_line = _format_badges(
                res=parse_video_resolution(f"{file_name} {first_cap}"),
                container=get_container_badge(file_name, first_mime),
                hls_summary=format_hls_plan_summary(get_cached_hls_plan(chat_id, str(first_msg.id))),
            )
            ov = get_media_override(f"{file_name} {first_cap}") or get_media_override(file_name) or {}

        if badge_line:
            description = f"{description}\n🏷 {badge_line}"

        poster = logo_url
        background = banner_url
        title_guess, year_guess = meta_enricher.derive_title_year(file_name)
        lookup_title = (ov.get("title") or "").strip() or (title_guess if title_guess and len(title_guess) >= 2 else "")
        lookup_year = ov.get("year") if ov.get("year") else year_guess
        release_info = str(ov["year"]) if ov.get("year") else ""

        try:
            if lookup_title and len(lookup_title) >= 2:
                info = await meta_enricher.enrich(lookup_title, type, lookup_year)
                if info:
                    poster = info.get("poster") or poster
                    background = info.get("background") or background
                    if not release_info and info.get("year"):
                        release_info = str(info["year"])
                    bits = []
                    disp_year = ov.get("year") or info.get("year")
                    if disp_year:
                        bits.append(f"📆 {disp_year}")
                    if info.get("genres"):
                        bits.append(f"🎭 {', '.join(info['genres'][:6])}")
                    if bits:
                        description = f"{description}\n" + "\n".join(bits)
                    if info.get("description"):
                        description = f"{description}\n\n{info['description'][:400]}"
                elif ov.get("year"):
                    description = f"{description}\n📆 {ov['year']}"
        except Exception as e:
            logger.debug(f"Meta enrichment failed for {meta_id}: {e}")

        if not release_info and year_guess:
            release_info = str(year_guess)

        display_name = (ov.get("title") or "").strip() or file_name
        meta = {
            "id": meta_id,
            "type": type,
            "name": display_name,
            "description": description,
            "poster": poster,
            "background": background,
            "logo": logo_url,
        }
        if release_info:
            meta["releaseInfo"] = release_info

        if type == "series" and not is_zip_entry:
            season, episode = parse_season_episode(file_name)
            if season is None:
                season, episode = 1, 1
            meta["videos"] = [{"id": meta_id, "title": display_name, "season": season, "episode": episode}]

        return {"meta": meta, "cacheMaxAge": 0}
    except Exception as e:
        if _is_tg_cooldown_error(e):
            return _cooldown_response(getattr(e, "retry_after", _tg_cooldown_seconds()), {"meta": {}})
        if _is_tg_fatal_error(e):
            return _cooldown_response(300, {"meta": {}}, detail="Telegram authentication error.")
        logger.error(f"Failed to generate metadata for {meta_id}: {e}")
        return {"meta": {}}


def _append_direct_and_optional_hls_streams(
    target: list,
    chat_id,
    msg,
    file_name: str,
    file_size: int,
    resolution: str,
    type_str: str,
    actual_key: str,
    subs: list,
    with_sort_keys: bool = False,
) -> None:
    media = getattr(msg, "video", None) or getattr(msg, "document", None) or getattr(msg, "audio", None)
    mime_type = (getattr(media, "mime_type", None) or "") if media else ""
    cbadge = get_container_badge(file_name, mime_type)
    hls_plan = get_cached_hls_plan(chat_id, str(msg.id))
    hls_sum = format_hls_plan_summary(hls_plan)
    extra_bits = [b for b in (cbadge, hls_sum) if b]
    extra_suffix = f" · {' · '.join(extra_bits)}" if extra_bits else ""
    qs = stream_qs(actual_key, type_str)
    stream_url = f"{Config.ADDON_URL}/stream/file/{chat_id}/{msg.id}/{urllib.parse.quote(file_name, safe='')}{qs}"
    entry = {
        "name": f"▶ TG Play{_res_tag(resolution)}",
        "title": f"{file_name}\n💾 Direct stream{extra_suffix} | 📦 {format_size(file_size)}",
        "url": stream_url,
        "subtitles": subs,
        "behaviorHints": _behavior_hints(file_name, file_size),
    }
    if with_sort_keys:
        entry.update({
            "_res_score": get_resolution_score(resolution),
            "_file_size": file_size,
            "_group_size": file_size,
            "_part_idx": 0,
        })
    target.append(entry)

    audio_tracks = hls_plan.get("audio_tracks") or []
    if hls.is_available() and isinstance(audio_tracks, list) and len(audio_tracks) > 1:
        master_url = f"{Config.ADDON_URL}/stream/hls/{chat_id}/{msg.id}/master.m3u8{qs}"
        master_meta = f"🎧 Multi-Audio HLS ({len(audio_tracks)} tracks){extra_suffix}"
        hls_entry = {
            "name": f"▶ TG Play [Multi-Audio HLS · {len(audio_tracks)} Tracks]{_res_tag(resolution)}",
            "title": f"{file_name}\n{master_meta} | 📦 {format_size(file_size)}",
            "url": master_url,
            "subtitles": subs,
            "behaviorHints": _behavior_hints(file_name, file_size),
        }
        if with_sort_keys:
            hls_entry.update({
                "_res_score": get_resolution_score(resolution),
                "_file_size": file_size,
                "_group_size": file_size,
                "_part_idx": 0.5,
            })
        target.append(hls_entry)


def _find_local_override_messages(imdb_id: str, media_type: str) -> tuple:
    """Look up indexed local messages matching overrides for an IMDb ID with 0 Telegram RPCs."""
    ov_matches = list_media_overrides_for_imdb(imdb_id, media_type)
    if not ov_matches:
        return [], []
    _flush_albums_safe()
    chat_ids = _configured_chat_ids_safe()
    if not chat_ids:
        return ov_matches, []

    seen = set()
    found = []
    for ov in ov_matches:
        mkey = str(ov.get("match_key") or "").strip()
        if not mkey:
            continue
        try:
            raw_rows = cache.channel_query_messages(chat_ids, mkey, limit=50) or []
        except Exception:
            raw_rows = []
        for item in raw_rows:
            msg = coerce_to_message(item)
            if msg is None or not getattr(msg, "chat", None):
                continue
            key = (str(msg.chat.id), msg.id)
            if key not in seen:
                seen.add(key)
                found.append(msg)
    return ov_matches, found


def _override_matches_imdb(file_name: str, caption: str, imdb_id: str, season=None, episode=None) -> tuple:
    """Return (decision, override_dict) where decision is 'match', 'reject', or 'neutral'."""
    ov = get_media_override(f"{file_name} {caption}") or get_media_override(file_name)
    if not ov:
        return "neutral", {}
    ov_imdb = str(ov.get("imdb_id") or "").strip().lower()
    if ov_imdb:
        if ov_imdb != imdb_id.lower():
            return "reject", ov
        if season is not None and episode is not None and not matches_episode(file_name, season, episode):
            return "reject", ov
        return "match", ov
    return "neutral", ov


@app.get("/stream/{type}/{stream_id}.json")
@app.get("/{api_key}/stream/{type}/{stream_id}.json")
async def stream_handler(type: str, stream_id: str, request: Request, api_key: str = ""):
    actual_key = api_key or request.query_params.get("api_key", "")
    if Config.API_KEY and not _keys_equal(actual_key, Config.API_KEY):
        raise HTTPException(status_code=403, detail="Unauthorized")
    if type not in ("movie", "series"):
        return {"streams": []}

    streams = []

    if stream_id.startswith("tgfile_"):
        try:
            is_zip_entry = "//" in stream_id
            base_stream_id, zip_entry_filename = stream_id.split("//", 1) if is_zip_entry else (stream_id, "")
            chat_id, msg_ids_str, is_split = parse_media_id(base_stream_id)
            messages = await fetch_messages_by_ids(chat_id, msg_ids_str)

            if is_zip_entry and messages:
                zip_entries = await list_zip_files(tg_client_manager.client, messages)
                file_size = next((int(e.file_size or 0) for e in zip_entries if e.filename == zip_entry_filename), 0)
                entry_res = parse_video_resolution(zip_entry_filename)
                entry_cb = get_container_badge(zip_entry_filename)
                entry_csuf = f" · {entry_cb}" if entry_cb else ""
                stream_url = (
                    f"{Config.ADDON_URL}/stream/zip/{chat_id}/{msg_ids_str}/"
                    f"{urllib.parse.quote(zip_entry_filename, safe='')}{stream_qs(actual_key, type)}"
                )
                subs = await find_subtitles_for_video(zip_entry_filename, api_key=actual_key)
                streams.append({
                    "name": f"▶ TG ZIP Play{_res_tag(entry_res)}",
                    "title": f"{zip_entry_filename}\n💾 Stream ZIP entry{entry_csuf} | 📦 {format_size(file_size)}",
                    "url": stream_url,
                    "subtitles": subs,
                    "behaviorHints": _behavior_hints(zip_entry_filename, file_size),
                })
            elif is_split and messages:
                messages = _order_messages_if_split(messages)
                first_fn = get_message_filename(messages[0])
                base_name, _ = parse_split_info(first_fn)
                base_name = base_name or first_fn
                resolution = parse_video_resolution(f"{base_name} {messages[0].caption or ''}")
                built = await build_streams_for_split(
                    chat_id, messages, base_name, type, actual_key, res_label=resolution
                )
                for s in built:
                    streams.append(_strip_internal_stream_keys(s))
            elif messages:
                msg = messages[0]
                media = msg.video or msg.document or msg.audio
                if media:
                    file_name = get_message_filename(msg)
                    file_size = _media_size(msg)
                    resolution = parse_video_resolution(f"{file_name} {msg.caption or ''}")
                    subs = await find_subtitles_for_video(file_name, api_key=actual_key)
                    _append_direct_and_optional_hls_streams(
                        streams, chat_id, msg, file_name, file_size, resolution, type, actual_key, subs,
                        with_sort_keys=False,
                    )
        except Exception as e:
            if _is_tg_cooldown_error(e):
                return _cooldown_response(getattr(e, "retry_after", _tg_cooldown_seconds()), {"streams": []})
            if _is_tg_fatal_error(e):
                return _cooldown_response(300, {"streams": []}, detail="Telegram authentication error.")
            logger.error(f"Failed resolving stream for {stream_id}: {e}")

    elif stream_id.startswith("tt"):
        imdb_id, season, episode = _parse_imdb_request(stream_id, type)
        if not imdb_id:
            return {"streams": []}

        try:
            matcher = VideoMatcher()
            ov_matches, ov_local_msgs = _find_local_override_messages(imdb_id, type)
            if ov_local_msgs:
                ov_streams = []
                for item in group_tg_messages(ov_local_msgs):
                    if isinstance(item, tuple):
                        base_name, parts = item
                        first_msg = parts[0]
                        caption = first_msg.caption or ""
                        decision, _ = _override_matches_imdb(base_name, caption, imdb_id, season, episode)
                        if decision != "match":
                            continue
                        if not base_name.lower().endswith(".zip") and not is_video_file(base_name):
                            updated = _ensure_video_ext_if_video_msg(first_msg, base_name)
                            if is_video_file(updated):
                                base_name = updated
                            else:
                                continue
                        resolution = parse_video_resolution(f"{base_name} {caption}")
                        built = await build_streams_for_split(
                            first_msg.chat.id,
                            parts,
                            base_name,
                            type,
                            actual_key,
                            res_label=resolution,
                            cached_messages=ov_local_msgs,
                        )
                        ov_streams.extend(built)
                    else:
                        msg = item
                        file_name = get_message_filename(msg)
                        caption = msg.caption or ""
                        if not is_video_file(file_name) and not file_name.lower().endswith(".zip"):
                            file_name = _ensure_video_ext_if_video_msg(msg, file_name)
                        decision, _ = _override_matches_imdb(file_name, caption, imdb_id, season, episode)
                        if decision != "match" or not is_video_file(file_name):
                            continue
                        file_size = _media_size(msg)
                        resolution = parse_video_resolution(f"{file_name} {caption}")
                        subs = await find_subtitles_for_video(
                            file_name, api_key=actual_key, cached_messages=ov_local_msgs
                        )
                        _append_direct_and_optional_hls_streams(
                            ov_streams, msg.chat.id, msg, file_name, file_size, resolution, type, actual_key, subs,
                            with_sort_keys=True,
                        )
                if ov_streams:
                    ov_streams.sort(
                        key=lambda s: (
                            s.get("_res_score", 0),
                            s.get("_group_size", s.get("_file_size", 0)),
                            -s.get("_part_idx", 0),
                        ),
                        reverse=True,
                    )
                    for s in ov_streams:
                        streams.append(_strip_internal_stream_keys(s))
                    return {"streams": streams, "cacheMaxAge": 0}

            meta = await get_metadata_from_cinemeta(type, imdb_id)
            movie_name = meta.get("name")
            if not movie_name and ov_matches:
                movie_name = (ov_matches[0].get("title") or "").strip()
            year = None
            if meta.get("year"):
                ym = _YEAR_ANY_RE.search(str(meta["year"]))
                if ym:
                    year = int(ym.group(1))
            if year is None and ov_matches and ov_matches[0].get("year"):
                year = ov_matches[0]["year"]

            if movie_name:
                if type == "series" and season is not None and episode is not None:
                    queries = matcher.make_series_search_queries(movie_name, season, episode)
                else:
                    queries = matcher.make_movie_search_queries(movie_name, year)

                queries_to_run = queries[:2]
                logger.info(f"Resolved IMDb {imdb_id} -> '{movie_name}'. Searching index ({len(queries_to_run)} queries)...")
                search_results_lists = []
                cooldown_wait = 0
                fatal_auth = False
                for q in queries_to_run:
                    try:
                        res = await tg_client_manager.search_messages(query=q, limit=100)
                        search_results_lists.append(res)
                    except Exception as se:
                        if _is_tg_cooldown_error(se):
                            cooldown_wait = max(cooldown_wait, getattr(se, "retry_after", _tg_cooldown_seconds()) or 1)
                            break
                        if _is_tg_fatal_error(se):
                            fatal_auth = True
                            break
                        search_results_lists.append(se)

                seen_messages = set()
                tg_results_flat = []
                for res_list in search_results_lists:
                    if isinstance(res_list, list):
                        for msg in res_list:
                            if msg and getattr(msg, "chat", None) and (msg.chat.id, msg.id) not in seen_messages:
                                seen_messages.add((msg.chat.id, msg.id))
                                tg_results_flat.append(msg)

                if not tg_results_flat:
                    if fatal_auth:
                        return _cooldown_response(300, {"streams": []}, detail="Telegram authentication error.")
                    wait_s = cooldown_wait or _tg_cooldown_seconds()
                    if wait_s > 0:
                        return _cooldown_response(wait_s, {"streams": []})

                grouped_results = group_tg_messages(tg_results_flat)
                valid_streams = []

                for item in grouped_results:
                    if isinstance(item, tuple):
                        base_name, parts = item
                        first_msg = parts[0]
                        caption = first_msg.caption or ""

                        decision, ov = _override_matches_imdb(base_name, caption, imdb_id, season, episode)
                        if decision == "reject":
                            continue
                        if decision == "match":
                            score = 100
                        else:
                            score = matcher.calculate_match_score(
                                filename=base_name,
                                caption=caption,
                                title=movie_name,
                                year=year,
                                season=season,
                                episode=episode,
                            )
                            if ov.get("title"):
                                score = max(
                                    score,
                                    matcher.calculate_match_score(
                                        filename=ov["title"],
                                        caption=caption,
                                        title=movie_name,
                                        year=ov.get("year") or year,
                                        season=season,
                                        episode=episode,
                                    ),
                                )
                        if score < matcher.score_threshold:
                            continue

                        if not base_name.lower().endswith(".zip") and not is_video_file(base_name):
                            updated = _ensure_video_ext_if_video_msg(first_msg, base_name)
                            if is_video_file(updated):
                                base_name = updated
                            else:
                                continue

                        resolution = parse_video_resolution(f"{base_name} {caption}")
                        built = await build_streams_for_split(
                            first_msg.chat.id,
                            parts,
                            base_name,
                            type,
                            actual_key,
                            res_label=resolution,
                            cached_messages=tg_results_flat,
                        )
                        for s in built:
                            # Keep ZIP entries filtered by title/episode match too
                            if base_name.lower().endswith(".zip"):
                                entry_fn = s["title"].split("\n", 1)[0]
                                entry_score = matcher.calculate_match_score(
                                    filename=entry_fn,
                                    caption="",
                                    title=movie_name,
                                    year=year,
                                    season=season,
                                    episode=episode,
                                )
                                if entry_score < matcher.score_threshold:
                                    continue
                            valid_streams.append(s)
                    else:
                        msg = item
                        file_name = get_message_filename(msg)
                        caption = msg.caption or ""

                        if not is_video_file(file_name) and not file_name.lower().endswith(".zip"):
                            file_name = _ensure_video_ext_if_video_msg(msg, file_name or movie_name)

                        decision, ov = _override_matches_imdb(file_name, caption, imdb_id, season, episode)
                        if decision == "reject":
                            continue
                        if decision == "match":
                            score = 100
                        else:
                            score = matcher.calculate_match_score(
                                filename=file_name,
                                caption=caption,
                                title=movie_name,
                                year=year,
                                season=season,
                                episode=episode,
                            )
                            if ov.get("title"):
                                score = max(
                                    score,
                                    matcher.calculate_match_score(
                                        filename=ov["title"],
                                        caption=caption,
                                        title=movie_name,
                                        year=ov.get("year") or year,
                                        season=season,
                                        episode=episode,
                                    ),
                                )
                        if score < matcher.score_threshold:
                            continue

                        file_size = _media_size(msg)
                        chat_id = msg.chat.id
                        resolution = parse_video_resolution(f"{file_name} {caption}")

                        is_zip = False
                        if file_name.lower().endswith(".zip"):
                            try:
                                entries = await list_zip_files(tg_client_manager.client, msg)
                                video_entries = [e for e in entries if is_video_file(e.filename)]
                                if video_entries:
                                    is_zip = True
                                    for entry in video_entries:
                                        entry_score = matcher.calculate_match_score(
                                            filename=entry.filename,
                                            caption="",
                                            title=movie_name,
                                            year=year,
                                            season=season,
                                            episode=episode,
                                        )
                                        if entry_score < matcher.score_threshold:
                                            continue
                                        entry_res = parse_video_resolution(entry.filename)
                                        entry_cb = get_container_badge(entry.filename)
                                        entry_csuf = f" · {entry_cb}" if entry_cb else ""
                                        entry_sz = int(getattr(entry, "file_size", 0) or 0)
                                        stream_url = (
                                            f"{Config.ADDON_URL}/stream/zip/{chat_id}/{msg.id}/"
                                            f"{urllib.parse.quote(entry.filename, safe='')}{stream_qs(actual_key, type)}"
                                        )
                                        subs = await find_subtitles_for_video(
                                            entry.filename, api_key=actual_key, cached_messages=tg_results_flat
                                        )
                                        valid_streams.append({
                                            "name": f"▶ TG ZIP Play{_res_tag(entry_res)}",
                                            "title": f"{entry.filename}\n💾 Stream ZIP entry{entry_csuf} | 📦 {format_size(entry_sz)}",
                                            "url": stream_url,
                                            "subtitles": subs,
                                            "behaviorHints": _behavior_hints(entry.filename, entry_sz),
                                            "_res_score": get_resolution_score(entry_res),
                                            "_file_size": entry_sz,
                                            "_group_size": entry_sz,
                                            "_part_idx": 0,
                                        })
                            except Exception as e:
                                logger.error(f"Error checking standalone ZIP for IMDB: {e}")

                        if not is_zip:
                            if not is_video_file(file_name):
                                continue
                            subs = await find_subtitles_for_video(
                                file_name, api_key=actual_key, cached_messages=tg_results_flat
                            )
                            _append_direct_and_optional_hls_streams(
                                valid_streams, chat_id, msg, file_name, file_size, resolution, type, actual_key, subs,
                                with_sort_keys=True,
                            )

                # Keep Full HLS / raw split first, then Multi-Audio HLS, then Part 1..N in strict numeric order
                valid_streams.sort(
                    key=lambda s: (
                        s.get("_res_score", 0),
                        s.get("_group_size", s.get("_file_size", 0)),
                        -s.get("_part_idx", 0),
                    ),
                    reverse=True,
                )
                for s in valid_streams:
                    streams.append(_strip_internal_stream_keys(s))

        except Exception as e:
            if _is_tg_cooldown_error(e):
                return _cooldown_response(getattr(e, "retry_after", _tg_cooldown_seconds()), {"streams": []})
            if _is_tg_fatal_error(e):
                return _cooldown_response(300, {"streams": []}, detail="Telegram authentication error.")
            logger.error(f"Cinemeta search/resolve failed: {e}")

    return {"streams": streams, "cacheMaxAge": 0}


@app.get("/subtitles/{type}/{id}.json")
@app.get("/subtitles/{type}/{id}/{extra}.json")
@app.get("/{api_key}/subtitles/{type}/{id}.json")
@app.get("/{api_key}/subtitles/{type}/{id}/{extra}.json")
async def subtitles_handler(type: str, id: str, request: Request, extra: str = None, api_key: str = ""):
    actual_key = api_key or request.query_params.get("api_key", "")
    if Config.API_KEY and not _keys_equal(actual_key, Config.API_KEY):
        raise HTTPException(status_code=403, detail="Unauthorized")
    if type not in ("movie", "series"):
        return {"subtitles": []}

    subtitles = []

    if id.startswith("tgfile_"):
        try:
            base_id, zip_entry = id.split("//", 1) if "//" in id else (id, "")
            chat_id, msg_ids_str, _ = parse_media_id(base_id)
            if zip_entry:
                subtitles = await find_subtitles_for_video(zip_entry, api_key=actual_key)
            else:
                messages = await fetch_messages_by_ids(chat_id, msg_ids_str)
                if messages:
                    video_fn = get_message_filename(messages[0])
                    if video_fn:
                        subtitles = await find_subtitles_for_video(video_fn, api_key=actual_key)
        except Exception as e:
            if _is_tg_cooldown_error(e):
                return _cooldown_response(getattr(e, "retry_after", _tg_cooldown_seconds()), {"subtitles": []})
            if _is_tg_fatal_error(e):
                return _cooldown_response(300, {"subtitles": []}, detail="Telegram authentication error.")
            logger.error(f"Failed to resolve subtitles for {id}: {e}")

    elif id.startswith("tt"):
        imdb_id, season, episode = _parse_imdb_request(id, type)
        if not imdb_id:
            return {"subtitles": []}

        try:
            video_filename = None
            if extra:
                decoded_extra = urllib.parse.unquote(extra).split("?", 1)[0]
                params = urllib.parse.parse_qs(decoded_extra)
                if "filename" in params:
                    video_filename = params["filename"][0][:300]

            if video_filename:
                subtitles = await find_subtitles_for_video(video_filename, api_key=actual_key)
            else:
                _, ov_local_msgs = _find_local_override_messages(imdb_id, type)
                for msg in ov_local_msgs:
                    fn = get_message_filename(msg)
                    if type == "series" and season is not None and episode is not None:
                        if not matches_episode(fn, season, episode):
                            continue
                    if is_video_file(fn):
                        video_filename = fn
                        break
                if video_filename:
                    subtitles = await find_subtitles_for_video(
                        video_filename, api_key=actual_key, cached_messages=ov_local_msgs
                    )
                else:
                    meta = await get_metadata_from_cinemeta(type, imdb_id)
                    movie_name = meta.get("name")
                    if movie_name:
                        tg_results = await tg_client_manager.search_messages(query=movie_name, limit=50)
                        for msg in tg_results:
                            fn = get_message_filename(msg)
                            if type == "series" and season is not None and episode is not None:
                                if not matches_episode(fn, season, episode):
                                    continue
                            video_filename = fn
                            break
                        if video_filename:
                            subtitles = await find_subtitles_for_video(
                                video_filename, api_key=actual_key, cached_messages=tg_results
                            )
        except Exception as e:
            if _is_tg_cooldown_error(e):
                return _cooldown_response(getattr(e, "retry_after", _tg_cooldown_seconds()), {"subtitles": []})
            if _is_tg_fatal_error(e):
                return _cooldown_response(300, {"subtitles": []}, detail="Telegram authentication error.")
            logger.error(f"Failed to resolve subtitles for IMDb ID {id}: {e}")

    return {"subtitles": subtitles, "cacheMaxAge": 0}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("addon:app", host="0.0.0.0", port=Config.PORT, reload=True, timeout_keep_alive=300)
