#!/usr/bin/env bash
# Free & safe Cloudflare Tunnel launcher for stremio-telegram-debrid (Linux / macOS / VPS).
# Zero Render bandwidth is used; Telegram and rclone credentials stay strictly on this machine.
set -euo pipefail

PORT="${PORT:-7860}"

if ! command -v cloudflared >/dev/null 2>&1; then
  echo "cloudflared is not installed."
  echo "Install it from Cloudflare's official cloudflared package for your OS."
  exit 1
fi

if [[ -n "${CLOUDFLARE_TUNNEL_TOKEN:-}" ]]; then
  echo "Starting Named Cloudflare Tunnel (permanent HTTPS hostname)..."
  exec cloudflared tunnel --no-autoupdate run --token "${CLOUDFLARE_TUNNEL_TOKEN}"
else
  TARGET="http://127.0.0.1:${PORT}"
  echo "Starting Free Quick Cloudflare Tunnel -> ${TARGET}"
  echo "Tip: Set API_KEY and CONFIG_PASSWORD in /configure so only you can access your addon."
  exec cloudflared tunnel --no-autoupdate --url "${TARGET}"
fi
