import hashlib
import hmac
import re
import time
import logging
import urllib.parse
from datetime import datetime, timezone

import cache
from config import Config
import metadata as meta_enricher
from metadata import SMART_FILTER_OPTIONS
from tg_client import tg_client_manager
import utils as _utils
from utils import (
    SUBTITLE_EXTS,
    behavior_hints,
    clean_title_prefix,
    extract_series_binge_key,
    format_size,
    get_container_badge,
    get_message_filename,
    get_search_query_from_filename,
    is_ascii_digits,
    is_subtitle_file,
    is_video_file,
    is_video_media,
    make_tg_binge_group,
    matches_subtitle,
    media_size,
    normalize_title,
    parse_season_episode,
    parse_split_info,
    res_tag,
    to_int_chat,
)
from zip_helper import list_zip_files
from streaming import is_standalone_container_parts
import hls
from search_utils import parse_video_resolution, get_resolution_score

logger = logging.getLogger("catalog")

_GENRE_ALIASES = {
    "sci-fi": "science fiction",
    "sci-fi & fantasy": "science fiction",
    "science fiction & fantasy": "science fiction",
    "sci-fi and fantasy": "science fiction",
    "romance": "romance",
    "kids": "family",
    "family": "family",
    "superhero": "action",
}

_SMART_FILTER_SET = {s.lower() for s in SMART_FILTER_OPTIONS}
_RES_FILTER_MAP = {
    "4k": "4K",
    "1080p": "1080p",
    "720p": "720p",
    "480p": "480p",
}
_CONTAINER_FILTER_MAP = {
    "mkv": "MKV",
    "mp4": "MP4",
}

_MEDIA_ID_RE = re.compile(r"^tgfile_(?:(splitzip|split|zip)_)?(.+)_(\d+(?:,\d+)*)$")
_SHOW_ID_RE = re.compile(r"^tgshow_(.+)_(\d+(?:,\d+)*)$")
_YEAR_HINT_RE = re.compile(r"(?<![A-Za-z0-9])(19\d{2}|20[0-3]\d)(?![A-Za-z0-9])")
_UNSUPPORTED_HLS_VCODECS = {"av1", "vp9", "av01", "vp09"}
_FALLBACK_PROFILE_RE = re.compile(r"[^a-z0-9_-]+")

# Backwards-compatible aliases
_res_tag = res_tag
_behavior_hints = behavior_hints


def safe_https_url(url) -> str:
    """Return a stripped URL only when it strictly uses https:// with a valid host."""
    if not isinstance(url, str):
        return ""
    cleaned = url.strip()
    if not cleaned or len(cleaned) > 1000 or not cleaned.lower().startswith("https://"):
        return ""
    if any(ord(c) <= 32 or c in ('"', "'", "<", ">") for c in cleaned):
        return ""
    parsed = urllib.parse.urlsplit(cleaned)
    if parsed.scheme.lower() != "https" or not parsed.hostname or parsed.username or parsed.password:
        return ""
    return cleaned


def normalize_profile_safe(raw) -> str:
    """Sanitize optional watch profile name via cache.normalize_profile when available."""
    if raw is None:
        return ""
    val = str(raw).strip()
    if not val:
        return ""
    fn = getattr(cache, "normalize_profile", None)
    if callable(fn):
        try:
            return str(fn(val) or "").strip()
        except Exception:
            return ""
    cleaned = _FALLBACK_PROFILE_RE.sub("", val.lower())[:32]
    return "" if cleaned in ("", "default") else cleaned


def playback_preset_hint(vcodec: str = "", acodec: str = "", container: str = "", hdr: str = "") -> str:
    """Return '[Direct-Play]' or '[Modern Player]' when codec metadata is known, else ''."""
    if not (vcodec or acodec or hdr):
        return ""
    fn = getattr(_utils, "is_direct_play_friendly", None)
    if not callable(fn):
        return ""
    try:
        result = fn(vcodec, acodec, bool(hdr))
    except Exception:
        return ""
    if isinstance(result, tuple) and len(result) >= 2:
        label = str(result[1] or "").strip()
        return f"[{label}]" if label else ""
    if isinstance(result, bool):
        return "[Direct-Play]" if result else "[Modern Player]"
    return ""


def _normalize_sub_lang_safe(val: str) -> str:
    if not val:
        return ""
    fn = getattr(_utils, "normalize_subtitle_lang", None)
    if callable(fn):
        try:
            res = str(fn(val) or "").strip().lower()
            if res:
                return res
        except Exception:
            pass
    return str(val).strip().lower()


def msg_date_epoch(msg) -> float:
    date = getattr(msg, "date", None)
    if isinstance(date, datetime):
        try:
            return date.timestamp()
        except (OverflowError, OSError, ValueError):
            return 0.0
    if isinstance(date, (int, float)):
        return float(date)
    return 0.0


def epoch_to_iso(epoch: float) -> str:
    try:
        val = float(epoch or 0.0)
        if val <= 0:
            return ""
        return datetime.fromtimestamp(val, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OverflowError, OSError, ValueError, TypeError):
        return ""


def coerce_to_message(item):
    """Convert an indexed message dict into a CachedMessage when needed."""
    if item is None:
        return None
    if isinstance(item, dict):
        d = dict(item)
        if "msg_id" not in d and "id" in d:
            d["msg_id"] = d["id"]
        if "chat_id" not in d or d.get("msg_id") is None:
            return None
        try:
            return cache.dict_to_msg(d)
        except Exception:
            return None
    return item


def is_smart_filter(wanted: str) -> bool:
    return bool(wanted) and wanted.strip().lower() in _SMART_FILTER_SET


def filter_and_sort_smart(items: list, wanted: str) -> list:
    """Filter or sort catalog entries purely from local metadata (0 extra RPCs)."""
    if not wanted or not items:
        return items
    w = wanted.strip().lower()
    if w in _RES_FILTER_MAP:
        target = _RES_FILTER_MAP[w]
        return [
            it for it in items
            if it.get("res") == target or target in (it.get("res_set") or ())
        ]
    if w in _CONTAINER_FILTER_MAP:
        target = _CONTAINER_FILTER_MAP[w]
        return [
            it for it in items
            if it.get("container") == target or target in (it.get("container_set") or ())
        ]
    if w == "split/hls":
        return [it for it in items if bool(it.get("is_split"))]
    if w == "newest":
        return sorted(
            items,
            key=lambda it: (float(it.get("date") or 0.0), int(it.get("sort_id") or 0)),
            reverse=True,
        )
    if w == "by size":
        return sorted(items, key=lambda it: int(it.get("size") or 0), reverse=True)
    return items


def get_media_override(text: str):
    """Safely look up a manual title/IMDb override matching text."""
    fn = getattr(cache, "override_match_text", None)
    if not callable(fn) or not text:
        return None
    try:
        res = fn(text)
        return res if isinstance(res, dict) else None
    except Exception:
        return None


def list_media_overrides_for_imdb(imdb_id: str, media_type: str = "") -> list:
    """Return user-configured overrides whose imdb_id matches the requested ID."""
    if not imdb_id:
        return []
    fn = getattr(cache, "override_list", None)
    if not callable(fn):
        return []
    try:
        rows = fn(limit=500) or []
    except TypeError:
        try:
            rows = fn() or []
        except Exception:
            return []
    except Exception:
        return []
    out = []
    target_id = imdb_id.strip().lower()
    for row in rows:
        if not isinstance(row, dict):
            continue
        rid = str(row.get("imdb_id") or "").strip().lower()
        if rid != target_id:
            continue
        rtype = str(row.get("media_type") or "").strip().lower()
        if media_type and rtype and rtype != media_type.lower():
            continue
        out.append(row)
    return out


