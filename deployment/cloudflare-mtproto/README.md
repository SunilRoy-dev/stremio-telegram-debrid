# 24/7 Cloudflare Workers Paid ($5/mo) — Direct MTProto Edge Streaming (Template & Guide)

> **Status:** This folder currently provides an architecture guide and `wrangler.toml` template only. No bundled `src/index.js` Worker implementation is included in this repository — bring your own MTProto edge Worker implementation or use the ready-to-deploy HTTP stream proxy in [`deployment/cloudflare/`](../cloudflare/README.md).

Use this mode when you want **Render** (or Koyeb/Railway) to only serve tiny Stremio/Nuvio JSON catalogs (~5 KB) while **your own Cloudflare Workers Paid ($5/month) account** streams 100% of Telegram video bytes directly from Telegram Data Centers.

## Why Workers Paid (\$5/month) Is Required

- Cloudflare streaming and MTProto AES-IGE decryption require **Workers Paid** (not a free CDN/Workers plan).
- The **Workers Paid plan (starts at \$5 USD/month)** includes **10M requests/month** (+\$0.30/million after), **30M CPU ms/month** (+\$0.02/million after), up to **5 minutes of CPU time per request** (default **30 seconds**), and **no additional charges for data transfer (egress) or bandwidth** per [Cloudflare Workers Pricing](https://developers.cloudflare.com/workers/platform/pricing/). Storage and **Durable Objects** have separate usage allowances/billing.
- Under Cloudflare's [Service-Specific Terms — Content Delivery Network (Free, Pro, or Business)](https://www.cloudflare.com/service-specific-terms-application-services/), qualifying **Paid Services** (such as Developer Platform / Workers Paid or Stream) are required to serve video and large files.
- Durable Objects let a persistent worker maintain MTProto connections over `cloudflare:sockets` / Telegram WebSocket DCs (`zws1–zws5.web.telegram.org/apiws`) and stream HTTP 206 byte ranges directly to Stremio and Nuvio.

## Security Model (Zero Credential Exposure)

- All Telegram credentials stay strictly inside **your own Cloudflare account** as encrypted write-only Worker Secrets:
  ```bash
  npx wrangler secret put TG_API_ID
  npx wrangler secret put TG_API_HASH
  npx wrangler secret put TG_BOT_TOKEN      # or TG_SESSION for 4 GB files
  npx wrangler secret put CF_STREAM_SECRET  # 16+ char shared HMAC secret
  ```
- Your Render server only holds `CF_STREAM_URL` and `CF_STREAM_SECRET` and signs short-lived URLs (`?e=<unix_exp>&s=<32_hex_hmac>`).
- Requests without a valid HMAC signature are rejected with `403` before touching Telegram.
- Always return `Cache-Control: no-store` so video bytes are never cached on Cloudflare CDN storage.

## Enabling in `/configure`

1. Open `/configure` → **Section 6**.
2. Set **Deployment mode** to **24/7 Cloudflare Workers Paid ($5/mo) — Direct MTProto Edge (0 Render BW)**.
3. Set **Cloudflare stream mode** to `cloudflare` (or `both` while testing).
4. Set **Cloudflare Worker URL** (`CF_STREAM_URL`) to your deployed Worker HTTPS URL and **Cloudflare signing secret** (`CF_STREAM_SECRET`) to the exact same 16+ character secret stored via `wrangler secret put CF_STREAM_SECRET`.
5. Save & apply, then refresh your Stremio / Nuvio manifest.
