import re
import logging
import urllib.parse
from datetime import datetime

import cache
from config import Config
from metadata import SMART_FILTER_OPTIONS
from tg_client import tg_client_manager
from utils import (
    format_size,
    get_container_badge,
    get_message_filename,
    get_search_query_from_filename,
    is_subtitle_file,
    is_video_file,
    matches_subtitle,
    normalize_title,
    parse_season_episode,
    parse_split_info,
    clean_title_prefix,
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


def to_int_chat(chat_id):
    try:
        return int(chat_id)
    except (ValueError, TypeError):
        return chat_id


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
    raw_ids = [int(x.strip()) for x in msg_ids_str.split(",") if x.strip().isdigit()]
    if not raw_ids:
        return []
    # Deduplicate while preserving order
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


def stream_qs(actual_key: str, type_str: str = "") -> str:
    params = []
    if actual_key:
        params.append(f"api_key={urllib.parse.quote(actual_key, safe='')}")
    if type_str in ("movie", "series"):
        params.append(f"type={type_str}")
    return ("?" + "&".join(params)) if params else ""


def parse_catalog_extra(extra: str) -> dict:
    out = {}
    if not extra:
        return out
    decoded = urllib.parse.unquote(extra)
    if "?" in decoded:
        decoded = decoded.split("?", 1)[0]
    try:
        params = urllib.parse.parse_qs(decoded)
    except Exception:
        return out
    if "search" in params:
        out["search"] = params["search"][0].strip()[:200]
    if "genre" in params:
        out["genre"] = params["genre"][0].strip()[:80]
    if "skip" in params:
        try:
            out["skip"] = max(0, int(params["skip"][0]))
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


def _split_conflicts(parts_dict: dict) -> list:
    """
    Guard against accidentally merging parts that carry conflicting explicit
    resolutions (e.g. 1080p vs 720p in captions) or distinct video MIME types.
    Returns list of compatible parts dicts (usually length 1).
    """
    buckets = []
    for part_num, msg in sorted(parts_dict.items(), key=lambda kv: (kv[0], kv[1].id)):
        fn = get_message_filename(msg)
        res = _msg_resolution_hint(msg, fn)
        mime = _explicit_video_mime(msg)

        placed = False
        for bucket in buckets:
            if part_num in bucket["parts"]:
                continue
            if res and bucket["res"] and res != bucket["res"]:
                continue
            if mime and bucket["mime"] and mime != bucket["mime"]:
                continue
            bucket["parts"][part_num] = msg
            if not bucket["res"] and res:
                bucket["res"] = res
            if not bucket["mime"] and mime:
                bucket["mime"] = mime
            placed = True
            break
        if not placed:
            buckets.append({"res": res, "mime": mime, "parts": {part_num: msg}})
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
            entry = grouped.setdefault(key, {"base_name": base, "parts": {}, "extras": []})
            if part not in entry["parts"]:
                entry["parts"][part] = msg
            else:
                entry["extras"].append(msg)
        else:
            standalone.append(msg)

    results = []
    for data in grouped.values():
        compatible_groups = _split_conflicts(data["parts"])
        for g_parts in compatible_groups:
            if len(g_parts) == 1:
                results.append(next(iter(g_parts.values())))
            else:
                sorted_parts = [msg for _, msg in sorted(g_parts.items(), key=lambda kv: (kv[0], kv[1].id))]
                results.append((data["base_name"], sorted_parts))
        for extra_msg in data["extras"]:
            standalone.append(extra_msg)

    results.extend(standalone)
    return results


def build_show_groups(messages: list) -> list:
    """Group episode messages into series entries with split parts ordered numerically."""
    shows = {}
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
        if not media or getattr(msg, "audio", None):
            continue
        fn = get_message_filename(msg)
        if not fn or is_subtitle_file(fn):
            continue
        season, episode = parse_season_episode(fn)
        if season is None or episode is None:
            continue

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
        show = shows.setdefault(key, {"name": title, "chat_id": chat.id, "episodes": []})
        base, part = parse_split_info(fn)
        ep_base = (base or fn).lower()
        size = getattr(media, "file_size", 0) or 0
        res = _msg_resolution_hint(msg, fn)
        mime = _explicit_video_mime(msg)

        if part is None:
            show["episodes"].append({
                "season": season,
                "episode": episode,
                "base_lower": ep_base,
                "name": base or fn,
                "res": res,
                "mime": mime,
                "parts_map": {0: msg},
                "is_split": False,
                "size": size,
            })
        else:
            target = None
            for cand in show["episodes"]:
                if (
                    cand["is_split"]
                    and cand["season"] == season
                    and cand["episode"] == episode
                    and cand["base_lower"] == ep_base
                    and part not in cand["parts_map"]
                    and not (res and cand["res"] and res != cand["res"])
                    and not (mime and cand["mime"] and mime != cand["mime"])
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
            else:
                show["episodes"].append({
                    "season": season,
                    "episode": episode,
                    "base_lower": ep_base,
                    "name": base or fn,
                    "res": res,
                    "mime": mime,
                    "parts_map": {part: msg},
                    "is_split": True,
                    "size": size,
                })

    out = []
    for show in shows.values():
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
            for pm in parts_sorted:
                newest_date = max(newest_date, msg_date_epoch(pm))
                max_msg_id = max(max_msg_id, int(getattr(pm, "id", 0) or 0))
            vid = f"tgfile_split_{show['chat_id']}_{ids}" if is_ep_split else f"tgfile_{show['chat_id']}_{ids}"
            eps.append({
                "season": ep["season"],
                "episode": ep["episode"],
                "id": vid,
                "filename": ep["name"],
                "msg_ids": ids,
            })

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


def build_continue_metas(kind: str, logo_url: str) -> list:
    metas = []
    seen_ids = set()
    seen_show_names = set()
    try:
        items = cache.get_continue_watching(kind, 20)
    except Exception:
        items = []

    for it in items:
        if kind == "series" and it.get("show_meta_id"):
            meta_id = it["show_meta_id"]
            name = it.get("show_name") or it.get("display_name") or "Unknown show"
            show_norm = normalize_title(name)
            # Deduplicate shows when newly uploaded episodes rotate tgshow_<ids>
            if show_norm and show_norm in seen_show_names:
                continue
            if show_norm:
                seen_show_names.add(show_norm)
            poster = it.get("show_poster") or it.get("poster") or logo_url
            desc = (
                f"▶ Last watched: {it.get('display_name', '')} · "
                f"{it.get('progress_pct', 0)}% · played {it.get('play_count', 1)}x"
            )
        else:
            meta_id = it.get("meta_id")
            name = it.get("display_name") or "Unknown file"
            poster = it.get("poster") or logo_url
            desc = f"▶ {it.get('progress_pct', 0)}% watched · played {it.get('play_count', 1)}x"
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
        if not sub_fn.lower().endswith((".srt", ".vtt", ".ass")):
            return
        key = (str(cid), int(mid))
        if key in seen_msg_ids:
            return
        seen_msg_ids.add(key)
        subtitles.append({
            "id": f"tgsub_{cid}_{mid}",
            "url": f"{Config.ADDON_URL}/stream/subtitle/{cid}/{mid}/{urllib.parse.quote(sub_fn, safe='')}{query_param}",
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
                if cid is not None and mid is not None and sub_fn.lower().endswith((".srt", ".vtt", ".ass")):
                    before = len(seen_msg_ids)
                    _add_sub(cid, mid, sub_fn)
                    if len(seen_msg_ids) > before:
                        companion_found = True

    search_results = [] if cached_messages is None else cached_messages
    if cached_messages is None and not companion_found:
        query = get_search_query_from_filename(video_filename)
        if query:
            try:
                search_results = await tg_client_manager.search_messages(query=query, limit=20)
            except Exception as e:
                if _is_tg_circuit_error(e):
                    raise
                logger.error(f"Subtitle search failed for '{query}': {e}")

    for msg in search_results:
        cid, mid, sub_fn = _extract_sub_entry(msg)
        if sub_fn and matches_subtitle(video_filename, sub_fn):
            _add_sub(cid, mid, sub_fn)

    return subtitles


def _res_tag(res_label: str) -> str:
    if not res_label or res_label == "Unknown":
        return ""
    return f" [{res_label}]"


def _behavior_hints(filename: str = "", video_size: int = 0, binge_group: str = None) -> dict:
    hints = {"notWebReady": True}
    if filename:
        hints["filename"] = filename
    try:
        sz = int(video_size or 0)
        if sz > 0:
            hints["videoSize"] = sz
    except (TypeError, ValueError):
        pass
    if binge_group:
        hints["bingeGroup"] = binge_group
    return hints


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


def format_hls_plan_summary(plan: dict) -> str:
    """Format duration, codecs, multi-audio track count, subtitles, and chapters from a cached plan."""
    if not plan or not isinstance(plan, dict):
        return ""
    bits = []
    dur = _format_duration_short(plan.get("total_duration"))
    if dur:
        bits.append(dur)
    first = (plan.get("parts") or [{}])[0]
    if isinstance(first, dict):
        vcodec = (first.get("vcodec") or "").upper()
        acodec = (first.get("acodec") or "").upper()
        if vcodec:
            bits.append(vcodec)
        if acodec:
            bits.append(acodec)
    audio_tracks = plan.get("audio_tracks") or []
    if isinstance(audio_tracks, list) and len(audio_tracks) > 1:
        bits.append(f"{len(audio_tracks)} audio")
    subtitle_tracks = plan.get("subtitle_tracks") or []
    if isinstance(subtitle_tracks, list) and len(subtitle_tracks) > 0:
        n_sub = len(subtitle_tracks)
        bits.append(f"{n_sub} sub" if n_sub == 1 else f"{n_sub} subs")
    chapters = plan.get("chapters") or []
    if isinstance(chapters, list) and len(chapters) > 0:
        n_ch = len(chapters)
        bits.append(f"{n_ch} chapter" if n_ch == 1 else f"{n_ch} chapters")
    return " · ".join(bits)


def _cached_hls_summary(chat_id, msg_ids_str: str) -> str:
    """Read already-cached HLS plan metadata without triggering probes or Telegram RPCs."""
    return format_hls_plan_summary(get_cached_hls_plan(chat_id, msg_ids_str))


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
        base, pnum = parse_split_info(fn)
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
) -> list:
    """
    Build Stremio stream entries for a multi-part file.
    Raw binary splits (.001/.002, raw chunks, .ts) stitch into one continuous /stream/split/ URL;
    standalone muxed containers (e.g. separate MP4/MKV parts) expose both one combined HLS
    playlist and every individual part in strict numeric order.
    """
    if not parts:
        return []

    parts = _order_split_parts(parts)
    qs = stream_qs(actual_key, type_str)
    msg_ids = ",".join(str(m.id) for m in parts)
    res_tag = _res_tag(res_label)
    res_score = get_resolution_score(res_label) if res_label else 0
    container_badge = get_container_badge(base_name, _explicit_video_mime(parts[0]))
    container_suffix = f" · {container_badge}" if container_badge else ""

    if base_name.lower().endswith(".zip"):
        try:
            entries = await list_zip_files(tg_client_manager.client, parts)
            video_entries = [e for e in entries if is_video_file(e.filename)]
            out = []
            for entry in video_entries:
                entry_res = parse_video_resolution(entry.filename)
                entry_tag = _res_tag(entry_res)
                entry_cbadge = get_container_badge(entry.filename)
                entry_csuf = f" · {entry_cbadge}" if entry_cbadge else ""
                url = f"{Config.ADDON_URL}/stream/zip/{chat_id}/{msg_ids}/{urllib.parse.quote(entry.filename, safe='')}{qs}"
                subs = await find_subtitles_for_video(entry.filename, api_key=actual_key, cached_messages=cached_messages)
                sz = int(getattr(entry, "file_size", 0) or 0)
                out.append({
                    "name": f"▶ TG ZIP Play{entry_tag}",
                    "title": f"{entry.filename}\n💾 Stream ZIP entry{entry_csuf} | 📦 {format_size(sz)}",
                    "url": url,
                    "subtitles": subs,
                    "behaviorHints": _behavior_hints(entry.filename, sz),
                    "_res_score": get_resolution_score(entry_res),
                    "_file_size": sz,
                    "_group_size": sz,
                    "_part_idx": 0,
                })
            return out
        except Exception as e:
            if _is_tg_circuit_error(e):
                raise
            logger.error(f"Failed inspecting split ZIP {base_name}: {e}")
            return []

    total_size = sum(
        (getattr(m.video or m.document or m.audio, "file_size", 0) or 0)
        for m in parts
        if (m.video or m.document or m.audio)
    )
    subs = await find_subtitles_for_video(base_name, api_key=actual_key, cached_messages=cached_messages)

    if len(parts) > 1 and await is_standalone_container_parts(chat_id, parts):
        # Each part is its own MP4/MKV container: stitch them via HLS so Stremio
        # plays the full combined duration continuously with full seeking, and keep
        # individual parts below as fallback.
        out = []
        total_parts = len(parts)
        hls_plan = get_cached_hls_plan(chat_id, msg_ids)
        hls_meta = format_hls_plan_summary(hls_plan)
        audio_tracks = hls_plan.get("audio_tracks") or []

        if hls.is_available():
            hls_url = f"{Config.ADDON_URL}/stream/hls/{chat_id}/{msg_ids}/playlist.m3u8{qs}"
            title_meta = f"🎬 HLS combined ({total_parts} parts){container_suffix}"
            if hls_meta:
                title_meta += f" · {hls_meta}"
            out.append({
                "name": f"▶ TG Play [HLS · {total_parts} Parts]{res_tag}",
                "title": f"{base_name}\n{title_meta} | 📦 {format_size(total_size)}",
                "url": hls_url,
                "subtitles": subs,
                "behaviorHints": _behavior_hints(base_name, total_size),
                "_res_score": res_score,
                "_file_size": total_size,
                "_group_size": total_size,
                "_part_idx": 0,
            })

            if isinstance(audio_tracks, list) and len(audio_tracks) > 1:
                master_url = f"{Config.ADDON_URL}/stream/hls/{chat_id}/{msg_ids}/master.m3u8{qs}"
                master_meta = f"🎧 Multi-Audio HLS ({len(audio_tracks)} tracks · {total_parts} parts){container_suffix}"
                if hls_meta:
                    master_meta += f" · {hls_meta}"
                out.append({
                    "name": f"▶ TG Play [Multi-Audio HLS · {len(audio_tracks)} Tracks]{res_tag}",
                    "title": f"{base_name}\n{master_meta} | 📦 {format_size(total_size)}",
                    "url": master_url,
                    "subtitles": subs,
                    "behaviorHints": _behavior_hints(base_name, total_size),
                    "_res_score": res_score,
                    "_file_size": total_size,
                    "_group_size": total_size,
                    "_part_idx": 0.5,
                })

        binge_group = f"tg-parts-{chat_id}-{msg_ids}"
        hls_note = "" if hls.is_available() else " · Install ffmpeg for combined HLS"
        for idx, part_msg in enumerate(parts, start=1):
            media = part_msg.video or part_msg.document or part_msg.audio
            part_fn = get_message_filename(part_msg)
            part_size = getattr(media, "file_size", 0) or 0
            part_cbadge = get_container_badge(part_fn, _explicit_video_mime(part_msg))
            part_csuf = f" · {part_cbadge}" if part_cbadge else ""
            url = f"{Config.ADDON_URL}/stream/file/{chat_id}/{part_msg.id}/{urllib.parse.quote(part_fn, safe='')}{qs}"
            out.append({
                "name": f"▶ TG Play (Part {idx}/{total_parts}){res_tag}",
                "title": (
                    f"{part_fn}\n💾 Part {idx} of {total_parts}{part_csuf}{hls_note} | "
                    f"📦 {format_size(part_size)} (total {format_size(total_size)})"
                ),
                "url": url,
                "subtitles": subs,
                "behaviorHints": _behavior_hints(part_fn, part_size, binge_group=binge_group),
                "_res_score": res_score,
                "_file_size": part_size,
                "_group_size": total_size,
                "_part_idx": idx,
            })
        return out

    stream_url = f"{Config.ADDON_URL}/stream/split/{chat_id}/{msg_ids}/{urllib.parse.quote(base_name, safe='')}{qs}"
    return [{
        "name": f"▶ TG Play (Split · {len(parts)} Parts){res_tag}",
        "title": f"{base_name}\n💾 Raw concat ({len(parts)} parts){container_suffix} | 📦 {format_size(total_size)}",
        "url": stream_url,
        "subtitles": subs,
        "behaviorHints": _behavior_hints(base_name, total_size),
        "_res_score": res_score,
        "_file_size": total_size,
        "_group_size": total_size,
        "_part_idx": 0,
    }]
