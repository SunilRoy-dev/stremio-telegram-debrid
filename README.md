---
title: Telegram Stremio & Nuvio Addon
emoji: 🎬
colorFrom: blue
colorTo: purple
sdk: docker
pinned: false
---

# Telegram Stremio & Nuvio Addon

![Telegram Stremio & Nuvio Addon Banner](stremio_telegram_banner.png)

[![License](https://img.shields.io/badge/License-PolyForm_NC_1.0.0-blue?style=for-the-badge)](LICENSE)
[![GitHub Stars](https://img.shields.io/github/stars/SunilRoy-dev/stremio-telegram-debrid?style=for-the-badge&logo=github)](https://github.com/SunilRoy-dev/stremio-telegram-debrid/stargazers)
[![GitHub Forks](https://img.shields.io/github/forks/SunilRoy-dev/stremio-telegram-debrid?style=for-the-badge)](https://github.com/SunilRoy-dev/stremio-telegram-debrid/network/members)

Turn your private Telegram channels (and optionally your own Google Drive) into a personal video library in **Stremio** and **Nuvio**. Upload your own videos to a channel, connect this Stremio / Nuvio addon once, and browse and watch them with posters, clean part lists, and instant playback. Nothing gets downloaded to your phone or PC first — when you press play, it streams straight from your cloud as you watch.

### Why I built this

I keep my personal videos on a private Telegram channel and wanted to watch them on my TV through Stremio without downloading every file first or running a home server 24/7. So I wrote this. It started as a small weekend script and grew into a full setup wizard, home screen rows, watch progress, and smooth playback for large split videos.

Found a bug, or is something in this guide confusing? Please open an Issue. Pull requests are welcome too.
*This project is meant for your own personal cloud videos — please only use it with channels and files you own or have permission to watch.*

> [!NOTE]
> If you like this project, leaving a ⭐ on the repo helps a lot and keeps me motivated to maintain it.

---

## Key Features

- **Simple browser setup** — Open `/configure`, fill out a quick form, test your connection, and copy your Stremio install link. No editing config files.
- **Stream straight from your cloud** — Play videos from your private Telegram channels (and optionally your own Google Drive via `rclone`) without downloading them first.
- **Big split videos play as one** — Multi-part uploads (over Telegram's 2GB/4GB limit) combine into one smooth video with synced audio, subtitles, and language switching.
- **Clean library & fast search** — New uploads appear right away, episodes stay grouped under one card, and you can filter by quality (`4K`, `1080p`, `720p`) or file type (`MKV`, `MP4`).
- **Posters & subtitles included** — Loads posters in your language (TMDB, Cinemeta, TVDB, or optional Kitsu for anime), picks up `.srt`/`.vtt` subtitles automatically, and lets you fix wrong matches in one click.
- **Continue Watching & family profiles** — Remembers where you paused and gives each person a separate Stremio/Nuvio profile link so watch history stays separate.
- **Watch in any player** — Works in Stremio, Nuvio, the built-in browser player, or VLC/MPV/Kodi via a one-click M3U playlist link.
- **Cloud or local — your choice** — Run on your PC, a 24/7 Oracle VPS, Render/Koyeb/Heroku, or with optional Cloudflare Tunnel / Workers (Cloudflare requires a paid plan for serving video — see [Cloudflare options](#which-cloudflare-option-should-i-pick)).
- **Built for small free servers** — Includes a 512 MB low-memory mode, a monthly data usage meter, and an optional GB cap.
- **Safe for your account** — Automatically paces Telegram requests, caches lookups, and includes an optional rate limit if you share your link with friends.

Want the full breakdown of tools (duplicate finder, match tester, upload tagging, backups)? See [What it can do](#what-it-can-do) and [The configuration wizard](#the-configuration-wizard) below.

---

## Getting started in 5 steps

No coding needed. You only touch a terminal once (to create a session string).

| Step | What you do | Where |
| :--- | :--- | :--- |
| **1. Fork this repo** | Click **Fork** at the top of this page to copy the project to your GitHub account. | This page |
| **2. Get Telegram API keys** | Create free API keys at [my.telegram.org](https://my.telegram.org). Takes about 2 minutes — [guide below](#one-time-setup-telegram-api-keys). | Telegram website |
| **3. Get a session string** | Run one small script on your computer, phone, or browser to get `USER_SESSION_STRING`. [Computer guide](#how-to-generate-user_session_string-on-your-computer) · [Phone / browser guide](#how-to-generate-user_session_string-on-your-phone) | Your device |
| **4. Deploy it** | Pick a host from the [deploy options](#where-can-i-deploy-this) and click its deploy button. | Hosting platform |
| **5. Configure and install** | Open `https://your-deployed-url/configure`, sign in with `CONFIG_PASSWORD` (or claim it with the one-time **Setup Token** from your server logs and set a password), paste your keys, click **Save & apply**, and install in Stremio or Nuvio. ([Install guide](#installing-it-in-stremio-or-nuvio)) | Browser + Stremio / Nuvio |

If you prefer environment variables instead of the web wizard, those work too — see the [Technical Reference](#technical-reference-for-advanced-users) at the bottom.

### One-time setup: Telegram API keys

1. Go to [my.telegram.org](https://my.telegram.org) and sign in with your phone number (for example `+1234567890`). Enter the login code Telegram sends you.
2. Click **API development tools**.
3. Enter any **App title** and **Short name** (for example `tgaddon`). Leave the rest as-is.
4. Submit and copy your `api_id` and `api_hash`.

Getting an error when saving? Turn off your VPN or adblocker, or try a private window.

### One-time setup: find your channel ID

1. Create a channel in Telegram and keep it **Private** (recommended).
2. Open [web.telegram.org](https://web.telegram.org), open your channel, and check the address bar. It looks like `https://web.telegram.org/a/#-1001234567890` — the number starting with `-100` is your channel ID.
3. Or forward any message from your channel to `@username_to_id_bot` and it will reply with the ID.

---

## Where can I deploy this?

Every service below has a one-click deploy button.

| Platform | What to expect | Deploy |
| :--- | :--- | :--- |
| **Render** | Free tier, no card needed. Sleeps after 15 minutes idle (takes about a minute to wake up) and includes 5GB/month of outbound data — good for trying it out. | [![Deploy to Render](https://render.com/images/deploy-to-render-button.svg)](https://render.com/deploy?repo=https://github.com/SunilRoy-dev/stremio-telegram-debrid) |
| **Koyeb** | Free and always on (no sleep). Asks for a card check at signup, nothing charged. | [![Deploy to Koyeb](https://www.koyeb.com/static/images/deploy/button.svg)](https://app.koyeb.com/deploy?type=git&repository=github.com/SunilRoy-dev/stremio-telegram-debrid&branch=main&name=stremio-telegram-debrid) |
| **Hugging Face Spaces** | Docker Spaces now need a **paid PRO plan**. | [Setup guide](#deployment-platform-details) |
| **Railway** | Free trial credits (~500 hours), then stops unless upgraded. | [![Deploy on Railway](https://railway.app/button.svg)](https://railway.app/new/template?template=https://github.com/SunilRoy-dev/stremio-telegram-debrid) |
| **Zeabur** | Free trial credits, similar to Railway. | [![Deploy on Zeabur](https://zeabur.com/button.svg)](https://zeabur.com/templates/deploy?template=https://github.com/SunilRoy-dev/stremio-telegram-debrid) |
| **Heroku** | Paid from $5/month — always on, fast, and reliable. | [![Deploy to Heroku](https://www.herokucdn.com/deploy/button.svg)](https://www.heroku.com/deploy/?template=https://github.com/SunilRoy-dev/stremio-telegram-debrid) |
| **Oracle Cloud Free VPS + Cloudflare Tunnel** | Free VPS, 24/7 (PC stays off), 10TB/month outbound data. *(Note: Cloudflare's CDN terms require a paid service for serving video via Tunnel — see [free direct HTTPS alternatives](#which-cloudflare-option-should-i-pick).)* | [Setup guide](deployment/oracle-vps/README.md) |
| **Your own PC + Cloudflare Tunnel** | No Render bandwidth limits while your PC is on. *(Same Cloudflare paid-service note applies for video — see [Cloudflare options](#which-cloudflare-option-should-i-pick).)* | [Setup guide](deployment/cloudflare-tunnel/README.md) |
| **Cloudflare Workers Paid ($5/mo)** | Paid (starts at \$5/month), 24/7, streams directly from Cloudflare's edge with 0 Render bandwidth. *(Template & guide only.)* | [Setup guide](deployment/cloudflare-mtproto/README.md) |
| **Google Colab** | Free, temporary (shuts down after a few hours). Nice for quick testing. | [![Open In Colab](https://colab.research.google.com/assets/colab-badge.svg)](https://colab.research.google.com/github/SunilRoy-dev/stremio-telegram-debrid/blob/main/deployment/colab/deploy_colab.ipynb) |

**Honest advice:** watching video uses a lot of data — one 1080p video is roughly 1–2GB. Free PaaS tiers with small limits (like Render's 5GB/month) fill up fast. Render is the easiest place to try it, **Oracle Cloud Free VPS** is the best free 24/7 option with plenty of data (use direct HTTPS like Caddy/Traefik + Let's Encrypt or Tailscale if you want zero Cloudflare video restrictions), and **Cloudflare Workers Paid (from \$5/mo)** or Heroku is solid if you want a simple paid setup. See [Deployment platform details](#deployment-platform-details) below for more info.

---

## What it can do

### Your library inside Stremio

- **Home screen rows & Recently Added:** your videos appear neatly on Stremio's Home screen, along with a **Recently Added** row so new uploads show up at the top, plus **Continue Watching**. Add more than one channel and you'll also get separate `Channel 1`, `Channel 2` rows (private channel IDs stay hidden). Stray subtitle or audio files are kept out of your video rows.
- **Easy filters:** browse by genre, resolution (`4K`, `1080p`, `720p`, `480p`), file type (`MKV`, `MP4`), split videos (`Split/HLS`), or sort by **Newest** or **By Size**.
- **Smart, fast search:** finds newly uploaded files right away, handles small typos, accents, hyphens, and apostrophes, and caps how long it waits for poster services so search stays snappy.
- **Grouped episodes and parts:** files like `Demo Series S01E01.mkv`, `Demo Series S01E02.mkv`, season-pack ranges (`S01E01 to E04`, `S01E01~E04`), or `My Video Part 1.mp4` sit under one card in the proper order (`Part 1` .. `Part 10`). If you have multiple copies, the higher resolution is shown first.
- **Posters and descriptions:** add a free [TMDB API key](https://www.themoviedb.org/settings/api) for posters, years, genres, and titles in your language (for example `hi-IN` or `es-ES`). Without a key, it falls back to Stremio's built-in Cinemeta in English.
- **Manual title fixes:** if a personal video or unusual filename gets matched to the wrong title, add a simple override rule in `/configure` to set the exact title, year, or ID you want.

### Playback

- **Smooth split-video playback:** videos split over Telegram's 2GB / 4GB limit play back as **one combined video** with synced audio and video — plus every individual part (`Part 1/N`, `Part 2/N`, ...) is still listed if you prefer playing one part directly.
- **Multiple audio tracks, subtitles & chapters:** if your video has more than one audio track, you get a **Multi-Audio** option so you can switch languages while watching. Built-in text subtitles and chapter markers are supported too when present in the file.
- **Instant seeking:** jump forward or backward smoothly on both normal videos and combined split videos.
- **Links that refresh automatically:** Telegram file links expire after a few hours. If a link expires mid-video, the addon safely refreshes it so playback keeps going.
- **Automatic subtitles:** upload a `.srt` or `.vtt` file with a matching name next to your video and it shows up automatically in Stremio's subtitle menu (`.ass` files are also picked up).
- **Browser preview player (upgraded):** open `/preview/...` (for Telegram) or `/preview/gdrive/...` (for Google Drive) directly in your browser. Includes an embedded & companion subtitle menu, `±0.5s` sync offset, font size selector, Picture-in-Picture, **Direct / HLS** toggle, **Auto-play Up Next** 5-second countdown, live buffer/bandwidth/dropped-frame stats, and extra shortcuts (`Space`, `←/→`, `J/K/L`, `C`, `↑/↓`, `0–9`, `F`, `M`, `N`).
- **Next-episode autoplay (`bingeGroup`):** episodes of the same series share a matching group ID in Stremio and Nuvio (for direct files, combined HLS, ZIP packs, Google Drive, and Cloudflare proxy links), so pressing play on Episode 1 smoothly continues to Episode 2 of the same quality.
- **Experimental `fMP4` HLS option:** keep `HLS_SEGMENT_TYPE=ts` (default MPEG-TS, works everywhere); `fmp4` is experimental and not yet ready for playback.
- **Google Drive backup & fallback:** optionally connect your own Google Drive via `rclone serve http`. Episodes group neatly under one card (`Season N` folders collapse automatically), and if Telegram is temporarily rate-limited or unreachable, matching Google Drive copies still play.
- **Smarter search & Continue Watching:** supports non-Latin titles (such as Hindi, Japanese, Korean, Cyrillic, and Arabic), real Kitsu / AniList / MAL title search when anime lookup is enabled, hides older unfinished episodes once the latest watched episode is over 95% done, and merges backups using `newer_wins` by default.
- **Live status pill & Nuvio / M3U links:** the landing page shows a live Online / Degraded / GDrive status badge, copyable manifest and M3U playlist links, family profile links (`/p/name/manifest.json`) with optional per-profile quality cap and sort order, a compact Nuvio Collections import URL (`/nuvio-collections.json`), and Nuvio setup instructions.
- **Stricter wizard login:** `API_KEY` no longer unlocks `/configure` — only `CONFIG_PASSWORD` (or the one-time Setup Token on first run) can sign in.
- **ZIP archives (not recommended):** playback from `.zip` and split `.zip.001` files works, but seeking does not. See the [ZIP section](#zip-support-read-this-before-uploading).

### Safety and control

- **Password-protected `/configure` page:** change settings, test your connection, check live status, manage title fixes, and grab your Stremio link — all from your browser.
- **Keeps your Telegram account safe automatically:** the addon is gentle by default. It saves past results so it doesn't repeat requests, spaces out calls, automatically slows down and takes a breather whenever Telegram says "wait," groups burst uploads (like albums) cleanly, and learns about new channel uploads as they arrive instead of constantly scanning. Poster services (TMDB and Cinemeta) are paced and cached too.
- **Optional rate limit for shared links:** off by default for personal use. Turn on one checkbox in `/configure` if you share your link with friends so each visitor gets a fair request limit.
- **Watch history & Continue Watching:** pause a video between roughly 1% and 95% and pick up right where you left off from Continue Watching (kept tidy with one card per series).
- **Optional play logs in Telegram:** add a log channel in `/configure` to receive play, seek, and stop messages with the filename, your local date and time, year, and play count:

```text
🟢 Playback Started
📁 File: `My_Video_2025_1080p.mkv`
📅 Date & Time: `2026-09-25 21:45:10` (Asia/Kolkata)
📆 Year: `2026`
🔁 Play Count: `1`
💬 Source Channel: `-1001234567890`
🆔 Message ID: `42`
```

---

## The configuration wizard

The easiest way to set up and manage everything — no editing config files needed.

**How to use it:**

1. Deploy the addon and open `https://your-deployed-url/configure`.
2. **On your first visit (owner-only):** if you set `CONFIG_PASSWORD` in your host's environment variables before starting, sign in with it right away. Otherwise, open your server logs (Render, Koyeb, Heroku, Docker logs, or terminal), copy the one-time **Setup Token** printed there, and paste it into `/configure` along with your new password (at least 6 characters). Once claimed, that token is deleted automatically.
3. Fill in your Telegram API ID, API Hash, session string (or bot token), and channel ID(s). You can also add optional extras like a TMDB key, language, log channel, timezone, addon password (`API_KEY`), and rate limit switch.
4. Click **Test Telegram connection** to make sure your login works (takes about 15 seconds).
5. Click **Save & apply**. Your settings are saved, the addon reconnects right away, and a **copyable Stremio install link** appears on screen.

**Handy tools inside `/configure`:**

- **Status alert banner & configuration warnings:** explains in plain English if a Telegram session expired, Telegram asked for a short pause, pacing slowed down automatically, or your monthly bandwidth warning/cap was reached — plus a friendly note when running in bot-token mode (2 GB cap, pointing to Section 14 for older files) and reminders if a bandwidth warning is at or above your cap, anime lookup is on, or `ADDON_URL` points at `localhost`.
- **Family profile, Nuvio Collections & playlist links:** type a profile name to copy a `/p/<name>/manifest.json` link for Stremio or Nuvio (so each person keeps separate watch history), optionally cap quality or choose sort order (`Best`, `Smallest`, `Newest`) per profile, copy a compact `/nuvio-collections.json` import link for Nuvio Home rows, or copy a `/playlist.m3u` link for VLC, MPV, or Kodi.
- **Live status & health card:** see how many videos are indexed, whether fast search and video stitching are ready, when each channel was last updated, and your **monthly outbound bandwidth** usage against any warning or cap you set.
- **Manual title, poster, anime & episode overrides:** fix the name, year, type, IMDb/anime ID (`kitsu:`, `anilist:`, `mal:`), custom poster link (`https://`), short description, or season/episode numbers of any video.
- **Match tester ("Why didn't this match?"):** test a filename and caption locally to see the parsed title, season/episode, cleaned tags, media badges, override remap, and match score — with zero Telegram requests.
- **Unmatched / no-poster files quick-fix:** spot files that didn't match or are missing a poster, read the short plain-English **Hint** explaining why, and click **Add Override** to pre-fill Section 7 or **Tag File** to pre-fill Section 13.
- **Manual upload tagging session & quick-tag (Section 13):** start a timed session, upload files normally to Telegram, and let the addon tag them locally without editing Telegram messages (with **Undo Last**, **Stop Session**, and quick-tag for older uploads).
- **Older files scan — archive backfill & bot ID-range import (Section 14):** pull older channel history in small, safe batches with a user session (saves where it stopped so you can continue anytime), or scan a known message ID range (up to 500 IDs per click) when using a bot that is an admin in the channel.
- **Clear search cache:** refreshes search results right away **without** wiping your watch history, Continue Watching, saved videos, or title fixes.
- **Resync channels:** checks for any uploads missed while your server was offline (with a safe cooldown so it can't be spammed).
- **Clear persistent cache:** full reset of cached data and history (keeps you logged in).
- **Duplicate uploads finder:** checks your local index for matching duplicate files (name + size) without contacting Telegram.
- **Backup & restore title fixes / watch history:** save or restore your manual overrides, watch progress, and series mapping as a secret-free JSON file.
- **Export / import basic settings:** download or upload your tuning settings as a small file to reuse on another server — passwords, keys, tokens, and channel IDs are **never** included.
- **Advanced & safety settings (Section 6):** adjust pacing, search speed limit, memory mode (`auto` / `low` for 512 MB hosts / `standard`), optional Kitsu anime lookup (off by default), preferred subtitle language, monthly bandwidth warning/cap, separate channel rows, album grouping, and gap sync — the defaults are already safe for most people.
- **Pick your poster/metadata provider & fallback (Section 6):** choose TMDB, Cinemeta/IMDb, optional Kitsu (or AniList/MAL), or optional TVDB with your own API key — automatically falls back if a key isn't set or nothing matches.
- **Deployment & streaming mode (Section 6):** switch between standard hosting (`auto`), local PC + Cloudflare Tunnel, 24/7 Oracle VPS + Cloudflare Tunnel, self-hosted Cloudflare Worker proxy ([guide](deployment/cloudflare/README.md)), or Cloudflare Workers Paid ($5/mo) direct edge template ([guide](deployment/cloudflare-mtproto/README.md)), plus set your `CF_TUNNEL_URL` when using a tunnel.
- **HLS segment format (Section 6):** keep `ts` (default MPEG-TS, works everywhere); `fmp4` is experimental / not yet ready for playback.
- **Own Google Drive via rclone (Section 6):** turn on personal Google Drive browsing by pointing the addon to your `rclone serve http` server (with optional username/password and root folder path), then click **Test rclone connection** to verify it before saving. Saving clears the Drive cache right away.

**How to turn on the new features in `/configure`:**

| Feature | Where in `/configure` | What to set |
| :--- | :--- | :--- |
| **Manual Upload Tagging** | **Section 13** (Upload Tagging) | Enter title, IMDb/anime ID, type, and starting season/episode, click **Start Session**, upload files to Telegram, then click **Stop Session** when done. Use **Quick-Tag** for older uploads. |
| **Older Files Scan** | **Section 14** (Older files scan) | With a user session, click **Scan next older batch** to load older history safely step-by-step. With a bot (admin in channel), pick a channel and enter a Start/End message ID (max 500 per click) and click **Scan ID range**. |
| **Google Drive via `rclone`** | **Section 6** (Google Drive) | Turn on **Enable Google Drive (rclone)**, paste your `rclone serve http` URL (plus optional username, password, and starting folder), click **Test rclone connection**, then **Save & apply**. |
| **Cloudflare Tunnel** | **Section 6** (Deployment mode) | Pick `local_tunnel` (your PC) or `cloud_vps` (Oracle VPS), paste your `https://...` tunnel URL into `CF_TUNNEL_URL`, then **Save & apply**. *(See [Cloudflare plan note](#which-cloudflare-option-should-i-pick).)* |
| **Cloudflare Worker proxy** | **Section 6** (Cloudflare stream) | Pick `cloudflare` or `both` in `CF_STREAM_MODE`, enter your deployed Worker HTTPS URL (`CF_STREAM_URL`) and the same 16+ char `CF_STREAM_SECRET`, then **Save & apply**. |
| **`fMP4` HLS (experimental)** | **Section 6** (HLS segment format) | Keep `HLS_SEGMENT_TYPE=ts` for playback; `fmp4` is experimental / not yet ready for playback. |
| **Anime / TVDB lookup** | **Section 6** (Metadata) | Turn on `ENABLE_ANIME_KITSU` (or `ENABLE_TVDB` with `TVDB_API_KEY`) and pick `META_PROVIDER` / `META_FALLBACK_PROVIDER`, then **Save & apply**. |
| **Family profiles & M3U** | Top link box / Landing page | Type a profile name (for example `kids`) to copy `/p/kids/manifest.json` for Stremio/Nuvio, or copy `/playlist.m3u` for VLC/MPV/Kodi. |

> [!TIP]
> **Uploaded a new video?** It shows up automatically right away. If you ever want to refresh older cached results, click **Clear search cache** (your watch history stays safe). If your server was offline during an upload, click **Resync channels**.

> [!IMPORTANT]
> **Only the owner can claim `/configure`.** Random visitors cannot claim your deployment.
> - **Recommended:** set `CONFIG_PASSWORD` in your hosting platform's environment variables before starting so `/configure` is locked immediately.
> - **Deploying without `CONFIG_PASSWORD`?** The server creates a one-time **Setup Token** and prints it only in your server logs (Render/Koyeb/Heroku/Docker logs or terminal). Paste that token into `/configure` along with your new password to claim it — once claimed, the token is deleted automatically.
> - `API_KEY` only protects your Stremio/Nuvio links — it **never** unlocks `/configure`.
> - To turn `/configure` off completely, set `DISABLE_WIZARD=true`.

---

## Manual upload tagging (simple guide)

Use this when filenames are messy (for example `video_01.mkv`, `clip.mp4`, or forwarded files with no title) and you **do not** want to rename or edit messages in Telegram. Tags are stored locally in the addon's database and never touch your Telegram messages.

**Option 1 — Tag as you upload (timed session):**
1. Open `/configure` → **Section 13 (Manual Upload Tagging)**.
2. Fill in the **Title**, **IMDb ID** (like `tt1234567`) or **Anime ID** (`kitsu:123` / `anilist:123` / `mal:123`), **Type** (`movie` or `series`), and for shows the **Season** and starting **Episode** (Season `0` works for specials).
3. Click **Start Session**.
4. Upload your videos to your Telegram channel normally. Each upload is tagged automatically in order — split parts (`.001`/`.002`, `Part 1`/`Part 2`) automatically share the same episode number.
5. Made a mistake on the last file? Click **Undo Last** to remove its tag and step the episode number back.
6. Click **Stop Session** when you finish uploading.

**Option 2 — Tag older files already in your channel:**
1. In **Section 13** (or by clicking **Tag File** next to an item in the **Unmatched / no-poster files** list), enter the channel slot (`Channel 1`, `Channel 2`, etc.), message ID, and title/ID details.
2. Save the tag — it takes effect right away with zero extra Telegram scans.

**Tip:** When you download a backup in `/configure`, all manual upload tags are included automatically (and restoring merges safely with `newer_wins`).

---

## Google Drive via `rclone` (simple guide)

Connect your own personal Google Drive alongside Telegram — great as a second library **and** as a backup if Telegram rate-limits you temporarily.

1. On your PC or VPS where `rclone` is installed and signed in to your Google Drive, start the read-only HTTP server:
   ```bash
   rclone serve http mygdrive:Media --addr 127.0.0.1:8080 --user myuser --htpasswd /path/to/htpasswd
   ```
   *(Replace `mygdrive:Media` with your own rclone remote name and folder. You can also set the `RCLONE_PASS` environment variable instead of passing `--pass` on the command line, since CLI flags are visible in process lists.)*
2. Open `/configure` → **Section 6 (Google Drive via rclone)**.
3. Turn on **Enable Google Drive (rclone)**.
4. Fill in:
   - **rclone URL:** e.g. `http://127.0.0.1:8080` for a local Python run, or `http://host.docker.internal:8080` when running inside **Docker Compose** (local PC/LAN IPs are allowed; cloud-metadata/link-local addresses are blocked for safety).
   - **Username / Password:** the same `--user` and password configured via `--htpasswd` or `RCLONE_PASS` (password is stored as a secret and never shown again).
   - **Root folder:** leave `/` to scan the served folder, or set a subfolder like `/Videos`.
   - **Cache TTL:** how many seconds to keep directory listings cached (default `300`).
5. Click **Test rclone connection** to make sure the addon can reach your server.
6. Click **Save & apply**, then refresh your addon in Stremio or Nuvio.

**What you get automatically:**
- Two new rows: **Google Drive Movies** and **Google Drive Series** (with `Season 1`, `Season 2`, `Season 0` subfolders collapsed under one show card).
- Sidecar subtitles (`.srt`, `.vtt`, `.ass`, `.ssa`, `.sub`) in the **same folder** match automatically without colliding across folders.
- Browser preview at `/preview/gdrive/<file_id>` with subtitle controls and keyboard shortcuts.
- Automatic **fallback** during Telegram outages or cooldowns whenever a matching file exists on Drive.

---

## Which Cloudflare option should I pick?

All Cloudflare options are optional — pick the one that matches where you run the addon:

| Option | Monthly cost | Uses Render bandwidth? | Best for | Setup guide |
| :--- | :--- | :--- | :--- | :--- |
| **PC + Cloudflare Tunnel** | Paid Cloudflare plan required for video *(see note below)* | No (streams from your PC) | Watching while your PC is on, with an HTTPS link and no router port-forwarding | [cloudflare-tunnel/README.md](deployment/cloudflare-tunnel/README.md) |
| **Oracle Free VPS + Cloudflare Tunnel** | Free VPS *(paid Cloudflare plan required for video — see note below)* | No (Oracle gives 10 TB/mo) | 24/7 setup while your PC stays off | [oracle-vps/README.md](deployment/oracle-vps/README.md) |
| **Cloudflare Worker HTTP Proxy** | **Workers Paid from \$5/mo** | Yes (traffic still passes through your server) | Custom HTTPS stream domain + expiring HMAC-signed `/stream/` links (never shares Telegram secrets with Cloudflare) | [cloudflare/README.md](deployment/cloudflare/README.md) |
| **Cloudflare Workers Paid (MTProto)** | **\$5/mo+** | No (direct from edge) | *Template & guide only* — this repo provides `wrangler.toml` and architecture notes, not a bundled `src/index.js` | [cloudflare-mtproto/README.md](deployment/cloudflare-mtproto/README.md) |

> [!WARNING]
> **Cloudflare streaming bandwidth & paid-plan rules:**
> Under Cloudflare's [Service-Specific Terms — Content Delivery Network (Free, Pro, or Business)](https://www.cloudflare.com/service-specific-terms-application-services/), serving video and other large files through Cloudflare's CDN requires an **Enterprise** plan or qualifying **Paid Services** (such as Developer Platform / **Workers Paid**, **R2**, **Images**, or **Stream**). Otherwise, Cloudflare reserves the right to limit or disable your CDN access (with reasonable effort to notify you).
>
> - **Turning off caching is not enough:** this addon sets `Cache-Control: no-store` and `cacheTtl: 0`, which stops Cloudflare from storing video files, **but does not exempt CDN or Tunnel video streaming from those rules.**
> - **Workers Paid is required for Cloudflare streaming:** per [Cloudflare Workers Pricing](https://developers.cloudflare.com/workers/platform/pricing/), **Workers Paid starts at \$5 USD/month** and includes **10 million requests/month** (+\$0.30/million after), **30 million CPU ms/month** (+\$0.02/million after), up to **5 minutes CPU time per request** (default 30s), and **no extra charges for data transfer (egress) or bandwidth**. Products like **Cloudflare Stream**, **R2**, and **Durable Objects** are billed separately if used.
> - **Want a 100% free setup with zero Cloudflare video restrictions?** Run the addon directly on your PC or **Oracle Cloud Always Free VPS** (10 TB/month outbound) with your own HTTPS proxy (**Caddy**, **Traefik**, or **Nginx + Let's Encrypt**), or connect privately using **Tailscale** or **WireGuard**.

> [!TIP]
> None of the Cloudflare Tunnel or HTTP Proxy modes ever share your Telegram session string or bot token with Cloudflare — your Telegram login always stays on your own server.

---

## Split file playback

When a video is larger than Telegram's 2GB (regular) or 4GB (Premium) limit and gets uploaded in parts, the addon puts it back together automatically. Any of these naming styles work:

- **Numbered extensions:** `My_Video.mkv.001`, `My_Video.mkv.002`, `My_Video.mkv.0001`, `My_Video.mkv.0002`...
- **Part labels:** `My_Video.part1.mp4`, `My_Video.part2.mp4`, `My_Video.Part.1.of.2.mkv`, `My_Video_part_1.mp4`...
- **Short markers:** `My_Video.1of2.mkv`, `My_Video (1/2).mp4`, `My_Video [1/2].mkv`...

In Stremio you will see **both**:
1. **Combined smooth stream (`[HLS · N Parts]`):** plays all parts back-to-back as one video with audio and video kept in sync. If the file has multiple audio tracks, you also get a **Multi-Audio** option to pick your language, plus built-in subtitles and chapters when available.
2. **Individual parts (`Part 1/N`, `Part 2/N`, ...):** direct streams if you just want to watch one part on its own.

> [!NOTE]
> Combined split-video playback needs **`ffmpeg`** installed on the server. Docker, Heroku, and Google Colab include it automatically. If you run Python directly on your computer, install `ffmpeg` yourself first.

---

## ZIP support (read this before uploading)

> [!CAUTION]
> **ZIP playback cannot seek.** Jumping to minute 40 forces the server to read and unpack everything from the start up to minute 40, which is slow and often times out. Upload videos directly (`.mp4`, `.mkv`, or split parts) whenever you can.

If you already have `.zip` or split `.zip.001` files in your channel, they will still be listed and playable — just without smooth seeking.

---

## Naming and matching guide

The addon reads the filename, the message caption, or both. Clean names give the best results:

```text
[Title] [Part or Episode info] [Extra tags].extension
```

- **Title and part info** can go in the filename, the caption, or both.
- **Flexible numbering:** `S01E01`, `s1e1`, `1x01`, `Season 1 Episode 1`, `Part 1`, `Temporada 1 Capitulo 1`, `Ep 12`, `capitulo 12`, `[12]`, `- 12 -` all work.
- **Direct Telegram video uploads** work too, even if there's no file extension in the name.
- **Put extra tags at the end:** for example `Demo_Series_S01E02_[1080p]_[Multi-Lang].mkv`.

---

## Telegram credentials: bot token vs. user session

> [!IMPORTANT]
> **Use a user session string if you can.** Telegram caps bots at **2GB** files and slows them down. A user session handles files up to **4GB**, streams faster, and is much more reliable.

- **Bot token** (from [@BotFather](https://t.me/BotFather)): simple, but limited to 2GB files and must be added as an **admin** in private channels.
- **User session string:** logs in as your Telegram account, handles up to 4GB files, faster streaming, and only needs to be a **member** of the channel.

> [!CAUTION]
> **Treat your session string like your Telegram password.** Anyone who has it can access your account.
> - Never share it, screenshot it, or upload it anywhere public.
> - Only paste it into your host's private secrets or the `/configure` page over HTTPS.
> - Always generate it yourself using one of the options below.

### How to generate `USER_SESSION_STRING` on your computer

With Python installed, run `pip install pyrogram tgcrypto` once, then run:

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
asyncio.run(main())
"
```

Enter your API ID, API Hash, phone number, and login code, then copy the string printed out.

### How to generate `USER_SESSION_STRING` on your phone

**Option A — Android (Pydroid 3):**

1. Install **Pydroid 3 - IDE for Python 3** from the Play Store.
2. Open the menu → **Pip**, install `pyrogram tgcrypto`.
3. Paste and run:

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

4. Answer the prompts and copy the string.

**Option B — Any phone or PC in your browser (Google Colab):**

[![Open In Colab](https://colab.research.google.com/assets/colab-badge.svg)](https://colab.research.google.com/github/SunilRoy-dev/stremio-telegram-debrid/blob/main/deployment/colab/generate_session.ipynb)

Fill in your `API_ID` and `API_HASH`, run both steps, enter your login code, and copy the string. Nothing is installed on your device.

---

## Configuring your channels

You can add more than one channel — just separate them with commas:

- **Private channels:** numeric IDs like `-1001234567890` ([how to find it](#one-time-setup-find-your-channel-id)).
- **Public channels:** username with or without `@`, like `@my_channel`.
- **Multiple channels:** `-1001234567890, @my_public_channel, another_one`.

**Tip:** stick to roughly 5–10 channels max so searches stay quick and Telegram stays happy.

---

## Deployment platform details

- **Render:** free tier has no card requirement, sleeps after 15 minutes idle, includes 5GB/month outbound data, and wipes local files on restart unless you attach a paid persistent disk.
- **Koyeb:** always on with no sleep; requires a card check at signup (no charge). One free service per account.
- **Hugging Face Spaces:** Docker Spaces now require a **paid PRO subscription**, and public Spaces enforce strict content rules on video apps. If you have PRO, fork the repo, pick the **Docker** SDK, keep secrets in **Settings → Variables and secrets**, and optionally turn on `AUTO_UPDATE=true` with `GITHUB_REPO_URL`.
- **Railway & Zeabur:** free trial credits (~500 hours on Railway), then pause until upgraded.
- **Heroku:** paid from $5/month — fast, always on, zero sleep. Put your settings in Config Vars since dyno storage resets on restart. You can also use the [Colab Heroku deployer](https://colab.research.google.com/github/SunilRoy-dev/stremio-telegram-debrid/blob/main/deployment/colab/deploy_heroku.ipynb).
- **Google Colab:** free for quick testing via the [Colab notebook](https://colab.research.google.com/github/SunilRoy-dev/stremio-telegram-debrid/blob/main/deployment/colab/deploy_colab.ipynb). Shuts down after a few hours, so it's only for temporary runs.

---

## Run it on your own machine

**With Python (3.11+ recommended, 3.10+ supported):**

Install **`ffmpeg`** first if you want combined split-video playback.

```bash
git clone https://github.com/SunilRoy-dev/stremio-telegram-debrid.git
cd stremio-telegram-debrid
python -m venv .venv
# Windows: .venv\Scripts\activate   |   Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
python addon.py
```

Open `http://localhost:7860/configure` to set it up. To watch from your TV or phone over HTTPS without opening router ports, use the ready-made scripts in [`deployment/cloudflare-tunnel/`](deployment/cloudflare-tunnel/README.md) (`start-tunnel.ps1` on Windows or `start-tunnel.sh` on Linux/macOS).

**With Docker Compose:**

```bash
docker compose up --build
```

Your settings and cache are saved in the `data/` folder so they survive rebuilds. If you want Docker + Cloudflare Tunnel together, use `deployment/cloudflare-tunnel/docker-compose.tunnel.yml`. For a free 24/7 cloud server, see [`deployment/oracle-vps/README.md`](deployment/oracle-vps/README.md).

**On a VPS with Traefik ([Viren070/docker-compose-template](https://github.com/Viren070/docker-compose-template)):**

```bash
mkdir -p apps/stremio-telegram-debrid
curl -s https://raw.githubusercontent.com/SunilRoy-dev/stremio-telegram-debrid/main/deployment/vps/compose.yaml -o apps/stremio-telegram-debrid/compose.yaml
```

Include `apps/stremio-telegram-debrid/compose.yaml` in your root compose file, make sure `addon` is in `COMPOSE_PROFILES`, set `TRUST_PROXY_HEADERS=true` in `.env`, and run `docker compose up -d`.

---

## Installing it in Stremio or Nuvio

This addon uses the standard Stremio manifest format, so it works out of the box in both **Stremio** and **Nuvio**.

### Method A — One-click install for Stremio (easiest)
1. Open your deployed URL `https://your-deployed-url` in your browser.
2. If you set an `API_KEY`, enter it in the box.
3. Click **Install on Stremio App** (desktop/mobile) or **Install on Stremio Web** (browser).

### Method B — Manual install (Stremio & Nuvio)
1. Open **Stremio** → **Add-ons** (puzzle piece icon) **or** open **Nuvio** → **Settings → Add-ons**.
2. Paste your manifest URL (you can also use `/p/YOUR_NAME/manifest.json` for a separate profile):
   - Without API key: `https://your-deployed-url/manifest.json`
   - With API key: `https://your-deployed-url/YOUR_API_KEY/manifest.json`
3. Click **Install**.
4. Your Telegram (and optional Google Drive) video rows and Continue Watching will show up on your Home / Discover screen. Split videos show both the combined stream (`[HLS · N Parts]`) and individual parts (`Part 1/N` .. `Part N/N`).

### Troubleshooting: Nothing shows up?
- **Check your filenames:** make sure the title is easy to read — e.g. `My_Video_2025_1080p.mkv` or `Demo_Series_S01E01.mkv`. See the [naming guide](#naming-and-matching-guide).
- **Check your channel ID:** private channels start with `-100` (e.g. `-1001234567890`).
- **Using a bot token?** Make sure the bot is an **admin** in your private channel.
- **Wrong title or missing poster?** Add an override under **Manual title & IMDb overrides** in `/configure`.
- **Just uploaded a file or restarted?** Click **Resync channels** in `/configure` if the server was offline during the upload, or **Clear search cache** to refresh old results without losing watch history.
- **Check health & login:** open `/configure` and check the **Live status card** or click **Test Telegram connection**.

---

## Technical Reference (for advanced users)

Everything technical lives here so beginners can skip it completely.

<details>
<summary><strong>Click to expand: Environment variables, endpoints, internals, Docker/deploy details & tests</strong></summary>

### Environment variables (`config.py` / `config_store.py`)

Settings saved in `/configure` override environment variables. Items marked `(env only)` cannot be edited in the wizard.

| Variable | Required | Default / Range | Description |
| :--- | :---: | :--- | :--- |
| `API_ID` | Yes* | — | Telegram API ID from `my.telegram.org`. |
| `API_HASH` | Yes* | — | Telegram API Hash from `my.telegram.org`. |
| `TELEGRAM_CHANNEL_ID` | Yes* | — | Comma-separated channel IDs / usernames. |
| `USER_SESSION_STRING` | — | — | Pyrogram user session string (preferred over bot token; up to 4GB). |
| `BOT_TOKEN` | — | — | `@BotFather` bot token (2GB cap; session string wins if both set). |
| `ADDON_URL` | Yes* | `http://localhost:7860` | Public base URL of the deployment. |
| `API_KEY` | No | — | Protects `/<API_KEY>/manifest.json`, stream routes, and `/status`. |
| `CONFIG_PASSWORD` | No | — | Locks `/configure` immediately without a first-run claim step. |
| `SETUP_TOKEN` | No | — | `(env only)` Optional custom one-time setup token for first-run `/configure` claiming instead of the auto-generated log token. |
| `DISABLE_WIZARD` | No | `false` | `(env only)` Disables `/configure` (returns 404). |
| `LOG_CHANNEL_ID` | No | — | Target channel for optional playback event logs. |
| `TIMEZONE` | No | `UTC` | Log timestamp timezone (e.g. `Asia/Kolkata`, `UTC+05:30`). |
| `WATCH_LOG_EVENTS` | No | `true` | Record watch progress and Telegram log messages. |
| `TMDB_API_KEY` | No | — | Optional TMDB v3 API key (falls back to Cinemeta). |
| `TMDB_LANGUAGE` | No | `en-US` | TMDB `language=` parameter (e.g. `hi-IN`, `es-ES`). |
| `CACHE_TTL` | No | `1800` (`60–604800`) | Search cache TTL in seconds. |
| `NEGATIVE_CACHE_TTL` | No | `300` (`15–86400`) | Negative cache TTL for empty/404 lookups. |
| `CACHE_MAX_ENTRIES` | No | `5000` (`200–200000`) | `(env only)` Max rows in SQLite `kv_cache` (`wizard_session` exempt). |
| `RATE_LIMIT_ENABLED` | No | `false` | Enables per-IP sliding-window HTTP rate limiting. |
| `RATE_LIMIT_REQUESTS` | No | `120` (`1–100000`) | API requests per IP per window. |
| `RATE_LIMIT_WINDOW` | No | `60` (`1–86400`) | Rate-limit window length in seconds. |
| `RATE_LIMIT_STREAM_REQUESTS` | No | `600` (`1–200000`) | Media byte-range & HLS segment requests per IP per window. |
| `RATE_LIMIT_MAX_KEYS` | No | `10000` (`100–500000`) | `(env only)` Max tracked IP keys in memory (LRU evicted). |
| `RATE_LIMIT_GLOBAL_API` | No | `0` (unlimited) | `(env only)` Optional global API ceiling per window. |
| `RATE_LIMIT_GLOBAL_STREAM` | No | `0` (unlimited) | `(env only)` Optional global stream ceiling per window. |
| `TRUST_PROXY_HEADERS` | No | `false` | Trust `X-Forwarded-For` / `X-Forwarded-Proto` behind a reverse proxy. |
| `TRUST_PROXY_HOPS` | No | `1` (`1–10`) | `(env only)` Rightmost trusted proxy hop count. |
| `TG_MIN_RPC_GAP` | No | `1.0` (`0.25–30.0`) | Base pacing delay between Telegram RPC calls (seconds). |
| `TG_MAX_CONCURRENT_MEDIA` | No | `2` (`1–4`) | Max concurrent Telegram DC media downloads. |
| `TG_MIN_CHUNK_GAP` | No | `0.05` (`0.0–5.0`) | `(env only)` Min delay between media chunk reads (seconds). |
| `TG_MAX_STREAM_MBPS` | No | `0.0` (unlimited) | `(env only)` Optional per-stream bandwidth cap (Mbps). |
| `TG_FILE_REF_REFRESH_COOLDOWN` | No | `30` (`5–3600`) | `(env only)` Cooldown between forced `FileReferenceExpired` refreshes. |
| `TG_MAX_FLOOD_WAIT_SLEEP` | No | `60` (`5–300`) | `(env only)` Max inline `FloodWait` sleep threshold (seconds). |
| `TG_SYNC_COOLDOWN` | No | `120` (`30–86400`) | Min seconds between incremental channel sync scans. |
| `TG_INITIAL_SYNC_LIMIT` | No | `200` (`1–500`) | `(env only)` Max messages pulled on initial backfill. |
| `TG_INCREMENTAL_SYNC_LIMIT` | No | `40` (`1–200`) | `(env only)` Max messages pulled on incremental sync. |
| `FAST_SEARCH_BUDGET_S` | No | `1.5` (`0.2–15.0`) | Time cap for cold TMDB/Cinemeta enrichment during catalog search. |
| `ENABLE_CHANNEL_CATALOGS` | No | `true` | Adds neutral `tg-ch-1`, `tg-ch-2`, ... rows when >1 channel configured. |
| `ALBUM_DEBOUNCE_S` | No | `0.75` (`0.0–5.0`) | Coalesce window for `media_group_id` SQLite writes (flushed on search/recent/stop). |
| `ENABLE_GAP_SYNC` | No | `true` | One-shot cooldown-gated `sync_channels(force=False)` on message ID gaps. |
| `MEMORY_MODE` | No | `auto` (`auto`/`low`/`standard`) | Memory tuning profile (`low` for 512 MB hosts such as Render free tier; `auto` detects low-RAM containers). |
| `HLS_SEGMENT_TYPE` | No | `ts` (`ts`/`fmp4`) | HLS segment format (keep `ts` default MPEG-TS; `fmp4` is experimental / not yet ready for playback). |
| `ENABLE_ANIME_KITSU` | No | `false` | Optional anime metadata lookup via Kitsu (off by default). |
| `PREFERRED_SUB_LANG` | No | `""` | Optional preferred subtitle language code (2–3 lowercase letters, e.g. `en`, `hi`, `jpn`). |
| `MONTHLY_BANDWIDTH_WARN_GB` | No | `0` (`0–100000`) | Monthly outbound bandwidth warning threshold in GB (`0` = disabled). |
| `MONTHLY_BANDWIDTH_CAP_GB` | No | `0` (`0–100000`) | Optional monthly outbound bandwidth cap in GB (`0` = unlimited). |
| `META_PROVIDER` | No | `auto` (`auto`/`tmdb`/`cinemeta`/`tvdb`/`kitsu`/`anilist`/`mal`) | Primary metadata provider (`auto` prefers TMDB when keyed, else Cinemeta). |
| `META_FALLBACK_PROVIDER` | No | `cinemeta` (`cinemeta`/`tmdb`/`tvdb`/`kitsu`/`anilist`/`mal`/`none`) | Fallback metadata provider when the primary provider is unconfigured or misses. |
| `ENABLE_TVDB` | No | `false` | Enables optional TheTVDB v4 metadata lookup (off by default; requires `TVDB_API_KEY`). |
| `TVDB_API_KEY` | No | — | Optional TheTVDB v4 API key (secret; never echoed in `/configure`). |
| `TVDB_PIN` | No | — | Optional TheTVDB subscriber PIN (secret; never echoed in `/configure`). |
| `DEPLOYMENT_MODE` | No | `auto` (`auto`/`local_tunnel`/`cloud_vps`/`cloud_worker`/`cloud_worker_mtproto`) | Selects streaming/deployment mode in `/configure` and enables mode-specific URL routing and warnings. |
| `CF_TUNNEL_URL` | No | — | HTTPS URL of your Cloudflare Tunnel; automatically used for manifest/stream links in `local_tunnel` / `cloud_vps` when `ADDON_URL` is empty or `localhost`. |
| `CF_STREAM_MODE` | No | `off` (`off`/`cloudflare`/`both`) | Stream link mode for optional self-hosted Cloudflare Worker proxy or MTProto edge Worker *(video serving requires qualifying Paid Services such as Workers Paid from \$5/mo under Cloudflare CDN terms)*. |
| `CF_STREAM_URL` | No | — | HTTPS URL of your deployed Cloudflare Worker (`deployment/cloudflare/worker.js` or `deployment/cloudflare-mtproto/`). |
| `CF_STREAM_SECRET` | No | — | HMAC signing secret shared with your Worker (secret, min 16 chars when enabled; never echoed). |
| `CF_STREAM_TTL_HOURS` | No | `24` (`1–168`) | Expiry lifetime in hours for HMAC-signed Cloudflare stream links. |
| `GDRIVE_RCLONE_ENABLED` | No | `false` | Enables personal Google Drive catalog and streaming via your `rclone serve http` endpoint. |
| `GDRIVE_RCLONE_URL` | No | — | Base HTTP/HTTPS URL of your `rclone serve http` server. |
| `GDRIVE_RCLONE_USER` | No | — | Optional HTTP Basic Auth username for `rclone serve http`. |
| `GDRIVE_RCLONE_PASS` | No | — | Optional HTTP Basic Auth password for `rclone serve http` (secret; never echoed). |
| `GDRIVE_RCLONE_ROOT` | No | `/` | Starting directory path inside the rclone remote. |
| `GDRIVE_RCLONE_TTL` | No | `300` (`30–86400`) | Directory listing cache TTL in seconds (cleared immediately on `/configure/save`). |
| `DATA_DIR` | No | `./data` | `(env only)` Persistent directory for SQLite DB and `config.json`. |
| `PORT` | No | `7860` (`1–65535`) | `(env only)` HTTP listen port. |
| `AUTO_UPDATE` | No | `false` | `(env only)` Pull latest repo code on Docker restart (fails open). |
| `GITHUB_REPO_URL` | No | upstream URL | `(env only)` Fork URL used when `AUTO_UPDATE=true`. |

*\* Required only when skipping `/configure` or using ephemeral storage.*

### Key HTTP endpoints

- **Stremio / Nuvio:** `GET /manifest.json` (and `/<API_KEY>/manifest.json`), `GET /p/{profile}/manifest.json` (and `/{API_KEY}/p/{profile}/...` for catalog/meta/stream/subtitles), `GET /catalog/{type}/{id}[/{extra}].json`, `GET /meta/{type}/{id}.json`, `GET /stream/{type}/{id}.json`, `GET /subtitles/{type}/{id}.json` — all return `Cache-Control: no-store` and `cacheMaxAge: 0`. Append `?profile=<name>` or use the `/p/{profile}/` path prefix for separate watch-progress profiles (default `""` keeps legacy keys).
- **Google Drive via rclone (`gdrive.py`, when enabled):** adds `gdrive-movies` and `gdrive-series` catalogs (with sibling episodes grouped under `gdrive_` series metadata and Season `N` subfolders collapsed), plus `GET /stream/gdrive/rclone/{file_id}/{filename}` (pooled SSRF-guarded byte-range proxy with monthly bandwidth cap and byte tracking), `GET /stream/gdrive-sub/rclone/{file_id}/{filename}` (same-folder sidecar subtitles), and `GET /preview/gdrive/{file_id}` (browser preview player). Also serves as a fallback source during Telegram outages/cooldowns.
- **M3U playlist export:** `GET /playlist.m3u` and `GET /{API_KEY}/playlist.m3u` — generates an M3U playlist for external players (VLC, MPV, Kodi), including optional Google Drive videos.
- **Nuvio Collections JSON export:** `GET /nuvio-collections.json`, `GET /{API_KEY}/nuvio-collections.json`, and `/p/{profile}/nuvio-collections.json` — compact JSON array referencing the enabled manifest catalogs (`Movies`, `Series`, optional `Channels` and `Google Drive` folders) for Nuvio Home screen import (0 Telegram RPCs).
- **Browser preview:** `GET /preview/{chat}/{msg_id}` (and split/HLS variants under `/preview/...`) — browser preview player with keyboard shortcuts (`Space`, `Left`/`Right`, `J`/`K`/`L`, `C`, `Up`/`Down`, `0`–`9`, `F`, `M`, `N`), `0.5x–2x` speed, `localStorage` resume, **Up Next** auto-play countdown, companion/embedded subtitle menu with sync offset & font controls, Picture-in-Picture, Direct/HLS toggle, live buffer stats, track details, and plain-English `503` notices.
- **Health & metrics:**
  - `GET /health` — unauthenticated liveness/degraded JSON (`ffmpeg_available`, `effective_rpc_gap`, `backoff_warning`, `backoff_message`, `telegram_alert`, `bandwidth`, plus `Retry-After` during cooldowns; no secrets, paths, channel IDs, or filenames).
  - `GET /status` — API-key protected when `API_KEY` is set; adds `hls`, `streaming`, `metadata`, sanitized per-channel cursor summaries, `fts_enabled`, `overrides_count`, `telegram_alert`, and `bandwidth`.
- **HLS multi-part streaming (`hls.py`):**
  - `GET /stream/hls/{chat}/{ids}/playlist.m3u8[?a=<idx>]` — media playlist (`#EXTINF:`) with optional audio-track selection (`a=0` default).
  - `GET /stream/hls/{chat}/{ids}/master.m3u8` — `#EXT-X-VERSION:7` master playlist (`#EXT-X-INDEPENDENT-SEGMENTS`, peak & average bandwidth) with `#EXT-X-MEDIA` audio & text subtitle renditions (linked as an extra stream entry when >1 audio track exists).
  - `GET /stream/hls/{chat}/{ids}/audio/{audio_idx}.m3u8` & `/audio/{audio_idx}/{part}/{seg}.ts` — audio-only alternate rendition playlist and segments.
  - `GET /stream/hls/{chat}/{ids}/info.json` — stream probe metadata (codecs, duration, tracks, compatibility warnings).
  - `GET /stream/hls/{chat}/{ids}/seg/{part}/{seg}.ts[?a=<idx>]` — MPEG-TS segments keyed per audio track.
  - `GET /stream/hls/{chat}/{ids}/subs/{sub_idx}.m3u8` & `.vtt` — offset-aligned WebVTT subtitle extraction across parts.
  - `GET /stream/hls/{chat}/{ids}/chapters.json` — chapter markers from MP4 `moov/udta/chpl`, MKV EBML `Chapters` (`0x1043A770`), or `ffprobe -show_chapters`.
- **Wizard API (`wizard.py`, auth-protected + CSRF-protected mutations):**
  - `GET /configure/health` (includes `bandwidth` monthly usage, plain-English `alert`, and `config_warnings`), `POST /configure/clear-search-cache`, `POST /configure/clear-cache`, `POST /configure/resync` (429 + `Retry-After` during cooldown), `POST /configure/backfill` (resumable older-history batch scan, user session only, 1–200 msgs/click), `POST /configure/scan-range` (paced message-ID range scan, bot admin or user, max 500 IDs/click), `POST /configure/test`, `POST /configure/test-rclone` (SSRF-guarded rclone connection check), `GET/POST /configure/overrides` (accepts optional `poster_url` (`https://`, max 500), `description` (max 1000), `episode_map` (JSON, max 4096), and `anime_id` (`kitsu:`/`anilist:`/`mal:`)), `DELETE /configure/overrides/{match_key}`, `GET/POST /configure/profiles`, `DELETE /configure/profiles/{profile}` (per-profile `max_quality` and `sort_order` rules), `GET /configure/upload-session`, `POST /configure/upload-session/start`, `POST /configure/upload-session/stop`, `POST /configure/upload-session/undo`, `GET/POST /configure/upload-tags`, `DELETE /configure/upload-tags/{channel_index}/{msg_id}` (channels masked as `Channel N`; never exposes raw private chat IDs), `POST /configure/match-test` (local match debugger, 64 KB max, 0 Telegram/provider RPCs), `GET /configure/unmatched` (unmatched / no-poster local index list with plain-English `hint`, 0 Telegram RPCs), `GET /configure/export` (strict non-secret `EXPORTABLE_KEYS` allowlist), `POST /configure/import` (64 KB max, drops unknown/secret keys), `GET /configure/duplicates` (local index duplicate scan, 0 Telegram RPCs), `GET /configure/backup` (secret-free overrides, `upload_tags`, `profile_prefs`, and watch-history JSON), `POST /configure/restore` (2 MB max, validated restore including `upload_tags` and optional `profile_prefs`).

### Internals & safety architecture

- **HLS stitching (`hls_plan` v4):** rolling `_PartSession` using `ffmpeg -f hls -hls_time 10 -hls_flags temp_file -muxdelay 0 -muxpreload 0`; MP4 `ctts`/`elst` and MKV `Cues`/tail-duration probing; `EXT-X-DISCONTINUITY` between parts; unified cross-part audio (stream-copied only when codec, sample rate, and channel count match identically across parts, else transcoded uniformly to AAC 48 kHz stereo with `aresample=async=1`); bounded runahead/disk/session caps, subprocess kill/reap, and disconnect checks.
- **Database & indexing (`cache.py`, `PRAGMA user_version = 5`):** SQLite WAL mode with `busy_timeout=5000`, `quick_check` corruption recovery, `channel_messages_fts` (`unicode61 remove_diacritics 2`) with `norm_text` accent/apostrophe folding and Damerau-Levenshtein typo fallback (auto-falls back to `LIKE` if FTS5 is unavailable), `media_overrides` (posters, descriptions, episode maps, anime IDs), `upload_tags` and timed upload-tagging session state (stored locally without editing Telegram messages; included in backup/restore), `profile_prefs` (optional per-profile quality cap and sort order), `watch_sessions.profile`, monthly outbound bandwidth tracking, `channel_cursors`, and revision-keyed cache entries (`(size, file_unique_id)`) so in-place Telegram media replacements invalidate stale `hls_plan`, `split_probe`, `_block_cache`, and `zip`/`zip_neg` caches.
- **Telegram & provider anti-ban (`tg_client.py`, `metadata.py`, `ratelimit.py`):** always-on global `FloodWait`/`SlowmodeWait` circuit breakers, fatal auth/ban stop, adaptive DC backoff (relaxes `effective_rpc_gap` up to `min(base*4, 10s)` when `flood_streak >= 2`, decaying after clean RPCs), `sleep_threshold=0` chunk-paced `_patched_get_file`, capped `CdnFileReuploadNeeded` retries, singleflight coalescing, passive `filters.channel | filters.group` message/edit handlers with `_index_version` race guard, `media_group_id` debouncing, one-shot gap catch-up sync, and rate-limited shared `httpx.AsyncClient` for TMDB/Cinemeta (plus opt-in Kitsu/AniList/MAL) with `Retry-After` backoff and 6h negative caching.
- **Wizard security (`config_store.py`, `wizard.py`):** versioned `pbkdf2$210000$<salt>$<digest>` password hashing, atomic `0600` writes with `fsync`, owner-only first-run claiming via `CONFIG_PASSWORD` or a one-time setup token at `data/.setup_token` (`0600`, deleted after claim; overridable with `SETUP_TOKEN`), fail-closed claiming on corrupt `config.json`, `HttpOnly` `/configure`-scoped cookies, SHA-256 hashed 12h SQLite sessions rotated on password change, CSRF/Origin + JSON content-type checks, strict CSP headers, and iframe-safe `sessionStorage` + `x-wizard-token` auth (no tokens in URLs).
- **Platform notes:**
  - `render.yaml`: `runtime: docker`, `healthCheckPath: /health`; attach a persistent disk at `/app/data` on paid plans to keep SQLite/config across restarts.
  - `app.json`: uses `heroku/heroku-buildpack-activestorage-preview` (for `ffmpeg`/`ffprobe`) ahead of `heroku/python` and sets `TRUST_PROXY_HEADERS=true`.
  - `docker-compose.yml` & `deployment/vps/compose.yaml`: mount `./data:/app/data` (writable by UID `1000`), set `init: true` (reaps `ffmpeg` zombies), `stop_grace_period: 15s`, and `/health` healthcheck.
  - `deployment/cloudflare-tunnel/` & `deployment/oracle-vps/`: ready-to-run configs and setup scripts for local Cloudflare Tunnel (`cloudflared`) and 24/7 Oracle Cloud Always Free VPS.
  - `deployment/cloudflare-mtproto/`: architecture guide and `wrangler.toml` template only (no bundled `src/index.js` Worker implementation is included).
  - `deployment/colab/*.ipynb`: tracks `main`, installs `ffmpeg`, and `generate_session.ipynb` uses `in_memory=True, no_updates=True`.

### Running the offline test suite

No live Telegram or TMDB credentials are needed (uses synthetic `ffmpeg` media and mocked clients; `.github/workflows/tests.yml` runs the same offline check read-only on push and PR):

```bash
pip install pytest
python3 -m py_compile *.py
python3 -m pytest -v --tb=short
```

</details>

---

## Contributing

Bug reports, feature ideas, and pull requests are all welcome. If something breaks, opening an Issue with your hosting platform, what you played, and what happened usually gets it fixed fastest.

## Credits

Built on top of great open source software:

- **[FastAPI](https://fastapi.tiangolo.com/)** and **[Uvicorn](https://www.uvicorn.org/)** — the web server doing the streaming.
- **[Pyrogram](https://github.com/pyrogram/pyrogram)** + **[tgcrypto](https://github.com/pyrogram/tgcrypto)** — fast Telegram connection.
- **[FFmpeg](https://ffmpeg.org/)** — smooth split-video stitching and audio sync.
- **[Cinemeta](https://github.com/Stremio/stremio-cinemeta)** — Stremio's built-in metadata fallback.
- **[TMDB](https://www.themoviedb.org/)** — posters, titles, and genres. This product uses the TMDB API but is not endorsed or certified by TMDB.
- **[TheTVDB](https://thetvdb.com/)** — optional metadata provider (when enabled with your own API key).

## License, Attribution and Stars

### PolyForm Noncommercial License 1.0.0
This project is licensed under the **[PolyForm Noncommercial License 1.0.0](https://polyformproject.org/licenses/noncommercial/1.0.0)** — see the [LICENSE](LICENSE) file for the full terms. Required Notice: Copyright (c) 2026 SunilRoy.

Commercial use, sublicensing, selling, renting, or monetizing this software (including its source code and derivatives) is **not permitted** without separate written permission.

### License Violations
Removing attribution, selling, renting, or monetizing this project or its derivatives without permission violates the license and copyright. Violating forks, copies, or hosted deployments may be reported for DMCA takedown and removed from GitHub or hosting platforms.

### Attribution
If you fork, copy, modify, or redistribute this project:
1. Keep the original copyright notice, license text, and attribution to [SunilRoy-dev](https://github.com/SunilRoy-dev).
2. If you find the project useful, starring the repository helps support maintenance.

---

## Before you deploy

This addon streams files from the Telegram channels *you* configure. Please use it with content you own or have permission to stream — what gets hosted in your channels, and who you share your addon link with, is on you. Also give the terms of your hosting platform a skim so there are no surprises.

---

## Educational Disclaimer

> [!WARNING]
> This software is created solely for **educational, personal backup, and research purposes**. The author (`SunilRoy`) does not condone, promote, or encourage copyright infringement or the unauthorized streaming/sharing of copyrighted media. 
> - Users are solely responsible for the media files they host in their private Telegram channels.
> - By deploying or running this software, you agree that you are using it in compliance with all local copyright laws and terms of service.
