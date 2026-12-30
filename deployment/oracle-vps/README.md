# 24/7 Free Cloud Deployment (Oracle Cloud Always Free VPS + Cloudflare Tunnel)

Run **stremio-telegram-debrid** 24/7 in the cloud with your **local PC completely turned off**, **zero Render bandwidth**, and **up to 10 TB/month free outbound bandwidth** on Oracle Cloud Always Free (or any Ubuntu/Debian VPS).

## Why This Works Best for 24/7 Free Hosting

- **PC stays OFF:** Everything runs on your always-on cloud VPS.
- **Zero Render bandwidth:** Video bytes flow directly `Telegram -> Your VPS -> Stremio/Nuvio`.
- **100% private credentials:** Your Telegram `API_ID`, `API_HASH`, `USER_SESSION_STRING`/`BOT_TOKEN`, and `rclone` credentials live only on your own VPS, never on any third-party Worker.
- **Zero open firewall ports (with Tunnel):** `cloudflared` makes an outbound-only encrypted tunnel to Cloudflare with automatic HTTPS.

> [!WARNING]
> **Cloudflare Tunnel & video terms:** Under Cloudflare's [Service-Specific Terms — Content Delivery Network (Free, Pro, or Business)](https://www.cloudflare.com/service-specific-terms-application-services/), serving video and large files through Cloudflare's CDN requires an **Enterprise** plan or qualifying **Paid Services** (such as **Workers Paid** starting at \$5/month, **Images**, or **Stream**), even when caching is disabled. Cloudflare may limit or disable CDN access for heavy video traffic on Free/Pro/Business plans.
> **Free alternative with no Cloudflare video restrictions:** Expose the VPS directly over HTTPS using **Caddy**, **Traefik**, or **Nginx + Let's Encrypt** (ports 80/443), or connect privately using **Tailscale** / **WireGuard**.

## Quick Setup (4 Steps)

1. Provision an **Ubuntu** VM on **Oracle Cloud Always Free** (Ampere A1 ARM or Micro AMD).
2. Clone your repository onto the VPS:
   ```bash
   git clone <your-repo-url> ~/stremio-telegram-debrid
   cd ~/stremio-telegram-debrid
   ```
3. Run the setup script once to generate a locked `.env` file (`chmod 600`):
   ```bash
   bash deployment/oracle-vps/setup-oracle-vps.sh
   ```
   Edit `.env` to set `CONFIG_PASSWORD`, `API_KEY`, and your `CLOUDFLARE_TUNNEL_TOKEN` (from Cloudflare Zero Trust → Networks → Tunnels, with Public Hostname mapped to `HTTP` → `addon:7860`).
4. Run the script again to build and launch both containers:
   ```bash
   bash deployment/oracle-vps/setup-oracle-vps.sh
   ```
5. Open your Cloudflare Tunnel HTTPS URL + `/configure`, set **Deployment & Streaming Mode** to **24/7 Cloud VPS + Cloudflare Tunnel (Oracle Free / VPS)**, paste your tunnel `https://...` URL into `CF_TUNNEL_URL` (or `ADDON_URL`), confirm `TRUST_PROXY_HEADERS` is enabled, save, and copy your Stremio / Nuvio manifest link.
