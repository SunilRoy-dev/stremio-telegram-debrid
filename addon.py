import asyncio
import json
import logging
import os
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
import wizard
from catalog import (
    build_continue_metas,
    build_show_groups,
    build_streams_for_split,
    fetch_messages_by_ids,
    find_subtitles_for_video,
    genre_matches,
    group_tg_messages,
    parse_catalog_extra,
    parse_media_id,
    stream_qs,
    to_int_chat,
)
from config import Config
from metadata import GENRE_OPTIONS
from ratelimit import check_rate_limit
from search_utils import VideoMatcher, get_resolution_score, parse_video_resolution
from streaming import router as streaming_router
import hls
from tg_client import tg_client_manager
from utils import (
    format_size,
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

_background_tasks = set()
_finalizer_task = None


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
)


@app.middleware("http")
async def addon_middleware(request: Request, call_next):
    is_internal = (
        request.query_params.get("internal") == "1"
        and request.client is not None
        and request.client.host in ("127.0.0.1", "::1")
    )
    if Config.RATE_LIMIT_ENABLED and not is_internal:
        path = request.url.path
        bucket = None
        if (
            "/stream/file/" in path
            or "/stream/split/" in path
            or "/stream/zip/" in path
            or "/stream/subtitle/" in path
        ):
            bucket = "stream"
        elif path.endswith(".json") and ("/catalog/" in path or "/meta/" in path or "/subtitles/" in path):
            bucket = "api"
        if bucket:
            allowed, _, headers = await check_rate_limit(request, bucket)
            if not allowed:
                return JSONResponse(
                    {"detail": "Rate limit exceeded. Please slow down."},
                    status_code=429,
                    headers=headers,
                )

    response = await call_next(request)
    response.headers.setdefault("X-Robots-Tag", "noindex, nofollow")
    if "/stream/" in request.url.path:
        response.headers["X-Accel-Buffering"] = "no"
    return response


def verify_api_key(request: Request):
    if Config.API_KEY:
        api_key = request.query_params.get("api_key", "") or request.path_params.get("api_key", "")
        if api_key != Config.API_KEY:
            raise HTTPException(status_code=403, detail="Unauthorized: Invalid API Key")