def _coerce_int_opt(val):
    """Parse an optional integer (rejecting booleans/empty strings), else return None."""
    if val is None or isinstance(val, bool):
        return None
    s = str(val).strip()
    if not s:
        return None
    try:
        return int(s)
    except (TypeError, ValueError):
        return None


def get_upload_tags_map() -> dict:
    """Return {(str(chat_id), int(msg_id)): tag_dict} from cache.upload_tags_map when available."""
    fn = getattr(cache, "upload_tags_map", None)
    if not callable(fn):
        return {}
    try:
        raw = fn()
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def get_upload_tag(chat_id, msg_id):
    """Safely look up a per-upload tag for (chat_id, msg_id)."""
    fn = getattr(cache, "upload_tag_get", None)
    if not callable(fn) or chat_id is None or msg_id is None:
        return None
    try:
        mid_int = _coerce_int_opt(msg_id)
        if mid_int is None:
            return None
        res = fn(chat_id, mid_int)
        return res if isinstance(res, dict) else None
    except Exception:
        return None


def list_upload_tags_for_id(target_id: str, media_type: str = "", season=None, episode=None) -> list:
    """Return per-upload tag rows linked to target_id (IMDb or anime ID) via cache.upload_tags_for_id."""
    fn = getattr(cache, "upload_tags_for_id", None)
    if not callable(fn) or not target_id:
        return []
    try:
        rows = fn(target_id, media_type=media_type or "", season=season, episode=episode)
        return [r for r in (rows or []) if isinstance(r, dict)]
    except TypeError:
        try:
            rows = fn(target_id, media_type or "", season, episode)
            return [r for r in (rows or []) if isinstance(r, dict)]
        except Exception:
            return []
    except Exception:
        return []


def lookup_tag_in_map(tags_map: dict, chat_id, msg_id):
    """O(1) lookup of a message tag in a preloaded tags_map dict."""
    if not tags_map or chat_id is None or msg_id is None:
        return None
    mid_int = _coerce_int_opt(msg_id)
    if mid_int is None:
        return None
    tag = tags_map.get((str(chat_id), mid_int))
    return tag if isinstance(tag, dict) else None


def merge_tag_and_override(tag, override) -> dict:
    """Combine per-upload tag and fuzzy media_override, with tag taking precedence per field."""
    t = tag if isinstance(tag, dict) else {}
    o = override if isinstance(override, dict) else {}
    if not t and not o:
        return {}
    merged = dict(o)
    for key in ("title", "poster_url", "description", "media_type", "target_id", "imdb_id", "anime_id"):
        val = t.get(key)
        if isinstance(val, str) and val.strip():
            merged[key] = val.strip()
    yr = _coerce_int_opt(t.get("year"))
    if yr is not None:
        merged["year"] = yr
    for key in ("season", "episode"):
        iv = _coerce_int_opt(t.get(key))
        if iv is not None:
            merged[key] = iv
    return merged


def parse_media_id(base_meta_id: str) -> tuple:
    """Return (chat_id, msg_ids_str, is_split) from a tgfile_* or tgshow_* id."""
    m_show = _SHOW_ID_RE.match(base_meta_id)
    if m_show:
        return m_show.group(1), m_show.group(2), False

    m_file = _MEDIA_ID_RE.match(base_meta_id)
    if m_file:
        kind, chat_id, msg_ids_str = m_file.group(1), m_file.group(2), m_file.group(3)
        return chat_id, msg_ids_str, kind in ("split", "splitzip")

    raise ValueError(f"Unrecognized media id: {base_meta_id}")


def _is_tg_circuit_error(exc: Exception) -> bool:
    return type(exc).__name__ in ("TelegramCooldownError", "TelegramFatalAuthError")


async def fetch_messages_by_ids(chat_id, msg_ids_str: str) -> list:
    raw_ids = [int(x.strip()) for x in msg_ids_str.split(",") if is_ascii_digits(x.strip())]
    if not raw_ids:
        return []
    msg_id_list = list(dict.fromkeys(raw_ids))
    chat_val = to_int_chat(chat_id)

    by_id = {}
    missing = []
    for mid in msg_id_list:
        cached_msg = None
        try:
            cached_msg = cache.message_cache_get(chat_val, mid)
        except Exception:
            cached_msg = None
        if cached_msg is not None:
            by_id[mid] = cached_msg
        else:
            missing.append(mid)

    if len(missing) == 1:
        mid = missing[0]
        try:
            msg = await tg_client_manager.get_message(mid, chat_id=chat_val)
            if msg:
                by_id[mid] = msg
        except Exception as e:
            if _is_tg_circuit_error(e):
                raise
            logger.warning(f"Message {mid} unavailable in {chat_id}: {e}")
    elif missing:
        for i in range(0, len(missing), 100):
            batch = missing[i:i + 100]
            try:
                fetched = await tg_client_manager.get_fresh_messages(batch, chat_id=chat_val)
                for msg in fetched or []:
                    if msg and getattr(msg, "id", None) is not None:
                        by_id[msg.id] = msg
            except Exception as e:
                if _is_tg_circuit_error(e):
                    raise
                logger.warning(f"Batch fetch ({len(batch)} ids) failed in {chat_id}: {e}")

    return [by_id[mid] for mid in msg_id_list if mid in by_id]


def stream_qs(actual_key: str, type_str: str = "", profile: str = "") -> str:
    params = []
    if actual_key:
        params.append(f"api_key={urllib.parse.quote(actual_key, safe='')}")
    if type_str in ("movie", "series"):
        params.append(f"type={type_str}")
    clean_prof = normalize_profile_safe(profile)
    if clean_prof:
        params.append(f"profile={urllib.parse.quote(clean_prof, safe='')}")
    return ("?" + "&".join(params)) if params else ""


def build_preview_url(chat_id, msg_ids_str: str, actual_key: str = "", profile: str = "") -> str:
    from config import get_effective_addon_url
    base = get_effective_addon_url()
    if not base:
        return ""
    params = []
    if actual_key:
        params.append(f"api_key={urllib.parse.quote(actual_key, safe='')}")
    clean_prof = normalize_profile_safe(profile)
    if clean_prof:
        params.append(f"profile={urllib.parse.quote(clean_prof, safe='')}")
    qs = ("?" + "&".join(params)) if params else ""
    return f"{base}/preview/{urllib.parse.quote(str(chat_id), safe='')}/{urllib.parse.quote(str(msg_ids_str), safe=',')}{qs}"


_CF_STREAM_KINDS = frozenset({"file", "split", "zip", "subtitle", "hls", "gdrive", "gdrive-sub"})


def is_cf_stream_enabled() -> bool:
    """Return True when Cloudflare Worker stream proxying is configured and active."""
    mode = str(getattr(Config, "CF_STREAM_MODE", "off") or "off").strip().lower()
    if mode not in ("cloudflare", "both"):
        return False
    cf_url = str(getattr(Config, "CF_STREAM_URL", "") or "").strip().rstrip("/")
    if not cf_url.lower().startswith("https://") or not safe_https_url(cf_url):
        return False
    secret = str(getattr(Config, "CF_STREAM_SECRET", "") or "").strip()
    return len(secret) >= 16


