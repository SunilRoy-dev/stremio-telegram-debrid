---
title: Telegram Stremio Addon
emoji: 🎬
colorFrom: blue
colorTo: purple
sdk: docker
pinned: false
---

# Telegram Stremio Addon

![Telegram Stremio Addon Banner](stremio_telegram_banner.png)

[![License](https://img.shields.io/badge/License-MIT--NC-blue?style=for-the-badge)](LICENSE)
[![GitHub Stars](https://img.shields.io/github/stars/SunilRoy-dev/stremio-telegram-debrid?style=for-the-badge&logo=github)](https://github.com/SunilRoy-dev/stremio-telegram-debrid/stargazers)
[![GitHub Forks](https://img.shields.io/github/forks/SunilRoy-dev/stremio-telegram-debrid?style=for-the-badge)](https://github.com/SunilRoy-dev/stremio-telegram-debrid/network/members)

Turn your private Telegram channels into a personal cloud media streaming library for Stremio. Upload your own video files to a channel, connect this addon once, and browse them inside Stremio with optional metadata posters, clean part lists and instant playback. Nothing gets downloaded first — when you press play, the addon pulls the file straight from Telegram and streams it to your player as you watch.

### Why I built this

I keep my personal videos on a private Telegram channel and wanted to watch them on my TV through Stremio without downloading every file first or running a media server at home. Everything I found either needed a paid subscription, a home server running around the clock, or an afternoon of configuration. So I wrote this. It started as a tiny weekend script and slowly grew into what you see here — a setup wizard, home screen catalogs, watch progress, the works.

Found a bug, or something in this guide confusing? Please open an Issue. Pull requests are welcome too.
*This project is for self-hosted personal cloud media only — please do not open issues asking about external content or third-party media sources.*

> [!NOTE]
> If you like this Project, keeping a ⭐ on the repo helps more than you'd think. It keeps me motivated to maintain it.

---

## Key Features

- **Web setup wizard** — deploy it, open `/configure` in your browser, set an owner password, fill in a form (including anti-ban safety and tuning settings), inspect live index/cooldown/health telemetry, manage manual title/IMDb overrides, run cooldown-gated channel resync or non-destructive search-cache clearing, copy your manifest URL right after saving, and export/import secret-free tuning JSON.
- **Recently Added, smart filters & channel-scoped catalogs** — your library includes a **Recently Added** row (`tg-recent`), genre rows, local quality/container filters (`4K`, `1080p`, `720p`, `480p`, `MKV`, `MP4`, `Split/HLS`, `Newest`, `By Size`), and neutral channel-scoped catalog rows (`Channel 1`, `Channel 2`, ...) when multiple channels are configured without exposing private channel IDs.
- **Videos grouped the right way** — multi-part and episodic videos are grouped cleanly under one title card with numerically sorted part/episode lists (`Part 1` .. `Part 10`), instead of appearing as a pile of loose files.
- **Fast local-first search (FTS5)** — indexed uploads live in SQLite FTS5 (`unicode61 remove_diacritics 2`) with prefix, multi-token, accent/apostrophe folding, conservative typo fallback, automatic fallback to `LIKE` when FTS5 is unavailable, and a configurable metadata budget (`FAST_SEARCH_BUDGET_S`) so cold external lookups never stall searches.
- **Posters and titles in your language** — add a free TMDB key, set `TMDB_LANGUAGE` (say `hi-IN` or `es-ES`), and posters, titles and descriptions come back in that language, backed by rate-limited caching so TMDB/Cinemeta aren't hammered.
- **Survives restarts** — searches, file details, negative-cached misses, posters, watch progress, manual overrides, per-channel sync cursors and wizard sessions live in a SQLite database file (with WAL mode and corruption recovery), so restarts don't wipe state or repeat lookups against Telegram.
- **Continue Watching** — pause a video halfway, come back tomorrow, and resume seamlessly right from the Continue Watching row on the home screen (deduplicated per series).
- **Play logs in a Telegram channel (optional)** — every play, seek and stop can be posted to a log channel of your choice, with your local date, time, year and total play count.
- **Rate limiting per visitor (optional)** — off by default. Sharing your addon link with friends or a group? Flip one switch so nobody can hog all the bandwidth (with proxy-header trust opt-in via `TRUST_PROXY_HEADERS`).
- **Split files with multi-audio, subtitles & chapters (HLS)** — big videos uploaded in parts (Telegram caps uploads at 2GB for regular accounts, 4GB for Premium) are offered as both a stitched HLS stream (powered by `ffmpeg`/`ffprobe` with unified audio & monotonic timestamps, plus `master.m3u8` multi-audio switching, embedded WebVTT subtitle extraction, and `chapters.json` across parts) and individual selectable parts.
- **Hardened anti-ban protections** — always-on Telegram RPC pacing, adaptive DC backoff on repeated floods, concurrent media caps, global FloodWait/SlowmodeWait circuit breaker, fatal auth stop, singleflight deduplication, negative caching, album (`media_group_id`) debouncing, passive real-time channel indexing, and one-shot cooldown-gated gap catch-up sync.

---

## Getting started in 5 steps

No coding needed. You'll touch a terminal exactly once (to generate a session string), and that's it.

| Step | What you do | Where |
| :--- | :--- | :--- |
| **1. Fork this repo** | Click **Fork** at the top of this page. That copies the project to your own GitHub account so you can deploy it. | This page |
| **2. Get Telegram API keys** | Create free API keys at [my.telegram.org](https://my.telegram.org). Takes about 2 minutes — [walkthrough below](#one-time-setup-telegram-api-keys). | Telegram website |
| **3. Get a session string** | One small script run on a computer or phone gives you a `USER_SESSION_STRING`. [Computer guide](#how-to-generate-user_session_string-on-your-computer) · [phone guide](#how-to-generate-user_session_string-on-your-phone) | Your device |
| **4. Deploy it** | Pick a platform from the [deploy options](#where-can-i-deploy-this) and click its deploy button. | Hosting platform |
| **5. Configure and install** | Open `https://your-deployed-url/configure`, set your owner password, paste your keys into the form, hit save. Then install into Stremio with one click or via manifest link. ([Stremio guide](#installing-it-in-stremio)) | Browser + Stremio |

That's genuinely the whole process. If you'd rather configure things the old way with environment variables, that's still fully supported — see the [settings reference](#all-settings-reference) further down. The two play nicely together: anything saved in the wizard wins.

### One-time setup: Telegram API keys

1. Go to [my.telegram.org](https://my.telegram.org) and log in with your phone number (international format, e.g. `+1234567890`). Telegram sends a code to your app — enter it.
2. Click **API development tools**.
3. Fill in **App title** and **Short name** — anything works, like `tgaddon`. Leave the rest as-is.
4. Hit submit and copy your `api_id` and `api_hash`.

Getting an error when saving? Turn off your VPN or adblocker, or try a private/incognito window. That fixes it most of the time.

### One-time setup: find your channel ID

The addon needs to know which channel(s) to read from.

1. Create a channel in Telegram and keep it **Private** (recommended).
2. Open [web.telegram.org](https://web.telegram.org), click your channel, and look at the browser URL. It'll look like `https://web.telegram.org/a/#-1001234567890` — that number starting with `-100` is your channel ID.
3. Prefer a bot? Forward any message from the channel to `@username_to_id_bot` and it replies with the ID.

---

## Where can I deploy this?

Every service below works with the one-click buttons. None of them charge you at signup unless noted.

| Platform | What to expect | Deploy |
| :--- | :--- | :--- |
| **Render** | Free tier, no card needed. Sleeps after 15 min of inactivity (about a minute to wake). Has a 5GB/month outbound data cap — fine for testing, tight for daily use. | [![Deploy to Render](https://render.com/images/deploy-to-render-button.svg)](https://render.com/deploy?repo=https://github.com/SunilRoy-dev/stremio-telegram-debrid) |
| **Koyeb** | Free and always on (no sleeping). Needs a card check at signup, but doesn't charge it. | [![Deploy to Koyeb](https://www.koyeb.com/static/images/deploy/button.svg)](https://app.koyeb.com/deploy?type=git&repository=github.com/SunilRoy-dev/stremio-telegram-debrid&branch=main&name=stremio-telegram-debrid) |
| **Hugging Face Spaces** | Docker Spaces now require a **paid PRO plan** — this used to be free, but not anymore. | [Setup guide](#hugging-face-spaces) |
| **Railway** | Trial credits (roughly 500 hours of runtime), then it stops until you upgrade. | [![Deploy on Railway](https://railway.app/button.svg)](https://railway.app/new/template?template=https://github.com/SunilRoy-dev/stremio-telegram-debrid) |
| **Zeabur** | Trial credits, similar story to Railway. | [![Deploy on Zeabur](https://zeabur.com/button.svg)](https://zeabur.com/templates/deploy?template=https://github.com/SunilRoy-dev/stremio-telegram-debrid) |
| **Heroku** | Paid from $5/month, but rock solid, fast, and always on. | [![Deploy to Heroku](https://www.herokucdn.com/deploy/button.svg)](https://www.heroku.com/deploy/?template=https://github.com/SunilRoy-dev/stremio-telegram-debrid) |
| **Google Colab** | Free but temporary. Great for trying it out; shuts down after a few hours. | [![Open In Colab](https://colab.research.google.com/assets/colab-badge.svg)](https://colab.research.google.com/github/SunilRoy-dev/stremio-telegram-debrid/blob/main/deployment/colab/deploy_colab.ipynb) |

**Honest advice:** streaming is a bandwidth-hungry activity — one 1080p video uses roughly 1–2GB of outbound data. Free tiers with small monthly caps will run out quickly with regular watching. For a personal addon used by one or two people: start with Render (easiest, just know the 5GB cap), use Koyeb if you don't mind the card check (always on, no cap surprise), and go Heroku if you want zero drama and don't mind $5. More detail on each platform [further down](#deployment-platform-details).

## What it can do

Grouped by the stuff you'd actually care about, not the order I wrote the code in.

### Your library inside Stremio

**Catalog rows on the home screen.** The addon registers dedicated catalogs for your video collections, a **Recently Added** row (`tg-recent`, newest-first from the local SQLite index with zero extra Telegram calls), and Continue Watching rows. When `ENABLE_CHANNEL_CATALOGS=true` and multiple channels are configured, neutral channel-scoped rows (`tg-ch-1`, `tg-ch-2`, ...) are added without exposing private channel IDs in `manifest.json`. Only real video files are listed — subtitle and audio files that happen to sit in the channel are filtered out automatically, so you never get a stray `.srt` file cluttering your video catalogs.

**Smart filters & genre rows.** Alongside standard genres, `tg-movies`, `tg-series`, `tg-recent`, and channel-scoped catalogs expose local smart filters (`4K`, `1080p`, `720p`, `480p`, `MKV`, `MP4`, `Split/HLS`, `Newest`, `By Size`) evaluated purely from parsed local metadata, container extensions, split counts, timestamps, and sizes (zero extra API calls).

**Fast local-first search (FTS5) & manual overrides.** Indexed uploads are searchable via SQLite FTS5 (`unicode61 remove_diacritics 2`) with prefix matching, accent/apostrophe folding, conservative typo fallback, and automatic fallback to `LIKE` if FTS5 is unavailable. During catalog search, cached TMDB/Cinemeta hits return immediately while cold metadata fetches are capped by `FAST_SEARCH_BUDGET_S`. Manual title/IMDb overrides saved in `/configure` let you pin clean display titles, years, and IMDb IDs (`tt...`) for ambiguous personal uploads with zero Telegram RPCs.

**Multi-part and episodic videos grouped properly.** Files like `Demo Series S01E01.mkv`, `Demo Series S01E02.mkv` or `My Video Part 1.mp4` become one entry with an organized episode and part list. If the same part exists in multiple copies or resolutions, the highest resolution file wins. Split parts are stitched together automatically.

**Real posters and details.** Every item gets a poster, a description, a year and genres. With a free [TMDB API key](https://www.themoviedb.org/settings/api) you get the best results, including titles and posters in your own language via `TMDB_LANGUAGE` — for example `hi-IN` for Hindi or `es-ES` for Spanish. Without a key it falls back to Stremio's built-in Cinemeta, which works fine but stays in English. Either way, results are cached for 7 days so catalogs load fast and the metadata service isn't hammered.

### Playback

**Split files become one continuous video.** Telegram caps uploads at 2GB (regular accounts) or 4GB (Premium), so long videos often get uploaded in chunks — `My_Video.mkv.001`, `My_Video.mkv.002`, `My_Video.part1.mkv`, `My_Video.Part.1.of.2.mp4`, `1of2`, `(1/2)` and friends. The addon recognizes these patterns, exposes **both** a combined HLS stream (stitched on the fly with `ffmpeg`/`ffprobe`, unified audio parameters, monotonic timestamps, discontinuity markers, multi-audio `master.m3u8` switching when multiple tracks exist, embedded WebVTT subtitle extraction, and `chapters.json`) and the individual parts sorted numerically (`Part 1/N` .. `Part N/N`). More detail [below](#split-file-playback).

**Instant seeking.** Full range request support end to end (HTTP 206) for direct streams and individual parts, plus segment-level seeking on stitched HLS playlists.

**Stream links that don't die mid-video.** Telegram file references expire after a few hours. If a stream hits `FileReferenceExpired`, the addon refreshes it safely with a cooldown (`TG_FILE_REF_REFRESH_COOLDOWN`) so playback recovers without hammering Telegram.

**Companion & embedded subtitles.** Drop `.srt` or `.vtt` companion files next to your videos in the channel and they are discovered automatically from the local index with zero extra Telegram RPCs (matching both exact video stem and split-stripped stem), while `.ass` uploads are also supported via standard lookup. For HLS streams with embedded text subtitle tracks (`subrip`/`srt`/`webvtt`/`ass`/`ssa`/`mov_text`), the addon exposes offset-aligned WebVTT playlists (`subs/<idx>.m3u8`, `subs/<idx>.vtt`) on demand.

**ZIP archives — possible, but I don't recommend it.** You can play videos stored inside a `.zip` (including split ones like `.zip.001` / `.zip.002`). The catch: seeking doesn't work, startup is slow, and it's heavy on the server. If you care about the details, read the [ZIP section](#zip-support-read-this-before-uploading) — otherwise, just upload files directly.

### Safety and control

**The `/configure` wizard.** A password-protected web page where you set up everything — Telegram keys, channels, TMDB, timezone, rate limits, anti-ban & tuning settings, manual overrides, live health telemetry, and secret-free tuning export/import — with a live connection test before saving. Set `DISABLE_WIZARD=true` to disable it entirely. It's described in full [in its own section](#the-configuration-wizard), because it's the part most people will use.

**Always-on anti-ban protections.** Hammering Telegram's API is how accounts end up restricted. Regardless of `RATE_LIMIT_ENABLED`, the addon serves repeat lookups from SQLite first, negative-caches missing results (`NEGATIVE_CACHE_TTL`), coalesces duplicate concurrent lookups (singleflight), paces RPCs (`TG_MIN_RPC_GAP`) and chunk reads (`TG_MIN_CHUNK_GAP`), applies **adaptive DC backoff** (relaxing the effective RPC gap when repeated floods occur and decaying gradually after clean RPCs), caps concurrent DC media downloads (`TG_MAX_CONCURRENT_MEDIA`), pauses all RPCs during a `FloodWait`/`SlowmodeWait` circuit breaker, halts cleanly on fatal auth/ban errors, debounces `media_group_id` album bursts (`ALBUM_DEBOUNCE_S`, flushed automatically on search/recent/stop), indexes new channel posts passively via event handlers rather than polling loops, and schedules at most one cooldown-gated gap catch-up sync (`ENABLE_GAP_SYNC`) when message ID gaps appear. TMDB and Cinemeta metadata lookups are also rate-limited, retried with `Retry-After` backoff, and negative-cached.

**Health & status endpoints.** `GET /health` exposes unauthenticated liveness/degraded status (`ffmpeg_available`, `effective_rpc_gap`, `backoff_warning`, and `backoff_message`, plus `Retry-After` during cooldowns — no secrets, paths, filenames, or channel contents) for Docker/Render healthchecks. `GET /status` exposes safe aggregate stats (`hls`, `streaming`, `metadata`, sanitized per-channel cursor summaries, `fts_enabled`, and `overrides_count`, protected by `API_KEY` when configured).

**Rate limiting you control.** Off by default — your personal instance, your call. If you ever share the addon link with a group, turn it on (one checkbox in the wizard or `RATE_LIMIT_ENABLED=true`) and each visitor gets their own budget: 120 API requests per minute and 600 media range / HLS segment requests per minute (generous so normal playback never trips it). Exceeding it returns HTTP 429 with CORS headers and `Retry-After`. Behind a reverse proxy (Traefik, Nginx, Render, Heroku), enable `TRUST_PROXY_HEADERS=true` so real visitor IPs are read from the rightmost proxy hop (`TRUST_PROXY_HOPS`).

**Watch history.** Every stream gets start, seek and stop events recorded. A session that sits idle for 10 minutes is treated as stopped. Anything between roughly 1% and 95% watched shows up in the Continue Watching rows (deduplicated per series), with progress and play counts. For episodic videos, the entry links back to the collection's part list with the last-watched item noted.

**Play logs in Telegram (optional).** Set `LOG_CHANNEL_ID` (or fill it in the wizard) and a channel of your choice receives a message for every playback event — with the file name, your region's date and time (from `TIMEZONE`), the year, and how many times that file has been played in total. Example:

```text
🟢 Playback Started
📁 File: `My_Video_2025_1080p.mkv`
📅 Date & Time: `2026-09-25 21:45:10` (Asia/Kolkata)
📆 Year: `2026`
🔁 Play Count: `1`
💬 Source Channel: `-1001234567890`
🆔 Message ID: `42`
```

Seek, stop and finish events get logged the same way, including progress. Not interested? `WATCH_LOG_EVENTS=false` turns the whole thing off.

---

## The configuration wizard

This is the part designed for people who don't want to touch config files, and it replaces the old "edit a dozen environment variables" ritual.

**How it works:**

1. Deploy the addon with no configuration at all (on platforms with persistent disk/volumes).
2. Open `https://your-deployed-url/configure` in a browser.
3. **On first visit** (only when no `data/config.json` and no credentials exist in env vars) the page asks you to *claim* it by setting an owner password (minimum 6 characters). From that moment on, only that password opens the page.
4. Fill in the form: API ID and Hash, your session string (or bot token), your channel IDs, optional extras (TMDB key and language, log channel, timezone, manifest `API_KEY`, rate limit toggle, cache TTL), and **Section 6: Advanced & anti-ban safety** (`TG_MIN_RPC_GAP`, `TG_MAX_CONCURRENT_MEDIA`, `TG_SYNC_COOLDOWN`, `NEGATIVE_CACHE_TTL`, `FAST_SEARCH_BUDGET_S`, `ALBUM_DEBOUNCE_S`, `ENABLE_CHANNEL_CATALOGS`, `ENABLE_GAP_SYNC`, `TRUST_PROXY_HEADERS`).
5. Hit **Test Telegram connection**. It checks your credentials against Telegram (cooldown-protected and rate-limited against spam) and tells you who you're logged in as. Takes about 15 seconds.
6. Hit **Save & apply**. The settings are validated, written atomically (`0600`) to `data/config.json`, the Telegram client restarts with the new values, and a copyable **Addon Manifest URL** box appears right away (`/<api_key>/manifest.json` or `/manifest.json`, with clipboard fallback).

Built-in wizard tools (all auth-protected, with CSRF enforcement on every mutation):

- **Live Index, Cooldown & Health card (`GET /configure/health`):** zero-RPC view of indexed messages, FTS5 status, per-channel cursor counts/timestamps (no private chat IDs), active FloodWait or adaptive backoff warnings, active HLS sessions, cache/temp byte usage, and `ffmpeg` availability.
- **Manual Title & IMDb Overrides (`GET/POST/DELETE /configure/overrides`):** map ambiguous personal filenames or keywords to a clean title, year, media type (`movie`/`series`), notes, or IMDb ID (`tt...`).
- **Cooldown-gated Resync (`POST /configure/resync`):** runs an incremental `sync_channels(force=False)` scan while strictly enforcing `TG_SYNC_COOLDOWN` and FloodWait breakers (returns HTTP 429 + `Retry-After` if on cooldown).
- **Non-destructive Clear Search Cache (`POST /configure/clear-search-cache`):** clears only search and negative caches while preserving watch history, Continue Watching, manual overrides, indexed messages, and wizard sessions.
- **Clear Persistent Cache (`POST /configure/clear-cache`):** full cache/history/index reset (still preserves active wizard login sessions).
- **Secret-free Tuning Export/Import (`GET /configure/export`, `POST /configure/import`):** exports and imports strictly non-secret tuning keys (`EXPORTABLE_KEYS`); credentials, tokens, passwords, channel IDs, hostnames, and `DISABLE_WIZARD` are never exported and are silently ignored on import.

> [!TIP]
> **Uploaded new videos to your channel?** New channel posts are indexed automatically in real time (with album burst coalescing via `ALBUM_DEBOUNCE_S`), and Telegram search results are cached for 30 minutes (`CACHE_TTL=1800`) to keep requests fast and prevent rate limits. Use **Clear search cache** for a non-destructive refresh, **Resync channels** after offline gaps, or **Clear persistent cache** only for a full reset.

> [!IMPORTANT]
> **Claim the wizard yourself, right after deploying.** If you deploy without setting `CONFIG_PASSWORD` or any Telegram credentials, the *first person* who opens `/configure` gets to claim it. If you'd rather be safe from the start, set `CONFIG_PASSWORD` as an env var (skipping the claim step entirely) or set `DISABLE_WIZARD=true` to disable `/configure` completely.

A few things worth knowing:

- Passwords are stored as versioned PBKDF2-HMAC-SHA256 hashes (`pbkdf2$120000$...`), never in plain text (including passwords containing `$`).
- If `data/config.json` exists but is corrupted or unreadable, first-run claiming **fails closed** instead of reopening takeover access.
- Wizard login cookies are `HttpOnly` and scoped to `/configure`; no session tokens are placed in URL query strings (iframe embeds like Hugging Face Spaces authenticate via `sessionStorage` + `x-wizard-token` header).
- Login sessions are SHA-256 hashed, capped, stored in SQLite with a **12-hour TTL**, survive restarts, and are invalidated immediately on logout or when `CONFIG_PASSWORD` is changed.
- Cross-site CSRF form posts are blocked, login/claim attempts are throttled per-IP and globally, and `X-Forwarded-For` is ignored unless `TRUST_PROXY_HEADERS=true`.
- Anything saved in the wizard overrides the same setting from env vars. Env vars still work as fallback for anything the wizard hasn't set.

---

## Split file playback

If Telegram's 2GB/4GB upload cap forced you to upload a long video in parts, the addon puts it back together at play time. You don't configure anything — it recognizes the patterns on its own:

- **Numbered extensions:** `My_Video.mkv.001`, `My_Video.mkv.002`, `My_Video.mkv.0001`, `My_Video.mkv.0002`...
- **Part indicators:** `My_Video.part1.mp4`, `My_Video.part2.mp4`, `My_Video.Part.1.of.2.mkv`, `My_Video_part_1.mp4`...
- **Compact markers:** `My_Video.1of2.mkv`, `My_Video (1/2).mp4`, `My_Video [1/2].mkv`...

What happens under the hood: distinct parts are deduplicated, grouped carefully (avoiding accidental merges across different resolutions/video MIME types), and sorted strictly numerically (`Part 1` .. `Part 10`). You get **both** stream choices in Stremio:

1. **Combined HLS stream (`[HLS · N Parts]`):** uses a rolling `ffmpeg`/`ffprobe` HLS pipeline (`-f hls -muxdelay 0 -muxpreload 0`) with MP4 `ctts`/`elst` and MKV Cues/tail duration probing, `EXT-X-DISCONTINUITY` between parts, and unified cross-part audio (stream-copied only when all parts share identical TS-safe codec/sample-rate/channels, otherwise transcoded consistently to AAC 48 kHz stereo). The default `playlist.m3u8` endpoint also supports `?a=<idx>` audio-track selection; when multiple audio tracks exist, an extra Multi-Audio HLS stream pointing to `master.m3u8` (`#EXT-X-VERSION:4` with `#EXT-X-MEDIA` audio and subtitle renditions) is offered. Embedded text subtitles are served as offset-aligned WebVTT via `subs/<idx>.m3u8` and `subs/<idx>.vtt`, and chapter markers from MP4 `chpl`, MKV EBML `Chapters`, or `ffprobe` are served at `chapters.json`. Runaway/abandoned `ffmpeg` processes are killed and reaped automatically on disconnect or timeout, with bounded disk/runahead backpressure.
2. **Individual part streams (`Part 1/N`, `Part 2/N`, ...):** direct HTTP 206 byte-range streams if you prefer playing one part directly without `ffmpeg`.

> [!NOTE]
> Combined HLS stitching requires **`ffmpeg` and `ffprobe`** on `PATH`. Both are included automatically in the Docker image, `app.json` (Heroku buildpack), and Colab notebook. If running directly via `python addon.py`, install `ffmpeg` on your system.

---

## ZIP support (read this before uploading)

> [!CAUTION]
> **ZIP playback can't seek.** To skip to minute 40 of a video inside a ZIP, the server has to download and unpack everything from the start to that point. For big files that takes so long your player gives up first. Startup is slow too. If seeking matters — and it does for most people — upload your videos **directly** as `.mp4`, `.mkv` etc., or as split video parts. ZIPs are a last resort.

That said, if you already have ZIPs in the channel: the addon opens them, lists the video files inside as playable items, and streams them. Split ZIPs (`.zip.001`, `.zip.002`) work as well. Just know the limitations above before you wonder why the scrub bar isn't cooperating.

---

## Naming and matching guide

The addon finds your files by reading file names and message captions. The cleaner the name, the better the matching.

```text
[Title] [Part/Episode info] [Extra tags].extension
```

**Rules of thumb:**

1. **Title and part details can go in the file name, the caption, or both.** The addon reads all of them.
2. **Numbering and part formats are flexible.** `S01E01`, `s1e1`, `1x01`, `Season 1 Episode 1`, `Part 1`, `Temporada 1 Capitulo 1` (Spanish and other languages work), `Ep 12`, `capitulo 12`, `[12]`, `- 12 -` — all work. Standalone part numbers are grouped together automatically.
3. **Videos sent directly as Telegram video messages work too**, even without an extension in the name.
4. **Put extras at the end:** resolution, audio tags and the like — e.g. `Demo_Series_S01E02_[1080p]_[Multi-Lang].mkv`.

## Telegram credentials: bot token vs. user session

The addon can log into Telegram two ways, and the difference matters a lot for streaming. my advice is to use both bot token and user session for best experience.  

> [!IMPORTANT]
> **Use a user session string if you can.** Bots are limited to 2GB files, get throttled hard by Telegram, and are generally flaky for streaming large files. A user session handles files up to 4GB, downloads faster, and is far more stable. It's what I use personally.

**Bot token** — what it is: a token from [@BotFather](https://t.me/BotFather). The catch: Telegram enforces a hard 2GB limit on bot downloads, and connection rates are throttled. Files over 2GB simply won't stream. Setup: the bot must be an **administrator** of your channel so it can read messages.

**User session** — what it is: a string that represents your own Telegram account login. The upside: no 2GB wall (up to 4GB), faster speeds, no throttling drama. Setup: your account just needs to be a member of the channel. No admin rights needed.

> [!CAUTION]
> **Treat your session string like a password to your whole Telegram account.** Anyone holding it can read and write your chats.
> - Never paste it into files, screenshots, or public repos.
> - Only enter it as a secret on your hosting platform, or into the wizard over HTTPS.
> - Generate it yourself, on your own device, using the scripts below.

### How to generate USER_SESSION_STRING on your computer

Run this in a terminal (Python installed, `pip install pyrogram tgcrypto` done once):

```bash
python -c "
import asyncio
from pyrogram import Client
api_id = int(input('API ID: '))
api_hash = input('API HASH: ')
async def main():
    async with Client('session_gen', api_id=api_id, api_hash=api_hash, in_memory=True, no_updates=True) as app:
        print('\nYour USER_SESSION_STRING is:\n')
        print(await app.export_session_string())
        print('\nCopy the string completely.')
async def run():
    try:
        await main()
    except Exception as e:
        import traceback
        traceback.print_exc()
asyncio.run(run())
"
```

Enter your API ID, API Hash, phone number and the login code Telegram sends you. Then copy the printed string.

### How to generate USER_SESSION_STRING on your phone

**Option A — Android with Pydroid 3 (works offline):**

1. Install **Pydroid 3 - IDE for Python 3** from the Play Store.
2. In the app menu, open **Pip**, search for `pyrogram tgcrypto`, install.
3. Paste this into the editor:

```python
import asyncio
from pyrogram import Client
api_id = int(input('API ID: '))
api_hash = input('API HASH: ')
async def main():
    async with Client('session_gen', api_id=api_id, api_hash=api_hash, in_memory=True, no_updates=True) as app:
        print('\nYour USER_SESSION_STRING is:\n')
        print(await app.export_session_string())
asyncio.run(main())
```

4. Tap the play button and answer the prompts (API ID, API Hash, phone number, login code).
5. Copy the string from the output.

**Option B — any phone or PC, straight in the browser (Google Colab):**

[![Open In Colab](https://colab.research.google.com/assets/colab-badge.svg)](https://colab.research.google.com/github/SunilRoy-dev/stremio-telegram-debrid/blob/main/deployment/colab/generate_session.ipynb)

Open the notebook, fill in your `API_ID` and `API_HASH`, run both steps, log in with the code Telegram sends, and copy the string. Nothing gets installed on your device.

---

## Configuring your channels

Multiple channels work fine — separate them with commas.

- **Private channels:** use their numeric IDs, e.g. `-1001234567890` (see [how to find it](#one-time-setup-find-your-channel-id)).
- **Public channels:** username with or without `@`, e.g. `@my_channel`.
- **Multiple channels:** `-1001234567890, @my_public_channel, another_one`.

Access rules: with a **bot token**, the bot must be an admin in each private channel. With a **user session**, your account just needs to be joined to the channel.

**Performance tip:** keep it to 5–10 channels max. Searches run channel by channel, and Stremio gives the addon only a few seconds to respond before it gives up. More channels = slower responses and a grumpier Telegram.

---

## All settings reference

You can set core options through the [wizard](#the-configuration-wizard) or via environment variables. Env-only variables are marked `(env only)`.

| Variable | Required | Default / Range | What it does |
| :--- | :---: | :--- | :--- |
| `API_ID` | Yes* | — | Telegram API ID from [my.telegram.org](https://my.telegram.org). |
| `API_HASH` | Yes* | — | Telegram API Hash from the same place. |
| `TELEGRAM_CHANNEL_ID` | Yes* | — | Channel IDs / usernames, comma-separated. |
| `USER_SESSION_STRING` | — | — | User session string. Recommended over a bot token (`>2 GB` files). |
| `BOT_TOKEN` | — | — | Bot token from @BotFather. Use this *or* a session string (session wins). |
| `ADDON_URL` | Yes* | `http://localhost:7860` | Public URL of your deployed app, e.g. `https://myaddon.onrender.com`. |
| `API_KEY` | No | — | Extra key for the manifest URL (`https://your-domain/YOUR_KEY/manifest.json`) and `/status`. |
| `CONFIG_PASSWORD` | No | — | Password for the `/configure` wizard. If unset and no credentials exist, the first visitor claims it. |
| `DISABLE_WIZARD` | No | `false` | `(env only)` Set `true` to disable `/configure` completely (returns 404). |
| `LOG_CHANNEL_ID` | No | — | Channel that receives play/seek/stop log messages. |
| `TIMEZONE` | No | `UTC` | Timezone for log timestamps, e.g. `Asia/Kolkata` or `UTC+05:30`. |
| `WATCH_LOG_EVENTS` | No | `true` | Record watch events. `false` disables logging and Continue Watching. |
| `TMDB_API_KEY` | No | — | Free key from [themoviedb.org](https://www.themoviedb.org/settings/api) for posters, genres and localized titles. Falls back to Cinemeta. |
| `TMDB_LANGUAGE` | No | `en-US` | Language code for TMDB results (`language=` param), e.g. `hi-IN`, `es-ES`. |
| `CACHE_TTL` | No | `1800` (`60–604800`) | Search cache duration in seconds. |
| `NEGATIVE_CACHE_TTL` | No | `300` (`15–86400`) | Cache duration for missing/404 lookups (prevents repeated hits). |
| `CACHE_MAX_ENTRIES` | No | `5000` (`200–200000`) | `(env only)` Maximum rows kept in SQLite `kv_cache` (wizard sessions excluded from eviction). |
| `RATE_LIMIT_ENABLED` | No | `false` | Enable per-IP rate limiting (recommended when sharing publicly). |
| `RATE_LIMIT_REQUESTS` | No | `120` (`1–100000`) | API requests per window per IP. |
| `RATE_LIMIT_WINDOW` | No | `60` (`1–86400`) | Rate limit sliding window in seconds. |
| `RATE_LIMIT_STREAM_REQUESTS` | No | `600` (`1–200000`) | Media range & HLS segment requests per window per IP. |
| `RATE_LIMIT_MAX_KEYS` | No | `10000` (`100–500000`) | `(env only)` Maximum tracked client IP buckets in memory (LRU evicted). |
| `RATE_LIMIT_GLOBAL_API` | No | `0` (unlimited) | `(env only)` Optional global API request ceiling per window. |
| `RATE_LIMIT_GLOBAL_STREAM` | No | `0` (unlimited) | `(env only)` Optional global stream request ceiling per window. |
| `TRUST_PROXY_HEADERS` | No | `false` | Trust `X-Forwarded-For` / `X-Forwarded-Proto` (enable only behind Traefik, Nginx, Render or Heroku). |
| `TRUST_PROXY_HOPS` | No | `1` (`1–10`) | `(env only)` Rightmost trusted proxy hop count when reading `X-Forwarded-For`. |
| `TG_MIN_RPC_GAP` | No | `1.0` (`0.25–30.0`) | Minimum pacing delay in seconds between Telegram RPC calls. |
| `TG_MAX_CONCURRENT_MEDIA` | No | `2` (`1–4`) | Maximum simultaneous Telegram DC media downloads. |
| `TG_MIN_CHUNK_GAP` | No | `0.05` (`0.0–5.0`) | `(env only)` Minimum delay in seconds between media chunk reads. |
| `TG_MAX_STREAM_MBPS` | No | `0.0` (unlimited) | `(env only)` Optional per-stream bandwidth ceiling (Mbps). |
| `TG_FILE_REF_REFRESH_COOLDOWN` | No | `30` (`5–3600`) | `(env only)` Cooldown between forced `FileReferenceExpired` refreshes. |
| `TG_MAX_FLOOD_WAIT_SLEEP` | No | `60` (`5–300`) | `(env only)` Maximum inline FloodWait sleep threshold in seconds. |
| `TG_SYNC_COOLDOWN` | No | `120` (`30–86400`) | Minimum interval between channel sync scans in seconds. |
| `TG_INITIAL_SYNC_LIMIT` | No | `200` (`1–500`) | `(env only)` Max messages fetched during initial channel backfill. |
| `TG_INCREMENTAL_SYNC_LIMIT` | No | `40` (`1–200`) | `(env only)` Max messages fetched during incremental channel sync. |
| `FAST_SEARCH_BUDGET_S` | No | `1.5` (`0.2–15.0`) | Time cap in seconds for cold TMDB/Cinemeta enrichment during catalog search. |
| `ENABLE_CHANNEL_CATALOGS` | No | `true` | Expose neutral channel-scoped catalog rows (`tg-ch-1`, `tg-ch-2`, ...) when multiple channels are configured. |
| `ALBUM_DEBOUNCE_S` | No | `0.75` (`0.0–5.0`) | Debounce delay in seconds to coalesce `media_group_id` album writes (flushed on search/recent/stop). |
| `ENABLE_GAP_SYNC` | No | `true` | Run one-shot cooldown-gated gap catch-up sync when message ID gaps are detected. |
| `DATA_DIR` | No | `./data` | `(env only)` Where the SQLite cache and wizard config live. Mount it as a volume to survive restarts. |
| `PORT` | No | `7860` (`1–65535`) | `(env only)` Server port. |
| `AUTO_UPDATE` | No | `false` | `(env only, Docker/Spaces)` Optionally pulls latest code on container restart (fails open with a warning). |
| `GITHUB_REPO_URL` | No | upstream URL | `(env only)` Custom fork URL to pull from when `AUTO_UPDATE=true`. |

*\* — "required" only if you skip the wizard or deploy on ephemeral storage (Heroku / Render free tier).*

---

## Deployment platform details

The details behind the table above, so you can pick with open eyes.

### Render

`render.yaml` deploys via Docker (`runtime: docker`, with `ffmpeg` & `ffprobe` included) and configures `healthCheckPath: /health`. Free hobby tier has **sleep** (15 min idle), a **5GB/month outbound cap**, and **ephemeral disk** (SQLite cache and `/configure` edits reset on restart unless you attach a paid persistent disk on `/app/data`).

### Koyeb

Free tier, always on, no sleep — but card verification at signup (nothing gets charged). One free service per account. If you want a free instance that behaves like a real server, this is the one.

### Hugging Face Spaces

> [!WARNING]
> Docker Spaces now require a **paid PRO subscription**. The free tier only supports Gradio/Streamlit/static templates, so this is no longer the free home it used to be. Also note Hugging Face enforces its content rules aggressively on public Spaces, and video streaming tends to get flagged quickly.

If you do have PRO, setup is simple: fork this repo, create a Space with the **Docker** SDK, upload the files (or set up auto-update), add `ADDON_URL` as a secret and configure the rest in the wizard. Public or private Space, keep secrets in **Settings → Variables and secrets**, never in files. `AUTO_UPDATE=true` + `GITHUB_REPO_URL=<your fork>` makes the Space pull your latest code on every restart, which is handy for updates.

### Railway

Trial credits worth about 500 hours of runtime per month. When the credits run out, the service stops until you upgrade to a developer plan (card required, usage-based billing).

### Zeabur

Same idea as Railway — trial credits, then it stops. Fine for a short test.

### Heroku

Paid (Eco dynos from $5/month), always on, fast, no sleep. `app.json` configures the official `heroku/heroku-buildpack-activestorage-preview` buildpack (for `ffmpeg`/`ffprobe`) ahead of `heroku/python` and sets `TRUST_PROXY_HEADERS=true`. Because Heroku dyno storage is ephemeral, pass credentials as Config Vars. Use the deploy button above, or the [Colab deployer notebook](https://colab.research.google.com/github/SunilRoy-dev/stremio-telegram-debrid/blob/main/deployment/colab/deploy_heroku.ipynb).

### Google Colab (temporary runs)

Free and useful for testing. The [Colab notebook](https://colab.research.google.com/github/SunilRoy-dev/stremio-telegram-debrid/blob/main/deployment/colab/deploy_colab.ipynb) clones `main`, installs `ffmpeg`, starts the server with an ngrok tunnel, and prints the manifest + `/configure` URLs. The container dies after a few hours or when you close the tab, so it's a demo environment, not a home.

---

## Run it on your own machine

**With Python (3.11+ recommended, 3.10+ supported):**

Install **`ffmpeg`** (includes `ffprobe`) first if you want combined HLS multi-part stitching.

```bash
git clone https://github.com/SunilRoy-dev/stremio-telegram-debrid.git
cd stremio-telegram-debrid
python -m venv .venv
# Windows: .venv\Scripts\activate   |   Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
python addon.py
```

Then open `http://localhost:7860` (or `http://localhost:7860/configure`) and set things up. For Stremio to reach a local server from other devices, you'll need a tunnel (ngrok, cloudflared) or to keep everything on one device.

**With Docker Compose:**

```bash
docker compose up --build
```

The `data/` folder is mounted as a volume at `/app/data` (ensure UID `1000` can write to it), `.env` is optional for wizard-first runs, `init: true` reaps child `ffmpeg` processes, and the container includes a `/health` healthcheck.

**On a VPS with Traefik (Viren070's template):** if you run [Viren070/docker-compose-template](https://github.com/Viren070/docker-compose-template), drop in the pre-made compose file:

```bash
mkdir -p apps/stremio-telegram-debrid
curl -s https://raw.githubusercontent.com/SunilRoy-dev/stremio-telegram-debrid/main/deployment/vps/compose.yaml -o apps/stremio-telegram-debrid/compose.yaml
```

Then add `- apps/stremio-telegram-debrid/compose.yaml` under the `include:` section of the template's root compose file, make sure `addon` is in your `COMPOSE_PROFILES`, set `TRUST_PROXY_HEADERS=true` in `.env` (since Traefik sits in front), and run `docker compose up -d`. The compose file mounts `./data:/app/data` so config and cache survive Watchtower updates. If you already run a global Watchtower container, delete the `stremio-telegram-debrid-updater` block from the compose file to avoid running two of them.

---

## Installing it in Stremio

### Method A — 1-Click Install via Landing Page (Easiest)
1. Open your deployed URL `https://your-deployed-url` in any web browser.
2. If you set an `API_KEY`, type it into the input box on the landing page.
3. Click **Install on Stremio App** to open the Stremio desktop or mobile app directly, or click **Install on Stremio Web** if you watch from your browser.

### Method B — Manual Install
1. Open **Stremio** (desktop, mobile or web).
2. Go to the **Add-ons** section (puzzle piece icon).
3. In the search bar at the top, paste your manifest URL:
   - Without API key: `https://your-deployed-url/manifest.json`
   - With API key: `https://your-deployed-url/YOUR_API_KEY/manifest.json` (or `https://your-deployed-url/manifest.json?api_key=YOUR_API_KEY`)
4. Click **Install** when prompted.
5. In Stremio, open your Discover or Home screen. Your Telegram video catalogs and Continue Watching rows will appear automatically.
6. When playing split videos, you'll see `[HLS · N Parts]` for combined playback followed by `Part 1/N` .. `Part N/N` in numeric order.

### Troubleshooting: Nothing shows up?
- **Check file names:** The addon matches files by reading captions and clean names. Check the [naming guide](#naming-and-matching-guide) — e.g. `My_Video_2025_1080p.mkv` or `Demo_Series_S01E01.mkv`.
- **Check channel ID:** Private channels must start with `-100` (e.g. `-1001234567890`). See [how to find your channel ID](#one-time-setup-find-your-channel-id).
- **Check bot permissions:** If using a bot token instead of a user session, the bot *must* be added as an administrator in the private channel.
- **Check health:** Open `https://your-deployed-url/health` (or the live health card inside `/configure`) to verify whether FTS5, `ffmpeg`, or Telegram cooldown/adaptive backoff are active.
- **Wrong title or missing IMDb match:** Add a rule under **Manual title & IMDb overrides** in `/configure` to map a filename/caption keyword to the right display title, year, or IMDb ID.
- **Refresh search or missed uploads:** Click **Clear search cache** in `/configure` (preserves watch history, Continue Watching, overrides, and indexed messages), or click **Resync channels** after offline gaps (cooldown-gated). Use **Clear persistent cache** only for a full reset.
- **Check connection:** Open `/configure` and click **Test Telegram connection** to verify your credentials are alive and responding.

---

## Contributing

Bug reports, feature ideas and pull requests are all welcome. If something breaks, an Issue with your platform, what you played and what happened usually gets it fixed fastest.

## Credits

Built on top of some great open source:

- **[FastAPI](https://fastapi.tiangolo.com/)** and **[Uvicorn](https://www.uvicorn.org/)** — the web server doing the proxying.
- **[Pyrogram](https://github.com/pyrogram/pyrogram)** + **[tgcrypto](https://github.com/pyrogram/tgcrypto)** — the Telegram connection and its speed.
- **[FFmpeg](https://ffmpeg.org/)** — multi-part HLS stitching and audio normalization.
- **[Cinemeta](https://github.com/Stremio/stremio-cinemeta)** — Stremio's own metadata service, used as fallback.
- **[TMDB](https://www.themoviedb.org/)** — posters, titles and genre data. This product uses the TMDB API but is not endorsed or certified by TMDB.

## License

This project is licensed under a non-commercial license — see the [LICENSE](LICENSE) file. In short: use it, modify it, self-host it as much as you like, but don't sell it, rent it out, or strip the credits. If you fork it, keeping the attribution links (footer, manifest, console banner) intact is the only real ask. If you come across someone reselling it or passing it off as their own, reporting it to the hosting platform usually gets it sorted.

## Before you deploy

This addon streams files from the Telegram channels *you* configure. Please use it with content you own or have permission to stream — what gets hosted in your channels, and who you share your addon link with, is on you. Also give the terms of your hosting platform a skim so there are no surprises.


