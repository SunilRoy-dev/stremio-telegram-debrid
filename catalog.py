import re
import logging
import urllib.parse

import cache
from config import Config
from tg_client import tg_client_manager
from utils import (
    format_size,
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

_MEDIA_ID_RE = re.compile(r"^tgfile_(?:(splitzip|split|zip)_)?(.+)_(\d+(?:,\d+)*)$")
_SHOW_ID_RE = re.compile(r"^tgshow_(.+)_(\d+(?:,\d+)*)$")


def to_int_chat(chat_id):
    try:
        return int(chat_id)
    except (ValueError, TypeError):
        return chat_id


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
        for _, ep in sorted(best_by_se.items()):
            parts_sorted = [m for _, m in sorted(ep["parts_map"].items(), key=lambda item: (item[0], item[1].id))]
            ids = ",".join(str(m.id) for m in parts_sorted)
            vid = f"tgfile_split_{show['chat_id']}_{ids}" if len(parts_sorted) > 1 else f"tgfile_{show['chat_id']}_{ids}"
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


async def find_subtitles_for_video(video_filename: str, api_key: str = "", cached_messages=None) -> list:
    subtitles = []
    search_results = [] if cached_messages is None else cached_messages
    query_param = f"?api_key={urllib.parse.quote(api_key, safe='')}" if api_key else ""

    if cached_messages is None:
        query = get_search_query_from_filename(video_filename)
        if query:
            try:
                search_results = await tg_client_manager.search_messages(query=query, limit=20)
            except Exception as e:
                if _is_tg_circuit_error(e):
                    raise
                logger.error(f"Subtitle search failed for '{query}': {e}")

    seen_msg_ids = set()
    for msg in search_results:
        chat = getattr(msg, "chat", None)
        mid = getattr(msg, "id", None)
        if chat is None or mid is None:
            continue
        key = (chat.id, mid)
        if key in seen_msg_ids:
            continue

        doc = getattr(msg, "document", None) or getattr(msg, "audio", None) or getattr(msg, "video", None)
        if not doc:
            continue

        sub_fn = getattr(doc, "file_name", "") or ""
        if sub_fn.lower().endswith((".srt", ".vtt", ".ass")) and matches_subtitle(video_filename, sub_fn):
            seen_msg_ids.add(key)
            subtitles.append({
                "id": f"tgsub_{chat.id}_{mid}",
                "url": f"{Config.ADDON_URL}/stream/subtitle/{chat.id}/{mid}/{urllib.parse.quote(sub_fn, safe='')}{query_param}",
                "lang": _detect_subtitle_lang(sub_fn),
            })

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


def _cached_hls_summary(chat_id, msg_ids_str: str) -> str:
    """Read already-cached HLS plan metadata without triggering probes or Telegram RPCs."""
    try:
        plan = cache.cache_get("hls_plan", f"{to_int_chat(chat_id)}:{msg_ids_str}")
        if not plan or not isinstance(plan, dict):
            return ""
        bits = []
        dur = _format_duration_short(plan.get("total_duration"))
        if dur:
            bits.append(dur)
        first = (plan.get("parts") or [{}])[0]
        vcodec = (first.get("vcodec") or "").upper()
        acodec = (first.get("acodec") or "").upper()
        if vcodec:
            bits.append(vcodec)
        if acodec:
            bits.append(acodec)
        return " · ".join(bits)
    except Exception:
        return ""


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

    if base_name.lower().endswith(".zip"):
        try:
            entries = await list_zip_files(tg_client_manager.client, parts)
            video_entries = [e for e in entries if is_video_file(e.filename)]
            out = []
            for entry in video_entries:
                entry_res = parse_video_resolution(entry.filename)
                entry_tag = _res_tag(entry_res)
                url = f"{Config.ADDON_URL}/stream/zip/{chat_id}/{msg_ids}/{urllib.parse.quote(entry.filename, safe='')}{qs}"
                subs = await find_subtitles_for_video(entry.filename, api_key=actual_key, cached_messages=cached_messages)
                sz = int(getattr(entry, "file_size", 0) or 0)
                out.append({
                    "name": f"▶ TG ZIP Play{entry_tag}",
                    "title": f"{entry.filename}\n💾 Stream ZIP entry | 📦 {format_size(sz)}",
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
        hls_meta = _cached_hls_summary(chat_id, msg_ids)

        if hls.is_available():
            hls_url = f"{Config.ADDON_URL}/stream/hls/{chat_id}/{msg_ids}/playlist.m3u8{qs}"
            title_meta = f"🎬 HLS combined ({total_parts} parts)"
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

        binge_group = f"tg-parts-{chat_id}-{msg_ids}"
        hls_note = "" if hls.is_available() else " · Install ffmpeg for combined HLS"
        for idx, part_msg in enumerate(parts, start=1):
            media = part_msg.video or part_msg.document or part_msg.audio
            part_fn = get_message_filename(part_msg)
            part_size = getattr(media, "file_size", 0) or 0
            url = f"{Config.ADDON_URL}/stream/file/{chat_id}/{part_msg.id}/{urllib.parse.quote(part_fn, safe='')}{qs}"
            out.append({
                "name": f"▶ TG Play (Part {idx}/{total_parts}){res_tag}",
                "title": (
                    f"{part_fn}\n💾 Part {idx} of {total_parts}{hls_note} | "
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
        "title": f"{base_name}\n💾 Raw concat ({len(parts)} parts) | 📦 {format_size(total_size)}",
        "url": stream_url,
        "subtitles": subs,
        "behaviorHints": _behavior_hints(base_name, total_size),
        "_res_score": res_score,
        "_file_size": total_size,
        "_group_size": total_size,
        "_part_idx": 0,
    }]