def _cf_sign_prefix(path: str) -> str:
    """
    Extract the 4-segment HMAC signing prefix for supported /stream/{kind}/{chat}/{ids}/... paths.
    Matches deployment/cloudflare/worker.js byte-for-byte.
    """
    if not isinstance(path, str) or not path or not path.startswith("/") or path.startswith("//"):
        return ""
    if "\\" in path or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in path):
        return ""
    lower_raw = path.lower()
    if "%00" in lower_raw or "%5c" in lower_raw:
        return ""
    if any(seg in (".", "..") for seg in path.split("/")):
        return ""
    candidate = path
    for _ in range(3):
        decoded = urllib.parse.unquote(candidate)
        if "\\" in decoded or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in decoded):
            return ""
        if any(seg in (".", "..") for seg in decoded.split("/")):
            return ""
        if decoded == candidate:
            break
        candidate = decoded
    raw_segs = path[1:].split("/")
    if len(raw_segs) < 5:
        return ""
    root, kind, seg2, seg3, *rest = raw_segs
    if root != "stream" or kind not in _CF_STREAM_KINDS:
        return ""
    if not seg2 or not seg3 or not "/".join(rest):
        return ""
    for seg in (root, kind, seg2, seg3):
        if seg in (".", ".."):
            return ""
        seg_cur = seg
        for _ in range(3):
            seg_dec = urllib.parse.unquote(seg_cur)
            if (
                "/" in seg_dec
                or "\\" in seg_dec
                or seg_dec in (".", "..")
                or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in seg_dec)
            ):
                return ""
            if seg_dec == seg_cur:
                break
            seg_cur = seg_dec
    return f"/{root}/{kind}/{seg2}/{seg3}"


