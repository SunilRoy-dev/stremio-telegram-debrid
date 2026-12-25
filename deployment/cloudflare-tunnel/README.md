# Free & Safe Cloudflare Tunnel Setup (Zero Render Bandwidth)

Use **Cloudflare Tunnel (`cloudflared`)** to stream both your **Telegram** channels and your **own Google Drive (`rclone`)** through Cloudflare's free edge network without paying for a Workers plan and without touching Render's bandwidth limit.

## Why This Is Free & Safe

- **100% Free:** Works on Cloudflare's free plan (no credit card needed for Quick Tunnels; free Zero Trust Named Tunnels for a permanent domain).
- **Zero Render Bandwidth:** Video bytes stream directly from your device (or cheap VPS) through `cloudflared` to Stremio and Nuvio.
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

Run `rclone serve http gdrive: --addr 127.0.0.1:8080 --user myuser --pass mypass` on the same machine, then enable **Own Google Drive via rclone** in `/configure` Section 6. Both Telegram and Google Drive streams will flow through your free Cloudflare Tunnel with zero Render bandwidth used.
