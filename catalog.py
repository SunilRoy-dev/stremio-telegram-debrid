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


async def fetch_messages_by_ids(chat_id, msg_ids_str: str) -> list:
    msg_id_list = [int(x.strip()) for x in msg_ids_str.split(",") if x.strip().isdigit()]
    if not msg_id_list:
        return []
    chat_val = to_int_chat(chat_id)
    messages = []
    for msg_id in msg_id_list:
        try:
            msg = await tg_client_manager.get_message(msg_id, chat_id=chat_val)
            if msg:
                messages.append(msg)
        except Exception as e:
            logger.warning(f"Message {msg_id} unavailable in {chat_id}: {e}")
    return messages


def stream_qs(actual_key: str, type_str: str = "") -> str:
    params = []
    if actual_key:
        params.append(f"api_key={urllib.parse.quote(actual_key)}")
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
        out["search"] = params["search"][0]
    if "genre" in params:
        out["genre"] = params["genre"][0]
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


def group_tg_messages(messages: list) -> list:
    """Group multi-part split messages together (sorted by part index) while leaving standalone files as-is."""
    grouped = {}
    standalone = []

    for msg in messages:
        media = getattr(msg, "video", None) or getattr(msg, "document", None) or getattr(msg, "audio", None)
        if not media:
            continue

        fn = get_message_filename(msg)
        if is_subtitle_file(fn):
            continue

        base, part = parse_split_info(fn)
        if base and part is not None:
            key = (str(msg.chat.id), base.lower())
            entry = grouped.setdefault(key, {"base_name": base, "parts": {}})
            # Prefer a non-zero/distinct part key; avoid overwriting if duplicate part # appears
            if part not in entry["parts"]:
                entry["parts"][part] = msg
            else:
                standalone.append(msg)
        else:
            standalone.append(msg)

    results = []
    for data in grouped.values():
        parts = data["parts"]
        if len(parts) == 1:
            results.append(next(iter(parts.values())))
        else:
            sorted_parts = [msg for _, msg in sorted(parts.items(), key=lambda kv: (kv[0], kv[1].id))]
            results.append((data["base_name"], sorted_parts))

    results.extend(standalone)
    return results


def build_show_groups(messages: list) -> list:
    """Group episode messages into series entries with split parts ordered properly."""
    shows = {}
    for msg in messages:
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

        key = (str(msg.chat.id), norm)
        show = shows.setdefault(key, {"name": title, "chat_id": msg.chat.id, "episodes": {}})
        base, part = parse_split_info(fn)
        ep_key = (season, episode, (base or fn).lower())
        ep = show["episodes"].setdefault(ep_key, {
            "season": season,
            "episode": episode,
            "parts": [],
            "name": base or fn,
            "size": 0,
        })
        ep["parts"].append((part or 0, msg))
        ep["size"] += getattr(media, "file_size", 0) or 0

    out = []
    for show in shows.values():
        best_by_se = {}
        for ep in show["episodes"].values():
            se = (ep["season"], ep["episode"])
            if se not in best_by_se or ep["size"] > best_by_se[se]["size"]:
                best_by_se[se] = ep

        eps = []
        for _, ep in sorted(best_by_se.items()):
            parts_sorted = [m for _, m in sorted(ep["parts"], key=lambda item: (item[0], item[1].id))]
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
        all_ids = ",".join(i for e in eps for i in e["msg_ids"].split(","))
        show["meta_id"] = f"tgshow_{show['chat_id']}_{all_ids}"
        show["episodes_list"] = eps
        show["msg_ids_ints"] = [int(i) for i in all_ids.split(",")]
        out.append(show)

    out.sort(key=lambda s: s["name"].lower())
    return out


def build_continue_metas(kind: str, logo_url: str) -> list:
    metas = []
    try:
        items = cache.get_continue_watching(kind, 20)
    except Exception:
        items = []

    for it in items:
        if kind == "series" and it.get("show_meta_id"):
            meta_id = it["show_meta_id"]
            name = it.get("show_name") or it.get("display_name") or "Unknown show"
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
        if not meta_id:
            continue
        metas.append({
            "id": meta_id,
            "type": kind,
            "name": name,
            "poster": poster,
            "description": desc,
        })
    return metas