def sign_cf_stream_url(raw_url: str, ttl_hours: int = None) -> str:
    """
    Rewrite a /stream/... origin URL to an HMAC-signed Cloudflare Worker URL.
    Strips api_key, clamps ttl_hours to 1..168, preserves non-secret query params,
    and appends e=<exp>&s=<32-hex-hmac>. Returns '' if disabled or path is invalid.
    """
    if not is_cf_stream_enabled() or not isinstance(raw_url, str) or not raw_url.strip():
        return ""
    parsed = urllib.parse.urlsplit(raw_url.strip())
    path = parsed.path
    prefix = _cf_sign_prefix(path)
    if not prefix:
        return ""
    secret = str(getattr(Config, "CF_STREAM_SECRET", "") or "").strip()
    if len(secret) < 16:
        return ""
    cf_base = str(getattr(Config, "CF_STREAM_URL", "") or "").strip().rstrip("/")
    raw_ttl = getattr(Config, "CF_STREAM_TTL_HOURS", 24) if ttl_hours is None else ttl_hours
    if isinstance(raw_ttl, bool):
        ttl = 24
    else:
        try:
            ttl = int(raw_ttl)
        except (TypeError, ValueError):
            ttl = 24
    ttl = max(1, min(168, ttl))
    exp = int(time.time()) + ttl * 3600
    sig = hmac.new(
        secret.encode("utf-8"),
        f"{prefix}:{exp}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()[:32]
    kept = [
        (k, v)
        for k, v in urllib.parse.parse_qsl(parsed.query, keep_blank_values=False)
        if k.lower() not in ("api_key", "e", "s")
    ]
    kept.append(("e", str(exp)))
    kept.append(("s", sig))
    return f"{cf_base}{path}?{urllib.parse.urlencode(kept)}"


def apply_cf_stream_mode(streams: list) -> list:
    """Apply CF_STREAM_MODE ('off' | 'cloudflare' | 'both') to Stremio stream entries."""
    if not streams:
        return streams
    mode = str(getattr(Config, "CF_STREAM_MODE", "off") or "off").strip().lower()
    if mode == "off" or not is_cf_stream_enabled():
        return streams

    out = []
    seen_urls = set()
    for item in streams:
        if not isinstance(item, dict):
            out.append(item)
            continue
        raw_url = item.get("url")
        if not isinstance(raw_url, str) or not raw_url.strip():
            out.append(item)
            continue
        cf_url = sign_cf_stream_url(raw_url)
        if not cf_url:
            if raw_url not in seen_urls:
                seen_urls.add(raw_url)
                out.append(item)
            continue

        cf_item = dict(item)
        cf_item["url"] = cf_url
        orig_name = str(cf_item.get("name") or "")
        if "[CF]" not in orig_name:
            cf_item["name"] = f"{orig_name} [CF]".strip()
        orig_title = str(cf_item.get("title") or "")
        if orig_title and "[CF]" not in orig_title:
            lines = orig_title.split("\n", 1)
            if len(lines) == 2:
                cf_item["title"] = f"{lines[0]}\n[CF] {lines[1]}"
            else:
                cf_item["title"] = f"{orig_title} [CF]"
        if isinstance(item.get("behaviorHints"), dict):
            bh = dict(item["behaviorHints"])
            if bh.get("bingeGroup"):
                bh["bingeGroup"] = f"{bh['bingeGroup']}-cf"
            cf_item["behaviorHints"] = bh

        # Sign companion subtitle URLs inside CF stream entries so origin host & API_KEY never leak
        if isinstance(item.get("subtitles"), list) and item["subtitles"]:
            signed_subs = []
            for sub in item["subtitles"]:
                if isinstance(sub, dict) and isinstance(sub.get("url"), str):
                    s_cf = sign_cf_stream_url(sub["url"])
                    if s_cf:
                        sc = dict(sub)
                        sc["url"] = s_cf
                        signed_subs.append(sc)
                        continue
                signed_subs.append(sub)
            cf_item["subtitles"] = signed_subs

        if mode == "cloudflare":
            cf_item.pop("previewUrl", None)
            if cf_url not in seen_urls:
                seen_urls.add(cf_url)
                out.append(cf_item)
        else:
            if cf_url not in seen_urls:
                seen_urls.add(cf_url)
                out.append(cf_item)
            if raw_url not in seen_urls:
                seen_urls.add(raw_url)
                out.append(item)
    return out


def parse_catalog_extra(extra: str) -> dict:
    """Split on literal '&' and '=' before percent-decoding so %26/%3F/%2B survive intact."""
    out = {}
    if not extra:
        return out
    raw = str(extra).split("?", 1)[0]
    params = {}
    for pair in raw.split("&"):
        if not pair:
            continue
        if "=" not in pair:
            continue
        k_raw, v_raw = pair.split("=", 1)
        key = urllib.parse.unquote(k_raw.replace("+", " ")).strip().lower()
        val = urllib.parse.unquote(v_raw.replace("+", " "))
        if key and key not in params:
            params[key] = val
    if "search" in params:
        out["search"] = params["search"].strip()[:200]
    if "genre" in params:
        out["genre"] = params["genre"].strip()[:80]
    if "skip" in params:
        try:
            out["skip"] = max(0, int(params["skip"].strip()))
        except ValueError:
            out["skip"] = 0
    return out


def genre_matches(genres: list, wanted: str) -> bool:
    if not wanted:
        return True
    w = _GENRE_ALIASES.get(wanted.strip().lower(), wanted.strip().lower())
    for g in genres or []:
        gn = _GENRE_ALIASES.get(str(g).strip().lower(), str(g).strip().lower())
        if gn == w or w in gn or gn in w:
            return True
    return False


def _explicit_video_mime(msg) -> str:
    media = getattr(msg, "video", None) or getattr(msg, "document", None) or getattr(msg, "audio", None)
    mime = (getattr(media, "mime_type", None) or "").strip().lower()
    if mime.startswith("video/"):
        return mime
    return ""


def _msg_resolution_hint(msg, fn: str) -> str:
    cap = getattr(msg, "caption", None) or ""
    res = parse_video_resolution(f"{fn} {cap}")
    return "" if res == "Unknown" else res


def _msg_year_hint(fn: str) -> int:
    if not fn:
        return 0
    matches = list(_YEAR_HINT_RE.finditer(fn))
    if not matches:
        return 0
    try:
        return int(matches[-1].group(1))
    except ValueError:
        return 0


def _split_conflicts(parts_input) -> list:
    """
    Guard against accidentally merging parts that carry conflicting explicit
    resolutions, distinct video MIME types, conflicting years, conflicting episode
    tags, or duplicate part numbers. Accepts a dict or list of (part_num, msg).
    """
    if isinstance(parts_input, dict):
        items = sorted(parts_input.items(), key=lambda kv: (kv[0], getattr(kv[1], "id", 0) or 0))
    else:
        items = sorted(parts_input, key=lambda kv: (kv[0], getattr(kv[1], "id", 0) or 0))

    buckets = []
    for part_num, msg in items:
        fn = get_message_filename(msg)
        res = _msg_resolution_hint(msg, fn)
        mime = _explicit_video_mime(msg)
        year = _msg_year_hint(fn)
        se = parse_season_episode(fn)

        placed = False
        for bucket in buckets:
            if part_num in bucket["parts"]:
                continue
            if res and bucket["res"] and res != bucket["res"]:
                continue
            if mime and bucket["mime"] and mime != bucket["mime"]:
                continue
            if year and bucket["year"] and year != bucket["year"]:
                continue
            if se != (None, None) and bucket["se"] != (None, None) and se != bucket["se"]:
                continue
            bucket["parts"][part_num] = msg
            if not bucket["res"] and res:
                bucket["res"] = res
            if not bucket["mime"] and mime:
                bucket["mime"] = mime
            if not bucket["year"] and year:
                bucket["year"] = year
            if bucket["se"] == (None, None) and se != (None, None):
                bucket["se"] = se
            placed = True
            break
        if not placed:
            buckets.append({
                "res": res,
                "mime": mime,
                "year": year,
                "se": se,
                "parts": {part_num: msg},
            })
    return [b["parts"] for b in buckets]


def group_tg_messages(messages: list) -> list:
    """Group multi-part split messages together (sorted numerically by part index) while leaving standalone files as-is."""
    grouped = {}
    standalone = []
    seen_msg_keys = set()

    for msg in messages:
        chat = getattr(msg, "chat", None)
        mid = getattr(msg, "id", None)
        if chat is None or mid is None:
            continue
        msg_key = (str(chat.id), mid)
        if msg_key in seen_msg_keys:
            continue
        seen_msg_keys.add(msg_key)

        media = getattr(msg, "video", None) or getattr(msg, "document", None) or getattr(msg, "audio", None)
        if not media:
            continue

        fn = get_message_filename(msg)
        if is_subtitle_file(fn):
            continue

        base, part = parse_split_info(fn)
        if base and part is not None:
            key = (str(chat.id), base.lower())
            entry = grouped.setdefault(key, {"base_name": base, "items": []})
            entry["items"].append((part, msg))
        else:
            standalone.append(msg)

    results = []
    for data in grouped.values():
        compatible_groups = _split_conflicts(data["items"])
        for g_parts in compatible_groups:
            if len(g_parts) == 1:
                results.append(next(iter(g_parts.values())))
            else:
                sorted_parts = [msg for _, msg in sorted(g_parts.items(), key=lambda kv: (kv[0], kv[1].id))]
                results.append((data["base_name"], sorted_parts))

    results.extend(standalone)
    return results


def build_show_groups(messages: list, tags_map: dict = None) -> list:
    """Group video episode messages into series entries with split parts ordered numerically."""
    shows = {}
    seen_msg_keys = set()
    active_tags = tags_map if isinstance(tags_map, dict) else get_upload_tags_map()

    for msg in messages:
        chat = getattr(msg, "chat", None)
        mid = getattr(msg, "id", None)
        if chat is None or mid is None:
            continue
        msg_key = (str(chat.id), mid)
        if msg_key in seen_msg_keys:
            continue
        seen_msg_keys.add(msg_key)

        tag = lookup_tag_in_map(active_tags, chat.id, mid)
        tag_type = str((tag or {}).get("media_type") or "").strip().lower()
        if tag_type == "movie":
            continue

        fn = get_message_filename(msg)
        if not is_video_media(msg, fn):
            continue
        tag_title = str((tag or {}).get("title") or "").strip()
        if not fn:
            if not tag:
                continue
            fn = tag_title or f"video_{mid}"

        parsed_s, parsed_e = parse_season_episode(fn)
        tag_s = _coerce_int_opt((tag or {}).get("season"))
        tag_e = _coerce_int_opt((tag or {}).get("episode"))
        season = tag_s if tag_s is not None else parsed_s
        episode = tag_e if tag_e is not None else parsed_e
        if tag_type == "series":
            if season is None:
                season = 1
            if episode is None:
                episode = 1
        elif season is None or episode is None:
            continue

        if tag_title:
            title = tag_title
        else:
            raw_prefix = clean_title_prefix(fn) or fn
            base_prefix, _ = parse_split_info(raw_prefix)
            if base_prefix:
                raw_prefix = base_prefix
            title = raw_prefix.replace(".", " ").replace("_", " ")
            title = re.sub(r"\s+", " ", title).strip(" -–—.,([{)]}")
        norm = normalize_title(title)
        if not norm:
            continue

        key = (str(chat.id), norm)
        show = shows.setdefault(
            key,
            {"name": title, "norm": norm, "chat_id": chat.id, "episodes": [], "split_index": {}},
        )
        if tag:
            if tag_title:
                show["name"] = tag_title
            existing_tag = show.get("_tag") or {}
            merged_tag = dict(existing_tag)
            for tkey in ("title", "poster_url", "description", "media_type", "target_id", "imdb_id", "anime_id"):
                tval = tag.get(tkey)
                if isinstance(tval, str) and tval.strip() and not merged_tag.get(tkey):
                    merged_tag[tkey] = tval.strip()
            tyr = _coerce_int_opt(tag.get("year"))
            if tyr is not None and not merged_tag.get("year"):
                merged_tag["year"] = tyr
            if merged_tag:
                show["_tag"] = merged_tag

        base, part = parse_split_info(fn)
        ep_base = (base or fn).lower()
        size = media_size(msg)
        res = _msg_resolution_hint(msg, fn)
        mime = _explicit_video_mime(msg)
        tag_year = _coerce_int_opt((tag or {}).get("year"))
        year = tag_year if tag_year is not None else _msg_year_hint(fn)

        if part is None:
            show["episodes"].append({
                "season": season,
                "episode": episode,
                "base_lower": ep_base,
                "name": base or fn,
                "res": res,
                "mime": mime,
                "year": year,
                "parts_map": {0: msg},
                "is_split": False,
                "size": size,
            })
        else:
            idx_key = (season, episode, ep_base)
            candidates = show["split_index"].setdefault(idx_key, [])
            target = None
            for cand in candidates:
                if (
                    part not in cand["parts_map"]
                    and not (res and cand["res"] and res != cand["res"])
                    and not (mime and cand["mime"] and mime != cand["mime"])
                    and not (year and cand["year"] and year != cand["year"])
                ):
                    target = cand
                    break
            if target is not None:
                target["parts_map"][part] = msg
                target["size"] += size
                if not target["res"] and res:
                    target["res"] = res
                if not target["mime"] and mime:
                    target["mime"] = mime
                if not target["year"] and year:
                    target["year"] = year
            else:
                bucket = {
                    "season": season,
                    "episode": episode,
                    "base_lower": ep_base,
                    "name": base or fn,
                    "res": res,
                    "mime": mime,
                    "year": year,
                    "parts_map": {part: msg},
                    "is_split": True,
                    "size": size,
                }
                candidates.append(bucket)
                show["episodes"].append(bucket)

    out = []
    for show in shows.values():
        show.pop("split_index", None)
        best_by_se = {}
        for ep in show["episodes"]:
            se = (ep["season"], ep["episode"])
            if se not in best_by_se or ep["size"] > best_by_se[se]["size"]:
                best_by_se[se] = ep

        eps = []
        res_set = set()
        container_set = set()
        has_split = False
        total_size = 0
        newest_date = 0.0
        max_msg_id = 0
        binge_group = f"tg-series-{show['chat_id']}-{show['norm']}"
        for _, ep in sorted(best_by_se.items()):
            parts_sorted = [m for _, m in sorted(ep["parts_map"].items(), key=lambda item: (item[0], item[1].id))]
            ids = ",".join(str(m.id) for m in parts_sorted)
            is_ep_split = len(parts_sorted) > 1
            if is_ep_split:
                has_split = True
            if ep.get("res"):
                res_set.add(ep["res"])
            cbadge = get_container_badge(ep["name"], ep.get("mime") or "")
            if cbadge:
                container_set.add(cbadge)
            total_size += int(ep.get("size") or 0)
            ep_date = 0.0
            for pm in parts_sorted:
                dt = msg_date_epoch(pm)
                ep_date = max(ep_date, dt)
                newest_date = max(newest_date, dt)
                max_msg_id = max(max_msg_id, int(getattr(pm, "id", 0) or 0))
            vid = f"tgfile_split_{show['chat_id']}_{ids}" if is_ep_split else f"tgfile_{show['chat_id']}_{ids}"
            ep_item = {
                "season": ep["season"],
                "episode": ep["episode"],
                "id": vid,
                "filename": ep["name"],
                "msg_ids": ids,
                "bingeGroup": binge_group,
            }
            released = epoch_to_iso(ep_date)
            if released:
                ep_item["released"] = released
            eps.append(ep_item)

        if not eps:
            continue
        unique_ids = list(dict.fromkeys(i for e in eps for i in e["msg_ids"].split(",") if i))
        all_ids = ",".join(unique_ids)
        show["meta_id"] = f"tgshow_{show['chat_id']}_{all_ids}"
        show["episodes_list"] = eps
        show["msg_ids_ints"] = [int(i) for i in unique_ids]
        show["res_set"] = res_set
        show["container_set"] = container_set
        show["is_split"] = has_split
        show["size"] = total_size
        show["date"] = newest_date
        show["sort_id"] = max_msg_id
        out.append(show)

    out.sort(key=lambda s: s["name"].lower())
    return out


def _cached_poster_for_title(title: str, kind: str) -> str:
    if not title or kind not in ("movie", "series"):
        return ""
    try:
        lang = getattr(Config, "TMDB_LANGUAGE", "en-US") or "en-US"
        clean_title, yr = meta_enricher.derive_title_year(title)
        for cand_title, cand_year in ((title.strip(), None), (clean_title, yr), (clean_title, None)):
            if not cand_title:
                continue
            hit, info = meta_enricher._get_cached_meta(cand_title, kind, cand_year, lang)
            if hit and isinstance(info, dict) and info.get("poster"):
                return info["poster"]
    except Exception:
        pass
    return ""


def _resolve_latest_show_meta(meta_id: str, fallback_show_id: str, fallback_show_name: str) -> tuple:
    """Resolve rotated/stale tgshow_* IDs via show_map using the episode's message ID."""
    show_id = fallback_show_id
    show_name = fallback_show_name
    if not meta_id or not meta_id.startswith("tgfile_"):
        return show_id, show_name
    try:
        cid, msg_ids_str, _ = parse_media_id(meta_id.split("//", 1)[0])
        first_mid = next((int(x) for x in msg_ids_str.split(",") if is_ascii_digits(x)), None)
        if first_mid is not None:
            mapped_id, mapped_name = cache.show_map_get(to_int_chat(cid), first_mid)
            if mapped_id:
                show_id = mapped_id
            if mapped_name:
                show_name = mapped_name
    except Exception:
        pass
    return show_id, show_name


def build_continue_metas(kind: str, logo_url: str, profile: str = "") -> list:
    metas = []
    seen_ids = set()
    seen_show_names = set()
    clean_prof = normalize_profile_safe(profile)
    try:
        if clean_prof:
            try:
                items = cache.get_continue_watching(kind, 20, profile=clean_prof)
            except TypeError:
                items = cache.get_continue_watching(kind, 20)
        else:
            items = cache.get_continue_watching(kind, 20)
    except Exception:
        items = []

    for it in items:
        try:
            pct = float(it.get("progress_pct", 0) or 0)
        except (TypeError, ValueError):
            pct = 0.0
        if pct <= 0:
            continue

        play_count = int(it.get("play_count", 1) or 1)
        if kind == "series":
            raw_meta_id = it.get("meta_id") or ""
            show_meta_id, show_name = _resolve_latest_show_meta(
                raw_meta_id,
                it.get("show_meta_id") or "",
                it.get("show_name") or "",
            )
            if show_meta_id:
                meta_id = show_meta_id
                name = show_name or it.get("display_name") or "Unknown show"
                show_norm = normalize_title(name)
                if show_norm and show_norm in seen_show_names:
                    continue
                if show_norm:
                    seen_show_names.add(show_norm)
                ov_poster = ""
                if not (it.get("show_poster") or it.get("poster")):
                    ov_row = get_media_override(name)
                    ov_poster = safe_https_url((ov_row or {}).get("poster_url"))
                poster = (
                    it.get("show_poster")
                    or it.get("poster")
                    or ov_poster
                    or _cached_poster_for_title(name, "series")
                    or logo_url
                )
                ep_disp = it.get("display_name", "")
                ep_s, ep_e = parse_season_episode(ep_disp)
                ep_label = f"S{ep_s:02d}E{ep_e:02d}" if (ep_s is not None and ep_e is not None) else ep_disp
                if pct >= 85 and ep_s is not None and ep_e is not None:
                    desc = f"▶ Finished {ep_label} ({pct:.0f}%) · Up next: S{ep_s:02d}E{ep_e + 1:02d} · played {play_count}x"
                else:
                    desc = f"▶ Last watched: {ep_label} · {pct:.0f}% · played {play_count}x"
            else:
                meta_id = raw_meta_id
                name = it.get("display_name") or "Unknown file"
                ov_poster = ""
                if not it.get("poster"):
                    ov_row = get_media_override(name)
                    ov_poster = safe_https_url((ov_row or {}).get("poster_url"))
                poster = it.get("poster") or ov_poster or _cached_poster_for_title(name, "series") or logo_url
                desc = f"▶ {pct:.0f}% watched · played {play_count}x"
        else:
            meta_id = it.get("meta_id")
            name = it.get("display_name") or "Unknown file"
            ov_poster = ""
            if not it.get("poster"):
                ov_row = get_media_override(name)
                ov_poster = safe_https_url((ov_row or {}).get("poster_url"))
            poster = it.get("poster") or ov_poster or _cached_poster_for_title(name, "movie") or logo_url
            desc = f"▶ {pct:.0f}% watched · played {play_count}x"

        if not meta_id or meta_id in seen_ids:
            continue
        seen_ids.add(meta_id)
        metas.append({
            "id": meta_id,
            "type": kind,
            "name": name,
            "poster": poster,
            "description": desc,
        })
    return metas


_SUB_LANG_PATTERNS = (
    (re.compile(r"(?<![a-z])(?:eng|en|english)(?![a-z])", re.IGNORECASE), "eng"),
    (re.compile(r"(?<![a-z])(?:spa|es|spanish|espanol)(?![a-z])", re.IGNORECASE), "spa"),
    (re.compile(r"(?<![a-z])(?:fre|fra|fr|french)(?![a-z])", re.IGNORECASE), "fre"),
    (re.compile(r"(?<![a-z])(?:hin|hi|hindi)(?![a-z])", re.IGNORECASE), "hin"),
    (re.compile(r"(?<![a-z])(?:tam|ta|tamil)(?![a-z])", re.IGNORECASE), "tam"),
    (re.compile(r"(?<![a-z])(?:tel|te|telugu)(?![a-z])", re.IGNORECASE), "tel"),
    (re.compile(r"(?<![a-z])(?:mal|ml|malayalam)(?![a-z])", re.IGNORECASE), "mal"),
    (re.compile(r"(?<![a-z])(?:kan|kn|kannada)(?![a-z])", re.IGNORECASE), "kan"),
    (re.compile(r"(?<![a-z])(?:por|pt|portuguese)(?![a-z])", re.IGNORECASE), "por"),
    (re.compile(r"(?<![a-z])(?:ger|deu|de|german)(?![a-z])", re.IGNORECASE), "ger"),
    (re.compile(r"(?<![a-z])(?:ita|it|italian)(?![a-z])", re.IGNORECASE), "ita"),
    (re.compile(r"(?<![a-z])(?:rus|ru|russian)(?![a-z])", re.IGNORECASE), "rus"),
    (re.compile(r"(?<![a-z])(?:jpn|ja|japanese)(?![a-z])", re.IGNORECASE), "jpn"),
    (re.compile(r"(?<![a-z])(?:kor|ko|korean)(?![a-z])", re.IGNORECASE), "kor"),
    (re.compile(r"(?<![a-z])(?:chi|zho|zh|chinese)(?![a-z])", re.IGNORECASE), "chi"),
    (re.compile(r"(?<![a-z])(?:ara|ar|arabic)(?![a-z])", re.IGNORECASE), "ara"),
    (re.compile(r"(?<![a-z])(?:dut|nld|nl|dutch)(?![a-z])", re.IGNORECASE), "dut"),
    (re.compile(r"(?<![a-z])(?:pol|pl|polish)(?![a-z])", re.IGNORECASE), "pol"),
    (re.compile(r"(?<![a-z])(?:tur|tr|turkish)(?![a-z])", re.IGNORECASE), "tur"),
    (re.compile(r"(?<![a-z])(?:ind|id|indonesian)(?![a-z])", re.IGNORECASE), "ind"),
)


def _detect_subtitle_lang(sub_fn: str) -> str:
    stem = sub_fn.rsplit(".", 1)[0]
    tail = stem[-24:] if len(stem) > 24 else stem
    for pat, code in _SUB_LANG_PATTERNS:
        if pat.search(tail):
            return code
    return "eng"


def _subtitle_base_names(video_filename: str) -> list:
    if not video_filename:
        return []
    clean = re.sub(r"\.0\d{2,3}$", "", video_filename.strip())

    def _strip_vext(name: str) -> str:
        if "." in name:
            stem, ext = name.rsplit(".", 1)
            if ext.lower() in ("mp4", "mkv", "avi", "mov", "wmv", "flv", "webm", "ts", "m2ts", "m4v"):
                return stem.strip()
        return name.strip()

    candidates = []
    exact_stem = _strip_vext(clean)
    if exact_stem:
        candidates.append(exact_stem)
    base, part = parse_split_info(clean)
    if base and part is not None:
        split_stem = _strip_vext(base)
        if split_stem and split_stem.lower() != exact_stem.lower():
            candidates.append(split_stem)
    return candidates


def _extract_sub_entry(item):
    """Return (chat_id, msg_id, sub_filename) from either a message object or an index dict."""
    if item is None:
        return None, None, ""
    if isinstance(item, dict):
        cid = item.get("chat_id")
        mid = item.get("msg_id") if item.get("msg_id") is not None else item.get("id")
        sub_fn = (item.get("file_name") or "").strip()
        return cid, mid, sub_fn
    chat = getattr(item, "chat", None)
    mid = getattr(item, "id", None)
    if chat is None or mid is None:
        return None, None, ""
    doc = getattr(item, "document", None) or getattr(item, "audio", None) or getattr(item, "video", None)
    if not doc:
        return None, None, ""
    sub_fn = (getattr(doc, "file_name", "") or "").strip()
    return chat.id, mid, sub_fn


async def find_subtitles_for_video(video_filename: str, api_key: str = "", cached_messages=None) -> list:
    subtitles = []
    seen_msg_ids = set()
    query_param = f"?api_key={urllib.parse.quote(api_key, safe='')}" if api_key else ""

    def _add_sub(cid, mid, sub_fn: str):
        if cid is None or mid is None or not sub_fn:
            return
        if not sub_fn.lower().endswith(SUBTITLE_EXTS):
            return
        try:
            mid_int = int(mid)
        except (TypeError, ValueError):
            return
        key = (str(cid), mid_int)
        if key in seen_msg_ids:
            return
        seen_msg_ids.add(key)
        from config import get_effective_addon_url
        eff_base = get_effective_addon_url()
        sub_url = f"{eff_base}/stream/subtitle/{cid}/{mid_int}/{urllib.parse.quote(sub_fn, safe='')}{query_param}"
        if str(getattr(Config, "CF_STREAM_MODE", "off") or "off").strip().lower() == "cloudflare":
            signed_sub = sign_cf_stream_url(sub_url)
            if signed_sub:
                sub_url = signed_sub
        subtitles.append({
            "id": f"tgsub_{cid}_{mid_int}",
            "url": sub_url,
            "lang": _detect_subtitle_lang(sub_fn),
        })

    # Zero-RPC companion subtitle lookup from local SQLite index
    companion_fn = getattr(cache, "channel_find_companion_subtitles", None)
    companion_found = False
    if callable(companion_fn):
        for sub_base in _subtitle_base_names(video_filename):
            try:
                companion_rows = companion_fn(sub_base) or []
            except Exception as e:
                logger.debug(f"Companion subtitle lookup failed for '{sub_base}': {e}")
                companion_rows = []
            for row in companion_rows:
                cid, mid, sub_fn = _extract_sub_entry(row)
                if cid is not None and mid is not None and sub_fn.lower().endswith(SUBTITLE_EXTS):
                    before = len(seen_msg_ids)
                    _add_sub(cid, mid, sub_fn)
                    if len(seen_msg_ids) > before:
                        companion_found = True

    search_results = []
    if cached_messages is None:
        if not companion_found:
            query = get_search_query_from_filename(video_filename)
            if query:
                try:
                    search_results = await tg_client_manager.search_messages(query=query, limit=20)
                except Exception as e:
                    if _is_tg_circuit_error(e):
                        raise
                    logger.error(f"Subtitle search failed for '{query}': {e}")
    else:
        search_results = list(cached_messages)

    for msg in search_results:
        if msg is None:
            continue
        cid, mid, sub_fn = _extract_sub_entry(msg)
        if sub_fn and sub_fn.lower().endswith(SUBTITLE_EXTS) and matches_subtitle(video_filename, sub_fn):
            _add_sub(cid, mid, sub_fn)

    pref_raw = (getattr(Config, "PREFERRED_SUB_LANG", "") or "").strip()
    pref_lang = _normalize_sub_lang_safe(pref_raw) if pref_raw else ""
    if pref_lang and len(subtitles) > 1:
        subtitles.sort(
            key=lambda s: 0 if _normalize_sub_lang_safe(s.get("lang", "")) == pref_lang else 1
        )

    return subtitles


def _format_duration_short(seconds: float) -> str:
    try:
        total = int(round(float(seconds or 0)))
    except (TypeError, ValueError):
        return ""
    if total <= 0:
        return ""
    h, rem = divmod(total, 3600)
    m = rem // 60
    if h > 0:
        return f"{h}h {m:02d}m"
    if m > 0:
        return f"{m}m"
    return f"{total}s"


def get_cached_hls_plan(chat_id, msg_ids_str: str) -> dict:
    """Return an already-cached HLS plan dict without triggering probes or Telegram RPCs."""
    try:
        plan = cache.cache_get("hls_plan", f"{to_int_chat(chat_id)}:{msg_ids_str}")
        return plan if isinstance(plan, dict) else {}
    except Exception:
        return {}


def extract_hls_diagnostics(plan: dict) -> dict:
    """Extract normalized codec, HDR, track counts, compatibility flag, and warnings from an hls_plan."""
    if not plan or not isinstance(plan, dict):
        return {
            "vcodec": "",
            "acodec": "",
            "hdr": "",
            "audio_count": 0,
            "sub_count": 0,
            "chapter_count": 0,
            "hls_supported": True,
            "warning": "",
        }
    parts = plan.get("parts") or []
    first = parts[0] if parts and isinstance(parts[0], dict) else {}
    vcodec = str(plan.get("vcodec") or first.get("vcodec") or "").strip().lower()
    acodec = str(plan.get("acodec") or first.get("acodec") or "").strip().lower()
    hdr = str(plan.get("hdr") or first.get("hdr") or "").strip()
    audio_tracks = plan.get("audio_tracks") or []
    subtitle_tracks = plan.get("subtitle_tracks") or []
    chapters = plan.get("chapters") or []

    raw_supported = plan.get("hls_supported")
    if raw_supported is None:
        hls_supported = vcodec not in _UNSUPPORTED_HLS_VCODECS
    else:
        hls_supported = bool(raw_supported)

    warning = str(plan.get("warning") or "").strip()
    if not warning and not hls_supported:
        codec_label = vcodec.upper() if vcodec else "This video codec"
        warning = f"MPEG-TS HLS unsupported for {codec_label} — prefer Direct Part stream"

    return {
        "vcodec": vcodec,
        "acodec": acodec,
        "hdr": hdr,
        "audio_count": len(audio_tracks) if isinstance(audio_tracks, list) else 0,
        "sub_count": len(subtitle_tracks) if isinstance(subtitle_tracks, list) else 0,
        "chapter_count": len(chapters) if isinstance(chapters, list) else 0,
        "hls_supported": hls_supported,
        "warning": warning,
    }


def format_hls_plan_summary(plan: dict) -> str:
    """Format duration, codecs, HDR, multi-audio track count, subtitles, chapters, and warnings."""
    if not plan or not isinstance(plan, dict):
        return ""
    diag = extract_hls_diagnostics(plan)
    bits = []
    dur = _format_duration_short(plan.get("total_duration"))
    if dur:
        bits.append(dur)
    if diag["vcodec"]:
        bits.append(diag["vcodec"].upper())
    if diag["hdr"]:
        bits.append(diag["hdr"])
    if diag["acodec"]:
        bits.append(diag["acodec"].upper())
    if diag["audio_count"] > 1:
        bits.append(f"{diag['audio_count']} audio")
    if diag["sub_count"] > 0:
        n_sub = diag["sub_count"]
        bits.append(f"{n_sub} sub" if n_sub == 1 else f"{n_sub} subs")
    if diag["chapter_count"] > 0:
        n_ch = diag["chapter_count"]
        bits.append(f"{n_ch} chapter" if n_ch == 1 else f"{n_ch} chapters")
    if not diag["hls_supported"]:
        bits.append("⚠ Direct recommended")
    return " · ".join(bits)


def _order_split_parts(parts: list) -> list:
    """Deduplicate by message ID and sort numerically when parts carry distinct split indices."""
    deduped = []
    seen = set()
    for m in parts:
        mid = getattr(m, "id", None)
        if mid is not None and mid in seen:
            continue
        if mid is not None:
            seen.add(mid)
        deduped.append(m)

    parsed = []
    part_nums = set()
    for m in deduped:
        fn = get_message_filename(m)
        _, pnum = parse_split_info(fn)
        if pnum is None or pnum in part_nums:
            return deduped
        part_nums.add(pnum)
        parsed.append((pnum, getattr(m, "id", 0) or 0, m))

    if len(parsed) == len(deduped):
        parsed.sort(key=lambda item: (item[0], item[1]))
        return [item[2] for item in parsed]
    return deduped


async def build_streams_for_split(
    chat_id,
    parts: list,
    base_name: str,
    type_str: str,
    actual_key: str,
    res_label: str = "",
    cached_messages=None,
    entry_filter=None,
    profile: str = "",
    binge_group_base: str = "",
    binge_show_key: str = "",
) -> list:
    """
    Build Stremio stream entries for a multi-part file.
    Raw binary splits (.001/.002, raw chunks, .ts) stitch into one continuous /stream/split/ URL;
    standalone muxed containers (e.g. separate MP4/MKV parts) expose both one combined HLS
    playlist and every individual part in strict numeric order (placing Direct Part streams first
    when cached diagnostics report MPEG-TS incompatibility such as AV1/VP9).
    """
    if not parts:
        return []

    parts = _order_split_parts(parts)
    qs = stream_qs(actual_key, type_str, profile=profile)
    msg_ids = ",".join(str(m.id) for m in parts)
    rtag = res_tag(res_label)
    res_score = get_resolution_score(res_label) if res_label else 0
    container_badge = get_container_badge(base_name, _explicit_video_mime(parts[0]))
    container_suffix = f" · {container_badge}" if container_badge else ""
    preview_url = build_preview_url(chat_id, msg_ids, actual_key, profile=profile)

    if base_name.lower().endswith(".zip"):
        try:
            entries = await list_zip_files(tg_client_manager.client, parts)
            video_entries = [e for e in entries if is_video_file(e.filename)]
            out = []
            for entry in video_entries:
                entry_name = str(entry.filename or "")
                if (
                    not entry_name
                    or entry_name.startswith("/")
                    or "\\" in entry_name
                    or "\x00" in entry_name
                    or any(seg in (".", "..") for seg in entry_name.split("/"))
                ):
                    continue
                if entry_filter is not None and not entry_filter(entry.filename):
                    continue
                entry_res = parse_video_resolution(entry.filename)
                entry_tag = res_tag(entry_res)
                entry_cbadge = get_container_badge(entry.filename)
                entry_csuf = f" · {entry_cbadge}" if entry_cbadge else ""
                from config import get_effective_addon_url
                eff_base = get_effective_addon_url()
                url = f"{eff_base}/stream/zip/{chat_id}/{msg_ids}/{urllib.parse.quote(entry.filename, safe='')}{qs}"
                subs = await find_subtitles_for_video(entry.filename, api_key=actual_key, cached_messages=cached_messages)
                sz = int(getattr(entry, "file_size", 0) or 0)
                zip_show_key = binge_show_key or extract_series_binge_key(entry.filename)
                zip_bg = make_tg_binge_group(chat_id, zip_show_key, entry_res, "zip") if zip_show_key else ""
                stream_item = {
                    "name": f"▶ TG ZIP Play{entry_tag}",
                    "title": (
                        f"{entry.filename}\n"
                        f"💾 Stream ZIP entry{entry_csuf} | 📦 {format_size(sz)}\n"
                        f"⚠ Non-seekable ZIP stream"
                    ),
                    "url": url,
                    "subtitles": subs,
                    "behaviorHints": behavior_hints(entry.filename, sz, binge_group=zip_bg or None),
                    "_res_score": get_resolution_score(entry_res),
                    "_file_size": sz,
                    "_group_size": sz,
                    "_part_idx": 0,
                }
                out.append(stream_item)
            return out
        except Exception as e:
            if _is_tg_circuit_error(e):
                raise
            logger.error(f"Failed inspecting split ZIP {base_name}: {e}")
            return []

    total_size = sum(media_size(m) for m in parts)
    subs = await find_subtitles_for_video(base_name, api_key=actual_key, cached_messages=cached_messages)
    hls_bg = f"{binge_group_base}-hls" if binge_group_base else None
    mhls_bg = f"{binge_group_base}-mhls" if binge_group_base else None
    split_bg = f"{binge_group_base}-split" if binge_group_base else None

    if len(parts) > 1 and await is_standalone_container_parts(chat_id, parts):
        out = []
        total_parts = len(parts)
        hls_plan = get_cached_hls_plan(chat_id, msg_ids)
        hls_diag = extract_hls_diagnostics(hls_plan)
        hls_meta = format_hls_plan_summary(hls_plan)
        preset_hint = playback_preset_hint(hls_diag["vcodec"], hls_diag["acodec"], container_badge, hls_diag["hdr"])
        preset_suffix = f" · {preset_hint}" if preset_hint else ""
        hls_ok = hls_diag["hls_supported"]
        warn_line = f"\n⚠ {hls_diag['warning']}" if hls_diag["warning"] else ""

        hls_entries = []
        if hls.is_available():
            from config import get_effective_addon_url
            eff_base = get_effective_addon_url()
            hls_url = f"{eff_base}/stream/hls/{chat_id}/{msg_ids}/playlist.m3u8{qs}"
            title_meta = f"🎬 HLS combined ({total_parts} parts){container_suffix}"
            if hls_meta:
                title_meta += f" · {hls_meta}"
            if preset_suffix:
                title_meta += preset_suffix
            warn_tag = " ⚠" if not hls_ok else ""
            item = {
                "name": f"▶ TG Play [HLS · {total_parts} Parts]{rtag}{warn_tag}",
                "title": f"{base_name}\n{title_meta} | 📦 {format_size(total_size)}{warn_line}",
                "url": hls_url,
                "subtitles": subs,
                "behaviorHints": behavior_hints(base_name, total_size, binge_group=hls_bg),
                "_res_score": res_score,
                "_file_size": total_size,
                "_group_size": total_size,
                "_part_idx": 0 if hls_ok else 900,
            }
            if preview_url:
                item["previewUrl"] = preview_url
            hls_entries.append(item)

            if hls_diag["audio_count"] > 1:
                from config import get_effective_addon_url
                eff_base = get_effective_addon_url()
                master_url = f"{eff_base}/stream/hls/{chat_id}/{msg_ids}/master.m3u8{qs}"
                master_meta = f"🎧 Multi-Audio HLS ({hls_diag['audio_count']} tracks · {total_parts} parts){container_suffix}"
                if hls_meta:
                    master_meta += f" · {hls_meta}"
                if preset_suffix:
                    master_meta += preset_suffix
                m_item = {
                    "name": f"▶ TG Play [Multi-Audio HLS · {hls_diag['audio_count']} Tracks]{rtag}{warn_tag}",
                    "title": f"{base_name}\n{master_meta} | 📦 {format_size(total_size)}{warn_line}",
                    "url": master_url,
                    "subtitles": subs,
                    "behaviorHints": behavior_hints(base_name, total_size, binge_group=mhls_bg),
                    "_res_score": res_score,
                    "_file_size": total_size,
                    "_group_size": total_size,
                    "_part_idx": 0.5 if hls_ok else 901,
                }
                if preview_url:
                    m_item["previewUrl"] = preview_url
                hls_entries.append(m_item)

        part_entries = []
        binge_group = f"tg-parts-{chat_id}-{msg_ids}"
        hls_note = "" if hls.is_available() else " · Install ffmpeg for combined HLS"
        rec_note = " · Recommended" if (hls.is_available() and not hls_ok) else ""
        for idx, part_msg in enumerate(parts, start=1):
            part_fn = get_message_filename(part_msg)
            part_size = media_size(part_msg)
            part_cbadge = get_container_badge(part_fn, _explicit_video_mime(part_msg))
            part_csuf = f" · {part_cbadge}" if part_cbadge else ""
            part_preset = playback_preset_hint(hls_diag["vcodec"], hls_diag["acodec"], part_cbadge, hls_diag["hdr"])
            part_psuf = f" · {part_preset}" if part_preset else ""
            from config import get_effective_addon_url
            eff_base = get_effective_addon_url()
            url = f"{eff_base}/stream/file/{chat_id}/{part_msg.id}/{urllib.parse.quote(part_fn, safe='')}{qs}"
            p_item = {
                "name": f"▶ TG Play (Part {idx}/{total_parts}){rtag}",
                "title": (
                    f"{part_fn}\n💾 Part {idx} of {total_parts}{part_csuf}{part_psuf}{hls_note}{rec_note} | "
                    f"📦 {format_size(part_size)} (total {format_size(total_size)})"
                ),
                "url": url,
                "subtitles": subs,
                "behaviorHints": behavior_hints(part_fn, part_size, binge_group=binge_group),
                "_res_score": res_score,
                "_file_size": part_size,
                "_group_size": total_size,
                "_part_idx": idx if hls_ok else idx * 0.01,
            }
            if preview_url:
                p_item["previewUrl"] = preview_url
            part_entries.append(p_item)

        if hls_ok:
            out.extend(hls_entries)
            out.extend(part_entries)
        else:
            out.extend(part_entries)
            out.extend(hls_entries)
        return out

    from config import get_effective_addon_url
    eff_base = get_effective_addon_url()
    stream_url = f"{eff_base}/stream/split/{chat_id}/{msg_ids}/{urllib.parse.quote(base_name, safe='')}{qs}"
    raw_item = {
        "name": f"▶ TG Play (Split · {len(parts)} Parts){rtag}",
        "title": (
            f"{base_name}\n"
            f"💾 Raw binary concat ({len(parts)} parts){container_suffix} | 📦 {format_size(total_size)}\n"
            f"⚠ Raw concat split · seeking depends on container"
        ),
        "url": stream_url,
        "subtitles": subs,
        "behaviorHints": behavior_hints(base_name, total_size, binge_group=split_bg),
        "_res_score": res_score,
        "_file_size": total_size,
        "_group_size": total_size,
        "_part_idx": 0,
    }
    if preview_url:
        raw_item["previewUrl"] = preview_url
    return [raw_item]
