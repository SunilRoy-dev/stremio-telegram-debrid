import asyncio
import hashlib
import hmac
import json
import logging
import math
import os
import re
import time
import urllib.parse
import warnings
from contextlib import asynccontextmanager
from string import Template

# Pyrogram expects a current event loop at import time on Python 3.12+
with warnings.catch_warnings():
    warnings.simplefilter("ignore", DeprecationWarning)
    try:
        asyncio.get_event_loop()
    except RuntimeError:
        asyncio.set_event_loop(asyncio.new_event_loop())

import httpx
import markupsafe
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

import cache
import config_store
import gdrive
import hls
import metadata as meta_enricher
import streaming
import utils as _utils
import wizard
from catalog import (
    _coerce_int_opt,
    apply_cf_stream_mode,
    build_continue_metas,
    build_preview_url,
    build_show_groups,
    build_streams_for_split,
    coerce_to_message,
    epoch_to_iso,
    extract_hls_diagnostics,
    fetch_messages_by_ids,
    filter_and_sort_smart,
    find_subtitles_for_video,
    format_hls_plan_summary,
    genre_matches,
    get_cached_hls_plan,
    get_media_override,
    get_upload_tag,
    get_upload_tags_map,
    group_tg_messages,
    is_smart_filter,
    list_media_overrides_for_imdb,
    list_upload_tags_for_id,
    lookup_tag_in_map,
    merge_tag_and_override,
    msg_date_epoch,
    normalize_profile_safe,
    parse_catalog_extra,
    parse_media_id,
    playback_preset_hint,
    safe_https_url,
    stream_qs,
)
from config import Config
from metadata import CATALOG_GENRE_OPTIONS
from ratelimit import check_rate_limit
from search_utils import (
    VideoMatcher,
    _normalize_compact_apostrophes,
    get_resolution_score,
    normalize_text,
    parse_video_resolution,
)
from streaming import router as streaming_router
from tg_client import tg_client_manager
from utils import (
    IMDB_ID_RE,
    behavior_hints,
    clean_title_prefix,
    extract_series_binge_key,
    format_size,
    get_container_badge,
    get_message_filename,
    get_metadata_from_cinemeta,
    is_ascii_digits,
    is_subtitle_file,
    is_video_file,
    is_video_media,
    make_tg_binge_group,
    matches_episode,
    media_size,
    parse_season_episode,
    parse_split_info,
    res_tag,
    to_int_chat,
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
PLAYER_TEMPLATE_PATH = os.path.join(BASE_DIR, "templates", "player.html")
PAGE_SIZE = 100
ADDON_VERSION = "1.0.0"

_YEAR_ANY_RE = re.compile(r"(19\d{2}|20\d{2})")
_VALID_CATALOG_IDS = {"tg-movies", "tg-series", "tg-recent", "tg-continue-movie", "tg-continue-series", "gdrive-movies", "gdrive-series"}
_CHANNEL_CATALOG_ID_RE = re.compile(r"^tg-ch-(\d+)$")
_RAW_CHAT_ID_IN_LABEL_RE = re.compile(r"-?\d{6,}")
_MSG_IDS_PARAM_RE = re.compile(r"^\d+(?:,\d+)*$")
_CHAT_ID_PARAM_RE = re.compile(r"^-?\d{1,20}$|^@[A-Za-z0-9_]{3,64}$|^[A-Za-z0-9_]{3,64}$")
_SUB_EXTRA_SPLIT_RE = re.compile(r"/((?:filename|videoHash|videoSize)=.*)$")
_SEASON_TAG_RE = re.compile(r"(?<![a-z0-9])(?:s|season[.\-_ ]*)(\d{1,2})(?![a-z0-9])", re.IGNORECASE)
_PROFILE_PATH_RE = re.compile(
    r"^(?P<prefix>/[^/]+)?"
    r"/p/(?P<profile>[^/]+)"
    r"(?P<rest>/(?:manifest\.json|playlist\.m3u|nuvio-collections\.json|(?:catalog|meta|subtitles|preview)/.+|"
    r"stream/(?!file(?:/|$)|hls(?:/|$)|split(?:/|$)|zip(?:/|$)|subtitle(?:/|$)|gdrive(?:/|$)|gdrive-sub(?:/|$))[^/]+/.+))$"
)
_RESERVED_PATH_PREFIXES = frozenset({
    "/p", "/configure", "/health", "/status", "/stream", "/catalog", "/meta", "/subtitles", "/preview",
})
_M3U_STRIP_RE = re.compile(r'[\r\n\x00"]+')

_background_tasks = set()
_finalizer_task = None
_template_cache = {}
_alias_chat_cache = {}


class _ProfilePathMiddleware:
    """Pure ASGI middleware rewriting safe /p/{profile}/... prefixes before routing."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http":
            path = scope.get("path") or ""
            m = _PROFILE_PATH_RE.match(path) if "\x00" not in path else None
            if m:
                prefix = m.group("prefix") or ""
                raw_profile = m.group("profile") or ""
                rest = m.group("rest") or ""
                normalized = normalize_profile_safe(raw_profile)
                if (
                    raw_profile
                    and raw_profile == normalized
                    and prefix not in _RESERVED_PATH_PREFIXES
                    and prefix not in ("/.", "/..")
                    and "/../" not in rest
                    and not rest.endswith("/..")
                ):
                    scope = dict(scope)
                    scope["path"] = f"{prefix}{rest}"
                    raw_path = scope.get("raw_path")
                    if raw_path:
                        try:
                            raw_text = raw_path.decode("latin-1")
                            rm = _PROFILE_PATH_RE.match(raw_text)
                            if rm and rm.group("profile") == raw_profile:
                                r_prefix = rm.group("prefix") or ""
                                r_rest = rm.group("rest") or ""
                                scope["raw_path"] = f"{r_prefix}{r_rest}".encode("latin-1")
                        except Exception:
                            pass
                    state = dict(scope.get("state") or {})
                    state["profile"] = normalized
                    scope["state"] = state
        await self.app(scope, receive, send)


def _addon_url() -> str:
    from config import get_effective_addon_url
    return get_effective_addon_url()


def _load_template(path: str):
    try:
        st = os.stat(path)
    except OSError:
        return None
    cached = _template_cache.get(path)
    if cached and cached[0] == st.st_mtime_ns:
        return cached[1]
    try:
        with open(path, "r", encoding="utf-8") as f:
            tpl = Template(f.read())
        _template_cache[path] = (st.st_mtime_ns, tpl)
        return tpl
    except OSError:
        return None


def _js_safe_json(obj) -> str:
    return (
        json.dumps(obj)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )


def _keys_equal(provided: str, expected: str) -> bool:
    if not expected:
        return True
    if not provided:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


_CF_PROXY_STREAM_PREFIXES = (
    "/stream/file/",
    "/stream/split/",
    "/stream/zip/",
    "/stream/subtitle/",
    "/stream/hls/",
    "/stream/gdrive/",
    "/stream/gdrive-sub/",
)


def _is_cf_proxy_stream_path(path: str) -> bool:
    if not isinstance(path, str) or not path or not path.startswith("/") or path.startswith("//"):
        return False
    if "\\" in path or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in path):
        return False
    lower_raw = path.lower()
    if "%00" in lower_raw or "%5c" in lower_raw:
        return False
    if any(seg in (".", "..") for seg in path.split("/")):
        return False
    candidate = path
    for _ in range(3):
        decoded = urllib.parse.unquote(candidate)
        if "\\" in decoded or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in decoded):
            return False
        if any(seg in (".", "..") for seg in decoded.split("/")):
            return False
        if decoded == candidate:
            break
        candidate = decoded
    if not path.startswith(_CF_PROXY_STREAM_PREFIXES):
        return False
    raw_segs = path[1:].split("/")
    if len(raw_segs) < 5:
        return False
    root, kind, seg2, seg3, *rest = raw_segs
    if root != "stream" or not seg2 or not seg3 or not "/".join(rest):
        return False
    for seg in (root, kind, seg2, seg3):
        if seg in (".", ".."):
            return False
        seg_cur = seg
        for _ in range(3):
            seg_dec = urllib.parse.unquote(seg_cur)
            if (
                "/" in seg_dec
                or "\\" in seg_dec
                or seg_dec in (".", "..")
                or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in seg_dec)
            ):
                return False
            if seg_dec == seg_cur:
                break
            seg_cur = seg_dec
    return True


def _has_valid_cf_proxy_secret(request: Request) -> bool:
    """Validate X-CF-Proxy-Secret header against Config.CF_STREAM_SECRET (min 16 chars)."""
    if request is None:
        return False
    expected = str(getattr(Config, "CF_STREAM_SECRET", "") or "").strip()
    if len(expected) < 16:
        return False
    provided = request.headers.get("x-cf-proxy-secret", "")
    if not provided:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


def _meta_primary_provider_safe() -> str:
    return str(getattr(Config, "META_PROVIDER", "auto") or "auto").strip().lower()


def _meta_fallback_provider_safe() -> str:
    return str(getattr(Config, "META_FALLBACK_PROVIDER", "cinemeta") or "cinemeta").strip().lower()


def _tvdb_enabled_safe() -> bool:
    fn = getattr(meta_enricher, "tvdb_enabled", None)
    if callable(fn):
        try:
            return bool(fn())
        except Exception:
            return False
    return bool(getattr(Config, "ENABLE_TVDB", False)) and bool(str(getattr(Config, "TVDB_API_KEY", "") or "").strip())


def _is_tvdb_id(raw_id: str) -> bool:
    return bool(raw_id) and raw_id.lower().startswith("tvdb:")


def _parse_tvdb_request(raw_id: str, media_type: str) -> tuple:
    """Parse tvdb:ID[:EP|:S:EP] via metadata.parse_tvdb_id."""
    if media_type not in ("movie", "series") or not _is_tvdb_id(raw_id):
        return "", None, None
    fn = getattr(meta_enricher, "parse_tvdb_id", None)
    if not callable(fn):
        return "", None, None
    try:
        parsed = fn(raw_id)
    except Exception:
        return "", None, None
    if not parsed or len(parsed) < 3:
        return "", None, None
    return str(parsed[0] or "").strip(), parsed[1], parsed[2]


async def _call_get_tvdb_meta(tvdb_id: str, media_type: str = "series") -> dict:
    fn = getattr(meta_enricher, "get_tvdb_meta", None)
    if not callable(fn) or not tvdb_id:
        return {}
    try:
        res = fn(tvdb_id, media_type)
        if asyncio.iscoroutine(res):
            res = await res
    except Exception:
        return {}
    return res if isinstance(res, dict) else {}


async def _call_search_tvdb_title(query: str, media_type: str = "series", year=None) -> dict:
    fn = getattr(meta_enricher, "search_tvdb_title", None)
    if not callable(fn) or not query:
        return {}
    try:
        res = fn(query, media_type, year=year)
        if asyncio.iscoroutine(res):
            res = await res
    except Exception:
        return {}
    return res if isinstance(res, dict) else {}


def _is_tg_cooldown_error(exc: Exception) -> bool:
    return type(exc).__name__ == "TelegramCooldownError"


def _is_tg_fatal_error(exc: Exception) -> bool:
    return type(exc).__name__ == "TelegramFatalAuthError"


def _is_bandwidth_cap_error(exc: Exception) -> bool:
    name = type(exc).__name__.lower()
    return "bandwidth" in name and ("cap" in name or "limit" in name or "exceed" in name)


def _is_tg_circuit_error(exc: Exception) -> bool:
    return _is_tg_cooldown_error(exc) or _is_tg_fatal_error(exc) or _is_bandwidth_cap_error(exc)


def _request_profile(request: Request) -> str:
    if request is None:
        return ""
    state_profile = normalize_profile_safe(getattr(getattr(request, "state", None), "profile", ""))
    if state_profile:
        return state_profile
    return normalize_profile_safe(request.query_params.get("profile", ""))


def _is_anime_id(raw_id: str) -> bool:
    return bool(raw_id) and raw_id.lower().startswith(("kitsu:", "anilist:", "mal:"))


def _parse_anime_request(raw_id: str, media_type: str) -> tuple:
    """Parse kitsu:/anilist:/mal: IDs via metadata.parse_anime_id when available."""
    if media_type not in ("movie", "series") or not _is_anime_id(raw_id):
        return None, None, None, None
    fn = getattr(meta_enricher, "parse_anime_id", None)
    if not callable(fn):
        return None, None, None, None
    try:
        parsed = fn(raw_id)
    except Exception:
        return None, None, None, None
    if not parsed:
        return None, None, None, None
    provider = ext_id = season = episode = None
    if isinstance(parsed, dict):
        provider = parsed.get("provider")
        ext_id = parsed.get("id") or parsed.get("ext_id") or parsed.get("external_id")
        season = parsed.get("season")
        episode = parsed.get("episode")
    elif isinstance(parsed, (tuple, list)):
        if len(parsed) == 3:
            provider, ext_id, episode = parsed
        elif len(parsed) >= 4:
            provider, ext_id, season, episode = parsed[:4]
    if not provider or ext_id is None or str(ext_id).strip() == "":
        return None, None, None, None
    try:
        season_int = int(season) if season is not None and not isinstance(season, bool) else None
    except (TypeError, ValueError):
        season_int = None
    try:
        episode_int = int(episode) if episode is not None and not isinstance(episode, bool) else None
    except (TypeError, ValueError):
        episode_int = None
    return str(provider).strip().lower(), str(ext_id).strip(), season_int, episode_int


async def _call_get_anime_meta(provider: str, ext_id: str, media_type: str = "") -> dict:
    fn = getattr(meta_enricher, "get_anime_meta", None)
    if not callable(fn) or not provider or not ext_id:
        return {}
    try:
        res = fn(provider, ext_id)
    except TypeError:
        try:
            res = fn(provider, ext_id, media_type)
        except Exception:
            return {}
    except Exception:
        return {}
    if asyncio.iscoroutine(res):
        try:
            res = await res
        except Exception:
            return {}
    return res if isinstance(res, dict) else {}


def _call_override_list_for_anime(provider: str, ext_id: str, media_type: str = "") -> list:
    fn = getattr(cache, "override_list_for_anime", None)
    if not callable(fn) or not provider or not ext_id:
        return []
    raw_key = f"{provider}:{ext_id}"
    try:
        rows = fn(raw_key) or []
    except TypeError:
        try:
            rows = fn(provider, ext_id) or []
        except Exception:
            return []
    except Exception:
        return []
    out = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        rtype = str(row.get("media_type") or "").strip().lower()
        if media_type and rtype and rtype != media_type.lower():
            continue
        out.append(row)
    return out


def _score_match(
    matcher: VideoMatcher,
    filename: str,
    caption: str,
    title: str,
    year=None,
    season=None,
    episode=None,
    alt_titles=None,
    abs_episode=None,
) -> int:
    clean_alts = [str(t).strip() for t in (alt_titles or []) if str(t or "").strip()] or None
    if clean_alts is not None or abs_episode is not None:
        try:
            return matcher.calculate_match_score(
                filename,
                caption,
                title,
                year=year,
                season=season,
                episode=episode,
                alt_titles=clean_alts,
                abs_episode=abs_episode,
            )
        except TypeError:
            pass
    return matcher.calculate_match_score(
        filename,
        caption,
        title,
        year=year,
        season=season,
        episode=episode,
    )


def _parse_abs_episode_safe(file_name: str):
    fn = getattr(_utils, "parse_absolute_episode", None)
    if not callable(fn) or not file_name:
        return None
    try:
        val = fn(file_name)
        return int(val) if val is not None and not isinstance(val, bool) else None
    except (TypeError, ValueError):
        return None


def _resolve_override_target(ov: dict, season, episode) -> tuple:
    """Resolve optional episode remap via cache.resolve_override_episode -> (season, episode, abs_ep)."""
    target_season, target_episode, target_abs = season, episode, None
    fn = getattr(cache, "resolve_override_episode", None)
    if not callable(fn) or not ov or season is None or episode is None:
        return target_season, target_episode, target_abs
    try:
        res = fn(ov, season, episode)
    except Exception:
        return target_season, target_episode, target_abs
    if res is None:
        return target_season, target_episode, target_abs
    if isinstance(res, dict):
        if res.get("mapped") is False:
            return target_season, target_episode, target_abs
        rs = res.get("target_season", res.get("season"))
        re_ep = res.get("target_episode", res.get("episode"))
        ra = res.get("target_abs", res.get("abs_episode", res.get("abs")))
        if rs is None and re_ep is None and ra is None:
            return target_season, target_episode, target_abs
        return rs, re_ep, ra
    if isinstance(res, (tuple, list)):
        if len(res) == 2:
            if res[0] == "abs":
                return None, None, res[1]
            return res[0], res[1], None
        if len(res) >= 3:
            if res[0] is None and res[1] is None and res[2] is None:
                return target_season, target_episode, target_abs
            return res[0], res[1], res[2]
    return target_season, target_episode, target_abs


def _episode_matches_override(file_name: str, ov: dict, season, episode) -> bool:
    if season is None or episode is None:
        return True
    target_season, target_episode, target_abs = _resolve_override_target(ov, season, episode)
    if target_season == "abs" and target_episode is not None:
        target_abs = target_episode
        target_season = None
        target_episode = None
    if target_season is not None and target_episode is not None:
        try:
            if matches_episode(file_name, int(target_season), int(target_episode)):
                return True
        except (TypeError, ValueError):
            pass
    if target_abs is not None:
        try:
            target_abs_int = int(target_abs)
            file_abs = _parse_abs_episode_safe(file_name)
            if file_abs is not None and file_abs == target_abs_int:
                return True
        except (TypeError, ValueError):
            pass
    return False


def _safe_monthly_bandwidth() -> dict:
    fn = getattr(cache, "get_monthly_bandwidth", None)
    if not callable(fn):
        return {}
    try:
        raw = fn()
    except Exception:
        return {}
    if not isinstance(raw, dict):
        return {}
    safe = {}
    for k, v in raw.items():
        if k in ("month", "period", "unit", "status") and isinstance(v, str):
            safe[k] = v[:32]
        elif isinstance(v, bool):
            safe[k] = v
        elif isinstance(v, (int, float)) and math.isfinite(v):
            safe[k] = v
    return safe


def _safe_user_friendly_alert() -> dict:
    """Return a safe plain-English {level, title, message, action} alert dict."""
    fn = getattr(tg_client_manager, "user_friendly_status_message", None)
    if callable(fn):
        try:
            raw = fn()
            if isinstance(raw, dict):
                return {
                    "level": str(raw.get("level") or "info")[:20],
                    "title": str(raw.get("title") or "")[:120],
                    "message": str(raw.get("message") or raw.get("detail") or "")[:300],
                    "action": str(raw.get("action") or "")[:240],
                }
            if isinstance(raw, str) and raw.strip():
                return {
                    "level": "info",
                    "title": "Telegram status",
                    "message": raw.strip()[:300],
                    "action": "",
                }
        except Exception:
            pass
    tg = _tg_status_safe()
    wait_s = int(math.ceil(float(tg.get("flood_wait_remaining_s") or 0)))
    fatal = bool(tg.get("fatal_error"))
    configured = _is_configured()
    connected = bool(tg.get("running"))
    bw = _safe_monthly_bandwidth()
    if fatal:
        return {
            "level": "error",
            "title": "Telegram session expired",
            "message": "Your Telegram session is no longer valid and requests are paused.",
            "action": "Open /configure to sign in again or update your session string.",
        }
    if wait_s > 0:
        return {
            "level": "warning",
            "title": "Telegram rate limit active",
            "message": f"Telegram asked this addon to pause requests for about {wait_s} seconds.",
            "action": f"Wait {wait_s} seconds and retry playback.",
        }
    if bw.get("status") == "cap_exceeded" or bw.get("cap_reached") or bw.get("exceeded"):
        return {
            "level": "warning",
            "title": "Monthly bandwidth limit reached",
            "message": "This addon has reached its configured monthly streaming bandwidth limit.",
            "action": "Wait for the monthly reset or raise the limit in /configure.",
        }
    if not configured:
        return {
            "level": "info",
            "title": "Setup required",
            "message": "Telegram credentials have not been configured yet.",
            "action": "Open /configure to finish setup.",
        }
    if not connected:
        return {
            "level": "warning",
            "title": "Telegram disconnected",
            "message": "The addon is not currently connected to Telegram.",
            "action": "Check your Telegram credentials and status in /configure.",
        }
    return {
        "level": "ok",
        "title": "Connected",
        "message": "Telegram connection is healthy.",
        "action": "",
    }


def _find_local_up_next(chat_id, ordered: list, qs_api: str) -> tuple:
    """Resolve next episode preview URL strictly from local show_map and SQLite index (0 Telegram RPCs)."""
    if not ordered:
        return "", ""
    first_msg = ordered[0]
    first_fn = get_message_filename(first_msg)
    cur_se = parse_season_episode(first_fn)
    if cur_se == (None, None):
        return "", ""
    first_mid = int(getattr(first_msg, "id", 0) or 0)
    if first_mid <= 0:
        return "", ""
    chat_val = to_int_chat(chat_id)

    local_msgs = []
    seen = set()

    def _add_local(m):
        if m is None or getattr(m, "chat", None) is None or getattr(m, "id", None) is None:
            return
        k = (str(m.chat.id), int(m.id))
        if k not in seen:
            seen.add(k)
            local_msgs.append(m)

    for m in ordered:
        _add_local(m)

    show_meta_id = ""
    show_name = ""
    try:
        sm_id, sm_name = cache.show_map_get(chat_val, first_mid)
        show_meta_id = sm_id or ""
        show_name = sm_name or ""
    except Exception:
        pass

    if show_meta_id.startswith("tgshow_"):
        try:
            sm_chat, sm_ids_str, _ = parse_media_id(show_meta_id)
            sm_chat_val = to_int_chat(sm_chat)
            for s_id in sm_ids_str.split(","):
                if not is_ascii_digits(s_id.strip()):
                    continue
                mid_i = int(s_id.strip())
                try:
                    cm = cache.message_cache_get(sm_chat_val, mid_i)
                except Exception:
                    cm = None
                if cm is not None:
                    _add_local(cm)
        except Exception:
            pass

    q_title = show_name.strip()
    if not q_title:
        raw_pref = clean_title_prefix(first_fn) or ""
        q_title = re.sub(r"\s+", " ", raw_pref.replace(".", " ").replace("_", " ")).strip()
    if q_title and isinstance(chat_val, int):
        try:
            rows = cache.channel_query_messages([chat_val], q_title, limit=200) or []
            for row in rows:
                _add_local(coerce_to_message(row))
        except Exception:
            pass

    if len(local_msgs) <= 1:
        return "", ""
    shows = build_show_groups(local_msgs)
    target_show = None
    cur_mid_str = str(first_mid)
    for sh in shows:
        for ep in sh.get("episodes_list") or []:
            ep_ids = [x.strip() for x in (ep.get("msg_ids") or "").split(",") if x.strip()]
            if cur_mid_str in ep_ids:
                target_show = sh
                break
        if target_show is not None:
            break
    if not target_show:
        return "", ""
    eps = target_show.get("episodes_list") or []
    cur_idx = None
    for i, ep in enumerate(eps):
        ep_ids = [x.strip() for x in (ep.get("msg_ids") or "").split(",") if x.strip()]
        if cur_mid_str in ep_ids or (ep.get("season"), ep.get("episode")) == cur_se:
            cur_idx = i
            break
    if cur_idx is None or cur_idx + 1 >= len(eps):
        return "", ""
    next_ep = eps[cur_idx + 1]
    next_ids = str(next_ep.get("msg_ids") or "").strip()
    if not next_ids:
        return "", ""
    safe_chat = urllib.parse.quote(str(chat_id), safe="")
    safe_next = urllib.parse.quote(next_ids, safe=",")
    next_url = f"/preview/{safe_chat}/{safe_next}{qs_api}"
    next_label = f"Up Next: S{int(next_ep['season']):02d}E{int(next_ep['episode']):02d}"
    return next_url, next_label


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


def _map_channel_alias_to_numeric(raw_id):
    coerced = to_int_chat(raw_id)
    if isinstance(coerced, int):
        return coerced
    key = str(raw_id or "").strip().lower().lstrip("@")
    if not key:
        return raw_id
    if key in _alias_chat_cache:
        return _alias_chat_cache[key]
    for attr in ("_chat_id_map", "_resolved_alias_map", "_username_to_id"):
        mapping = getattr(tg_client_manager, attr, None)
        if isinstance(mapping, dict):
            for k, v in mapping.items():
                if str(k).strip().lower().lstrip("@") == key:
                    v_int = to_int_chat(v)
                    if isinstance(v_int, int):
                        _alias_chat_cache[key] = v_int
                        return v_int
    return raw_id


def _channel_display_list_safe() -> list:
    fn = getattr(tg_client_manager, "get_channel_display_list", None)
    if not callable(fn):
        return []
    try:
        raw = fn() or []
    except Exception:
        return []
    out = []
    unresolved_indices = []
    known_numeric = set()
    for i, entry in enumerate(raw, start=1):
        if not isinstance(entry, dict) or entry.get("id") is None:
            continue
        idx = int(entry.get("index") or i)
        label = str(entry.get("label") or f"Channel {idx}").strip()
        if not label or _RAW_CHAT_ID_IN_LABEL_RE.search(label):
            label = f"Channel {idx}"
        resolved_id = _map_channel_alias_to_numeric(entry["id"])
        if isinstance(resolved_id, int):
            known_numeric.add(resolved_id)
        else:
            unresolved_indices.append(len(out))
        out.append({"id": resolved_id, "index": idx, "label": label})

    # If exactly one @username entry is unresolved and one numeric ID is unmatched, pair them
    if len(unresolved_indices) == 1:
        pool = [to_int_chat(x) for x in _configured_chat_ids_safe()]
        unmatched = [x for x in pool if isinstance(x, int) and x not in known_numeric]
        if len(unmatched) == 1:
            u_idx = unresolved_indices[0]
            alias = str(out[u_idx]["id"]).strip().lower().lstrip("@")
            if alias:
                _alias_chat_cache[alias] = unmatched[0]
            out[u_idx]["id"] = unmatched[0]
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


async def _resolve_channel_target_async(target_chat_id):
    coerced = _map_channel_alias_to_numeric(target_chat_id)
    if isinstance(coerced, int):
        return coerced
    key = str(target_chat_id or "").strip().lower().lstrip("@")
    client = getattr(tg_client_manager, "client", None)
    if client is not None and callable(getattr(client, "get_chat", None)) and key:
        try:
            chat = await client.get_chat(target_chat_id)
            cid = getattr(chat, "id", None)
            if cid is not None:
                cid_int = to_int_chat(cid)
                if isinstance(cid_int, int):
                    _alias_chat_cache[key] = cid_int
                    return cid_int
        except Exception as e:
            if _is_tg_circuit_error(e):
                raise
            logger.debug(f"Could not resolve channel alias '{key}': {e}")
    return target_chat_id


def _flush_albums_safe() -> None:
    fn = getattr(tg_client_manager, "flush_pending_albums", None)
    if callable(fn):
        try:
            fn()
        except Exception:
            pass


def _batch_put_show_map(shows: list) -> None:
    if not shows:
        return
    many_fn = getattr(cache, "show_map_put_many", None)
    if callable(many_fn):
        rows = [
            (s["chat_id"], s["msg_ids_ints"], s["meta_id"], s["name"])
            for s in shows
            if s.get("msg_ids_ints")
        ]
        if rows:
            try:
                many_fn(rows)
                return
            except Exception as e:
                logger.debug(f"show_map_put_many failed, falling back: {e}")
    for s in shows:
        try:
            cache.show_map_put(s["chat_id"], s["msg_ids_ints"], s["meta_id"], s["name"])
        except Exception:
            pass


def _local_display_title(raw_name: str) -> tuple:
    tg_title, tg_year = meta_enricher.derive_title_year(raw_name)
    if tg_title and len(tg_title) >= 2:
        return tg_title, tg_year
    return raw_name, None


def _fast_search_budget(catalog_id: str, query: str, genre: str) -> float:
    if catalog_id == "tg-recent":
        return 0.0
    try:
        return max(0.0, float(getattr(Config, "FAST_SEARCH_BUDGET_S", 1.5)))
    except (TypeError, ValueError):
        return 1.5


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


def _cooldown_response(
    wait_s: int,
    extra_body: dict = None,
    detail: str = None,
    action: str = None,
    kind: str = "cooldown",
) -> JSONResponse:
    retry = max(1, int(wait_s or 1))
    alert = _safe_user_friendly_alert()
    if kind == "fatal":
        default_detail = (
            alert["message"]
            if alert.get("level") == "error" and alert.get("message")
            else "Your Telegram session is no longer valid and requests are paused."
        )
        default_action = alert.get("action") or "Open /configure to sign in again or update your session string."
    elif kind == "bandwidth":
        default_detail = "Monthly streaming bandwidth limit has been reached."
        default_action = "Wait for the monthly reset or raise the limit in /configure."
    else:
        default_detail = (
            alert["message"]
            if alert.get("level") in ("warn", "warning", "error") and alert.get("message")
            else f"Telegram cooldown active. Retry in {retry}s."
        )
        default_action = alert.get("action") or f"Wait {retry} seconds and retry playback."
    body = {
        "detail": detail or default_detail,
        "action": action or default_action,
    }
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
    if not IMDB_ID_RE.match(imdb_id):
        return None, None, None
    if len(parts) == 1:
        return imdb_id, None, None
    if len(parts) == 3 and is_ascii_digits(parts[1]) and is_ascii_digits(parts[2]):
        try:
            return imdb_id, int(parts[1]), int(parts[2])
        except ValueError:
            return None, None, None
    return None, None, None


def _strip_internal_stream_keys(stream_dict: dict) -> dict:
    for k in ("_res_score", "_file_size", "_group_size", "_part_idx", "_msg_date"):
        stream_dict.pop(k, None)
    return stream_dict


_PROFILE_MAX_QUALITY_CAPS = {
    "2160p": 2160,
    "4k": 2160,
    "1440p": 1440,
    "1080p": 1080,
    "720p": 720,
    "480p": 480,
}


def _profile_prefs_safe(profile: str = "") -> dict:
    clean_p = normalize_profile_safe(profile)
    if not clean_p:
        return {"profile": "", "max_quality": "", "sort_order": "best"}
    fn = getattr(cache, "get_profile_prefs", None)
    if callable(fn):
        try:
            res = fn(clean_p)
            if isinstance(res, dict):
                return {
                    "profile": clean_p,
                    "max_quality": str(res.get("max_quality") or "").strip().lower(),
                    "sort_order": str(res.get("sort_order") or "best").strip().lower(),
                }
        except Exception:
            pass
    return {"profile": clean_p, "max_quality": "", "sort_order": "best"}


def _msg_date_ts(msg) -> float:
    raw = getattr(msg, "date", None)
    if raw is None:
        return 0.0
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return float(raw) if raw > 0 else 0.0
    ts_fn = getattr(raw, "timestamp", None)
    if callable(ts_fn):
        try:
            val = float(ts_fn())
            return val if val > 0 else 0.0
        except Exception:
            return 0.0
    return 0.0


def _stream_res_height(stream_dict: dict) -> int:
    text = f"{stream_dict.get('name', '')} {stream_dict.get('title', '')}"
    res = (parse_video_resolution(text) or "").strip().lower()
    if res in ("4k", "2160p", "uhd"):
        return 2160
    if res == "1440p":
        return 1440
    if res == "1080p":
        return 1080
    if res == "720p":
        return 720
    if res == "576p":
        return 576
    if res == "480p":
        return 480
    if res == "360p":
        return 360
    return 0


def _stream_video_size(stream_dict: dict) -> int:
    bh = stream_dict.get("behaviorHints")
    if isinstance(bh, dict):
        try:
            v = int(bh.get("videoSize") or 0)
            return v if v > 0 else 0
        except (TypeError, ValueError):
            return 0
    return 0


def _finalize_streams(streams: list, profile: str = "") -> list:
    """Apply optional per-profile quality cap / sort order (with safe fallback) then CF stream mode."""
    items = list(streams or [])
    prefs = _profile_prefs_safe(profile)
    max_q = prefs.get("max_quality") or ""
    sort_order = prefs.get("sort_order") or "best"

    cap_h = _PROFILE_MAX_QUALITY_CAPS.get(max_q, 0)
    if cap_h > 0 and items:
        filtered = []
        for s in items:
            if not isinstance(s, dict):
                continue
            h = _stream_res_height(s)
            if h == 0 or h <= cap_h:
                filtered.append(s)
        if filtered:
            items = filtered

    if sort_order == "smallest" and len(items) > 1:
        items.sort(
            key=lambda s: (
                0 if _stream_video_size(s) > 0 else 1,
                _stream_video_size(s),
                -_stream_res_height(s),
            )
        )
    return apply_cf_stream_mode(items)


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
    hay_tokens = set()
    compact_tokens = set()
    for t in texts:
        if not t:
            continue
        hay_tokens.update(normalize_text(t).split())
        compact_tokens.update(_normalize_compact_apostrophes(t).split())
    if not hay_tokens and not compact_tokens:
        return False

    def _tok_ok(tok: str, token_set: set) -> bool:
        if tok in token_set:
            return True
        if len(tok) >= 4:
            return any(ht.startswith(tok) for ht in token_set)
        return False

    return all(_tok_ok(tok, hay_tokens) for tok in search_tokens) or all(
        _tok_ok(tok, compact_tokens) for tok in search_tokens
    )


def _extract_raw_extra(request: Request, fallback_extra: str, marker: str) -> str:
    """Recover the undecoded path segment before .json so %26/%3F/%2B survive Starlette routing."""
    raw_path = request.scope.get("raw_path")
    if raw_path:
        try:
            text = raw_path.decode("latin-1")
            idx = text.find(marker)
            if idx >= 0:
                seg = text[idx + len(marker):].split("?", 1)[0]
                if seg.endswith(".json"):
                    seg = seg[:-5]
                if seg:
                    return seg
        except Exception:
            pass
    return fallback_extra or ""


def _split_subtitles_id_and_extra(raw_id_and_extra: str) -> tuple:
    if not raw_id_and_extra:
        return "", None
    m = _SUB_EXTRA_SPLIT_RE.search(raw_id_and_extra)
    if m:
        return raw_id_and_extra[:m.start()], m.group(1)
    return raw_id_and_extra, None


def _parse_subtitle_filename(extra: str) -> str:
    if not extra:
        return ""
    raw = str(extra).split("?", 1)[0]
    for pair in raw.split("&"):
        if "=" not in pair:
            continue
        k_raw, v_raw = pair.split("=", 1)
        if urllib.parse.unquote(k_raw).strip().lower() == "filename":
            return urllib.parse.unquote(v_raw.replace("+", " "))[:300]
    return ""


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
        pending_bg = [t for t in list(_background_tasks) if not t.done()]
        for task in pending_bg:
            task.cancel()
        if pending_bg:
            try:
                await asyncio.wait_for(asyncio.gather(*pending_bg, return_exceptions=True), timeout=3.0)
            except Exception:
                pass
        close_sessions = getattr(hls, "close_all_sessions", None)
        if callable(close_sessions):
            try:
                await close_sessions()
            except Exception as e:
                logger.debug(f"HLS shutdown error: {e}")
        try:
            await gdrive.gdrive_client.close()
        except Exception as e:
            logger.debug(f"GDrive shutdown error: {e}")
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


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException):
    headers = dict(exc.headers or {})
    if exc.status_code == 503:
        headers.setdefault("Access-Control-Allow-Origin", "*")
        headers.setdefault("Access-Control-Expose-Headers", "Retry-After")
        alert = _safe_user_friendly_alert()
        raw_detail = exc.detail
        if isinstance(raw_detail, dict):
            body = dict(raw_detail)
            if not body.get("detail"):
                body["detail"] = alert.get("message") or alert.get("title") or "Service temporarily unavailable."
            if not body.get("action"):
                body["action"] = alert.get("action") or "Please wait a moment and try again."
        else:
            detail_str = str(raw_detail or "").strip()
            if "bandwidth" in detail_str.lower():
                body = {
                    "detail": detail_str,
                    "action": "Wait for the monthly reset or raise the limit in /configure.",
                }
            elif alert.get("level") in ("warn", "warning", "error") and alert.get("message"):
                body = {
                    "detail": alert["message"],
                    "action": alert.get("action") or "Please wait a moment and try again.",
                }
            else:
                body = {
                    "detail": detail_str or alert.get("message") or "Service temporarily unavailable.",
                    "action": alert.get("action") or "Please wait a moment and try again.",
                }
        return JSONResponse(body, status_code=503, headers=headers)
    return JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=headers)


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
    path = request.url.path
    if _is_cf_proxy_stream_path(path) and _has_valid_cf_proxy_secret(request):
        request.state.cf_proxy_authed = True
    # Only honor internal requests via per-process token or direct proxy-free loopback
    proxy_headers = getattr(
        streaming,
        "_PROXY_DISQUALIFYING_HEADERS",
        (
            "x-forwarded-for", "x-real-ip", "cf-connecting-ip", "cf-ray",
            "true-client-ip", "forwarded", "x-forwarded-proto", "x-forwarded-host",
        ),
    )
    is_loopback = request.client is not None and request.client.host in ("127.0.0.1", "::1")
    has_proxy_hdr = any(request.headers.get(h) for h in proxy_headers)
    tok = request.query_params.get("internal_token", "")
    if tok:
        tok_fn = getattr(streaming, "_is_valid_internal_token_request", None)
        if callable(tok_fn):
            is_internal = bool(tok_fn(request))
        else:
            from config import get_internal_request_token
            is_internal = (
                is_loopback
                and not getattr(request.state, "cf_proxy_authed", False)
                and not has_proxy_hdr
                and hmac.compare_digest(tok.encode("utf-8"), get_internal_request_token().encode("utf-8"))
            )
    else:
        is_internal = (
            request.query_params.get("internal") == "1"
            and is_loopback
            and not getattr(request.state, "cf_proxy_authed", False)
            and not has_proxy_hdr
        )
    request.state.is_internal = is_internal
    if Config.RATE_LIMIT_ENABLED and not is_internal:
        bucket = None
        if (
            "/stream/file/" in path
            or "/stream/split/" in path
            or "/stream/zip/" in path
            or "/stream/subtitle/" in path
            or "/stream/hls/" in path
            or "/stream/gdrive/" in path
            or "/stream/gdrive-sub/" in path
        ):
            bucket = "stream"
        elif (
            path == "/playlist.m3u"
            or path.endswith("/playlist.m3u")
            or path == "/nuvio-collections.json"
            or path.endswith("/nuvio-collections.json")
            or "/preview/" in path
            or (
                path.endswith(".json")
                and (
                    "/catalog/" in path
                    or "/meta/" in path
                    or "/subtitles/" in path
                    or "/stream/" in path
                )
            )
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
        if path.endswith((".m3u8", ".vtt")) or path.endswith(("/chapters.json", "/info.json")):
            response.headers.setdefault("Cache-Control", "no-cache")
            response.headers.setdefault("Access-Control-Allow-Origin", "*")
    if path.startswith("/configure") and "access-control-allow-origin" in response.headers:
        del response.headers["access-control-allow-origin"]
    if path.endswith(".json") and (
        path.endswith("/manifest.json")
        or "/catalog/" in path
        or "/meta/" in path
        or "/subtitles/" in path
        or "/stream/" in path
    ):
        response.headers.setdefault("Cache-Control", "no-store")
    return response


# Added last so Starlette LIFO middleware ordering runs path rewriting first (outermost).
app.add_middleware(_ProfilePathMiddleware)


def verify_api_key(request: Request):
    if Config.API_KEY:
        api_key = request.query_params.get("api_key", "") or request.path_params.get("api_key", "")
        if not _keys_equal(api_key, Config.API_KEY):
            raise HTTPException(status_code=403, detail="Unauthorized: Invalid API Key")


def get_manifest(profile: str = ""):
    base_url = _addon_url()
    clean_profile = normalize_profile_safe(profile)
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
            "name": "Continue Watching (Movies)",
            "extra": [{"name": "skip"}],
        },
        {
            "id": "tg-continue-series",
            "type": "series",
            "name": "Continue Watching (Series)",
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

    meta_prefixes = ["tgfile_", "tgshow_"]
    stream_prefixes = ["tgfile_", "tt"]
    sub_prefixes = ["tgfile_", "tt"]
    if gdrive.is_gdrive_enabled():
        catalogs.extend([
            {
                "id": "gdrive-movies",
                "type": "movie",
                "name": "Google Drive Movies (rclone)",
                "extra": [{"name": "search"}, {"name": "skip"}],
            },
            {
                "id": "gdrive-series",
                "type": "series",
                "name": "Google Drive Series (rclone)",
                "extra": [{"name": "search"}, {"name": "skip"}],
            },
        ])
        meta_prefixes.append("gdrive_")
        stream_prefixes.append("gdrive_")
        sub_prefixes.append("gdrive_")
    if bool(getattr(Config, "ENABLE_ANIME_KITSU", False)):
        anime_prefixes = ["kitsu:", "anilist:", "mal:"]
        stream_prefixes.extend(anime_prefixes)
        sub_prefixes.extend(anime_prefixes)
    if _tvdb_enabled_safe():
        stream_prefixes.append("tvdb:")
        sub_prefixes.append("tvdb:")

    manifest_id = (
        f"community.telegram.stremio.addon.p.{clean_profile}"
        if clean_profile
        else "community.telegram.stremio.addon"
    )
    manifest_name = (
        f"Telegram Addon by SunilRoy-dev ({clean_profile})"
        if clean_profile
        else "Telegram Addon by SunilRoy-dev"
    )
    manifest = {
        "id": manifest_id,
        "version": ADDON_VERSION,
        "name": manifest_name,
        "description": (
            "Personal Telegram & self-hosted rclone Google Drive streaming proxy with catalogs, TMDB posters, "
            "genre rows, Continue Watching and split-file stitching. For educational & personal testing only."
        ),
        "logo": "https://upload.wikimedia.org/wikipedia/commons/8/82/Telegram_logo.svg",
        "resources": [
            {"name": "catalog", "types": ["movie", "series"]},
            {"name": "meta", "types": ["movie", "series"], "idPrefixes": meta_prefixes},
            {"name": "stream", "types": ["movie", "series"], "idPrefixes": stream_prefixes},
            {"name": "subtitles", "types": ["movie", "series"], "idPrefixes": sub_prefixes},
        ],
        "types": ["movie", "series"],
        "catalogs": catalogs,
        "behaviorHints": {
            "configurable": True,
            "configurationRequired": False,
        },
    }
    if base_url:
        manifest["background"] = f"{base_url}/stremio_telegram_banner.png"
    return manifest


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
        "telegram_alert": _safe_user_friendly_alert(),
        "bandwidth": _safe_monthly_bandwidth(),
        "gdrive": gdrive.gdrive_client.get_status(),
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
        "gdrive": gdrive.gdrive_client.get_status(),
        "hls_available": hls.is_available(),
        "ffmpeg_available": bool(hls_stats.get("ffmpeg_available", hls.is_available())),
        "rate_limit_enabled": bool(Config.RATE_LIMIT_ENABLED),
        "fts_enabled": bool(safe_cache.get("fts_enabled", False)),
        "overrides_count": int(safe_cache.get("overrides_count", 0) or 0),
        "telegram": telegram_info,
        "telegram_alert": _safe_user_friendly_alert(),
        "bandwidth": _safe_monthly_bandwidth(),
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
    api_key = request.query_params.get("api_key", "") if Config.API_KEY else ""
    base_url = _addon_url()
    if api_key:
        manifest_url = f"{base_url}/{urllib.parse.quote(api_key, safe='')}/manifest.json"
    else:
        manifest_url = f"{base_url}/manifest.json"

    web_stremio_url = f"https://web.stremio.com/#/addons?addon={urllib.parse.quote(manifest_url, safe='')}"

    api_key_section = ""
    if Config.API_KEY:
        escaped_api_key = markupsafe.escape(api_key)
        api_key_section = f"""
        <div class="url-section" style="margin-bottom: 16px;">
            <label class="section-title" for="apiKeyInput">Enter API Key</label>
            <div class="input-group">
                <input class="url-box" id="apiKeyInput" type="password" autocomplete="off" spellcheck="false" aria-label="Addon API key" placeholder="Enter your API Key..." value="{escaped_api_key}">
                <button class="copy-btn" type="button" id="toggleApiKeyBtn" aria-label="Show or hide API key">Show</button>
            </div>
        </div>
        """

    wizard_nav_html = (
        '<a href="/configure" class="btn-config">⚙️ Configure</a>'
        if not getattr(Config, "DISABLE_WIZARD", False)
        else ""
    )

    tpl = _load_template(LANDING_TEMPLATE_PATH)
    if tpl is None:
        return HTMLResponse("<h1>Telegram Addon</h1>", status_code=200)

    addon_url_js = _js_safe_json(base_url)
    html = tpl.safe_substitute(
        api_key_section=api_key_section,
        wizard_nav_html=wizard_nav_html,
        escaped_manifest_url=markupsafe.escape(manifest_url),
        escaped_stremio_url=markupsafe.escape(manifest_url.replace("http://", "").replace("https://", "")),
        escaped_web_stremio_url=markupsafe.escape(web_stremio_url),
        addon_url_js=addon_url_js,
    )
    return HTMLResponse(
        content=html,
        headers={
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "no-store",
        },
    )


@app.api_route("/manifest.json", methods=["GET", "HEAD"])
@app.api_route("/{api_key}/manifest.json", methods=["GET", "HEAD"])
async def manifest_endpoint(request: Request, api_key: str = ""):
    actual_key = api_key or request.query_params.get("api_key", "")
    if Config.API_KEY and not _keys_equal(actual_key, Config.API_KEY):
        return JSONResponse({"detail": "Unauthorized: Invalid API Key"}, status_code=403)
    return get_manifest(profile=_request_profile(request))


def _sanitize_m3u_field(val: str, max_len: int = 200) -> str:
    if not val:
        return ""
    cleaned = _M3U_STRIP_RE.sub(" ", str(val))
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:max_len]


def _pick_first_tag(tags_map: dict, msgs: list) -> dict:
    for m in msgs:
        chat = getattr(m, "chat", None)
        mid = getattr(m, "id", None)
        if chat is None or mid is None:
            continue
        t = lookup_tag_in_map(tags_map, chat.id, mid)
        if t:
            return t
    return {}


@app.get("/playlist.m3u", dependencies=[Depends(verify_api_key)])
@app.get("/{api_key}/playlist.m3u", dependencies=[Depends(verify_api_key)])
async def playlist_m3u(request: Request, api_key: str = ""):
    """Read-only M3U playlist export built purely from local SQLite metadata (0 Telegram RPCs)."""
    actual_key = api_key or request.query_params.get("api_key", "")
    profile = _request_profile(request)
    base_url = _addon_url() or str(request.base_url).rstrip("/")
    base_url = re.sub(r"[\r\n\x00]+", "", base_url)

    _flush_albums_safe()
    recent_fn = getattr(cache, "channel_recent_messages", None) or getattr(cache, "channel_get_recent", None)
    raw_rows = []
    if callable(recent_fn):
        try:
            raw_rows = recent_fn(limit=500, offset=0) or []
        except TypeError:
            try:
                raw_rows = recent_fn(500) or []
            except Exception:
                raw_rows = []
        except Exception:
            raw_rows = []

    video_msgs = []
    for row in raw_rows:
        msg = coerce_to_message(row)
        if msg is None or getattr(msg, "chat", None) is None or getattr(msg, "id", None) is None:
            continue
        fn = get_message_filename(msg)
        if is_video_media(msg, fn):
            video_msgs.append(msg)

    grouped = group_tg_messages(video_msgs)
    tags_map = get_upload_tags_map()
    hls_ready = bool(hls.is_available())

    entries = []
    for item in grouped:
        if isinstance(item, tuple):
            base_name, parts = item
            if not parts:
                continue
            first_msg = parts[0]
            if not is_video_media(first_msg, base_name):
                continue
            raw_name = base_name
            cap = getattr(first_msg, "caption", None) or ""
            tag = _pick_first_tag(tags_map, parts)
            sort_date = max(msg_date_epoch(p) for p in parts)
            sort_id = max(int(getattr(p, "id", 0) or 0) for p in parts)
            ids = ",".join(str(p.id) for p in parts)
            raw_chat_id = str(first_msg.chat.id)
            part2_id = parts[1].id if len(parts) >= 2 else None
            safe_chat = urllib.parse.quote(raw_chat_id, safe="")
            safe_ids = urllib.parse.quote(ids, safe=",")
            is_split = True
        else:
            msg = item
            raw_name = get_message_filename(msg) or f"video_{msg.id}.mp4"
            if not is_video_media(msg, get_message_filename(msg)):
                continue
            cap = getattr(msg, "caption", None) or ""
            tag = lookup_tag_in_map(tags_map, msg.chat.id, msg.id) or {}
            sort_date = msg_date_epoch(msg)
            sort_id = int(getattr(msg, "id", 0) or 0)
            raw_chat_id = str(msg.chat.id)
            part2_id = None
            safe_chat = urllib.parse.quote(raw_chat_id, safe="")
            safe_ids = str(msg.id)
            is_split = False

        ov = get_media_override(f"{raw_name} {cap}") or get_media_override(raw_name)
        eff = merge_tag_and_override(tag, ov)
        eff_type = str(eff.get("media_type") or "").strip().lower()
        tag_s = _coerce_int_opt(tag.get("season"))
        tag_e = _coerce_int_opt(tag.get("episode"))
        parsed_s, parsed_e = parse_season_episode(raw_name)
        if eff_type == "movie":
            media_type = "movie"
        elif eff_type == "series" or (tag_s is not None and tag_e is not None) or parsed_s is not None:
            media_type = "series"
        else:
            media_type = "movie"

        group_title = "Series" if media_type == "series" else "Movies"
        eff_title = (eff.get("title") or "").strip()
        if eff_title:
            disp_title = eff_title
        else:
            guess_title, _ = _local_display_title(raw_name)
            disp_title = guess_title or raw_name
        if media_type == "series":
            s_num = tag_s if tag_s is not None else parsed_s
            e_num = tag_e if tag_e is not None else parsed_e
            if s_num is not None and e_num is not None:
                ep_code = f"S{s_num:02d}E{e_num:02d}"
                if ep_code.lower() not in disp_title.lower():
                    disp_title = f"{disp_title} {ep_code}"
        eff_year = _coerce_int_opt(eff.get("year"))
        if eff_year is not None and str(eff_year) not in disp_title:
            disp_title = f"{disp_title} ({eff_year})"

        qs = stream_qs(actual_key, media_type, profile=profile)
        if is_split:
            is_raw_bin = bool(re.search(r"\.\d{3,4}$", raw_name))
            cached_probe = (
                cache.cache_get("split_probe", f"{raw_chat_id}:{part2_id}")
                if (not is_raw_bin and part2_id is not None)
                else None
            )
            can_hls = (
                hls_ready
                and not is_raw_bin
                and isinstance(cached_probe, dict)
                and bool(cached_probe.get("is_container"))
            )
            if can_hls:
                stream_url = f"{base_url}/stream/hls/{safe_chat}/{safe_ids}/playlist.m3u8{qs}"
            else:
                stream_url = f"{base_url}/stream/split/{safe_chat}/{safe_ids}/{urllib.parse.quote(raw_name, safe='')}{qs}"
        else:
            stream_url = f"{base_url}/stream/file/{safe_chat}/{safe_ids}/{urllib.parse.quote(raw_name, safe='')}{qs}"

        if str(getattr(Config, "CF_STREAM_MODE", "off") or "off").strip().lower() == "cloudflare":
            from catalog import sign_cf_stream_url
            signed_m3u_url = sign_cf_stream_url(stream_url)
            if signed_m3u_url:
                stream_url = signed_m3u_url

        safe_title = _sanitize_m3u_field(disp_title) or f"Video {safe_ids}"
        safe_group = _sanitize_m3u_field(group_title, max_len=64) or "Movies"
        safe_url = re.sub(r"[\r\n\x00]+", "", stream_url)
        entries.append((sort_date, sort_id, safe_title, safe_group, safe_url))

    gd_entries = []
    if gdrive.is_gdrive_enabled():
        try:
            gd_videos = await gdrive.gdrive_client.get_videos()
            gd_qs = f"?api_key={urllib.parse.quote(actual_key, safe='')}" if actual_key else ""
            cf_only = str(getattr(Config, "CF_STREAM_MODE", "off") or "off").strip().lower() == "cloudflare"
            from catalog import sign_cf_stream_url
            for v in gd_videos[:200]:
                v_url = f"{base_url}/stream/gdrive/rclone/{v['id']}/{urllib.parse.quote(v['name'], safe='')}{gd_qs}"
                if cf_only:
                    signed_v = sign_cf_stream_url(v_url)
                    if signed_v:
                        v_url = signed_v
                v_title = _sanitize_m3u_field(v.get("title") or v["name"]) or v["id"]
                v_group = "GDrive Series" if v.get("media_type") == "series" else "GDrive Movies"
                gd_entries.append((0, 0, v_title, v_group, re.sub(r"[\r\n\x00]+", "", v_url)))
        except Exception:
            pass

    entries.sort(key=lambda e: (e[0], e[1]), reverse=True)
    max_playlist = 500
    if gd_entries and len(entries) + len(gd_entries) > max_playlist:
        gd_cap = min(len(gd_entries), 200)
        tg_cap = max(0, max_playlist - gd_cap)
        selected_entries = entries[:tg_cap] + gd_entries[:gd_cap]
    else:
        selected_entries = (entries + gd_entries)[:max_playlist]
    lines = ["#EXTM3U"]
    for _, _, safe_title, safe_group, safe_url in selected_entries:
        lines.append(f'#EXTINF:-1 tvg-name="{safe_title}" group-title="{safe_group}",{safe_title}')
        lines.append(safe_url)

    return Response(
        content="\n".join(lines) + "\n",
        media_type="audio/x-mpegurl; charset=utf-8",
        headers={
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Disposition": 'inline; filename="playlist.m3u"',
        },
    )


def _build_nuvio_collections(profile: str = "") -> list:
    """Build a compact Nuvio-compatible Collections JSON array referencing enabled manifest catalogs."""
    clean_p = normalize_profile_safe(profile)
    manifest = get_manifest(profile=clean_p)
    addon_id = str(manifest.get("id") or "community.telegram.stremio.addon")
    catalogs = manifest.get("catalogs") if isinstance(manifest.get("catalogs"), list) else []

    movies_src = []
    series_src = []
    channels_src = []
    gdrive_src = []
    for cat in catalogs:
        if not isinstance(cat, dict):
            continue
        cid = str(cat.get("id") or "").strip()
        ctype = str(cat.get("type") or "").strip()
        if not cid or ctype not in ("movie", "series"):
            continue
        src = {"addonId": addon_id, "catalogId": cid, "type": ctype}
        if cid in ("tg-movies", "tg-recent", "tg-continue-movie"):
            movies_src.append(src)
        elif cid in ("tg-series", "tg-continue-series"):
            series_src.append(src)
        elif cid.startswith("tg-ch-"):
            channels_src.append(src)
        elif cid.startswith("gdrive-"):
            gdrive_src.append(src)

    folders = []
    if movies_src:
        folders.append({
            "id": "tg-folder-movies",
            "title": "Movies",
            "hideTitle": False,
            "tileShape": "POSTER",
            "catalogSources": movies_src,
        })
    if series_src:
        folders.append({
            "id": "tg-folder-series",
            "title": "Series",
            "hideTitle": False,
            "tileShape": "POSTER",
            "catalogSources": series_src,
        })
    if channels_src:
        folders.append({
            "id": "tg-folder-channels",
            "title": "Channels",
            "hideTitle": False,
            "tileShape": "LANDSCAPE",
            "catalogSources": channels_src,
        })
    if gdrive_src:
        folders.append({
            "id": "tg-folder-gdrive",
            "title": "Google Drive",
            "hideTitle": False,
            "tileShape": "POSTER",
            "catalogSources": gdrive_src,
        })

    col_id = f"tg-library-{clean_p}" if clean_p else "tg-library"
    col_title = f"Telegram Library ({clean_p})" if clean_p else "Telegram Library"
    return [{
        "id": col_id,
        "title": col_title,
        "pinToTop": False,
        "viewMode": "TABBED_GRID",
        "showAllTab": False,
        "focusGlowEnabled": True,
        "folders": folders,
    }]


@app.get("/nuvio-collections.json", dependencies=[Depends(verify_api_key)])
@app.get("/{api_key}/nuvio-collections.json", dependencies=[Depends(verify_api_key)])
async def nuvio_collections_json(request: Request, api_key: str = ""):
    """Compact Nuvio Collections JSON export built from enabled manifest catalogs (0 Telegram RPCs)."""
    profile = _request_profile(request)
    payload = _build_nuvio_collections(profile=profile)
    body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    return Response(
        content=body,
        media_type="application/json; charset=utf-8",
        headers={
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Disposition": 'inline; filename="nuvio-collections.json"',
        },
    )


@app.get("/stremio_telegram_logo.png")
async def get_logo():
    path = os.path.join(BASE_DIR, "stremio_telegram_logo.png")
    return FileResponse(path, headers={"Cache-Control": "public, max-age=86400"}) if os.path.exists(path) else Response(status_code=404)


@app.get("/stremio_telegram_banner.png")
async def get_banner():
    path = os.path.join(BASE_DIR, "stremio_telegram_banner.png")
    return FileResponse(path, headers={"Cache-Control": "public, max-age=86400"}) if os.path.exists(path) else Response(status_code=404)


@app.get("/preview/gdrive/{file_id}", response_class=HTMLResponse)
@app.get("/{api_key}/preview/gdrive/{file_id}", response_class=HTMLResponse)
async def preview_gdrive_player(file_id: str, request: Request, api_key: str = ""):
    actual_key = api_key or request.query_params.get("api_key", "")
    if Config.API_KEY and not _keys_equal(actual_key, Config.API_KEY):
        raise HTTPException(status_code=403, detail="Unauthorized: Invalid API Key")
    if not gdrive.is_gdrive_enabled():
        raise HTTPException(status_code=404, detail="Google Drive rclone is not enabled")
    entry = await gdrive.gdrive_client.get_file_by_id(file_id)
    if not entry or entry.get("kind") != "video":
        raise HTTPException(status_code=404, detail="Google Drive file not found")
    tpl = _load_template(PLAYER_TEMPLATE_PATH)
    if tpl is None:
        raise HTTPException(status_code=500, detail="Player template unavailable")
    profile = _request_profile(request)
    qs_api = stream_qs(actual_key, profile=profile)
    safe_fn = urllib.parse.quote(entry["name"], safe="")
    direct_url = f"/stream/gdrive/rclone/{entry['id']}/{safe_fn}{qs_api}"
    subs = await gdrive.gdrive_client.find_subtitles_for_video(entry)
    sub_items = [
        {
            "label": f"{(s.get('lang') or 'und').upper()} ({s['name']})",
            "lang": s.get("lang") or "und",
            "url": f"/stream/gdrive-sub/rclone/{s['id']}/{urllib.parse.quote(s['name'], safe='')}{qs_api}",
        }
        for s in subs
    ]
    base_url = _addon_url()
    raw_copy_url = f"{base_url}{direct_url}" if base_url else direct_url
    if raw_copy_url and str(getattr(Config, "CF_STREAM_MODE", "off") or "off").strip().lower() == "cloudflare":
        from catalog import is_cf_stream_enabled, sign_cf_stream_url
        if is_cf_stream_enabled():
            signed_copy = sign_cf_stream_url(raw_copy_url)
            copy_url = signed_copy or raw_copy_url
        else:
            copy_url = raw_copy_url
    else:
        copy_url = raw_copy_url
    badges_list = [("badge", "GDrive")]
    if entry.get("resolution") and entry["resolution"] != "Unknown":
        badges_list.append(("badge", entry["resolution"]))
    if entry.get("ext"):
        badges_list.append(("badge", entry["ext"]))
    if entry.get("size_str"):
        badges_list.append(("badge", entry["size_str"]))
    badges_html = "".join(
        f'<span class="{cls}">{markupsafe.escape(lbl)}</span>' for cls, lbl in badges_list
    )
    player_cfg = {
        "title": entry.get("title") or entry["name"],
        "hlsAvailable": False,
        "hlsSupported": False,
        "hlsMasterUrl": "",
        "hlsPlaylistUrl": "",
        "infoUrl": "",
        "chaptersUrl": "",
        "streamCopyUrl": copy_url,
        "stremioUrl": f"stremio:///detail/{entry.get('media_type', 'movie')}/{entry['id']}",
        "directUrls": [{"label": "Google Drive Stream", "url": direct_url}],
        "companionSubtitles": sub_items,
        "audioTracks": [],
        "chapters": [],
        "resolution": entry.get("resolution") or "",
        "sizeLabel": entry.get("size_str") or "",
        "resumeKey": f"preview:gdrive:{entry['id']}",
        "upNextUrl": "",
        "upNextLabel": "",
    }
    direct_links_html = f'<a class="btn" href="{markupsafe.escape(direct_url)}">Direct Stream ({markupsafe.escape(entry.get("size_str") or "GDrive")})</a>'
    html = tpl.safe_substitute(
        escaped_title=markupsafe.escape(entry.get("title") or entry["name"]),
        escaped_subtitle=markupsafe.escape(entry["name"]),
        badges_html=badges_html,
        warning_hidden="hidden",
        warning_html="",
        escaped_up_next_url="#",
        up_next_hidden="hidden",
        escaped_up_next_label="Up Next",
        direct_links_html=direct_links_html,
        config_json=_js_safe_json(player_cfg),
    )
    return HTMLResponse(
        content=html,
        headers={
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
            "Cache-Control": "no-store",
            "X-Robots-Tag": "noindex, nofollow",
        },
    )


@app.get("/preview/{chat_id}/{message_ids}", response_class=HTMLResponse)
@app.get("/{api_key}/preview/{chat_id}/{message_ids}", response_class=HTMLResponse)
async def preview_player(chat_id: str, message_ids: str, request: Request, api_key: str = ""):
    actual_key = api_key or request.query_params.get("api_key", "")
    if Config.API_KEY and not _keys_equal(actual_key, Config.API_KEY):
        raise HTTPException(status_code=403, detail="Unauthorized: Invalid API Key")
    if not _CHAT_ID_PARAM_RE.match(chat_id) or not _MSG_IDS_PARAM_RE.match(message_ids):
        raise HTTPException(status_code=400, detail="Invalid preview parameters")

    profile = _request_profile(request)
    tpl = _load_template(PLAYER_TEMPLATE_PATH)
    if tpl is None:
        raise HTTPException(status_code=500, detail="Player template unavailable")

    messages = []
    try:
        messages = await fetch_messages_by_ids(chat_id, message_ids)
    except Exception as e:
        if _is_tg_cooldown_error(e):
            return _cooldown_response(getattr(e, "retry_after", _tg_cooldown_seconds()))
        if _is_tg_fatal_error(e):
            return _cooldown_response(300, kind="fatal")
        if _is_bandwidth_cap_error(e):
            return _cooldown_response(getattr(e, "retry_after", 3600), kind="bandwidth")
        logger.debug(f"Preview fetch failed for {chat_id}/{message_ids}: {e}")

    ordered = _order_messages_if_split(messages) if messages else []
    first_fn = get_message_filename(ordered[0]) if ordered else f"Telegram Media ({message_ids})"
    if len(ordered) > 1:
        base_name, _ = parse_split_info(first_fn)
        display_title = base_name or first_fn
    else:
        display_title = first_fn
    total_size = sum(media_size(m) for m in ordered)
    resolution = parse_video_resolution(f"{display_title} {(ordered[0].caption if ordered else '') or ''}")

    hls_plan = get_cached_hls_plan(chat_id, message_ids)
    diag = extract_hls_diagnostics(hls_plan)
    hls_avail = bool(hls.is_available())
    qs_api = stream_qs(actual_key, profile=profile)
    safe_chat = urllib.parse.quote(str(chat_id), safe="")
    safe_ids = urllib.parse.quote(str(message_ids), safe=",")

    hls_master_url = f"/stream/hls/{safe_chat}/{safe_ids}/master.m3u8{qs_api}" if hls_avail else ""
    hls_playlist_url = f"/stream/hls/{safe_chat}/{safe_ids}/playlist.m3u8{qs_api}" if hls_avail else ""
    info_url = f"/stream/hls/{safe_chat}/{safe_ids}/info.json{qs_api}" if hls_avail else ""
    chapters_url = f"/stream/hls/{safe_chat}/{safe_ids}/chapters.json{qs_api}" if hls_avail else ""
    up_next_url, up_next_label = _find_local_up_next(chat_id, ordered, qs_api)

    direct_urls = []
    if len(ordered) > 1:
        split_url = f"/stream/split/{safe_chat}/{safe_ids}/{urllib.parse.quote(display_title, safe='')}{qs_api}"
        direct_urls.append({"label": f"Combined Split ({len(ordered)} parts)", "url": split_url})
        for idx, m in enumerate(ordered, start=1):
            pfn = get_message_filename(m) or f"part-{idx}"
            direct_urls.append({
                "label": f"Part {idx} ({format_size(media_size(m))})",
                "url": f"/stream/file/{safe_chat}/{m.id}/{urllib.parse.quote(pfn, safe='')}{qs_api}",
            })
    elif ordered:
        m = ordered[0]
        pfn = get_message_filename(m) or display_title
        direct_urls.append({
            "label": f"Direct Stream ({format_size(media_size(m))})",
            "url": f"/stream/file/{safe_chat}/{m.id}/{urllib.parse.quote(pfn, safe='')}{qs_api}",
        })

    base_url = _addon_url()
    stremio_meta_id = f"tgfile_split_{chat_id}_{message_ids}" if len(ordered) > 1 else f"tgfile_{chat_id}_{message_ids}"
    ps_p, pe_p = parse_season_episode(display_title)
    stremio_kind = "series" if (ps_p is not None and pe_p is not None) else "movie"
    stremio_url = f"stremio:///detail/{stremio_kind}/{urllib.parse.quote(stremio_meta_id, safe='')}"
    raw_copy_url = f"{base_url}{hls_master_url or hls_playlist_url or (direct_urls[0]['url'] if direct_urls else '')}" if base_url else ""
    if raw_copy_url and str(getattr(Config, "CF_STREAM_MODE", "off") or "off").strip().lower() == "cloudflare":
        from catalog import sign_cf_stream_url
        signed_copy = sign_cf_stream_url(raw_copy_url)
        copy_url = signed_copy or raw_copy_url
    else:
        copy_url = raw_copy_url

    badges_list = []
    if diag["vcodec"]:
        badges_list.append(("badge", diag["vcodec"].upper()))
    if diag["hdr"]:
        badges_list.append(("badge ok", diag["hdr"]))
    if diag["acodec"]:
        badges_list.append(("badge", diag["acodec"].upper()))
    if resolution and resolution != "Unknown":
        badges_list.append(("badge", resolution))
    if total_size > 0:
        badges_list.append(("badge", format_size(total_size)))
    if len(ordered) > 1:
        badges_list.append(("badge", f"{len(ordered)} parts"))
    if not diag["hls_supported"]:
        badges_list.append(("badge warn", "Direct Recommended"))
    badges_html = "".join(
        f'<span class="{cls}">{markupsafe.escape(txt)}</span>' for cls, txt in badges_list
    )

    direct_links_html = "".join(
        f'<a class="btn" href="{markupsafe.escape(item["url"])}">{markupsafe.escape(item["label"])}</a>'
        for item in direct_urls
    ) or '<span class="subtitle">No direct links available.</span>'

    dur_label = ""
    raw_dur = hls_plan.get("total_duration") if hls_plan else None
    if raw_dur:
        try:
            tot = int(round(float(raw_dur)))
            if tot > 0:
                hh, rem = divmod(tot, 3600)
                mm = rem // 60
                dur_label = f"{hh}h {mm:02d}m" if hh else f"{mm}m"
        except (TypeError, ValueError):
            dur_label = ""

    subtitle_bits = [f"IDs: {message_ids}"]
    if total_size > 0:
        subtitle_bits.append(format_size(total_size))
    if dur_label:
        subtitle_bits.append(dur_label)

    resume_key = f"{profile}:{chat_id}:{message_ids}" if profile else f"{chat_id}:{message_ids}"
    cfg_obj = {
        "title": display_title,
        "hlsMasterUrl": hls_master_url,
        "hlsPlaylistUrl": hls_playlist_url,
        "infoUrl": info_url,
        "chaptersUrl": chapters_url,
        "directUrls": direct_urls,
        "hlsAvailable": hls_avail,
        "hlsSupported": diag["hls_supported"],
        "warning": diag["warning"],
        "audioTracks": hls_plan.get("audio_tracks") or [],
        "chapters": hls_plan.get("chapters") or [],
        "stremioUrl": stremio_url,
        "streamCopyUrl": copy_url,
        "vcodec": diag["vcodec"],
        "acodec": diag["acodec"],
        "hdr": diag["hdr"],
        "resolution": resolution,
        "sizeLabel": format_size(total_size) if total_size > 0 else "",
        "durationLabel": dur_label,
        "partCount": len(ordered),
        "profile": profile,
        "resumeKey": resume_key,
        "upNextUrl": up_next_url,
        "upNextLabel": up_next_label,
    }

    html = tpl.safe_substitute(
        escaped_title=markupsafe.escape(display_title),
        escaped_subtitle=markupsafe.escape(" · ".join(subtitle_bits)),
        badges_html=badges_html,
        warning_html=markupsafe.escape(diag["warning"]),
        warning_hidden="" if diag["warning"] else "hidden",
        direct_links_html=direct_links_html,
        up_next_hidden="" if up_next_url else "hidden",
        escaped_up_next_url=markupsafe.escape(up_next_url or "#"),
        escaped_up_next_label=markupsafe.escape(up_next_label or "Up Next"),
        config_json=_js_safe_json(cfg_obj),
    )
    return HTMLResponse(
        content=html,
        headers={
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
            "Cache-Control": "no-store",
            "X-Robots-Tag": "noindex, nofollow",
        },
    )


async def _render_series_catalog(
    messages: list,
    search_tokens: list,
    genre: str,
    smart_mode: bool,
    budget_s: float,
    skip: int,
    logo_url: str,
) -> list:
    shows = build_show_groups(messages)
    for s in shows:
        ov = get_media_override(s["name"])
        if not ov and s["episodes_list"]:
            ov = get_media_override(s["episodes_list"][0]["filename"])
        s["_override"] = ov
        s["_eff"] = merge_tag_and_override(s.get("_tag"), ov)

    if search_tokens:
        shows = [
            s for s in shows
            if _matches_search_tokens(
                search_tokens,
                s["name"],
                (s["_eff"] or {}).get("title", ""),
                (s["_override"] or {}).get("title", ""),
                (s.get("_tag") or {}).get("description", ""),
                " ".join(e["filename"] for e in s["episodes_list"]),
            )
        ]

    if smart_mode:
        shows = filter_and_sort_smart(shows, genre)
        shows_to_render = shows[skip:skip + PAGE_SIZE]
        lookup_shows = shows_to_render
    elif genre:
        shows_to_render = shows
        lookup_shows = shows[:150]
    else:
        shows_to_render = shows[skip:skip + PAGE_SIZE]
        lookup_shows = shows_to_render

    titles = []
    lookup_key_by_meta = {}
    for s in lookup_shows:
        eff = s.get("_eff") or {}
        ltitle = (eff.get("title") or "").strip() or s["name"]
        lookup_key_by_meta[s["meta_id"]] = ltitle.lower()
        titles.append(ltitle)

    try:
        enriched = await _call_enrich_batch(titles, "series", budget_s=budget_s) if titles else {}
    except Exception as e:
        logger.error(f"Series catalog enrichment failed: {e}")
        enriched = {}

    metas = []
    mapped_shows = []
    for show in shows_to_render:
        tag = show.get("_tag") or {}
        ov = show.get("_override") or {}
        eff = show.get("_eff") or {}
        lkey = lookup_key_by_meta.get(show["meta_id"], show["name"].lower())
        info = enriched.get(lkey) or {}
        genres = info.get("genres") or []
        if genre and not smart_mode and not genre_matches(genres, genre):
            continue

        mapped_shows.append(show)
        seasons = sorted({e["season"] for e in show["episodes_list"]})
        total_eps = len(show["episodes_list"])
        display_name = (eff.get("title") or "").strip() or info.get("name") or show["name"]
        display_year = eff.get("year") or info.get("year")

        desc = f"📺 Series · {total_eps} episode(s) · Season: {', '.join(map(str, seasons))}"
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
        if genres:
            desc += f"\n\n🎭 {', '.join(genres[:6])}"
        eff_desc = str(eff.get("description") or "").strip()
        disp_desc = eff_desc or (info.get("description") or "")
        if disp_desc:
            desc += f"\n\n{disp_desc[:400]}"

        eff_poster = safe_https_url(tag.get("poster_url")) or safe_https_url(ov.get("poster_url"))
        meta = {
            "id": show["meta_id"],
            "type": "series",
            "name": display_name,
            "poster": eff_poster or info.get("poster") or logo_url,
            "description": desc,
        }
        if info.get("background"):
            meta["background"] = info["background"]
        if genres:
            meta["genres"] = genres
        if display_year:
            meta["releaseInfo"] = str(display_year)
        metas.append(meta)

    _batch_put_show_map(mapped_shows)
    if genre and not smart_mode:
        return metas[skip:skip + PAGE_SIZE]
    return metas


async def _collect_catalog_pending(
    messages: list,
    search_tokens: list,
    include_series_items: bool,
) -> tuple:
    """Build catalog entries (strictly videos or video-bearing ZIPs). Returns (pending_list, shows_to_map)."""
    grouped_items = group_tg_messages(messages)
    tags_map = get_upload_tags_map()
    pending = []
    seen_tg_ids = set()
    hls_ready = hls.is_available()

    ep_to_show = {}
    shows_to_map = []
    if include_series_items:
        shows = build_show_groups(messages, tags_map=tags_map)
        for show in shows:
            shows_to_map.append(show)
            for ep in show["episodes_list"]:
                for mid_s in ep["msg_ids"].split(","):
                    if is_ascii_digits(mid_s):
                        ep_to_show[(str(show["chat_id"]), int(mid_s))] = (show["meta_id"], show["name"])

    def _add_pending(
        tg_id: str,
        name: str,
        desc: str,
        meta_type: str = "movie",
        res: str = "",
        container: str = "",
        is_split: bool = False,
        part_count: int = 1,
        size: int = 0,
        date_val: float = 0.0,
        sort_id: int = 0,
        hls_summary: str = "",
        override=None,
        tag=None,
    ):
        if tg_id not in seen_tg_ids:
            seen_tg_ids.add(tg_id)
            pending.append({
                "tg_id": tg_id,
                "meta_type": meta_type,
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
                "tag": tag,
            })

    for item in grouped_items:
        if isinstance(item, tuple):
            base_name, parts = item
            total_size = sum(media_size(x) for x in parts)
            first_msg = parts[0]
            chat_id = first_msg.chat.id
            msg_ids = ",".join(str(x.id) for x in parts)
            first_cap = first_msg.caption or ""
            newest_dt = max(msg_date_epoch(x) for x in parts)
            max_mid = max(int(getattr(x, "id", 0) or 0) for x in parts)
            first_media = getattr(first_msg, "video", None) or getattr(first_msg, "document", None) or getattr(first_msg, "audio", None)
            first_mime = (getattr(first_media, "mime_type", None) or "") if first_media else ""

            tag = _pick_first_tag(tags_map, parts)
            tag_type = str(tag.get("media_type") or "").strip().lower()
            tag_s = _coerce_int_opt(tag.get("season"))
            tag_e = _coerce_int_opt(tag.get("episode"))
            if tag_type == "movie":
                is_ep = False
            elif tag_type == "series" or (tag_s is not None and tag_e is not None):
                is_ep = True
            else:
                is_ep = parse_season_episode(base_name)[0] is not None
            if not include_series_items and is_ep:
                continue

            if base_name.lower().endswith(".zip"):
                if tg_client_manager.client is None:
                    continue
                try:
                    entries = await list_zip_files(tg_client_manager.client, parts)
                    video_entries = [e for e in entries if is_video_file(e.filename)]
                except Exception as e:
                    if _is_tg_circuit_error(e):
                        raise
                    logger.error(f"Error reading split ZIP archive: {e}")
                    continue
                for entry in video_entries:
                    ov = get_media_override(entry.filename) or get_media_override(f"{base_name} {first_cap}")
                    if not _matches_search_tokens(
                        search_tokens,
                        entry.filename,
                        base_name,
                        first_cap,
                        tag.get("title", ""),
                        (ov or {}).get("title", ""),
                    ):
                        continue
                    tg_id = f"tgfile_splitzip_{chat_id}_{msg_ids}//{entry.filename}"
                    _add_pending(
                        tg_id,
                        entry.filename,
                        f"💾 Telegram ZIP Entry\n📦 Size: {format_size(entry.file_size)}\n📂 ZIP Archive: {base_name}\n⚠ Non-seekable ZIP stream",
                        meta_type="movie",
                        res=parse_video_resolution(entry.filename),
                        container=get_container_badge(entry.filename),
                        is_split=True,
                        part_count=len(parts),
                        size=int(getattr(entry, "file_size", 0) or 0),
                        date_val=newest_dt,
                        sort_id=max_mid,
                        override=ov,
                        tag=tag or None,
                    )
                continue

            if not is_video_media(first_msg, base_name):
                continue
            ov = get_media_override(f"{base_name} {first_cap}") or get_media_override(base_name)
            if not _matches_search_tokens(
                search_tokens,
                base_name,
                first_cap,
                tag.get("title", ""),
                tag.get("description", ""),
                (ov or {}).get("title", ""),
            ):
                continue
            show_info = ep_to_show.get((str(chat_id), int(first_msg.id))) if (include_series_items and is_ep) else None
            if show_info:
                tg_id = show_info[0]
                meta_type = "series"
                disp_title = show_info[1]
            else:
                tg_id = f"tgfile_split_{chat_id}_{msg_ids}"
                meta_type = "series" if is_ep else "movie"
                disp_title = base_name
            split_badge = f"Split Parts: {len(parts)}" + (" · HLS Ready" if hls_ready else "")
            hls_sum = format_hls_plan_summary(get_cached_hls_plan(chat_id, msg_ids))
            _add_pending(
                tg_id,
                disp_title,
                f"💾 Telegram File ({split_badge})\n📦 Total Size: {format_size(total_size)}",
                meta_type=meta_type,
                res=parse_video_resolution(f"{base_name} {first_cap}"),
                container=get_container_badge(base_name, first_mime),
                is_split=True,
                part_count=len(parts),
                size=total_size,
                date_val=newest_dt,
                sort_id=max_mid,
                hls_summary=hls_sum,
                override=ov,
                tag=tag or None,
            )
        else:
            msg = item
            file_name = get_message_filename(msg)
            file_size = media_size(msg)
            caption = msg.caption or ""
            msg_dt = msg_date_epoch(msg)
            mid_int = int(getattr(msg, "id", 0) or 0)
            media = getattr(msg, "video", None) or getattr(msg, "document", None) or getattr(msg, "audio", None)
            mime_type = (getattr(media, "mime_type", None) or "") if media else ""

            if is_subtitle_file(file_name) or getattr(msg, "audio", None):
                continue
            tag = lookup_tag_in_map(tags_map, msg.chat.id, mid_int) or {}
            tag_type = str(tag.get("media_type") or "").strip().lower()
            tag_s = _coerce_int_opt(tag.get("season"))
            tag_e = _coerce_int_opt(tag.get("episode"))
            if tag_type == "movie":
                is_ep = False
            elif tag_type == "series" or (tag_s is not None and tag_e is not None):
                is_ep = True
            else:
                is_ep = parse_season_episode(file_name)[0] is not None
            if not include_series_items and is_ep:
                continue

            if file_name.lower().endswith(".zip"):
                if tg_client_manager.client is None:
                    continue
                try:
                    entries = await list_zip_files(tg_client_manager.client, msg)
                    video_entries = [e for e in entries if is_video_file(e.filename)]
                except Exception as e:
                    if _is_tg_circuit_error(e):
                        raise
                    logger.error(f"Error reading standalone ZIP archive: {e}")
                    continue
                for entry in video_entries:
                    ov = get_media_override(entry.filename) or get_media_override(f"{file_name} {caption}")
                    if not _matches_search_tokens(
                        search_tokens,
                        entry.filename,
                        file_name,
                        caption,
                        tag.get("title", ""),
                        (ov or {}).get("title", ""),
                    ):
                        continue
                    tg_id = f"tgfile_zip_{msg.chat.id}_{msg.id}//{entry.filename}"
                    _add_pending(
                        tg_id,
                        entry.filename,
                        f"💾 Telegram ZIP Entry\n📦 Size: {format_size(entry.file_size)}\n📂 ZIP Archive: {file_name}\n⚠ Non-seekable ZIP stream",
                        meta_type="movie",
                        res=parse_video_resolution(entry.filename),
                        container=get_container_badge(entry.filename),
                        is_split=False,
                        part_count=1,
                        size=int(getattr(entry, "file_size", 0) or 0),
                        date_val=msg_dt,
                        sort_id=mid_int,
                        override=ov,
                        tag=tag or None,
                    )
                continue

            if not is_video_media(msg, file_name):
                continue
            ov = get_media_override(f"{file_name} {caption}") or get_media_override(file_name)
            if not _matches_search_tokens(
                search_tokens,
                file_name,
                caption,
                tag.get("title", ""),
                tag.get("description", ""),
                (ov or {}).get("title", ""),
            ):
                continue
            show_info = ep_to_show.get((str(msg.chat.id), mid_int)) if (include_series_items and is_ep) else None
            eff_fn = file_name or (tag.get("title") or f"video_{mid_int}").strip()
            if show_info:
                tg_id = show_info[0]
                meta_type = "series"
                disp_title = show_info[1]
                desc = f"📺 Series · Latest: {eff_fn}\n📦 Size: {format_size(file_size)}"
            else:
                tg_id = f"tgfile_{msg.chat.id}_{msg.id}"
                meta_type = "series" if is_ep else "movie"
                disp_title = eff_fn
                desc = f"💾 Telegram File\n📦 Size: {format_size(file_size)}"
                if caption and caption != file_name:
                    desc += f"\n💬 {caption}"
            hls_sum = format_hls_plan_summary(get_cached_hls_plan(msg.chat.id, str(msg.id)))
            _add_pending(
                tg_id,
                disp_title,
                desc,
                meta_type=meta_type,
                res=parse_video_resolution(f"{eff_fn} {caption}"),
                container=get_container_badge(eff_fn, mime_type),
                is_split=False,
                part_count=1,
                size=file_size,
                date_val=msg_dt,
                sort_id=mid_int,
                hls_summary=hls_sum,
                override=ov,
                tag=tag or None,
            )

    return pending, shows_to_map


@app.get("/catalog/{type}/{catalog_id}.json", dependencies=[Depends(verify_api_key)])
@app.get("/catalog/{type}/{catalog_id}/{extra:path}.json", dependencies=[Depends(verify_api_key)])
@app.get("/{api_key}/catalog/{type}/{catalog_id}.json", dependencies=[Depends(verify_api_key)])
@app.get("/{api_key}/catalog/{type}/{catalog_id}/{extra:path}.json", dependencies=[Depends(verify_api_key)])
async def catalog_handler(request: Request, type: str, catalog_id: str, extra: str = None, api_key: str = ""):
    is_ch_cat = bool(_CHANNEL_CATALOG_ID_RE.match(catalog_id))
    if type not in ("movie", "series") or (catalog_id not in _VALID_CATALOG_IDS and not is_ch_cat):
        return {"metas": [], "cacheMaxAge": 0}

    raw_extra = _extract_raw_extra(request, extra, f"/catalog/{type}/{catalog_id}/") if extra else ""
    extras = parse_catalog_extra(raw_extra)
    query = extras.get("search", "")
    genre = extras.get("genre")
    skip = extras.get("skip", 0)
    base_url = _addon_url()
    logo_url = f"{base_url}/stremio_telegram_logo.png" if base_url else None

    if catalog_id.startswith("tg-continue"):
        kind = "series" if catalog_id.endswith("series") else "movie"
        profile = _request_profile(request)
        metas = build_continue_metas(kind, logo_url, profile=profile)
        return {"metas": metas[skip:skip + PAGE_SIZE], "cacheMaxAge": 0}

    if catalog_id in ("gdrive-movies", "gdrive-series"):
        if not gdrive.is_gdrive_enabled():
            return {"metas": [], "cacheMaxAge": 0}
        want_type = "series" if catalog_id == "gdrive-series" else "movie"
        if type != want_type:
            return {"metas": [], "cacheMaxAge": 0}
        videos = await gdrive.gdrive_client.get_videos(media_type=want_type, query=query)
        metas = []
        if want_type == "series":
            grouped = {}
            for v in videos:
                skey = ((v.get("show_dir") or v.get("dir_path") or "").lower(), (v.get("title") or "").strip().lower())
                if not skey[1]:
                    skey = (skey[0], v["id"])
                grouped.setdefault(skey, []).append(v)
            group_list = []
            for (_, _), eps in grouped.items():
                rep = eps[0]
                show_name = rep.get("title") or rep["name"]
                cached_m = _lookup_cached_gdrive_meta(show_name, "series", rep.get("year"))
                desc = (cached_m.get("description") or "").strip() or f"Google Drive (rclone) · {len(eps)} episode(s)"
                meta_obj = {
                    "id": rep["id"],
                    "type": "series",
                    "name": cached_m.get("name") or show_name,
                    "description": desc,
                }
                yr = cached_m.get("year") or rep.get("year")
                if yr:
                    meta_obj["releaseInfo"] = str(yr)
                poster = cached_m.get("poster") or logo_url
                if poster:
                    meta_obj["poster"] = poster
                if cached_m.get("genres"):
                    meta_obj["genres"] = cached_m["genres"]
                group_list.append(meta_obj)
            group_list.sort(key=lambda m: (m.get("name") or "").lower())
            return {"metas": group_list[skip:skip + PAGE_SIZE], "cacheMaxAge": 0}

        for v in videos[skip:skip + PAGE_SIZE]:
            v_title = v.get("title") or v["name"]
            cached_m = _lookup_cached_gdrive_meta(v_title, "movie", v.get("year"))
            desc_bits = [x for x in (v.get("resolution"), v.get("ext"), v.get("size_str")) if x and x != "Unknown"]
            base_desc = " · ".join(["Google Drive (rclone)"] + desc_bits)
            meta_obj = {
                "id": v["id"],
                "type": want_type,
                "name": cached_m.get("name") or v_title,
                "description": (cached_m.get("description") or "").strip() or base_desc,
            }
            yr = cached_m.get("year") or v.get("year")
            if yr:
                meta_obj["releaseInfo"] = str(yr)
            poster = cached_m.get("poster") or logo_url
            if poster:
                meta_obj["poster"] = poster
            if cached_m.get("genres"):
                meta_obj["genres"] = cached_m["genres"]
            metas.append(meta_obj)
        return {"metas": metas, "cacheMaxAge": 0}

    is_recent = catalog_id == "tg-recent"
    if is_recent and type != "movie":
        return {"metas": [], "cacheMaxAge": 0}

    search_limit = 150 if query else min(1000, max(200, skip + PAGE_SIZE + 100))
    try:
        if is_recent:
            _flush_albums_safe()
            recent_limit = min(1000, max(200, skip + PAGE_SIZE + 100))
            if query or genre:
                recent_limit = max(recent_limit, 500)
            recent_fn = getattr(tg_client_manager, "get_recent_messages", None)
            if callable(recent_fn):
                raw_msgs = recent_fn(limit=recent_limit, offset=0)
                if asyncio.iscoroutine(raw_msgs):
                    raw_msgs = await raw_msgs
            else:
                fb_fn = getattr(cache, "channel_recent_messages", None)
                raw_msgs = fb_fn(limit=recent_limit, offset=0) if callable(fb_fn) else []
            messages = [m for m in (coerce_to_message(x) for x in (raw_msgs or [])) if m is not None]
        elif is_ch_cat:
            target_chat_id, _ = _resolve_channel_catalog_id(catalog_id)
            if target_chat_id is None:
                return {"metas": [], "cacheMaxAge": 0}
            target_chat_id = await _resolve_channel_target_async(target_chat_id)
            _flush_albums_safe()
            local_count = 0
            try:
                if isinstance(target_chat_id, int):
                    local_count = int(cache.channel_count(target_chat_id) or 0)
            except Exception:
                local_count = 0
            if local_count > 0:
                raw_msgs = cache.channel_query_messages([target_chat_id], query, limit=search_limit)
                messages = [m for m in (coerce_to_message(x) for x in (raw_msgs or [])) if m is not None]
            else:
                all_msgs = await tg_client_manager.search_messages(query=query, limit=search_limit)
                want_str = str(target_chat_id)
                want_user = want_str.strip().lower().lstrip("@")
                messages = [
                    m for m in (all_msgs or [])
                    if str(getattr(getattr(m, "chat", None), "id", "")) == want_str
                    or (
                        not isinstance(target_chat_id, int)
                        and str(getattr(getattr(m, "chat", None), "username", "") or "").lower() == want_user
                    )
                ]
        else:
            messages = await tg_client_manager.search_messages(query=query, limit=search_limit)
    except Exception as e:
        if _is_tg_cooldown_error(e):
            return _cooldown_response(getattr(e, "retry_after", _tg_cooldown_seconds()), {"metas": []})
        if _is_tg_fatal_error(e):
            return _cooldown_response(300, {"metas": []}, kind="fatal")
        if _is_bandwidth_cap_error(e):
            return _cooldown_response(getattr(e, "retry_after", 3600), {"metas": []}, kind="bandwidth")
        logger.error(f"Catalog search failed: {e}")
        return {"metas": [], "cacheMaxAge": 0}

    if not messages and not is_recent and not is_ch_cat:
        wait_s = _tg_cooldown_seconds()
        if wait_s > 0:
            return _cooldown_response(wait_s, {"metas": []})

    search_tokens = _normalize_compact_apostrophes(query).split() if query else []
    smart_mode = is_smart_filter(genre)
    budget_s = _fast_search_budget(catalog_id, query, genre)

    if type == "series":
        metas = await _render_series_catalog(messages, search_tokens, genre, smart_mode, budget_s, skip, logo_url)
        return {"metas": metas, "cacheMaxAge": 0}

    try:
        pending, shows_to_map = await _collect_catalog_pending(
            messages,
            search_tokens,
            include_series_items=(is_recent or is_ch_cat),
        )
    except Exception as e:
        if _is_tg_cooldown_error(e):
            return _cooldown_response(getattr(e, "retry_after", _tg_cooldown_seconds()), {"metas": []})
        if _is_tg_fatal_error(e):
            return _cooldown_response(300, {"metas": []}, kind="fatal")
        if _is_bandwidth_cap_error(e):
            return _cooldown_response(getattr(e, "retry_after", 3600), {"metas": []}, kind="bandwidth")
        logger.error(f"Catalog collection failed: {e}")
        return {"metas": [], "cacheMaxAge": 0}

    if shows_to_map:
        _batch_put_show_map(shows_to_map)

    hls_ready = hls.is_available()
    if smart_mode:
        pending = filter_and_sort_smart(pending, genre)
        entries_to_render = pending[skip:skip + PAGE_SIZE]
        lookup_pool = entries_to_render
    else:
        pending.sort(key=lambda it: (it["date"], it["sort_id"]), reverse=True)
        if genre:
            entries_to_render = pending
            lookup_pool = pending[:150]
        else:
            entries_to_render = pending[skip:skip + PAGE_SIZE]
            lookup_pool = entries_to_render

    key_by_id = {}
    local_by_id = {}
    movie_pairs = []
    series_pairs = []
    for entry in lookup_pool:
        tag = entry.get("tag") or {}
        ov = entry.get("override") or {}
        eff = merge_tag_and_override(tag, ov)
        clean_title, tg_year = _local_display_title(entry["name"])
        local_by_id[entry["tg_id"]] = (clean_title, tg_year)
        lookup_title = (eff.get("title") or "").strip() or clean_title
        lookup_year = eff.get("year") if eff.get("year") else tg_year
        pair = (lookup_title.lower(), lookup_year)
        key_by_id[entry["tg_id"]] = pair
        if entry.get("meta_type") == "series":
            series_pairs.append((lookup_title, lookup_year))
        else:
            movie_pairs.append((lookup_title, lookup_year))

    enriched_movie = {}
    enriched_series = {}
    try:
        if movie_pairs:
            enriched_movie = await _call_enrich_batch_with_years(movie_pairs, "movie", budget_s=budget_s)
        if series_pairs:
            enriched_series = await _call_enrich_batch_with_years(series_pairs, "series", budget_s=budget_s)
    except Exception as e:
        logger.error(f"Catalog enrichment failed: {e}")

    metas = []
    for entry in entries_to_render:
        tg_id = entry["tg_id"]
        mtype = entry.get("meta_type") or "movie"
        tag = entry.get("tag") or {}
        ov = entry.get("override") or {}
        eff = merge_tag_and_override(tag, ov)
        pair = key_by_id.get(tg_id)
        pool_map = enriched_series if mtype == "series" else enriched_movie
        info = (pool_map.get(pair) if pair else None) or {}
        genres = info.get("genres") or []
        if genre and not smart_mode and not genre_matches(genres, genre):
            continue

        clean_title, tg_year = local_by_id.get(tg_id) or _local_display_title(entry["name"])
        display_name = (eff.get("title") or "").strip() or info.get("name") or clean_title
        display_year = eff.get("year") or info.get("year") or tg_year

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
        eff_desc = str(eff.get("description") or "").strip()
        disp_desc = eff_desc or (info.get("description") or "")
        if disp_desc:
            final_desc += f"\n\n{disp_desc[:300]}"

        eff_poster = safe_https_url(tag.get("poster_url")) or safe_https_url(ov.get("poster_url"))
        meta = {
            "id": tg_id,
            "type": mtype,
            "name": display_name,
            "description": final_desc,
            "poster": eff_poster or info.get("poster") or logo_url,
        }
        if info.get("background"):
            meta["background"] = info["background"]
        if display_year:
            meta["releaseInfo"] = str(display_year)
        if genres:
            meta["genres"] = genres
        metas.append(meta)

    if genre and not smart_mode:
        return {"metas": metas[skip:skip + PAGE_SIZE], "cacheMaxAge": 0}
    return {"metas": metas, "cacheMaxAge": 0}


@app.get("/meta/{type}/{meta_id:path}.json", dependencies=[Depends(verify_api_key)])
@app.get("/{api_key}/meta/{type}/{meta_id:path}.json", dependencies=[Depends(verify_api_key)])
async def meta_handler(type: str, meta_id: str, request: Request = None, api_key: str = ""):
    _ = _request_profile(request)
    if type not in ("movie", "series"):
        return {"meta": {}}
    if meta_id.startswith("gdrive_"):
        if not gdrive.is_gdrive_enabled():
            return {"meta": {}}
        entry = await gdrive.gdrive_client.get_file_by_id(meta_id)
        if not entry or entry.get("kind") != "video":
            return {"meta": {}}
        base_url = _addon_url()
        logo_url = f"{base_url}/stremio_telegram_logo.png" if base_url else None
        desc_bits = [x for x in (entry.get("resolution"), entry.get("ext"), entry.get("size_str")) if x and x != "Unknown"]
        meta_obj = {
            "id": entry["id"],
            "type": type,
            "name": entry.get("title") or entry["name"],
            "description": " · ".join(["Google Drive (rclone)", entry["name"]] + desc_bits),
        }
        if entry.get("year"):
            meta_obj["releaseInfo"] = str(entry["year"])
        if logo_url:
            meta_obj["poster"] = logo_url
        if type == "series":
            all_series = await gdrive.gdrive_client.get_videos(media_type="series")
            show_title_key = (entry.get("title") or "").strip().lower()
            entry_show_dir = (entry.get("show_dir") or entry.get("dir_path") or "").lower()
            siblings = [
                v for v in all_series
                if (v.get("show_dir") or v.get("dir_path") or "").lower() == entry_show_dir
                and ((v.get("title") or "").strip().lower() == show_title_key or not show_title_key)
            ]
            if not siblings:
                siblings = [entry]
            siblings.sort(key=lambda v: (
                v.get("season") if v.get("season") is not None else 1,
                v.get("episode") if v.get("episode") is not None else 1,
                v.get("name") or "",
            ))
            meta_obj["videos"] = [
                {
                    "id": v["id"],
                    "title": v["name"],
                    "season": v.get("season") if v.get("season") is not None else 1,
                    "episode": v.get("episode") if v.get("episode") is not None else 1,
                }
                for v in siblings
            ]
        return {"meta": meta_obj, "cacheMaxAge": 0}
    if not (meta_id.startswith("tgfile_") or meta_id.startswith("tgshow_")):
        return {"meta": {}}

    try:
        is_zip_entry = "//" in meta_id
        base_meta_id, zip_entry_filename = meta_id.split("//", 1) if is_zip_entry else (meta_id, "")
        base_url = _addon_url()
        logo_url = f"{base_url}/stremio_telegram_logo.png" if base_url else None
        banner_url = f"{base_url}/stremio_telegram_banner.png" if base_url else None

        if base_meta_id.startswith("tgshow_"):
            chat_id, msg_ids_str, _ = parse_media_id(base_meta_id)
            messages = await fetch_messages_by_ids(chat_id, msg_ids_str)
            if not messages:
                return {"meta": {}}

            shows = build_show_groups(messages)
            show = next((s for s in shows if s["meta_id"] == base_meta_id), shows[0] if shows else None)
            if not show:
                return {"meta": {}}

            tag = show.get("_tag") or {}
            ov = get_media_override(show["name"])
            if not ov and show["episodes_list"]:
                ov = get_media_override(show["episodes_list"][0]["filename"])
            ov = ov or {}
            eff = merge_tag_and_override(tag, ov)
            lookup_title = (eff.get("title") or "").strip() or show["name"]

            try:
                info = await meta_enricher.enrich(lookup_title, "series")
            except Exception as e:
                logger.debug(f"Series meta enrichment failed for {meta_id}: {e}")
                info = {}

            videos = []
            for e in show["episodes_list"]:
                part_count = len([x for x in (e.get("msg_ids") or "").split(",") if x])
                suffix = f" · {part_count} parts" if part_count > 1 else ""
                v_item = {
                    "id": e["id"],
                    "title": f"S{e['season']:02d}E{e['episode']:02d} · {e['filename']}{suffix}",
                    "name": e["filename"],
                    "season": e["season"],
                    "episode": e["episode"],
                }
                if e.get("released"):
                    v_item["released"] = e["released"]
                if e.get("bingeGroup"):
                    v_item["bingeGroup"] = e["bingeGroup"]
                videos.append(v_item)

            seasons = sorted({e["season"] for e in show["episodes_list"]})
            display_name = (eff.get("title") or "").strip() or info.get("name") or show["name"]
            display_year = eff.get("year") or info.get("year")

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
            eff_desc = str(eff.get("description") or "").strip()
            disp_desc = eff_desc or (info.get("description") or "")
            if disp_desc:
                desc += f"\n\n{disp_desc[:500]}"

            eff_poster = safe_https_url(tag.get("poster_url")) or safe_https_url(ov.get("poster_url"))
            meta = {
                "id": meta_id,
                "type": "series",
                "name": display_name,
                "description": desc,
                "poster": eff_poster or info.get("poster") or logo_url,
                "videos": videos,
            }
            bg = info.get("background") or banner_url
            if bg:
                meta["background"] = bg
            if logo_url:
                meta["logo"] = logo_url
            if info.get("genres"):
                meta["genres"] = info["genres"]
            if display_year:
                meta["releaseInfo"] = str(display_year)
            return {"meta": meta, "cacheMaxAge": 0}

        chat_id, msg_ids_str, is_split = parse_media_id(base_meta_id)
        messages = await fetch_messages_by_ids(chat_id, msg_ids_str)
        if not messages:
            return {"meta": {}}

        if is_split:
            messages = _order_messages_if_split(messages)

        tag = {}
        for m in messages:
            mc = getattr(m, "chat", None)
            mid = getattr(m, "id", None)
            if mc is not None and mid is not None:
                found_tag = get_upload_tag(mc.id, mid)
                if found_tag:
                    tag = found_tag
                    break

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
            total_size = sum(media_size(x) for x in messages)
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
            total_size = media_size(first_msg)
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

        eff = merge_tag_and_override(tag, ov)
        poster = logo_url
        background = banner_url
        title_guess, year_guess = meta_enricher.derive_title_year(file_name)
        lookup_title = (eff.get("title") or "").strip() or (title_guess if title_guess and len(title_guess) >= 2 else "")
        lookup_year = eff.get("year") if eff.get("year") else year_guess
        release_info = str(eff["year"]) if eff.get("year") else ""
        info_desc = ""

        try:
            if lookup_title and len(lookup_title) >= 2:
                info = await meta_enricher.enrich(lookup_title, type, lookup_year)
                if info:
                    poster = info.get("poster") or poster
                    background = info.get("background") or background
                    if not release_info and info.get("year"):
                        release_info = str(info["year"])
                    bits = []
                    disp_year = eff.get("year") or info.get("year")
                    if disp_year:
                        bits.append(f"📆 {disp_year}")
                    if info.get("genres"):
                        bits.append(f"🎭 {', '.join(info['genres'][:6])}")
                    if bits:
                        description = f"{description}\n" + "\n".join(bits)
                    info_desc = info.get("description") or ""
                elif eff.get("year"):
                    description = f"{description}\n📆 {eff['year']}"
        except Exception as e:
            logger.debug(f"Meta enrichment failed for {meta_id}: {e}")

        eff_desc = str(eff.get("description") or "").strip()
        disp_desc = eff_desc or info_desc
        if disp_desc:
            description = f"{description}\n\n{disp_desc[:400]}"
        eff_poster = safe_https_url(tag.get("poster_url")) or safe_https_url(ov.get("poster_url"))
        if eff_poster:
            poster = eff_poster

        if not release_info and year_guess:
            release_info = str(year_guess)

        display_name = (eff.get("title") or "").strip() or file_name
        meta = {
            "id": meta_id,
            "type": type,
            "name": display_name,
            "description": description,
            "poster": poster,
        }
        if background:
            meta["background"] = background
        if logo_url:
            meta["logo"] = logo_url
        if release_info:
            meta["releaseInfo"] = release_info

        if type == "series" and not is_zip_entry:
            parsed_s, parsed_e = parse_season_episode(file_name)
            tag_s = _coerce_int_opt(tag.get("season"))
            tag_e = _coerce_int_opt(tag.get("episode"))
            season = tag_s if tag_s is not None else parsed_s
            episode = tag_e if tag_e is not None else parsed_e
            if season is None:
                season = 1
            if episode is None:
                episode = 1
            vid_item = {"id": meta_id, "title": display_name, "season": season, "episode": episode}
            rel_iso = epoch_to_iso(msg_date_epoch(first_msg))
            if rel_iso:
                vid_item["released"] = rel_iso
            meta["videos"] = [vid_item]

        return {"meta": meta, "cacheMaxAge": 0}
    except Exception as e:
        if _is_tg_cooldown_error(e):
            return _cooldown_response(getattr(e, "retry_after", _tg_cooldown_seconds()), {"meta": {}})
        if _is_tg_fatal_error(e):
            return _cooldown_response(300, {"meta": {}}, kind="fatal")
        if _is_bandwidth_cap_error(e):
            return _cooldown_response(getattr(e, "retry_after", 3600), {"meta": {}}, kind="bandwidth")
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
    profile: str = "",
    binge_group: str = "",
) -> None:
    base_url = _addon_url()
    media = getattr(msg, "video", None) or getattr(msg, "document", None) or getattr(msg, "audio", None)
    mime_type = (getattr(media, "mime_type", None) or "") if media else ""
    cbadge = get_container_badge(file_name, mime_type)
    hls_plan = get_cached_hls_plan(chat_id, str(msg.id))
    hls_diag = extract_hls_diagnostics(hls_plan)
    hls_sum = format_hls_plan_summary(hls_plan)
    preset_hint = playback_preset_hint(hls_diag["vcodec"], hls_diag["acodec"], cbadge, hls_diag["hdr"])
    extra_bits = [b for b in (cbadge, hls_sum, preset_hint) if b]
    extra_suffix = f" · {' · '.join(extra_bits)}" if extra_bits else ""
    qs = stream_qs(actual_key, type_str, profile=profile)
    preview_url = build_preview_url(chat_id, str(msg.id), actual_key, profile=profile)
    stream_url = f"{base_url}/stream/file/{chat_id}/{msg.id}/{urllib.parse.quote(file_name, safe='')}{qs}"
    entry = {
        "name": f"▶ TG Play{res_tag(resolution)}",
        "title": f"{file_name}\n💾 Direct stream{extra_suffix} | 📦 {format_size(file_size)}",
        "url": stream_url,
        "subtitles": subs,
        "behaviorHints": behavior_hints(file_name, file_size, binge_group=binge_group or None),
    }
    if preview_url:
        entry["previewUrl"] = preview_url
    if with_sort_keys:
        entry.update({
            "_res_score": get_resolution_score(resolution),
            "_file_size": file_size,
            "_group_size": file_size,
            "_part_idx": 0,
        })
    target.append(entry)

    if hls.is_available() and hls_diag["audio_count"] > 1:
        master_url = f"{base_url}/stream/hls/{chat_id}/{msg.id}/master.m3u8{qs}"
        master_meta = f"🎧 Multi-Audio HLS ({hls_diag['audio_count']} tracks){extra_suffix}"
        warn_line = f"\n⚠ {hls_diag['warning']}" if hls_diag["warning"] else ""
        warn_tag = " ⚠" if not hls_diag["hls_supported"] else ""
        hls_entry = {
            "name": f"▶ TG Play [Multi-Audio HLS · {hls_diag['audio_count']} Tracks]{res_tag(resolution)}{warn_tag}",
            "title": f"{file_name}\n{master_meta} | 📦 {format_size(file_size)}{warn_line}",
            "url": master_url,
            "subtitles": subs,
            "behaviorHints": behavior_hints(
                file_name,
                file_size,
                binge_group=(f"{binge_group}-mhls" if binge_group else None),
            ),
        }
        if preview_url:
            hls_entry["previewUrl"] = preview_url
        if with_sort_keys:
            hls_entry.update({
                "_res_score": get_resolution_score(resolution),
                "_file_size": file_size,
                "_group_size": file_size,
                "_part_idx": 0.5 if hls_diag["hls_supported"] else 900,
            })
        target.append(hls_entry)


async def _expand_standalone_zip_streams(
    chat_id,
    msg,
    file_name: str,
    type_str: str,
    actual_key: str,
    cached_messages=None,
    entry_filter=None,
    with_sort_keys: bool = False,
    profile: str = "",
    binge_show_key: str = "",
) -> list:
    if tg_client_manager.client is None:
        return []
    base_url = _addon_url()
    entries = await list_zip_files(tg_client_manager.client, msg)
    video_entries = [e for e in entries if is_video_file(e.filename)]
    out = []
    for entry in video_entries:
        if entry_filter is not None and not entry_filter(entry.filename):
            continue
        entry_res = parse_video_resolution(entry.filename)
        entry_cb = get_container_badge(entry.filename)
        entry_csuf = f" · {entry_cb}" if entry_cb else ""
        entry_sz = int(getattr(entry, "file_size", 0) or 0)
        stream_url = (
            f"{base_url}/stream/zip/{chat_id}/{msg.id}/"
            f"{urllib.parse.quote(entry.filename, safe='')}{stream_qs(actual_key, type_str, profile=profile)}"
        )
        subs = await find_subtitles_for_video(entry.filename, api_key=actual_key, cached_messages=cached_messages)
        zip_show_key = binge_show_key or extract_series_binge_key(entry.filename)
        zip_bg = make_tg_binge_group(chat_id, zip_show_key, entry_res, "zip") if zip_show_key else ""
        s_item = {
            "name": f"▶ TG ZIP Play{res_tag(entry_res)}",
            "title": (
                f"{entry.filename}\n"
                f"💾 Stream ZIP entry{entry_csuf} | 📦 {format_size(entry_sz)}\n"
                f"⚠ Non-seekable ZIP stream"
            ),
            "url": stream_url,
            "subtitles": subs,
            "behaviorHints": behavior_hints(entry.filename, entry_sz, binge_group=zip_bg or None),
        }
        if with_sort_keys:
            s_item.update({
                "_res_score": get_resolution_score(entry_res),
                "_file_size": entry_sz,
                "_group_size": entry_sz,
                "_part_idx": 0,
            })
        out.append(s_item)
    return out


def _zip_could_match_request(zip_name: str, caption: str, title: str, season=None) -> bool:
    """Allow season-pack or title-matching ZIP archives to be inspected for matching entries."""
    combined_norm = normalize_text(f"{zip_name} {caption}")
    title_norm = normalize_text(title)
    if not title_norm or not combined_norm:
        return False
    t_words = title_norm.split()
    c_words = set(combined_norm.split())
    if not all(w in c_words for w in t_words):
        compact_t = _normalize_compact_apostrophes(title).split()
        compact_c = set(_normalize_compact_apostrophes(f"{zip_name} {caption}").split())
        if not compact_t or not all(w in compact_c for w in compact_t):
            return False
    if season is not None:
        sm = _SEASON_TAG_RE.search(zip_name)
        if sm and int(sm.group(1)) != int(season):
            return False
    return True


def _find_local_override_messages_for_rows(ov_matches: list) -> tuple:
    """Look up indexed local messages matching override rows with 0 Telegram RPCs."""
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


def _find_local_override_messages(imdb_id: str, media_type: str) -> tuple:
    """Look up indexed local messages matching overrides for an IMDb ID with 0 Telegram RPCs."""
    return _find_local_override_messages_for_rows(list_media_overrides_for_imdb(imdb_id, media_type))


def _fetch_local_messages_by_pairs(pairs: list) -> list:
    """Resolve (chat_id, msg_id) pairs purely from local caches/SQLite (0 Telegram RPCs)."""
    if not pairs:
        return []
    deduped = []
    seen_pairs = set()
    for cid, mid in pairs:
        mid_int = _coerce_int_opt(mid)
        if cid is None or mid_int is None:
            continue
        key = (str(cid), mid_int)
        if key not in seen_pairs:
            seen_pairs.add(key)
            deduped.append((to_int_chat(cid), str(cid), mid_int))
        if len(deduped) >= 200:
            break
    if not deduped:
        return []

    by_key = {}
    missing_by_chat = {}
    for cid_val, cid_str, mid_int in deduped:
        cached_msg = None
        try:
            cached_msg = cache.message_cache_get(cid_val, mid_int)
        except Exception:
            cached_msg = None
        if cached_msg is not None:
            by_key[(cid_str, mid_int)] = cached_msg
        else:
            missing_by_chat.setdefault(cid_str, []).append(mid_int)

    if missing_by_chat:
        fetch_fn = getattr(cache, "channel_get_messages_by_ids", None)
        if callable(fetch_fn):
            flat_pairs = [(cid_str, mid_int) for cid_str, mids in missing_by_chat.items() for mid_int in mids]
            try:
                rows = fetch_fn(flat_pairs) or []
                for item in rows:
                    msg = coerce_to_message(item)
                    if (
                        msg is not None
                        and getattr(msg, "chat", None) is not None
                        and getattr(msg, "id", None) is not None
                    ):
                        by_key[(str(msg.chat.id), int(msg.id))] = msg
            except Exception:
                pass
            missing_by_chat = {
                cid_str: [m for m in mids if (cid_str, m) not in by_key]
                for cid_str, mids in missing_by_chat.items()
            }
            missing_by_chat = {k: v for k, v in missing_by_chat.items() if v}

    if missing_by_chat:
        db_conn = getattr(cache, "conn", None)
        db_lock = getattr(cache, "_db_lock", None)
        row_conv = getattr(cache, "_row_to_cached_msg", None)
        if db_conn is not None and db_lock is not None:
            try:
                with db_lock:
                    for cid_str, mids in missing_by_chat.items():
                        for i in range(0, len(mids), 100):
                            chunk = mids[i:i + 100]
                            placeholders = ",".join("?" for _ in chunk)
                            rows = db_conn.execute(
                                "SELECT chat_id, msg_id, kind, file_name, file_size, mime_type, caption, date, "
                                "COALESCE(file_unique_id, '') "
                                f"FROM channel_messages WHERE chat_id=? AND msg_id IN ({placeholders})",
                                [cid_str] + chunk,
                            ).fetchall()
                            for r in rows:
                                if callable(row_conv):
                                    msg = row_conv(r)
                                else:
                                    msg = coerce_to_message({
                                        "chat_id": r[0], "msg_id": r[1], "kind": r[2],
                                        "file_name": r[3], "file_size": r[4], "mime_type": r[5],
                                        "caption": r[6], "date": r[7], "file_unique_id": r[8],
                                    })
                                if (
                                    msg is not None
                                    and getattr(msg, "chat", None) is not None
                                    and getattr(msg, "id", None) is not None
                                ):
                                    by_key[(str(msg.chat.id), int(msg.id))] = msg
            except Exception as e:
                logger.debug(f"Local tagged message SQL lookup failed: {e}")

    return [by_key[(cid_str, mid_int)] for _, cid_str, mid_int in deduped if (cid_str, mid_int) in by_key]


def _find_local_tagged_messages(target_id: str, media_type: str = "", season=None, episode=None) -> tuple:
    """Look up indexed local messages explicitly tagged for target_id (0 Telegram RPCs)."""
    raw_rows = list_upload_tags_for_id(target_id, media_type=media_type, season=season, episode=episode)
    if not raw_rows:
        return [], []
    matched_rows = []
    pairs = []
    for row in raw_rows:
        if season is not None:
            ts = _coerce_int_opt(row.get("season"))
            if ts is not None and ts != int(season):
                continue
        if episode is not None:
            te = _coerce_int_opt(row.get("episode"))
            if te is not None and te != int(episode):
                continue
        cid = row.get("chat_id")
        mid = row.get("msg_id") if row.get("msg_id") is not None else row.get("id")
        if cid is None or _coerce_int_opt(mid) is None:
            continue
        matched_rows.append(row)
        pairs.append((cid, mid))
    if not pairs:
        return [], []
    _flush_albums_safe()
    return matched_rows, _fetch_local_messages_by_pairs(pairs)


def _override_target_id_matches(ov: dict, target_id: str) -> tuple:
    """Return (has_id_constraint, matched) comparing override IMDb/anime IDs against target_id."""
    if not ov or not target_id:
        return False, False
    want = target_id.strip().lower()
    if ":" in want:
        candidates = set()
        for k in ("anime_id", "imdb_id", "external_id"):
            val = str(ov.get(k) or "").strip().lower()
            if val:
                candidates.add(val)
        prov = str(ov.get("provider") or "").strip().lower()
        ext = str(ov.get("external_id") or "").strip().lower()
        if prov and ext and ":" not in ext:
            candidates.add(f"{prov}:{ext}")
        for prefix in ("kitsu", "anilist", "mal"):
            pval = str(ov.get(f"{prefix}_id") or "").strip().lower()
            if pval:
                candidates.add(pval if ":" in pval else f"{prefix}:{pval}")
        if not candidates:
            return False, False
        return True, (want in candidates)
    ov_imdb = str(ov.get("imdb_id") or "").strip().lower()
    if not ov_imdb:
        return False, False
    return True, (ov_imdb == want)


def _override_matches_imdb(file_name: str, caption: str, imdb_id: str, season=None, episode=None) -> tuple:
    """Return (decision, override_dict) where decision is 'match', 'reject', or 'neutral'."""
    ov = get_media_override(f"{file_name} {caption}") or get_media_override(file_name)
    if not ov:
        return "neutral", {}
    has_id, id_matched = _override_target_id_matches(ov, imdb_id)
    if has_id:
        if not id_matched:
            return "reject", ov
        if (
            season is not None
            and episode is not None
            and not file_name.lower().endswith(".zip")
            and not _episode_matches_override(file_name, ov, season, episode)
        ):
            return "reject", ov
        return "match", ov
    return "neutral", ov


def _pick_bounded_queries(queries: list, type_str: str) -> list:
    if not queries:
        return []
    if type_str != "series":
        return queries[:2]
    # Keep title + SxxExx + SxYY + sXeY (up to 4 distinct forms)
    selected = []
    for q in queries:
        if q not in selected:
            selected.append(q)
        if len(selected) >= 4:
            break
    return selected


def _pick_bounded_anime_queries(matcher: VideoMatcher, primary_title: str, alt_titles: list, year, type_str: str, season, episode) -> list:
    queries = []
    seen = set()

    def _push(q_list):
        for q in q_list:
            qn = str(q or "").strip()
            if not qn:
                continue
            ql = qn.lower()
            if ql not in seen:
                seen.add(ql)
                queries.append(qn)
            if len(queries) >= 4:
                return

    if primary_title:
        if type_str == "series" and season is not None and episode is not None:
            _push(matcher.make_series_search_queries(primary_title, season, episode)[:2])
        else:
            _push(matcher.make_movie_search_queries(primary_title, year)[:2])
    for alt in alt_titles or []:
        if len(queries) >= 4:
            break
        alt_clean = str(alt or "").strip()
        if not alt_clean:
            continue
        if type_str == "series" and season is not None and episode is not None:
            _push(matcher.make_series_search_queries(alt_clean, season, episode)[:1])
        else:
            _push(matcher.make_movie_search_queries(alt_clean, year)[:1])
    return queries[:4]


async def _handle_direct_tgfile_stream(stream_id: str, type_str: str, actual_key: str, profile: str = "") -> list:
    is_zip_entry = "//" in stream_id
    base_stream_id, zip_entry_filename = stream_id.split("//", 1) if is_zip_entry else (stream_id, "")
    chat_id, msg_ids_str, is_split = parse_media_id(base_stream_id)
    messages = await fetch_messages_by_ids(chat_id, msg_ids_str)
    if not messages:
        return []

    base_url = _addon_url()
    if is_zip_entry:
        zip_entries = await list_zip_files(tg_client_manager.client, messages)
        file_size = next((int(e.file_size or 0) for e in zip_entries if e.filename == zip_entry_filename), 0)
        entry_res = parse_video_resolution(zip_entry_filename)
        entry_cb = get_container_badge(zip_entry_filename)
        entry_csuf = f" · {entry_cb}" if entry_cb else ""
        stream_url = (
            f"{base_url}/stream/zip/{chat_id}/{msg_ids_str}/"
            f"{urllib.parse.quote(zip_entry_filename, safe='')}{stream_qs(actual_key, type_str, profile=profile)}"
        )
        subs = await find_subtitles_for_video(zip_entry_filename, api_key=actual_key)
        zip_show_key = extract_series_binge_key(zip_entry_filename)
        zip_bg = make_tg_binge_group(chat_id, zip_show_key, entry_res, "zip") if zip_show_key else ""
        return [{
            "name": f"▶ TG ZIP Play{res_tag(entry_res)}",
            "title": (
                f"{zip_entry_filename}\n"
                f"💾 Stream ZIP entry{entry_csuf} | 📦 {format_size(file_size)}\n"
                f"⚠ Non-seekable ZIP stream"
            ),
            "url": stream_url,
            "subtitles": subs,
            "behaviorHints": behavior_hints(zip_entry_filename, file_size, binge_group=zip_bg or None),
        }]

    if is_split:
        messages = _order_messages_if_split(messages)
        first_fn = get_message_filename(messages[0])
        base_name, _ = parse_split_info(first_fn)
        base_name = base_name or first_fn
        if not base_name.lower().endswith(".zip") and not is_video_media(messages[0], base_name):
            return []
        resolution = parse_video_resolution(f"{base_name} {messages[0].caption or ''}")
        ep_show_key = extract_series_binge_key(base_name)
        ep_bg = make_tg_binge_group(chat_id, ep_show_key, resolution) if ep_show_key else ""
        built = await build_streams_for_split(
            chat_id, messages, base_name, type_str, actual_key, res_label=resolution, profile=profile,
            binge_group_base=ep_bg, binge_show_key=ep_show_key,
        )
        return [_strip_internal_stream_keys(s) for s in built]

    msg = messages[0]
    file_name = get_message_filename(msg)
    if file_name.lower().endswith(".zip"):
        return await _expand_standalone_zip_streams(
            chat_id, msg, file_name, type_str, actual_key, with_sort_keys=False, profile=profile
        )
    if not is_video_media(msg, file_name):
        return []
    file_size = media_size(msg)
    resolution = parse_video_resolution(f"{file_name} {msg.caption or ''}")
    ep_show_key = extract_series_binge_key(file_name)
    ep_bg = make_tg_binge_group(chat_id, ep_show_key, resolution) if ep_show_key else ""
    subs = await find_subtitles_for_video(file_name, api_key=actual_key)
    out = []
    _append_direct_and_optional_hls_streams(
        out, chat_id, msg, file_name, file_size, resolution, type_str, actual_key, subs,
        with_sort_keys=False, profile=profile, binge_group=ep_bg,
    )
    return out


async def _score_and_build_streams(
    grouped_results: list,
    imdb_id: str,
    movie_name: str,
    year,
    season,
    episode,
    type_str: str,
    actual_key: str,
    matcher: VideoMatcher,
    cached_messages: list,
    require_override_match: bool = False,
    profile: str = "",
    alt_titles=None,
    abs_episode=None,
    skip_match_check: bool = False,
) -> list:
    valid_streams = []

    def _entry_matches(entry_fn: str) -> bool:
        return _score_match(
            matcher,
            entry_fn,
            "",
            movie_name,
            year=year,
            season=season,
            episode=episode,
            alt_titles=alt_titles,
            abs_episode=abs_episode,
        ) >= matcher.score_threshold

    for item in grouped_results:
        if isinstance(item, tuple):
            base_name, parts = item
            first_msg = parts[0]
            caption = first_msg.caption or ""
            is_zip = base_name.lower().endswith(".zip")

            if not skip_match_check:
                decision, ov = _override_matches_imdb(base_name, caption, imdb_id, season, episode)
                if require_override_match:
                    if decision != "match":
                        continue
                else:
                    if decision == "reject":
                        continue
                    if decision != "match":
                        if is_zip:
                            if not _zip_could_match_request(base_name, caption, movie_name, season=season):
                                continue
                        else:
                            score = _score_match(
                                matcher, base_name, caption, movie_name,
                                year=year, season=season, episode=episode,
                                alt_titles=alt_titles, abs_episode=abs_episode,
                            )
                            if ov.get("title"):
                                score = max(
                                    score,
                                    _score_match(
                                        matcher, ov["title"], caption, movie_name,
                                        year=ov.get("year") or year, season=season, episode=episode,
                                        alt_titles=alt_titles, abs_episode=abs_episode,
                                    ),
                                )
                            if score < matcher.score_threshold:
                                continue

            if not is_zip and not is_video_file(base_name):
                updated = _ensure_video_ext_if_video_msg(first_msg, base_name)
                if is_video_file(updated):
                    base_name = updated
                else:
                    continue

            resolution = parse_video_resolution(f"{base_name} {caption}")
            entry_filter = None
            if is_zip and movie_name and not skip_match_check:
                entry_filter = _entry_matches
            series_binge_key = (
                (extract_series_binge_key("", fallback_id=imdb_id) or (movie_name or "").strip().lower())
                if (type_str == "series" or (season is not None and episode is not None))
                else ""
            )
            ep_show_key = series_binge_key or (extract_series_binge_key(base_name) if type_str == "series" else "")
            ep_bg = make_tg_binge_group(first_msg.chat.id, ep_show_key, resolution) if ep_show_key else ""
            built = await build_streams_for_split(
                first_msg.chat.id,
                parts,
                base_name,
                type_str,
                actual_key,
                res_label=resolution,
                cached_messages=cached_messages,
                entry_filter=entry_filter,
                profile=profile,
                binge_group_base=ep_bg,
                binge_show_key=ep_show_key,
            )
            part_ts = max((_msg_date_ts(p) for p in parts), default=0.0)
            for b in built:
                if isinstance(b, dict):
                    b["_msg_date"] = part_ts
            valid_streams.extend(built)
        else:
            msg = item
            file_name = get_message_filename(msg)
            caption = msg.caption or ""
            if not is_video_file(file_name) and not file_name.lower().endswith(".zip"):
                file_name = _ensure_video_ext_if_video_msg(msg, file_name or movie_name)
            is_zip = file_name.lower().endswith(".zip")

            if not skip_match_check:
                decision, ov = _override_matches_imdb(file_name, caption, imdb_id, season, episode)
                if require_override_match:
                    if decision != "match":
                        continue
                else:
                    if decision == "reject":
                        continue
                    if decision != "match":
                        if is_zip:
                            if not _zip_could_match_request(file_name, caption, movie_name, season=season):
                                continue
                        else:
                            score = _score_match(
                                matcher, file_name, caption, movie_name,
                                year=year, season=season, episode=episode,
                                alt_titles=alt_titles, abs_episode=abs_episode,
                            )
                            if ov.get("title"):
                                score = max(
                                    score,
                                    _score_match(
                                        matcher, ov["title"], caption, movie_name,
                                        year=ov.get("year") or year, season=season, episode=episode,
                                        alt_titles=alt_titles, abs_episode=abs_episode,
                                    ),
                                )
                            if score < matcher.score_threshold:
                                continue

            series_binge_key = (
                (extract_series_binge_key("", fallback_id=imdb_id) or (movie_name or "").strip().lower())
                if (type_str == "series" or (season is not None and episode is not None))
                else ""
            )
            msg_ts = _msg_date_ts(msg)
            if is_zip:
                entry_filter = _entry_matches if (movie_name and not skip_match_check) else None
                try:
                    zip_streams = await _expand_standalone_zip_streams(
                        msg.chat.id, msg, file_name, type_str, actual_key,
                        cached_messages=cached_messages, entry_filter=entry_filter,
                        with_sort_keys=True, profile=profile,
                        binge_show_key=series_binge_key,
                    )
                except Exception as e:
                    if _is_tg_circuit_error(e):
                        raise
                    logger.error(f"Error checking standalone ZIP for IMDb: {e}")
                    zip_streams = []
                for z in zip_streams:
                    if isinstance(z, dict):
                        z["_msg_date"] = msg_ts
                valid_streams.extend(zip_streams)
                continue

            if not is_video_file(file_name):
                continue
            file_size = media_size(msg)
            resolution = parse_video_resolution(f"{file_name} {caption}")
            ep_show_key = series_binge_key or (extract_series_binge_key(file_name) if type_str == "series" else "")
            ep_bg = make_tg_binge_group(msg.chat.id, ep_show_key, resolution) if ep_show_key else ""
            subs = await find_subtitles_for_video(file_name, api_key=actual_key, cached_messages=cached_messages)
            prev_len = len(valid_streams)
            _append_direct_and_optional_hls_streams(
                valid_streams, msg.chat.id, msg, file_name, file_size, resolution, type_str, actual_key, subs,
                with_sort_keys=True, profile=profile, binge_group=ep_bg,
            )
            for s in valid_streams[prev_len:]:
                if isinstance(s, dict):
                    s["_msg_date"] = msg_ts

    sort_order = (_profile_prefs_safe(profile).get("sort_order") or "best")
    if sort_order == "smallest":
        valid_streams.sort(
            key=lambda s: (
                0 if int(s.get("_group_size", s.get("_file_size", 0)) or 0) > 0 else 1,
                int(s.get("_group_size", s.get("_file_size", 0)) or 0),
                -s.get("_res_score", 0),
                s.get("_part_idx", 0),
            )
        )
    elif sort_order == "newest":
        valid_streams.sort(
            key=lambda s: (
                float(s.get("_msg_date", 0.0) or 0.0),
                s.get("_res_score", 0),
                s.get("_group_size", s.get("_file_size", 0)),
                -s.get("_part_idx", 0),
            ),
            reverse=True,
        )
    else:
        valid_streams.sort(
            key=lambda s: (
                s.get("_res_score", 0),
                s.get("_group_size", s.get("_file_size", 0)),
                -s.get("_part_idx", 0),
            ),
            reverse=True,
        )
    return [_strip_internal_stream_keys(s) for s in valid_streams]


@app.get("/stream/{type}/{stream_id:path}.json")
@app.get("/{api_key}/stream/{type}/{stream_id:path}.json")
async def stream_handler(type: str, stream_id: str, request: Request, api_key: str = ""):
    actual_key = api_key or request.query_params.get("api_key", "")
    if Config.API_KEY and not _keys_equal(actual_key, Config.API_KEY):
        raise HTTPException(status_code=403, detail="Unauthorized")
    if type not in ("movie", "series"):
        return {"streams": []}
    profile = _request_profile(request)

    if stream_id.startswith("gdrive_"):
        if not gdrive.is_gdrive_enabled():
            return {"streams": [], "cacheMaxAge": 0}
        entry = await gdrive.gdrive_client.get_file_by_id(stream_id)
        if not entry or entry.get("kind") != "video":
            return {"streams": [], "cacheMaxAge": 0}
        streams = await _build_gdrive_stream_entries_with_subs([entry], actual_key, profile=profile)
        return {"streams": _finalize_streams(streams, profile=profile), "cacheMaxAge": 0}

    if stream_id.startswith("tgfile_"):
        try:
            streams = await _handle_direct_tgfile_stream(stream_id, type, actual_key, profile=profile)
            return {"streams": _finalize_streams(streams, profile=profile), "cacheMaxAge": 0}
        except Exception as e:
            if _is_tg_cooldown_error(e):
                return _cooldown_response(getattr(e, "retry_after", _tg_cooldown_seconds()), {"streams": []})
            if _is_tg_fatal_error(e):
                return _cooldown_response(300, {"streams": []}, kind="fatal")
            if _is_bandwidth_cap_error(e):
                return _cooldown_response(getattr(e, "retry_after", 3600), {"streams": []}, kind="bandwidth")
            logger.error(f"Failed resolving stream for {stream_id}: {e}")
            return {"streams": [], "cacheMaxAge": 0}

    if bool(getattr(Config, "ENABLE_ANIME_KITSU", False)) and _is_anime_id(stream_id):
        provider, ext_id, season, episode = _parse_anime_request(stream_id, type)
        if not provider or not ext_id:
            return {"streams": []}
        anime_key = f"{provider}:{ext_id}"
        eff_season = season if season is not None else (1 if episode is not None else None)
        try:
            tag_rows, tag_local_msgs = _find_local_tagged_messages(
                anime_key, type, season=eff_season, episode=episode
            )
            if tag_local_msgs:
                tag_title = (tag_rows[0].get("title") or "").strip() if tag_rows else ""
                tag_year = _coerce_int_opt(tag_rows[0].get("year")) if tag_rows else None
                tag_streams = await _score_and_build_streams(
                    group_tg_messages(tag_local_msgs),
                    anime_key,
                    tag_title,
                    tag_year,
                    eff_season,
                    episode,
                    type,
                    actual_key,
                    VideoMatcher(),
                    tag_local_msgs,
                    require_override_match=False,
                    profile=profile,
                    abs_episode=episode,
                    skip_match_check=True,
                )
                if tag_streams:
                    out_streams = list(tag_streams)
                    if gdrive.is_gdrive_enabled():
                        try:
                            gd_extra = await gdrive.gdrive_client.match_title(
                                tag_title or tag_local_msgs[0].caption or "",
                                year=tag_year, season=season, episode=episode, media_type=type,
                            )
                            if gd_extra:
                                out_streams.extend(await _build_gdrive_stream_entries_with_subs(gd_extra, actual_key, profile=profile))
                        except Exception as gd_err:
                            logger.warning(f"rclone Google Drive match failed for {anime_key}: {type(gd_err).__name__}")
                    return {"streams": _finalize_streams(out_streams, profile=profile), "cacheMaxAge": 0}

            ov_rows = _call_override_list_for_anime(provider, ext_id, type)
            ov_matches, ov_local_msgs = _find_local_override_messages_for_rows(ov_rows)
            if ov_local_msgs:
                ov_title = (ov_matches[0].get("title") or "").strip() if ov_matches else ""
                ov_year = ov_matches[0].get("year") if ov_matches else None
                ov_matcher = VideoMatcher()
                ov_streams = await _score_and_build_streams(
                    group_tg_messages(ov_local_msgs),
                    anime_key,
                    ov_title,
                    ov_year,
                    eff_season,
                    episode,
                    type,
                    actual_key,
                    ov_matcher,
                    ov_local_msgs,
                    require_override_match=True,
                    profile=profile,
                    abs_episode=episode,
                )
                if ov_streams:
                    out_streams = list(ov_streams)
                    if gdrive.is_gdrive_enabled() and ov_title:
                        try:
                            gd_extra = await gdrive.gdrive_client.match_title(
                                ov_title, year=ov_year, season=season, episode=episode, media_type=type,
                            )
                            if gd_extra:
                                out_streams.extend(await _build_gdrive_stream_entries_with_subs(gd_extra, actual_key, profile=profile))
                        except Exception as gd_err:
                            logger.warning(f"rclone Google Drive match failed for {anime_key}: {type(gd_err).__name__}")
                    return {"streams": _finalize_streams(out_streams, profile=profile), "cacheMaxAge": 0}

            meta = await _call_get_anime_meta(provider, ext_id, type)
            movie_name = str(meta.get("name") or meta.get("title") or "").strip()
            fallback_prov = _meta_fallback_provider_safe()
            meta_imdb = str(meta.get("imdb_id") or "").strip()
            if not movie_name and IMDB_ID_RE.match(meta_imdb) and fallback_prov == "cinemeta":
                cm = await get_metadata_from_cinemeta(type, meta_imdb)
                if cm:
                    movie_name = str(cm.get("name") or "").strip()
                    if not meta.get("year") and cm.get("year"):
                        meta = dict(meta)
                        meta["year"] = cm["year"]
            if not movie_name and ov_matches:
                movie_name = (ov_matches[0].get("title") or "").strip()
            year = None
            if meta.get("year"):
                ym = _YEAR_ANY_RE.search(str(meta["year"]))
                if ym:
                    year = int(ym.group(1))
            if year is None and ov_matches and ov_matches[0].get("year"):
                year = ov_matches[0]["year"]
            alt_titles = list(meta.get("alt_titles") or meta.get("aliases") or [])
            if movie_name and not (meta.get("name") or meta.get("title")) and fallback_prov == "tvdb" and _tvdb_enabled_safe():
                tvdb_fb = await _call_search_tvdb_title(movie_name, type, year=year)
                if tvdb_fb:
                    if year is None and tvdb_fb.get("year"):
                        year = tvdb_fb["year"]
                    alt_titles.extend(tvdb_fb.get("alt_titles") or [])
            abs_ep = meta.get("abs_episode") if meta.get("abs_episode") is not None else episode
            if movie_name:
                matcher = VideoMatcher()
                queries_to_run = _pick_bounded_anime_queries(
                    matcher, movie_name, alt_titles, year, type, eff_season, episode
                )
                logger.info(f"Resolved anime {anime_key} -> '{movie_name}'. Searching index ({len(queries_to_run)} queries)...")
                search_results_lists = []
                cooldown_wait = 0
                fatal_auth = False
                bw_cap = False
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
                        if _is_bandwidth_cap_error(se):
                            bw_cap = True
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
                    if gdrive.is_gdrive_enabled() and movie_name:
                        try:
                            gd_fb = await gdrive.gdrive_client.match_title(
                                movie_name, year=year, season=eff_season, episode=episode,
                                media_type=type, alt_titles=alt_titles or None, abs_episode=abs_ep,
                            )
                            if gd_fb:
                                gd_streams = await _build_gdrive_stream_entries_with_subs(gd_fb, actual_key, profile=profile)
                                return {"streams": _finalize_streams(gd_streams, profile=profile), "cacheMaxAge": 0}
                        except Exception as gd_err:
                            logger.warning(f"rclone Google Drive fallback failed for {anime_key}: {type(gd_err).__name__}")
                    if fatal_auth:
                        return _cooldown_response(300, {"streams": []}, kind="fatal")
                    if bw_cap:
                        return _cooldown_response(3600, {"streams": []}, kind="bandwidth")
                    wait_s = cooldown_wait or _tg_cooldown_seconds()
                    if wait_s > 0:
                        return _cooldown_response(wait_s, {"streams": []})

                streams = await _score_and_build_streams(
                    group_tg_messages(tg_results_flat),
                    anime_key,
                    movie_name,
                    year,
                    eff_season,
                    episode,
                    type,
                    actual_key,
                    matcher,
                    tg_results_flat,
                    require_override_match=False,
                    profile=profile,
                    alt_titles=alt_titles,
                    abs_episode=abs_ep,
                )
                if gdrive.is_gdrive_enabled() and movie_name:
                    try:
                        gd_matches = await gdrive.gdrive_client.match_title(
                            movie_name, year=year, season=eff_season, episode=episode,
                            media_type=type, alt_titles=alt_titles or None, abs_episode=abs_ep,
                        )
                        if gd_matches:
                            streams = list(streams) + await _build_gdrive_stream_entries_with_subs(
                                gd_matches, actual_key, profile=profile
                            )
                    except Exception as gd_err:
                        logger.warning(f"rclone Google Drive match failed for {anime_key}: {type(gd_err).__name__}")
                return {"streams": _finalize_streams(streams, profile=profile), "cacheMaxAge": 0}
        except Exception as e:
            if _is_tg_cooldown_error(e):
                return _cooldown_response(getattr(e, "retry_after", _tg_cooldown_seconds()), {"streams": []})
            if _is_tg_fatal_error(e):
                return _cooldown_response(300, {"streams": []}, kind="fatal")
            if _is_bandwidth_cap_error(e):
                return _cooldown_response(getattr(e, "retry_after", 3600), {"streams": []}, kind="bandwidth")
            logger.error(f"Anime metadata search/resolve failed for {stream_id}: {e}")
        return {"streams": [], "cacheMaxAge": 0}

    if _tvdb_enabled_safe() and _is_tvdb_id(stream_id):
        tvdb_num, season, episode = _parse_tvdb_request(stream_id, type)
        if not tvdb_num:
            return {"streams": []}
        tvdb_key = f"tvdb:{tvdb_num}"
        eff_season = season if season is not None else (1 if episode is not None else None)
        try:
            matcher = VideoMatcher()
            tag_rows, tag_local_msgs = _find_local_tagged_messages(
                tvdb_key, type, season=eff_season, episode=episode
            )
            if tag_local_msgs:
                tag_title = (tag_rows[0].get("title") or "").strip() if tag_rows else ""
                tag_year = _coerce_int_opt(tag_rows[0].get("year")) if tag_rows else None
                tag_streams = await _score_and_build_streams(
                    group_tg_messages(tag_local_msgs),
                    tvdb_key,
                    tag_title,
                    tag_year,
                    eff_season,
                    episode,
                    type,
                    actual_key,
                    matcher,
                    tag_local_msgs,
                    require_override_match=False,
                    profile=profile,
                    skip_match_check=True,
                )
                if tag_streams:
                    out_streams = list(tag_streams)
                    if gdrive.is_gdrive_enabled():
                        try:
                            gd_extra = await gdrive.gdrive_client.match_title(
                                tag_title or tag_local_msgs[0].caption or "",
                                year=tag_year, season=season, episode=episode, media_type=type,
                            )
                            if gd_extra:
                                out_streams.extend(await _build_gdrive_stream_entries_with_subs(gd_extra, actual_key, profile=profile))
                        except Exception as gd_err:
                            logger.warning(f"rclone Google Drive match failed for {tvdb_key}: {type(gd_err).__name__}")
                    return {"streams": _finalize_streams(out_streams, profile=profile), "cacheMaxAge": 0}

            meta = await _call_get_tvdb_meta(tvdb_num, type)
            imdb_id = str(meta.get("imdb_id") or "").strip()
            has_imdb = bool(IMDB_ID_RE.match(imdb_id))
            if has_imdb:
                imdb_tag_rows, imdb_tag_msgs = _find_local_tagged_messages(
                    imdb_id, type, season=eff_season, episode=episode
                )
                if imdb_tag_msgs:
                    it_title = (imdb_tag_rows[0].get("title") or "").strip() if imdb_tag_rows else ""
                    it_year = _coerce_int_opt(imdb_tag_rows[0].get("year")) if imdb_tag_rows else None
                    it_streams = await _score_and_build_streams(
                        group_tg_messages(imdb_tag_msgs),
                        imdb_id,
                        it_title,
                        it_year,
                        eff_season,
                        episode,
                        type,
                        actual_key,
                        matcher,
                        imdb_tag_msgs,
                        require_override_match=False,
                        profile=profile,
                        skip_match_check=True,
                    )
                    if it_streams:
                        return {"streams": _finalize_streams(it_streams, profile=profile), "cacheMaxAge": 0}

                ov_matches, ov_local_msgs = _find_local_override_messages(imdb_id, type)
                if ov_local_msgs:
                    ov_title = (ov_matches[0].get("title") or "").strip() if ov_matches else ""
                    ov_year = ov_matches[0].get("year") if ov_matches else None
                    ov_streams = await _score_and_build_streams(
                        group_tg_messages(ov_local_msgs),
                        imdb_id,
                        ov_title,
                        ov_year,
                        eff_season,
                        episode,
                        type,
                        actual_key,
                        matcher,
                        ov_local_msgs,
                        require_override_match=True,
                        profile=profile,
                    )
                    if ov_streams:
                        return {"streams": _finalize_streams(ov_streams, profile=profile), "cacheMaxAge": 0}

            movie_name = str(meta.get("name") or "").strip()
            year = None
            if meta.get("year"):
                ym = _YEAR_ANY_RE.search(str(meta["year"]))
                if ym:
                    year = int(ym.group(1))
            alt_titles = list(meta.get("alt_titles") or [])
            if not movie_name and has_imdb and _meta_fallback_provider_safe() != "none":
                cm = await get_metadata_from_cinemeta(type, imdb_id)
                movie_name = str((cm or {}).get("name") or "").strip()
                if year is None and (cm or {}).get("year"):
                    ym = _YEAR_ANY_RE.search(str(cm["year"]))
                    if ym:
                        year = int(ym.group(1))

            if movie_name:
                queries_to_run = _pick_bounded_anime_queries(
                    matcher, movie_name, alt_titles, year, type, eff_season, episode
                )
                logger.info(f"Resolved TVDB {tvdb_key} -> '{movie_name}'. Searching index ({len(queries_to_run)} queries)...")
                search_results_lists = []
                cooldown_wait = 0
                fatal_auth = False
                bw_cap = False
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
                        if _is_bandwidth_cap_error(se):
                            bw_cap = True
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
                    if gdrive.is_gdrive_enabled() and movie_name:
                        try:
                            gd_fb = await gdrive.gdrive_client.match_title(
                                movie_name, year=year, season=eff_season, episode=episode,
                                media_type=type, alt_titles=alt_titles or None,
                            )
                            if gd_fb:
                                gd_streams = await _build_gdrive_stream_entries_with_subs(gd_fb, actual_key, profile=profile)
                                return {"streams": _finalize_streams(gd_streams, profile=profile), "cacheMaxAge": 0}
                        except Exception as gd_err:
                            logger.warning(f"rclone Google Drive fallback failed for {tvdb_key}: {type(gd_err).__name__}")
                    if fatal_auth:
                        return _cooldown_response(300, {"streams": []}, kind="fatal")
                    if bw_cap:
                        return _cooldown_response(3600, {"streams": []}, kind="bandwidth")
                    wait_s = cooldown_wait or _tg_cooldown_seconds()
                    if wait_s > 0:
                        return _cooldown_response(wait_s, {"streams": []})

                streams = await _score_and_build_streams(
                    group_tg_messages(tg_results_flat),
                    imdb_id if has_imdb else tvdb_key,
                    movie_name,
                    year,
                    eff_season,
                    episode,
                    type,
                    actual_key,
                    matcher,
                    tg_results_flat,
                    require_override_match=False,
                    profile=profile,
                    alt_titles=alt_titles,
                )
                if gdrive.is_gdrive_enabled() and movie_name:
                    try:
                        gd_matches = await gdrive.gdrive_client.match_title(
                            movie_name, year=year, season=eff_season, episode=episode,
                            media_type=type, alt_titles=alt_titles or None,
                        )
                        if gd_matches:
                            streams = list(streams) + await _build_gdrive_stream_entries_with_subs(
                                gd_matches, actual_key, profile=profile
                            )
                    except Exception as gd_err:
                        logger.warning(f"rclone Google Drive match failed for {tvdb_key}: {type(gd_err).__name__}")
                return {"streams": _finalize_streams(streams, profile=profile), "cacheMaxAge": 0}
        except Exception as e:
            if _is_tg_cooldown_error(e):
                return _cooldown_response(getattr(e, "retry_after", _tg_cooldown_seconds()), {"streams": []})
            if _is_tg_fatal_error(e):
                return _cooldown_response(300, {"streams": []}, kind="fatal")
            if _is_bandwidth_cap_error(e):
                return _cooldown_response(getattr(e, "retry_after", 3600), {"streams": []}, kind="bandwidth")
            logger.error(f"TVDB metadata search/resolve failed for {stream_id}: {e}")
        return {"streams": [], "cacheMaxAge": 0}

    if stream_id.startswith("tt"):
        imdb_id, season, episode = _parse_imdb_request(stream_id, type)
        if not imdb_id:
            return {"streams": []}

        try:
            matcher = VideoMatcher()
            tag_rows, tag_local_msgs = _find_local_tagged_messages(
                imdb_id, type, season=season, episode=episode
            )
            if tag_local_msgs:
                tag_title = (tag_rows[0].get("title") or "").strip() if tag_rows else ""
                tag_year = _coerce_int_opt(tag_rows[0].get("year")) if tag_rows else None
                tag_streams = await _score_and_build_streams(
                    group_tg_messages(tag_local_msgs),
                    imdb_id,
                    tag_title,
                    tag_year,
                    season,
                    episode,
                    type,
                    actual_key,
                    matcher,
                    tag_local_msgs,
                    require_override_match=False,
                    profile=profile,
                    skip_match_check=True,
                )
                if tag_streams:
                    out_streams = list(tag_streams)
                    if gdrive.is_gdrive_enabled():
                        try:
                            gd_extra = await gdrive.gdrive_client.match_title(
                                tag_title or tag_local_msgs[0].caption or "",
                                year=tag_year, season=season, episode=episode, media_type=type,
                            )
                            if gd_extra:
                                out_streams.extend(await _build_gdrive_stream_entries_with_subs(gd_extra, actual_key, profile=profile))
                        except Exception as gd_err:
                            logger.warning(f"rclone Google Drive match failed for {imdb_id}: {type(gd_err).__name__}")
                    return {"streams": _finalize_streams(out_streams, profile=profile), "cacheMaxAge": 0}

            ov_matches, ov_local_msgs = _find_local_override_messages(imdb_id, type)
            if ov_local_msgs:
                ov_title = (ov_matches[0].get("title") or "").strip() if ov_matches else ""
                ov_year = ov_matches[0].get("year") if ov_matches else None
                ov_streams = await _score_and_build_streams(
                    group_tg_messages(ov_local_msgs),
                    imdb_id,
                    ov_title,
                    ov_year,
                    season,
                    episode,
                    type,
                    actual_key,
                    matcher,
                    ov_local_msgs,
                    require_override_match=True,
                    profile=profile,
                )
                if ov_streams:
                    out_streams = list(ov_streams)
                    if gdrive.is_gdrive_enabled() and ov_title:
                        try:
                            gd_extra = await gdrive.gdrive_client.match_title(
                                ov_title, year=ov_year, season=season, episode=episode, media_type=type,
                            )
                            if gd_extra:
                                out_streams.extend(await _build_gdrive_stream_entries_with_subs(gd_extra, actual_key, profile=profile))
                        except Exception as gd_err:
                            logger.warning(f"rclone Google Drive match failed for {imdb_id}: {type(gd_err).__name__}")
                    return {"streams": _finalize_streams(out_streams, profile=profile), "cacheMaxAge": 0}

            primary_prov = _meta_primary_provider_safe()
            fallback_prov = _meta_fallback_provider_safe()
            if fallback_prov == "none" and primary_prov not in ("auto", "cinemeta"):
                meta = {}
            else:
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
            alt_titles = []
            if movie_name and not meta.get("name") and fallback_prov == "tvdb" and _tvdb_enabled_safe():
                tvdb_fb = await _call_search_tvdb_title(movie_name, type, year=year)
                if tvdb_fb:
                    if year is None and tvdb_fb.get("year"):
                        year = tvdb_fb["year"]
                    alt_titles = list(tvdb_fb.get("alt_titles") or [])

            if movie_name:
                if type == "series" and season is not None and episode is not None:
                    queries = matcher.make_series_search_queries(movie_name, season, episode)
                else:
                    queries = matcher.make_movie_search_queries(movie_name, year)

                queries_to_run = _pick_bounded_queries(queries, type)
                logger.info(f"Resolved IMDb {imdb_id} -> '{movie_name}'. Searching index ({len(queries_to_run)} queries)...")
                search_results_lists = []
                cooldown_wait = 0
                fatal_auth = False
                bw_cap = False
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
                        if _is_bandwidth_cap_error(se):
                            bw_cap = True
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
                    # Serve Google Drive backup streams during Telegram outages/cooldowns instead of failing with 503
                    if gdrive.is_gdrive_enabled() and movie_name:
                        try:
                            gd_fb = await gdrive.gdrive_client.match_title(
                                movie_name, year=year, season=season, episode=episode,
                                media_type=type, alt_titles=alt_titles or None,
                            )
                            if gd_fb:
                                gd_streams = await _build_gdrive_stream_entries_with_subs(gd_fb, actual_key, profile=profile)
                                return {"streams": _finalize_streams(gd_streams, profile=profile), "cacheMaxAge": 0}
                        except Exception as gd_err:
                            logger.warning(f"rclone Google Drive fallback failed for {imdb_id}: {type(gd_err).__name__}")
                    if fatal_auth:
                        return _cooldown_response(300, {"streams": []}, kind="fatal")
                    if bw_cap:
                        return _cooldown_response(3600, {"streams": []}, kind="bandwidth")
                    wait_s = cooldown_wait or _tg_cooldown_seconds()
                    if wait_s > 0:
                        return _cooldown_response(wait_s, {"streams": []})

                streams = await _score_and_build_streams(
                    group_tg_messages(tg_results_flat),
                    imdb_id,
                    movie_name,
                    year,
                    season,
                    episode,
                    type,
                    actual_key,
                    matcher,
                    tg_results_flat,
                    require_override_match=False,
                    profile=profile,
                    alt_titles=alt_titles or None,
                )
                if gdrive.is_gdrive_enabled() and movie_name:
                    try:
                        gd_matches = await gdrive.gdrive_client.match_title(
                            movie_name,
                            year=year,
                            season=season,
                            episode=episode,
                            media_type=type,
                            alt_titles=alt_titles or None,
                        )
                        if gd_matches:
                            streams = list(streams) + await _build_gdrive_stream_entries_with_subs(
                                gd_matches, actual_key, profile=profile
                            )
                    except Exception as gd_err:
                        logger.warning(f"rclone Google Drive match failed for {imdb_id}: {type(gd_err).__name__}")
                return {"streams": _finalize_streams(streams, profile=profile), "cacheMaxAge": 0}

        except Exception as e:
            if _is_tg_cooldown_error(e):
                return _cooldown_response(getattr(e, "retry_after", _tg_cooldown_seconds()), {"streams": []})
            if _is_tg_fatal_error(e):
                return _cooldown_response(300, {"streams": []}, kind="fatal")
            if _is_bandwidth_cap_error(e):
                return _cooldown_response(getattr(e, "retry_after", 3600), {"streams": []}, kind="bandwidth")
            logger.error(f"Cinemeta search/resolve failed: {e}")

    return {"streams": [], "cacheMaxAge": 0}


async def _resolve_tagged_subtitles(tag_local_msgs: list, actual_key: str) -> list:
    """Resolve companion/local subtitles for explicitly tagged messages with 0 Telegram RPCs."""
    found = []
    seen_ids = set()
    seen_fns = set()
    for msg in tag_local_msgs or []:
        fn = get_message_filename(msg)
        if not fn or not is_video_media(msg, fn):
            continue
        fn_key = fn.strip().lower()
        if fn_key in seen_fns:
            continue
        seen_fns.add(fn_key)
        subs = await find_subtitles_for_video(fn, api_key=actual_key, cached_messages=tag_local_msgs)
        for s in subs or []:
            sid = s.get("id")
            if sid and sid not in seen_ids:
                seen_ids.add(sid)
                found.append(s)
    return found


@app.get("/subtitles/{type}/{id_and_extra:path}.json")
@app.get("/{api_key}/subtitles/{type}/{id_and_extra:path}.json")
async def subtitles_handler(type: str, id_and_extra: str, request: Request, api_key: str = ""):
    actual_key = api_key or request.query_params.get("api_key", "")
    if Config.API_KEY and not _keys_equal(actual_key, Config.API_KEY):
        raise HTTPException(status_code=403, detail="Unauthorized")
    if type not in ("movie", "series"):
        return {"subtitles": []}

    raw_seg = _extract_raw_extra(request, id_and_extra, f"/subtitles/{type}/")
    item_id, raw_extra = _split_subtitles_id_and_extra(id_and_extra)
    _, raw_extra_undec = _split_subtitles_id_and_extra(raw_seg)
    effective_extra = raw_extra_undec if raw_extra_undec is not None else raw_extra

    subtitles = []
    if item_id.startswith("gdrive_"):
        if gdrive.is_gdrive_enabled():
            entry = await gdrive.gdrive_client.get_file_by_id(item_id)
            if entry and entry.get("kind") == "video":
                subs = await gdrive.gdrive_client.find_subtitles_for_video(entry)
                base_url = _addon_url()
                qs = f"?api_key={urllib.parse.quote(actual_key, safe='')}" if actual_key else ""
                for s in subs:
                    safe_fn = urllib.parse.quote(s["name"], safe="")
                    sub_url = f"{base_url}/stream/gdrive-sub/rclone/{s['id']}/{safe_fn}{qs}"
                    if str(getattr(Config, "CF_STREAM_MODE", "off") or "off").strip().lower() == "cloudflare":
                        from catalog import sign_cf_stream_url
                        signed = sign_cf_stream_url(sub_url)
                        if signed:
                            sub_url = signed
                    subtitles.append({
                        "id": s["id"],
                        "url": sub_url,
                        "lang": s.get("lang") or "und",
                    })
        return {"subtitles": subtitles, "cacheMaxAge": 0}
    if item_id.startswith("tgfile_"):
        try:
            base_id, zip_entry = item_id.split("//", 1) if "//" in item_id else (item_id, "")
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
                return _cooldown_response(300, {"subtitles": []}, kind="fatal")
            if _is_bandwidth_cap_error(e):
                return _cooldown_response(getattr(e, "retry_after", 3600), {"subtitles": []}, kind="bandwidth")
            logger.error(f"Failed to resolve subtitles for {item_id}: {e}")

    elif bool(getattr(Config, "ENABLE_ANIME_KITSU", False)) and _is_anime_id(item_id):
        provider, ext_id, season, episode = _parse_anime_request(item_id, type)
        if not provider or not ext_id:
            return {"subtitles": []}
        anime_key = f"{provider}:{ext_id}"
        eff_season = season if season is not None else (1 if episode is not None else None)
        try:
            video_filename = _parse_subtitle_filename(effective_extra)
            _, tag_local_msgs = _find_local_tagged_messages(
                anime_key, type, season=eff_season, episode=episode
            )
            if tag_local_msgs:
                subtitles = await _resolve_tagged_subtitles(tag_local_msgs, actual_key)
                if subtitles or not video_filename:
                    return {"subtitles": subtitles, "cacheMaxAge": 0}
            if video_filename:
                subtitles = await find_subtitles_for_video(video_filename, api_key=actual_key)
            else:
                ov_rows = _call_override_list_for_anime(provider, ext_id, type)
                ov_matches, ov_local_msgs = _find_local_override_messages_for_rows(ov_rows)
                for msg in ov_local_msgs:
                    fn = get_message_filename(msg)
                    if not is_video_media(msg, fn):
                        continue
                    if type == "series" and eff_season is not None and episode is not None:
                        ov_for_msg = get_media_override(f"{fn} {getattr(msg, 'caption', '') or ''}") or get_media_override(fn) or (ov_matches[0] if ov_matches else {})
                        if not _episode_matches_override(fn, ov_for_msg, eff_season, episode):
                            continue
                    video_filename = fn
                    break
                if video_filename:
                    subtitles = await find_subtitles_for_video(
                        video_filename, api_key=actual_key, cached_messages=ov_local_msgs
                    )
                else:
                    meta = await _call_get_anime_meta(provider, ext_id, type)
                    movie_name = str(meta.get("name") or meta.get("title") or "").strip()
                    year = None
                    if meta.get("year"):
                        ym = _YEAR_ANY_RE.search(str(meta["year"]))
                        if ym:
                            year = int(ym.group(1))
                    alt_titles = list(meta.get("alt_titles") or meta.get("aliases") or [])
                    abs_ep = meta.get("abs_episode") if meta.get("abs_episode") is not None else episode
                    if movie_name:
                        matcher = VideoMatcher()
                        tg_results = await tg_client_manager.search_messages(query=movie_name, limit=50)
                        best_fn = ""
                        best_score = -1
                        for msg in tg_results or []:
                            fn = get_message_filename(msg)
                            if not is_video_media(msg, fn):
                                continue
                            sc = _score_match(
                                matcher,
                                fn,
                                getattr(msg, "caption", "") or "",
                                movie_name,
                                year=year,
                                season=eff_season,
                                episode=episode,
                                alt_titles=alt_titles,
                                abs_episode=abs_ep,
                            )
                            if sc >= matcher.score_threshold and sc > best_score:
                                best_score = sc
                                best_fn = fn
                        if best_fn:
                            subtitles = await find_subtitles_for_video(
                                best_fn, api_key=actual_key, cached_messages=tg_results
                            )
        except Exception as e:
            if _is_tg_cooldown_error(e):
                return _cooldown_response(getattr(e, "retry_after", _tg_cooldown_seconds()), {"subtitles": []})
            if _is_tg_fatal_error(e):
                return _cooldown_response(300, {"subtitles": []}, kind="fatal")
            if _is_bandwidth_cap_error(e):
                return _cooldown_response(getattr(e, "retry_after", 3600), {"subtitles": []}, kind="bandwidth")
            logger.error(f"Failed to resolve subtitles for anime ID {item_id}: {e}")

    elif _tvdb_enabled_safe() and _is_tvdb_id(item_id):
        tvdb_num, season, episode = _parse_tvdb_request(item_id, type)
        if not tvdb_num:
            return {"subtitles": []}
        tvdb_key = f"tvdb:{tvdb_num}"
        eff_season = season if season is not None else (1 if episode is not None else None)
        try:
            video_filename = _parse_subtitle_filename(effective_extra)
            _, tag_local_msgs = _find_local_tagged_messages(
                tvdb_key, type, season=eff_season, episode=episode
            )
            if tag_local_msgs:
                subtitles = await _resolve_tagged_subtitles(tag_local_msgs, actual_key)
                if subtitles or not video_filename:
                    return {"subtitles": subtitles, "cacheMaxAge": 0}
            if video_filename:
                subtitles = await find_subtitles_for_video(video_filename, api_key=actual_key)
            else:
                meta = await _call_get_tvdb_meta(tvdb_num, type)
                imdb_id = str(meta.get("imdb_id") or "").strip()
                has_imdb = bool(IMDB_ID_RE.match(imdb_id))
                if has_imdb:
                    _, imdb_tag_msgs = _find_local_tagged_messages(
                        imdb_id, type, season=eff_season, episode=episode
                    )
                    if imdb_tag_msgs:
                        subtitles = await _resolve_tagged_subtitles(imdb_tag_msgs, actual_key)
                        if subtitles:
                            return {"subtitles": subtitles, "cacheMaxAge": 0}
                    ov_matches, ov_local_msgs = _find_local_override_messages(imdb_id, type)
                    for msg in ov_local_msgs:
                        fn = get_message_filename(msg)
                        if not is_video_media(msg, fn):
                            continue
                        if type == "series" and eff_season is not None and episode is not None:
                            ov_for_msg = get_media_override(f"{fn} {getattr(msg, 'caption', '') or ''}") or get_media_override(fn) or (ov_matches[0] if ov_matches else {})
                            if not _episode_matches_override(fn, ov_for_msg, eff_season, episode):
                                continue
                        video_filename = fn
                        break
                    if video_filename:
                        subtitles = await find_subtitles_for_video(
                            video_filename, api_key=actual_key, cached_messages=ov_local_msgs
                        )
                if not subtitles and not video_filename:
                    movie_name = str(meta.get("name") or "").strip()
                    year = None
                    if meta.get("year"):
                        ym = _YEAR_ANY_RE.search(str(meta["year"]))
                        if ym:
                            year = int(ym.group(1))
                    alt_titles = list(meta.get("alt_titles") or [])
                    if not movie_name and has_imdb and _meta_fallback_provider_safe() != "none":
                        cm = await get_metadata_from_cinemeta(type, imdb_id)
                        movie_name = str((cm or {}).get("name") or "").strip()
                        if year is None and (cm or {}).get("year"):
                            ym = _YEAR_ANY_RE.search(str(cm["year"]))
                            if ym:
                                year = int(ym.group(1))
                    if movie_name:
                        matcher = VideoMatcher()
                        tg_results = await tg_client_manager.search_messages(query=movie_name, limit=50)
                        best_fn = ""
                        best_score = -1
                        for msg in tg_results or []:
                            fn = get_message_filename(msg)
                            if not is_video_media(msg, fn):
                                continue
                            sc = _score_match(
                                matcher,
                                fn,
                                getattr(msg, "caption", "") or "",
                                movie_name,
                                year=year,
                                season=eff_season,
                                episode=episode,
                                alt_titles=alt_titles,
                            )
                            if sc >= matcher.score_threshold and sc > best_score:
                                best_score = sc
                                best_fn = fn
                        if best_fn:
                            subtitles = await find_subtitles_for_video(
                                best_fn, api_key=actual_key, cached_messages=tg_results
                            )
        except Exception as e:
            if _is_tg_cooldown_error(e):
                return _cooldown_response(getattr(e, "retry_after", _tg_cooldown_seconds()), {"subtitles": []})
            if _is_tg_fatal_error(e):
                return _cooldown_response(300, {"subtitles": []}, kind="fatal")
            if _is_bandwidth_cap_error(e):
                return _cooldown_response(getattr(e, "retry_after", 3600), {"subtitles": []}, kind="bandwidth")
            logger.error(f"Failed to resolve subtitles for TVDB ID {item_id}: {e}")

    elif item_id.startswith("tt"):
        imdb_id, season, episode = _parse_imdb_request(item_id, type)
        if not imdb_id:
            return {"subtitles": []}

        try:
            video_filename = _parse_subtitle_filename(effective_extra)
            _, tag_local_msgs = _find_local_tagged_messages(
                imdb_id, type, season=season, episode=episode
            )
            if tag_local_msgs:
                subtitles = await _resolve_tagged_subtitles(tag_local_msgs, actual_key)
                if subtitles or not video_filename:
                    return {"subtitles": subtitles, "cacheMaxAge": 0}
            if video_filename:
                subtitles = await find_subtitles_for_video(video_filename, api_key=actual_key)
            else:
                ov_matches, ov_local_msgs = _find_local_override_messages(imdb_id, type)
                for msg in ov_local_msgs:
                    fn = get_message_filename(msg)
                    if not is_video_media(msg, fn):
                        continue
                    if type == "series" and season is not None and episode is not None:
                        ov_for_msg = get_media_override(f"{fn} {getattr(msg, 'caption', '') or ''}") or get_media_override(fn) or (ov_matches[0] if ov_matches else {})
                        if not _episode_matches_override(fn, ov_for_msg, season, episode):
                            continue
                    video_filename = fn
                    break
                if video_filename:
                    subtitles = await find_subtitles_for_video(
                        video_filename, api_key=actual_key, cached_messages=ov_local_msgs
                    )
                else:
                    primary_prov = _meta_primary_provider_safe()
                    fallback_prov = _meta_fallback_provider_safe()
                    if fallback_prov == "none" and primary_prov not in ("auto", "cinemeta"):
                        meta = {}
                    else:
                        meta = await get_metadata_from_cinemeta(type, imdb_id)
                    movie_name = meta.get("name")
                    year = None
                    if meta.get("year"):
                        ym = _YEAR_ANY_RE.search(str(meta["year"]))
                        if ym:
                            year = int(ym.group(1))
                    if movie_name:
                        matcher = VideoMatcher()
                        tg_results = await tg_client_manager.search_messages(query=movie_name, limit=50)
                        best_fn = ""
                        best_score = -1
                        for msg in tg_results or []:
                            fn = get_message_filename(msg)
                            if not is_video_media(msg, fn):
                                continue
                            sc = matcher.calculate_match_score(
                                fn,
                                getattr(msg, "caption", "") or "",
                                movie_name,
                                year=year,
                                season=season,
                                episode=episode,
                            )
                            if sc >= matcher.score_threshold and sc > best_score:
                                best_score = sc
                                best_fn = fn
                        if best_fn:
                            subtitles = await find_subtitles_for_video(
                                best_fn, api_key=actual_key, cached_messages=tg_results
                            )
        except Exception as e:
            if _is_tg_cooldown_error(e):
                return _cooldown_response(getattr(e, "retry_after", _tg_cooldown_seconds()), {"subtitles": []})
            if _is_tg_fatal_error(e):
                return _cooldown_response(300, {"subtitles": []}, kind="fatal")
            if _is_bandwidth_cap_error(e):
                return _cooldown_response(getattr(e, "retry_after", 3600), {"subtitles": []}, kind="bandwidth")
            logger.error(f"Failed to resolve subtitles for IMDb ID {item_id}: {e}")

    return {"subtitles": subtitles, "cacheMaxAge": 0}


def _lookup_cached_gdrive_meta(title: str, mtype: str, year=None) -> dict:
    """Zero-RPC cached metadata lookup (TMDB/Cinemeta/TVDB) to enrich GDrive posters/descriptions."""
    if not title:
        return {}
    try:
        lang = getattr(Config, "TMDB_LANGUAGE", "en-US") or "en-US"
        hit, val = meta_enricher._get_cached_meta(title, mtype, year, lang)
        if hit and isinstance(val, dict):
            return val
    except Exception:
        pass
    return {}


def _build_gdrive_stream_entries(entries: list, actual_key: str = "", profile: str = "") -> list:
    base_url = _addon_url()
    qs_parts = []
    if actual_key:
        qs_parts.append(f"api_key={urllib.parse.quote(actual_key, safe='')}")
    norm_prof = normalize_profile_safe(profile)
    if norm_prof:
        qs_parts.append(f"profile={urllib.parse.quote(norm_prof, safe='')}")
    qs = ("?" + "&".join(qs_parts)) if qs_parts else ""
    out = []
    for entry in entries or []:
        fn = entry["name"]
        safe_fn = urllib.parse.quote(fn, safe="")
        url = f"{base_url}/stream/gdrive/rclone/{entry['id']}/{safe_fn}{qs}"
        res = entry.get("resolution") or ""
        ext_low = str(entry.get("ext") or "").lower()
        web_ready = ext_low in ("mp4", "m4v", "webm")
        badge_bits = [x for x in (res, entry.get("ext"), entry.get("size_str")) if x and x != "Unknown"]
        name_label = f"GDrive · {res}" if res and res != "Unknown" else "GDrive"
        title_line = " · ".join(badge_bits) if badge_bits else "Google Drive (rclone)"
        show_key = (entry.get("show_dir") or entry.get("dir_path") or "root") + ":" + (entry.get("title") or "").lower()
        bh = behavior_hints(
            fn,
            int(entry.get("size") or 0),
            binge_group=f"gdrive-{hashlib.sha256(show_key.encode('utf-8')).hexdigest()[:10]}",
            not_web_ready=not web_ready,
        )
        preview_url = f"{base_url}/preview/gdrive/{entry['id']}{qs}" if base_url else ""
        item = {
            "name": name_label,
            "title": f"{fn}\n[GDrive] {title_line}",
            "url": url,
            "behaviorHints": bh,
        }
        if preview_url:
            item["previewUrl"] = preview_url
        out.append(item)
    return out


async def _build_gdrive_stream_entries_with_subs(entries: list, actual_key: str = "", profile: str = "") -> list:
    items = _build_gdrive_stream_entries(entries, actual_key, profile=profile)
    base_url = _addon_url()
    qs = f"?api_key={urllib.parse.quote(actual_key, safe='')}" if actual_key else ""
    cf_only = str(getattr(Config, "CF_STREAM_MODE", "off") or "off").strip().lower() == "cloudflare"
    from catalog import sign_cf_stream_url
    for entry, item in zip(entries or [], items):
        try:
            subs = await gdrive.gdrive_client.find_subtitles_for_video(entry)
            if subs:
                sub_list = []
                for s in subs:
                    s_url = f"{base_url}/stream/gdrive-sub/rclone/{s['id']}/{urllib.parse.quote(s['name'], safe='')}{qs}"
                    if cf_only:
                        signed = sign_cf_stream_url(s_url)
                        if signed:
                            s_url = signed
                    sub_list.append({"id": s["id"], "url": s_url, "lang": s.get("lang") or "und"})
                item["subtitles"] = sub_list
        except Exception:
            pass
    return items


def _verify_stream_auth(request: Request, api_key: str = "") -> None:
    if getattr(getattr(request, "state", None), "cf_proxy_authed", False):
        return
    actual_key = api_key or request.query_params.get("api_key", "")
    if Config.API_KEY and not _keys_equal(actual_key, Config.API_KEY):
        raise HTTPException(status_code=403, detail="Unauthorized")


@app.api_route("/stream/gdrive/rclone/{file_id}/{filename}", methods=["GET", "HEAD"])
@app.api_route("/{api_key}/stream/gdrive/rclone/{file_id}/{filename}", methods=["GET", "HEAD"])
async def stream_gdrive_file(file_id: str, filename: str, request: Request, api_key: str = ""):
    _verify_stream_auth(request, api_key)
    is_internal = streaming.is_internal_request(request)
    if not is_internal and request.method != "HEAD":
        allowed, bw_info = streaming.check_bandwidth_cap()
        if not allowed:
            return streaming._bandwidth_exceeded_response(bw_info)
    if not gdrive.is_gdrive_enabled():
        raise HTTPException(status_code=404, detail="Google Drive rclone is not enabled")
    entry = await gdrive.gdrive_client.get_file_by_id(file_id)
    if not entry or entry.get("kind") != "video":
        raise HTTPException(status_code=404, detail="Google Drive file not found")

    upstream_url = gdrive.gdrive_client.build_upstream_url(entry["rel_path"])
    fwd_headers = {"Accept-Encoding": "identity"}
    for hdr in ("range", "if-range"):
        val = request.headers.get(hdr)
        if val:
            fwd_headers[hdr] = val

    try:
        upstream = await gdrive.gdrive_client.send_safe_stream_request(
            request.method, upstream_url, headers=fwd_headers
        )
    except BaseException as e:
        if isinstance(e, (asyncio.CancelledError, KeyboardInterrupt)):
            raise
        logger.warning(f"rclone Google Drive upstream error for {file_id}: {gdrive._sanitize_upstream_error(e)}")
        raise HTTPException(status_code=502, detail=gdrive._sanitize_upstream_error(e))

    try:
        upstream_enc = (upstream.headers.get("content-encoding") or "").strip().lower()
        has_encoded_body = bool(upstream_enc and upstream_enc != "identity")
        resp_headers = {
            "Accept-Ranges": upstream.headers.get("accept-ranges", "bytes"),
            "Cache-Control": "no-store",
            "Content-Type": upstream.headers.get("content-type") or entry.get("mime") or "application/octet-stream",
            "Content-Disposition": streaming.content_disposition(entry["name"]),
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Expose-Headers": "Content-Range, Content-Length, Accept-Ranges",
            "X-Content-Type-Options": "nosniff",
        }
        if has_encoded_body:
            resp_headers["Content-Encoding"] = upstream.headers["content-encoding"].strip()
        for hdr in ("content-length", "content-range", "etag", "last-modified"):
            val = upstream.headers.get(hdr)
            if val is not None:
                resp_headers[hdr.title()] = val

        status_code = upstream.status_code
        if request.method == "HEAD":
            await upstream.aclose()
            return Response(status_code=status_code, headers=resp_headers)

        if status_code not in (200, 206, 416):
            raise HTTPException(status_code=502 if status_code >= 500 else status_code, detail="Upstream rclone error")

        is_ok_stream = 200 <= status_code < 300
        if is_ok_stream:
            profile = str(request.query_params.get("profile", "") or getattr(request.state, "profile", "") or "").strip()[:64]
            start_pos = 0
            cr_hdr = upstream.headers.get("content-range", "")
            if cr_hdr.startswith("bytes "):
                try:
                    start_pos = max(0, int(cr_hdr[6:].split("-", 1)[0]))
                except (ValueError, IndexError):
                    start_pos = 0
            streaming.record_play(
                request,
                f"gdrive:{file_id}",
                file_id,
                entry["name"],
                int(entry.get("size") or 0),
                start_pos,
                chat_id=None,
                msg_id=None,
                profile=profile,
            )

        async def _body_iter():
            try:
                async for chunk in upstream.aiter_raw(chunk_size=65536):
                    if chunk:
                        if not is_internal and is_ok_stream:
                            streaming._record_bandwidth_bytes(len(chunk))
                        yield chunk
            finally:
                await upstream.aclose()

        from starlette.background import BackgroundTask
        return StreamingResponse(
            _body_iter(),
            status_code=status_code,
            headers=resp_headers,
            background=BackgroundTask(upstream.aclose),
        )
    except BaseException:
        await upstream.aclose()
        raise


@app.api_route("/stream/gdrive-sub/rclone/{file_id}/{filename}", methods=["GET", "HEAD"])
@app.api_route("/{api_key}/stream/gdrive-sub/rclone/{file_id}/{filename}", methods=["GET", "HEAD"])
async def stream_gdrive_subtitle(file_id: str, filename: str, request: Request, api_key: str = ""):
    _verify_stream_auth(request, api_key)
    is_internal = streaming.is_internal_request(request)
    if not is_internal and request.method != "HEAD":
        allowed, bw_info = streaming.check_bandwidth_cap()
        if not allowed:
            return streaming._bandwidth_exceeded_response(bw_info)
    if not gdrive.is_gdrive_enabled():
        raise HTTPException(status_code=404, detail="Google Drive rclone is not enabled")
    entry = await gdrive.gdrive_client.get_file_by_id(file_id)
    if not entry or entry.get("kind") != "subtitle":
        raise HTTPException(status_code=404, detail="Google Drive subtitle not found")

    upstream_url = gdrive.gdrive_client.build_upstream_url(entry["rel_path"])
    try:
        upstream = await gdrive.gdrive_client.send_safe_stream_request(
            request.method, upstream_url, headers={"Accept-Encoding": "identity"}
        )
    except BaseException as e:
        if isinstance(e, (asyncio.CancelledError, KeyboardInterrupt)):
            raise
        logger.warning(f"rclone Google Drive subtitle upstream error for {file_id}: {gdrive._sanitize_upstream_error(e)}")
        raise HTTPException(status_code=502, detail=gdrive._sanitize_upstream_error(e))

    try:
        if upstream.status_code != 200:
            raise HTTPException(
                status_code=502 if upstream.status_code >= 500 else upstream.status_code,
                detail="Upstream subtitle error",
            )
        headers = {
            "Cache-Control": "no-store",
            "Content-Type": entry.get("mime") or "text/plain; charset=utf-8",
            "Content-Disposition": streaming.content_disposition(entry["name"]),
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Expose-Headers": "X-Subtitle-Encoding",
            "X-Content-Type-Options": "nosniff",
        }
        cl = upstream.headers.get("content-length")
        upstream_enc = (upstream.headers.get("content-encoding") or "").strip().lower()
        if request.method == "HEAD":
            if cl is not None and not (upstream_enc and upstream_enc != "identity"):
                headers["Content-Length"] = cl
            return Response(status_code=200, headers=headers)

        buf = bytearray()
        async for chunk in upstream.aiter_bytes(chunk_size=65536):
            buf.extend(chunk)
            if len(buf) > gdrive._MAX_SUBTITLE_BYTES:
                raise HTTPException(status_code=413, detail="Subtitle file exceeds maximum allowed size")
        raw_content = bytes(buf)
    finally:
        await upstream.aclose()

    lower = entry["name"].lower()
    if lower.endswith(streaming._TEXT_SUB_EXTS) and not (lower.endswith(".sub") and raw_content.startswith(streaming._VOBSUB_PACK_MAGIC)):
        content, enc = streaming.decode_subtitle_to_utf8(raw_content)
        headers["X-Subtitle-Encoding"] = enc
    else:
        content = raw_content
    headers["Content-Length"] = str(len(content))
    if not is_internal and content:
        streaming._record_bandwidth_bytes(len(content))
    return Response(content=content, status_code=200, headers=headers)


if __name__ == "__main__":
    import uvicorn
    dev_reload = os.getenv("DEV_RELOAD", "").strip().lower() in ("1", "true", "yes")
    uvicorn.run("addon:app", host="0.0.0.0", port=Config.PORT, reload=dev_reload, timeout_keep_alive=300)