def get_manifest(api_key: str = ""):
    return {
        "id": "community.telegram.stremio.addon",
        "version": "1.0.0",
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
        "catalogs": [
            {
                "id": "tg-movies",
                "type": "movie",
                "name": "Telegram Videos",
                "genres": GENRE_OPTIONS,
                "extra": [{"name": "genre", "options": GENRE_OPTIONS}, {"name": "search"}, {"name": "skip"}],
            },
            {
                "id": "tg-series",
                "type": "series",
                "name": "Telegram Series",
                "genres": GENRE_OPTIONS,
                "extra": [{"name": "genre", "options": GENRE_OPTIONS}, {"name": "search"}, {"name": "skip"}],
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
        ],
        "behaviorHints": {
            "configurable": True,
            "configurationRequired": False,
        },
    }


@app.api_route("/", methods=["GET", "HEAD"], response_class=HTMLResponse)
async def landing(request: Request):
    api_key = request.query_params.get("api_key", "")
    if api_key:
        manifest_url = f"{Config.ADDON_URL}/{urllib.parse.quote(api_key)}/manifest.json"
    else:
        manifest_url = f"{Config.ADDON_URL}/manifest.json"

    web_stremio_url = f"https://web.stremio.com/#/addons?addon={urllib.parse.quote(manifest_url)}"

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

    with open(LANDING_TEMPLATE_PATH, "r", encoding="utf-8") as f:
        tpl = Template(f.read())

    html = tpl.safe_substitute(
        api_key_section=api_key_section,
        escaped_manifest_url=markupsafe.escape(manifest_url),
        escaped_stremio_url=markupsafe.escape(manifest_url.replace("http://", "").replace("https://", "")),
        escaped_web_stremio_url=markupsafe.escape(web_stremio_url),
        addon_url_js=json.dumps(Config.ADDON_URL),
    )
    return HTMLResponse(content=html)


@app.api_route("/manifest.json", methods=["GET", "HEAD"])
@app.api_route("/{api_key}/manifest.json", methods=["GET", "HEAD"])
async def manifest_endpoint(api_key: str = ""):
    if Config.API_KEY and api_key != Config.API_KEY:
        return JSONResponse({"detail": "Unauthorized: Invalid API Key"}, status_code=403)
    return get_manifest(api_key)


@app.get("/catalog/{type}/{catalog_id}.json", dependencies=[Depends(verify_api_key)])
@app.get("/catalog/{type}/{catalog_id}/{extra}.json", dependencies=[Depends(verify_api_key)])
@app.get("/{api_key}/catalog/{type}/{catalog_id}.json", dependencies=[Depends(verify_api_key)])
@app.get("/{api_key}/catalog/{type}/{catalog_id}/{extra}.json", dependencies=[Depends(verify_api_key)])
async def catalog_handler(type: str, catalog_id: str, extra: str = None, api_key: str = ""):
    if type not in ("movie", "series"):
        return {"metas": []}

    extras = parse_catalog_extra(extra)
    query = extras.get("search", "")
    genre = extras.get("genre")
    skip = extras.get("skip", 0)
    logo_url = f"{Config.ADDON_URL}/stremio_telegram_logo.png" if getattr(Config, "ADDON_URL", None) else None

    if catalog_id.startswith("tg-continue"):
        kind = "series" if catalog_id.endswith("series") else "movie"
        metas = build_continue_metas(kind, logo_url)
        return {"metas": metas[skip:skip + PAGE_SIZE]}

    try:
        messages = await tg_client_manager.search_messages(query=query, limit=150)
    except Exception as e:
        logger.error(f"Catalog search failed: {e}")
        return {"metas": []}

    search_lower = query.strip().lower()

    if type == "series":
        shows = build_show_groups(messages)
        if search_lower:
            shows = [s for s in shows if search_lower in s["name"].lower()]

        shows_to_render = shows if genre else shows[skip:skip + PAGE_SIZE]
        titles = [s["name"] for s in (shows[:150] if genre else shows_to_render)]
        enriched = await meta_enricher.enrich_batch(titles, "series") if titles else {}

        metas = []
        for show in shows_to_render:
            info = enriched.get(show["name"].lower()) or {}
            genres = info.get("genres") or []
            if genre and not genre_matches(genres, genre):
                continue

            try:
                cache.show_map_put(show["chat_id"], show["msg_ids_ints"], show["meta_id"], show["name"])
            except Exception:
                pass

            seasons = sorted({e["season"] for e in show["episodes_list"]})
            total_eps = len(show["episodes_list"])
            desc = f"📺 Series · {total_eps} episode(s) · Season: {', '.join(map(str, seasons))}"
            if info.get("year"):
                desc += f" · {info['year']}"
            if genres:
                desc += f"\n\n🎭 {', '.join(genres[:6])}"
            if info.get("description"):
                desc += f"\n\n{info['description'][:400]}"

            meta = {
                "id": show["meta_id"],
                "type": "series",
                "name": info.get("name") or show["name"],
                "poster": info.get("poster") or logo_url,
                "background": info.get("background") or None,
                "description": desc,
                "genres": genres,
            }
            if info.get("year"):
                meta["releaseInfo"] = str(info["year"])
            metas.append(meta)

        return {"metas": metas[skip:skip + PAGE_SIZE] if genre else metas}

    grouped_items = group_tg_messages(messages)
    pending = []

    for item in grouped_items:
        if isinstance(item, tuple):
            base_name, parts = item
            total_size = sum(
                (x.video or x.document or x.audio).file_size
                for x in parts
                if (x.video or x.document or x.audio)
            )
            first_msg = parts[0]
            chat_id = first_msg.chat.id
            msg_ids = ",".join(str(x.id) for x in parts)

            if parse_season_episode(base_name)[0] is not None:
                continue
            if search_lower and search_lower not in base_name.lower():
                continue

            is_zip = False
            if base_name.lower().endswith(".zip"):
                try:
                    entries = await list_zip_files(tg_client_manager.client, parts)
                    video_entries = [e for e in entries if is_video_file(e.filename)]
                    if video_entries:
                        is_zip = True
                        for entry in video_entries:
                            if search_lower and search_lower not in entry.filename.lower():
                                continue
                            tg_id = f"tgfile_splitzip_{chat_id}_{msg_ids}//{entry.filename}"
                            pending.append((
                                tg_id,
                                entry.filename,
                                f"💾 Telegram ZIP Entry\n📦 Size: {format_size(entry.file_size)}\n📂 ZIP Archive: {base_name}",
                            ))
                except Exception as e:
                    logger.error(f"Error reading split ZIP archive: {e}")

            if not is_zip:
                tg_id = f"tgfile_split_{chat_id}_{msg_ids}"
                pending.append((
                    tg_id,
                    base_name,
                    f"💾 Telegram File (Split Parts: {len(parts)})\n📦 Total Size: {format_size(total_size)}",
                ))
        else:
            msg = item
            media = msg.video or msg.document or msg.audio
            file_name = get_message_filename(msg)
            file_size = media.file_size
            caption = msg.caption or ""

            if is_subtitle_file(file_name) or msg.audio:
                continue
            if parse_season_episode(file_name)[0] is not None:
                continue
            if search_lower and search_lower not in file_name.lower() and search_lower not in caption.lower():
                continue

            is_zip = False
            if file_name.lower().endswith(".zip"):
                try:
                    entries = await list_zip_files(tg_client_manager.client, msg)
                    video_entries = [e for e in entries if is_video_file(e.filename)]
                    if video_entries:
                        is_zip = True
                        for entry in video_entries:
                            if search_lower and search_lower not in entry.filename.lower():
                                continue
                            tg_id = f"tgfile_zip_{msg.chat.id}_{msg.id}//{entry.filename}"
                            pending.append((
                                tg_id,
                                entry.filename,
                                f"💾 Telegram ZIP Entry\n📦 Size: {format_size(entry.file_size)}\n📂 ZIP Archive: {file_name}",
                            ))
                except Exception as e:
                    logger.error(f"Error reading standalone ZIP archive: {e}")

            if not is_zip:
                tg_id = f"tgfile_{msg.chat.id}_{msg.id}"
                desc = f"💾 Telegram File\n📦 Size: {format_size(file_size)}"
                if caption and caption != file_name:
                    desc += f"\n💬 {caption}"
                pending.append((tg_id, file_name, desc))

    entries_to_render = pending if genre else pending[skip:skip + PAGE_SIZE]
    try:
        titles = [p[1] for p in (pending[:150] if genre else entries_to_render)]
        enriched = await meta_enricher.enrich_batch(titles, "movie") if titles else {}
    except Exception as e:
        logger.error(f"Catalog enrichment failed: {e}")
        enriched = {}

    metas = []
    for tg_id, name, description in entries_to_render:
        info = enriched.get(name.lower()) or {}
        genres = info.get("genres") or []
        if genre and not genre_matches(genres, genre):
            continue

        final_desc = description
        if info.get("year"):
            final_desc += f"\n📆 {info['year']}"
        if genres:
            final_desc += f"\n🎭 {', '.join(genres[:6])}"
        if info.get("description"):
            final_desc += f"\n\n{info['description'][:300]}"

        meta = {
            "id": tg_id,
            "type": "movie",
            "name": info.get("name") or name,
            "description": final_desc,
            "poster": info.get("poster") or logo_url,
        }
        if info.get("background"):
            meta["background"] = info["background"]
        if info.get("year"):
            meta["releaseInfo"] = str(info["year"])
        if genres:
            meta["genres"] = genres
        metas.append(meta)

    return {"metas": metas[skip:skip + PAGE_SIZE] if genre else metas}


@app.get("/stremio_telegram_logo.png")
async def get_logo():
    path = os.path.join(BASE_DIR, "stremio_telegram_logo.png")
    return FileResponse(path) if os.path.exists(path) else Response(status_code=404)


@app.get("/stremio_telegram_banner.png")
async def get_banner():
    path = os.path.join(BASE_DIR, "stremio_telegram_banner.png")
    return FileResponse(path) if os.path.exists(path) else Response(status_code=404)


@app.get("/meta/{type}/{meta_id}.json", dependencies=[Depends(verify_api_key)])
@app.get("/{api_key}/meta/{type}/{meta_id}.json", dependencies=[Depends(verify_api_key)])
async def meta_handler(type: str, meta_id: str, api_key: str = ""):
    if not (meta_id.startswith("tgfile_") or meta_id.startswith("tgshow_")):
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

            info = await meta_enricher.enrich(show["name"], "series")
            videos = [
                {
                    "id": e["id"],
                    "title": f"S{e['season']:02d}E{e['episode']:02d} · {e['filename']}",
                    "name": e["filename"],
                    "season": e["season"],
                    "episode": e["episode"],
                }
                for e in show["episodes_list"]
            ]
            seasons = sorted({e["season"] for e in show["episodes_list"]})
            desc = f"📺 Series · {len(videos)} episode(s) · Season: {', '.join(map(str, seasons))}"
            if info.get("description"):
                desc += f"\n\n{info['description'][:500]}"

            return {
                "meta": {
                    "id": meta_id,
                    "type": "series",
                    "name": info.get("name") or show["name"],
                    "description": desc,
                    "poster": info.get("poster") or logo_url,
                    "background": info.get("background") or banner_url,
                    "logo": logo_url,
                    "genres": info.get("genres") or [],
                    "releaseInfo": str(info.get("year") or ""),
                    "videos": videos,
                }
            }

        chat_id, msg_ids_str, is_split = parse_media_id(base_meta_id)
        messages = await fetch_messages_by_ids(chat_id, msg_ids_str)
        if not messages:
            return {"meta": {}}

        first_msg = messages[0]
        media = first_msg.video or first_msg.document or first_msg.audio
        first_fn = get_message_filename(first_msg)

        if is_zip_entry and zip_entry_filename:
            file_name = zip_entry_filename
            zip_entries = await list_zip_files(tg_client_manager.client, messages)
            file_size = next((e.file_size for e in zip_entries if e.filename == zip_entry_filename), 0)
            description = f"💾 Telegram ZIP Entry\n📦 Size: {format_size(file_size)}\n📂 ZIP Archive: {first_fn}"
        elif is_split:
            base_name, _ = parse_split_info(first_fn)
            file_name = base_name or first_fn
            total_size = sum(
                (x.video or x.document or x.audio).file_size
                for x in messages
                if (x.video or x.document or x.audio)
            )
            description = f"💾 Telegram File (Split Parts: {len(messages)})\n📦 Total Size: {format_size(total_size)}"
        else:
            file_name = first_fn
            total_size = media.file_size
            caption = first_msg.caption or ""
            description = (
                f"💾 Telegram File\n📦 Size: {format_size(total_size)}\n💬 {caption}"
                if caption and caption != file_name
                else f"💾 Telegram File\n📦 Size: {format_size(total_size)}"
            )

        poster = logo_url
        background = banner_url
        release_info = ""
        try:
            title_guess, year_guess = meta_enricher.derive_title_year(file_name)
            if title_guess and len(title_guess) >= 2:
                info = await meta_enricher.enrich(title_guess, type if type in ("movie", "series") else "movie", year_guess)
                if info:
                    poster = info.get("poster") or poster
                    background = info.get("background") or background
                    if info.get("year"):
                        release_info = str(info["year"])
                    bits = []
                    if info.get("year"):
                        bits.append(f"📆 {info['year']}")
                    if info.get("genres"):
                        bits.append(f"🎭 {', '.join(info['genres'][:6])}")
                    if bits:
                        description = f"{description}\n" + "\n".join(bits)
                    if info.get("description"):
                        description = f"{description}\n\n{info['description'][:400]}"
        except Exception as e:
            logger.debug(f"Meta enrichment failed for {meta_id}: {e}")

        meta = {
            "id": meta_id,
            "type": type,
            "name": file_name,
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
            meta["videos"] = [{"id": meta_id, "title": file_name, "season": season, "episode": episode}]

        return {"meta": meta}
    except Exception as e:
        logger.error(f"Failed to generate metadata for {meta_id}: {e}")
        return {"meta": {}}


@app.get("/stream/{type}/{stream_id}.json")
@app.get("/{api_key}/stream/{type}/{stream_id}.json")
async def stream_handler(type: str, stream_id: str, request: Request, api_key: str = ""):
    actual_key = api_key or request.query_params.get("api_key", "")
    if Config.API_KEY and actual_key != Config.API_KEY:
        raise HTTPException(status_code=403, detail="Unauthorized")

    streams = []

    if stream_id.startswith("tgfile_"):
        try:
            is_zip_entry = "//" in stream_id
            base_stream_id, zip_entry_filename = stream_id.split("//", 1) if is_zip_entry else (stream_id, "")
            chat_id, msg_ids_str, is_split = parse_media_id(base_stream_id)
            messages = await fetch_messages_by_ids(chat_id, msg_ids_str)

            if is_zip_entry and messages:
                zip_entries = await list_zip_files(tg_client_manager.client, messages)
                file_size = next((e.file_size for e in zip_entries if e.filename == zip_entry_filename), 0)
                stream_url = (
                    f"{Config.ADDON_URL}/stream/zip/{chat_id}/{msg_ids_str}/"
                    f"{urllib.parse.quote(zip_entry_filename)}{stream_qs(actual_key, type)}"
                )
                subs = await find_subtitles_for_video(zip_entry_filename, api_key=actual_key)
                streams.append({
                    "name": "▶ TG ZIP Play",
                    "title": f"{zip_entry_filename}\n💾 Stream ZIP entry | 📦 {format_size(file_size)}",
                    "url": stream_url,
                    "subtitles": subs,
                    "behaviorHints": {"notWebReady": True},
                })
            elif is_split and messages:
                first_fn = get_message_filename(messages[0])
                base_name, _ = parse_split_info(first_fn)
                base_name = base_name or first_fn
                built = await build_streams_for_split(chat_id, messages, base_name, type, actual_key)
                for s in built:
                    s.pop("_res_score", None)
                    s.pop("_file_size", None)
                    streams.append(s)
            elif messages:
                msg = messages[0]
                media = msg.video or msg.document or msg.audio
                if media:
                    file_name = get_message_filename(msg)
                    stream_url = (
                        f"{Config.ADDON_URL}/stream/file/{chat_id}/{msg.id}/"
                        f"{urllib.parse.quote(file_name)}{stream_qs(actual_key, type)}"
                    )
                    subs = await find_subtitles_for_video(file_name, api_key=actual_key)
                    streams.append({
                        "name": "▶ TG Play",
                        "title": f"{file_name}\n💾 Direct stream | 📦 {format_size(media.file_size)}",
                        "url": stream_url,
                        "subtitles": subs,
                        "behaviorHints": {"notWebReady": True},
                    })
        except Exception as e:
            logger.error(f"Failed resolving stream for {stream_id}: {e}")

    elif stream_id.startswith("tt"):
        imdb_id = stream_id
        season = None
        episode = None
        if ":" in stream_id:
            parts = stream_id.split(":")
            imdb_id = parts[0]
            season = int(parts[1])
            episode = int(parts[2])

        try:
            meta = await get_metadata_from_cinemeta(type, imdb_id)
            movie_name = meta.get("name")
            year = None
            if meta.get("year"):
                try:
                    year = int(str(meta["year"]).split("-")[0])
                except Exception:
                    pass

            if movie_name:
                matcher = VideoMatcher()
                if type == "series" and season is not None and episode is not None:
                    queries = matcher.make_series_search_queries(movie_name, season, episode)
                else:
                    queries = matcher.make_movie_search_queries(movie_name, year)

                queries_to_run = queries[:2]
                logger.info(f"Resolved IMDb {imdb_id} -> '{movie_name}'. Searching index ({len(queries_to_run)} queries)...")
                search_results_lists = []
                for q in queries_to_run:
                    try:
                        res = await tg_client_manager.search_messages(query=q, limit=100)
                        search_results_lists.append(res)
                    except Exception as se:
                        search_results_lists.append(se)

                seen_messages = set()
                tg_results_flat = []
                for res_list in search_results_lists:
                    if isinstance(res_list, list):
                        for msg in res_list:
                            if msg and (msg.chat.id, msg.id) not in seen_messages:
                                seen_messages.add((msg.chat.id, msg.id))
                                tg_results_flat.append(msg)

                grouped_results = group_tg_messages(tg_results_flat)
                valid_streams = []

                for item in grouped_results:
                    if isinstance(item, tuple):
                        base_name, parts = item
                        first_msg = parts[0]
                        caption = first_msg.caption or ""

                        score = matcher.calculate_match_score(
                            filename=base_name,
                            caption=caption,
                            title=movie_name,
                            year=year,
                            season=season,
                            episode=episode,
                        )
                        if score < matcher.score_threshold:
                            continue

                        if not base_name.lower().endswith(".zip") and not is_video_file(base_name):
                            if getattr(first_msg, "video", None):
                                base_name = f"{base_name}.mp4"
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
                        media = msg.video or msg.document or msg.audio
                        file_name = get_message_filename(msg)
                        caption = msg.caption or ""

                        if getattr(msg, "video", None) and not is_video_file(file_name):
                            file_name = f"{file_name}.mp4" if file_name else f"{movie_name}.mp4"

                        score = matcher.calculate_match_score(
                            filename=file_name,
                            caption=caption,
                            title=movie_name,
                            year=year,
                            season=season,
                            episode=episode,
                        )
                        if score < matcher.score_threshold:
                            continue

                        file_size = media.file_size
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
                                        stream_url = (
                                            f"{Config.ADDON_URL}/stream/zip/{chat_id}/{msg.id}/"
                                            f"{urllib.parse.quote(entry.filename)}{stream_qs(actual_key, type)}"
                                        )
                                        subs = await find_subtitles_for_video(
                                            entry.filename, api_key=actual_key, cached_messages=tg_results_flat
                                        )
                                        valid_streams.append({
                                            "name": f"▶ TG ZIP Play [{entry_res}]",
                                            "title": f"{entry.filename}\n💾 Stream ZIP entry | 📦 {format_size(entry.file_size)}",
                                            "url": stream_url,
                                            "subtitles": subs,
                                            "behaviorHints": {"notWebReady": True},
                                            "_res_score": get_resolution_score(entry_res),
                                            "_file_size": entry.file_size,
                                        })
                            except Exception as e:
                                logger.error(f"Error checking standalone ZIP for IMDB: {e}")

                        if not is_zip:
                            if not is_video_file(file_name):
                                continue
                            stream_url = (
                                f"{Config.ADDON_URL}/stream/file/{chat_id}/{msg.id}/"
                                f"{urllib.parse.quote(file_name)}{stream_qs(actual_key, type)}"
                            )
                            subs = await find_subtitles_for_video(
                                file_name, api_key=actual_key, cached_messages=tg_results_flat
                            )
                            valid_streams.append({
                                "name": f"▶ TG Play [{resolution}]",
                                "title": f"{file_name}\n💾 Telegram File | 📦 {format_size(file_size)}",
                                "url": stream_url,
                                "subtitles": subs,
                                "behaviorHints": {"notWebReady": True},
                                "_res_score": get_resolution_score(resolution),
                                "_file_size": file_size,
                            })

                valid_streams.sort(key=lambda s: (s.get("_res_score", 0), s.get("_file_size", 0)), reverse=True)
                for s in valid_streams:
                    s.pop("_res_score", None)
                    s.pop("_file_size", None)
                    streams.append(s)

        except Exception as e:
            logger.error(f"Cinemeta search/resolve failed: {e}")

    return {"streams": streams}


@app.get("/subtitles/{type}/{id}.json")
@app.get("/subtitles/{type}/{id}/{extra}.json")
@app.get("/{api_key}/subtitles/{type}/{id}.json")
@app.get("/{api_key}/subtitles/{type}/{id}/{extra}.json")
async def subtitles_handler(type: str, id: str, request: Request, extra: str = None, api_key: str = ""):
    actual_key = api_key or request.query_params.get("api_key", "")
    if Config.API_KEY and actual_key != Config.API_KEY:
        raise HTTPException(status_code=403, detail="Unauthorized")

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
            logger.error(f"Failed to resolve subtitles for {id}: {e}")

    elif id.startswith("tt"):
        imdb_id = id
        season = None
        episode = None
        if ":" in id:
            parts = id.split(":")
            imdb_id = parts[0]
            season = int(parts[1])
            episode = int(parts[2])

        try:
            video_filename = None
            if extra:
                decoded_extra = urllib.parse.unquote(extra).split("?", 1)[0]
                params = urllib.parse.parse_qs(decoded_extra)
                if "filename" in params:
                    video_filename = params["filename"][0]

            if video_filename:
                subtitles = await find_subtitles_for_video(video_filename, api_key=actual_key)
            else:
                meta = await get_metadata_from_cinemeta(type, imdb_id)
                movie_name = meta.get("name")
                if movie_name:
                    tg_results = await tg_client_manager.search_messages(query=movie_name, limit=50)
                    for msg in tg_results:
                        fn = get_message_filename(msg)
                        if type == "series" and not matches_episode(fn, season, episode):
                            continue
                        video_filename = fn
                        break
                    if video_filename:
                        subtitles = await find_subtitles_for_video(
                            video_filename, api_key=actual_key, cached_messages=tg_results
                        )
        except Exception as e:
            logger.error(f"Failed to resolve subtitles for IMDb ID {id}: {e}")

    return {"subtitles": subtitles}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("addon:app", host="0.0.0.0", port=Config.PORT, reload=True, timeout_keep_alive=300)
