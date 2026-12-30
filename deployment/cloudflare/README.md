# Self-Hosted Cloudflare Worker Stream Proxy

This folder contains an optional, self-hosted Cloudflare Worker (`worker.js`) that sits in front of your addon's `/stream/` endpoints.

## What it does

- Routes playback traffic through Cloudflare's edge network and lets you use a custom HTTPS domain (`*.workers.dev` or your own domain).
- Protects every stream link with an expiring HMAC-SHA256 signature (`?e=<unix_exp>&s=<32_hex_sig>`), including rewritten HLS `.m3u8` playlists and segment/audio/subtitle URIs.
- Only forwards `/stream/file/`, `/stream/split/`, `/stream/zip/`, `/stream/subtitle/`, `/stream/hls/`, `/stream/gdrive/`, and `/stream/gdrive-sub/`. Admin, config, manifest, and status routes are blocked (`403`).
- **Never shares your Telegram login or session with Cloudflare.** Your Telegram credentials stay strictly on your own origin server.

## Important note about traffic, caching, and Cloudflare plans

- Video bytes **still flow through your origin server** to the Worker and then to your player.
- Caching is explicitly disabled (`cacheTtl: 0`, `cacheEverything: false`, and `Cache-Control: no-store`) so media bytes are **never** stored on Cloudflare's cache.
- **Paid plan & CDN terms note:** Disabling caching alone does **not** exempt video streaming from Cloudflare's CDN rules. Under Cloudflare's [Service-Specific Terms — Content Delivery Network (Free, Pro, or Business)](https://www.cloudflare.com/service-specific-terms-application-services/), serving video and other large files through the CDN requires either an **Enterprise** plan or qualifying **Paid Services** (such as Developer Platform / **Workers Paid**, **R2**, **Images**, or **Stream**), or Cloudflare may limit or disable CDN access (with reasonable effort to give notice).
  - **Workers Paid (starts at \$5 USD/month):** 10M requests/month included (+\$0.30/million), 30M CPU ms/month included (+\$0.02/million), up to 5 min CPU per request (default 30s), and **no additional charge for data transfer (egress) or bandwidth**. Other products like Durable Objects, R2, or Stream are billed separately if used.
  - **Want a completely free setup without Cloudflare video restrictions?** Point Stremio/Nuvio directly at your server over HTTPS (for example Caddy, Traefik, or Nginx + Let's Encrypt) or use a private VPN like Tailscale or WireGuard.

## 3-Step Setup

### 1. Configure `wrangler.toml`

Edit [`wrangler.toml`](wrangler.toml) and set `ORIGIN_URL` to your addon's public HTTPS URL (for example, `https://your-addon.example.com`, with no trailing slash, query string, or credentials).

Generate a random secret (at least 16 characters), for example:

```bash
openssl rand -hex 24
```

Save that value somewhere safe — you will enter the exact same secret in Cloudflare and in your addon.

### 2. Deploy with Wrangler

From `deployment/cloudflare/`:

```bash
npx wrangler login
npx wrangler secret put CF_STREAM_SECRET
npx wrangler deploy
```

Paste your generated secret when prompted by `wrangler secret put CF_STREAM_SECRET`. Note the `https://stremio-tg-proxy.<your-subdomain>.workers.dev` URL (or attach a custom domain in the Cloudflare dashboard).

### 3. Enable in `/configure`

Open your addon's `/configure` page (or set the matching environment variables) and fill in:

- `CF_STREAM_MODE`: `cloudflare` (Worker URLs only) or `both` (offer both direct origin and Worker URLs)
- `CF_STREAM_URL`: your deployed Worker URL (`https://...`, no trailing slash)
- `CF_STREAM_SECRET`: the exact same secret stored in Cloudflare
- `CF_STREAM_TTL_HOURS`: link lifetime in hours (`1`–`168`, default `24`)

Save your settings and restart or reload the addon if prompted. To turn the proxy off later, switch `CF_STREAM_MODE` back to `off`.

## Security checklist

- Never commit `CF_STREAM_SECRET` to git or place it in `wrangler.toml`.
- Keep `ORIGIN_URL` on HTTPS with a valid certificate.
- Optionally set `ALLOWED_ORIGIN` in `wrangler.toml` if you want to restrict CORS instead of `*`.
