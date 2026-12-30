# Cloudflare Tunnel Setup (Zero Render Bandwidth)

Use **Cloudflare Tunnel (`cloudflared`)** to expose your **Telegram** addon and **own Google Drive (`rclone`)** over HTTPS from your PC or VPS without router port-forwarding and without touching Render's bandwidth limit.

> [!WARNING]
> **Cloudflare plan & CDN terms for video streaming:** Under Cloudflare's [Service-Specific Terms — Content Delivery Network (Free, Pro, or Business)](https://www.cloudflare.com/service-specific-terms-application-services/), serving video and other large files via Cloudflare requires an **Enterprise** plan or qualifying **Paid Services** (such as Developer Platform / **Workers Paid** starting at \$5/month, **Images**, or **Stream**). Turning off caching does **not** bypass this rule — Cloudflare may limit or disable CDN access if it detects video serving without a paid service.
> For a **100% free setup with no Cloudflare video restrictions**, use direct HTTPS on your VPS/home server (Caddy, Traefik, or Nginx + Let's Encrypt) or a private VPN (Tailscale / WireGuard) instead.

## How It Works

- **No Render Bandwidth:** Video bytes stream directly from your device (or VPS) through `cloudflared` to Stremio and Nuvio.
- **Easy HTTPS Without Port-Forwarding:** Quick Tunnels need no domain or card; Named Tunnels use your own domain for a permanent HTTPS address.
- **Credentials Stay Private:** Your Telegram `API_ID`, `API_HASH`, `USER_SESSION_STRING`/`BOT_TOKEN`, and `rclone` credentials never leave your machine.
- **Password & API-Key Locked:**
  - Set `CONFIG_PASSWORD` so nobody can open `/configure`.
  - Set `API_KEY` so every `/manifest.json`, `/catalog`, `/meta`, `/stream`, and `/status` request requires your private key.
  - Set `TRUST_PROXY_HEADERS=true` so rate limiting and HTTPS links work cleanly behind Cloudflare.

---

## Option 1: Free Quick Tunnel (Windows, No Domain Needed)

1. Install `cloudflared`:
   ```powershell
   winget install --id Cloudflare.cloudflared
   ```
2. Start your addon locally (`python addon.py`).
3. Run the tunnel launcher in a second terminal:
   ```powershell
   .\deployment\cloudflare-tunnel\start-tunnel.ps1
   ```
4. Copy the generated `*.trycloudflare.com` HTTPS URL, open `<that-url>/configure`, set `ADDON_URL` to that URL, set `API_KEY` + `CONFIG_PASSWORD`, and install the manifest link in Stremio or Nuvio.

---

## Option 2: Permanent Free HTTPS URL (Named Tunnel)

1. Open **Cloudflare Zero Trust Dashboard → Networks → Tunnels → Create a tunnel → Cloudflared**.
2. Copy the **Tunnel Token** and save it as an environment variable (`CLOUDFLARE_TUNNEL_TOKEN`) — never commit it to Git.
3. Under **Public Hostname**, map your subdomain (for example `media.yourdomain.com`) to:
   - Local run: `HTTP` → `127.0.0.1:7860`
   - Docker Compose: `HTTP` → `addon:7860`
4. Start the tunnel:
   - **Windows PowerShell:**
     ```powershell
     $env:CLOUDFLARE_TUNNEL_TOKEN = "<your-tunnel-token>"
     .\deployment\cloudflare-tunnel\start-tunnel.ps1
     ```
   - **Docker Compose:**
     ```bash
     docker compose -f docker-compose.yml -f deployment/cloudflare-tunnel/docker-compose.tunnel.yml up -d
     ```
5. In `/configure`, set:
   - `ADDON_URL` = your permanent HTTPS subdomain
   - `TRUST_PROXY_HEADERS` = enabled (`true`)
   - `API_KEY` = strong random secret (locks all Stremio/Nuvio stream routes)
   - `CONFIG_PASSWORD` = strong password (locks `/configure`)

---

## Pairing with Own Google Drive (`rclone`)

Run `rclone serve http gdrive: --addr 127.0.0.1:8080 --user myuser --htpasswd /path/to/htpasswd` (or set the `RCLONE_PASS` environment variable instead of putting `--pass` in CLI flags, which can appear in process lists) on the same machine, then enable **Own Google Drive via rclone** in `/configure` Section 6. When running the addon with **Docker Compose**, use `http://host.docker.internal:8080` (not `127.0.0.1`) to reach `rclone` on the host. Both Telegram and Google Drive streams will flow through your Cloudflare Tunnel with zero Render bandwidth used (review the Cloudflare CDN video-terms note above before heavy streaming).