async def find_subtitles_for_video(video_filename: str, api_key: str = "", cached_messages=None) -> list:
    subtitles = []
    search_results = cached_messages or []
    query_param = f"?api_key={urllib.parse.quote(api_key)}" if api_key else ""

    if not search_results:
        query = get_search_query_from_filename(video_filename)
        if query:
            try:
                search_results = await tg_client_manager.search_messages(query=query, limit=20)
            except Exception as e:
                logger.error(f"Subtitle search failed for '{query}': {e}")

    seen_msg_ids = set()
    for msg in search_results:
        key = (msg.chat.id, msg.id)
        if key in seen_msg_ids:
            continue

        doc = getattr(msg, "document", None) or getattr(msg, "audio", None) or getattr(msg, "video", None)
        if not doc:
            continue

        sub_fn = getattr(doc, "file_name", "") or ""
        if sub_fn.lower().endswith((".srt", ".vtt", ".ass")) and matches_subtitle(video_filename, sub_fn):
            seen_msg_ids.add(key)

            lang = "eng"
            sub_lower = sub_fn.lower()
            if ".spa" in sub_lower or "spanish" in sub_lower:
                lang = "spa"
            elif ".fre" in sub_lower or "french" in sub_lower:
                lang = "fre"

            subtitles.append({
                "id": f"tgsub_{msg.chat.id}_{msg.id}",
                "url": f"{Config.ADDON_URL}/stream/subtitle/{msg.chat.id}/{msg.id}/{urllib.parse.quote(sub_fn)}{query_param}",
                "lang": lang,
            })

    return subtitles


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
    standalone muxed containers (e.g. separate MP4/MKV parts) are exposed individually so
    every part can actually play rather than stopping after part 1.
    """
    if not parts:
        return []

    qs = stream_qs(actual_key, type_str)
    msg_ids = ",".join(str(m.id) for m in parts)
    res_tag = f" [{res_label}]" if res_label else ""

    if base_name.lower().endswith(".zip"):
        try:
            entries = await list_zip_files(tg_client_manager.client, parts)
            video_entries = [e for e in entries if is_video_file(e.filename)]
            out = []
            for entry in video_entries:
                entry_res = parse_video_resolution(entry.filename)
                url = f"{Config.ADDON_URL}/stream/zip/{chat_id}/{msg_ids}/{urllib.parse.quote(entry.filename)}{qs}"
                subs = await find_subtitles_for_video(entry.filename, api_key=actual_key, cached_messages=cached_messages)
                out.append({
                    "name": f"▶ TG ZIP Play [{entry_res}]",
                    "title": f"{entry.filename}\n💾 Stream ZIP entry | 📦 {format_size(entry.file_size)}",
                    "url": url,
                    "subtitles": subs,
                    "behaviorHints": {"notWebReady": True},
                    "_res_score": get_resolution_score(entry_res),
                    "_file_size": entry.file_size,
                })
            return out
        except Exception as e:
            logger.error(f"Failed inspecting split ZIP {base_name}: {e}")
            return []

    total_size = sum(
        ((m.video or m.document or m.audio).file_size or 0)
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
        res_score = get_resolution_score(res_label) if res_label else 0

        if hls.is_available():
            hls_url = f"{Config.ADDON_URL}/stream/hls/{chat_id}/{msg_ids}/playlist.m3u8{qs}"
            out.append({
                "name": f"▶ TG Play (Full · {total_parts} Parts){res_tag}",
                "title": f"{base_name}\n🎬 Full video ({total_parts} parts combined) | 📦 {format_size(total_size)}",
                "url": hls_url,
                "subtitles": subs,
                "behaviorHints": {"notWebReady": False},
                "_res_score": res_score,
                "_file_size": total_size,
            })

        binge_group = f"tg-parts-{chat_id}-{msg_ids}"
        for idx, part_msg in enumerate(parts, start=1):
            media = part_msg.video or part_msg.document or part_msg.audio
            part_fn = get_message_filename(part_msg)
            part_size = getattr(media, "file_size", 0) or 0
            url = f"{Config.ADDON_URL}/stream/file/{chat_id}/{part_msg.id}/{urllib.parse.quote(part_fn)}{qs}"
            out.append({
                "name": f"▶ TG Play (Part {idx}/{total_parts}){res_tag}",
                "title": f"{part_fn}\n💾 Part {idx} of {total_parts} | 📦 {format_size(part_size)}",
                "url": url,
                "subtitles": subs,
                "behaviorHints": {"notWebReady": True, "bingeGroup": binge_group},
                "_res_score": res_score,
                "_file_size": part_size,
            })
        return out

    stream_url = f"{Config.ADDON_URL}/stream/split/{chat_id}/{msg_ids}/{urllib.parse.quote(base_name)}{qs}"
    return [{
        "name": f"▶ TG Play (Split){res_tag}",
        "title": f"{base_name}\n💾 Stitch stream ({len(parts)} parts) | 📦 {format_size(total_size)}",
        "url": stream_url,
        "subtitles": subs,
        "behaviorHints": {"notWebReady": True},
        "_res_score": get_resolution_score(res_label) if res_label else 0,
        "_file_size": total_size,
    }]
