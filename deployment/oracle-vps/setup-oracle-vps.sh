#!/usr/bin/env bash
# Turnkey 24/7 Cloud VPS + Free Cloudflare Tunnel setup script (Oracle Cloud Always Free / Ubuntu / Debian)
# Streams 24/7 with your local PC turned OFF, using zero Render bandwidth and up to 10 TB/month free on Oracle Cloud.
set -euo pipefail

APP_DIR="${APP_DIR:-$HOME/stremio-telegram-debrid}"

echo "=== Stremio Telegram Addon — 24/7 Cloud VPS + Cloudflare Tunnel Setup ==="

if ! command -v docker >/dev/null 2>&1; then
  echo "[1/4] Installing Docker..."
  sudo apt-get update -y
  sudo apt-get install -y ca-certificates curl gnupg docker.io docker-compose-plugin
  sudo systemctl enable --now docker
  sudo usermod -aG docker "$USER" || true
else
  echo "[1/4] Docker already installed."
fi

mkdir -p "$APP_DIR/data"
cd "$APP_DIR"

if [[ ! -f "docker-compose.yml" ]]; then
  echo "[2/4] Copy or git-clone your stremio-telegram-debrid repository into $APP_DIR first, then re-run this script."
  exit 1
fi

if [[ ! -f ".env" ]]; then
  echo "[3/4] Creating minimal .env template (edit with your own secrets before starting)..."
  cat > .env << 'EOF'
PORT=7860
DEPLOYMENT_MODE=cloud_vps
TRUST_PROXY_HEADERS=true
TRUST_PROXY_HOPS=1
# Set CONFIG_PASSWORD and API_KEY to lock /configure and all stream endpoints:
CONFIG_PASSWORD=
API_KEY=
# Paste your Cloudflare Zero Trust Tunnel Token (never commit .env to git):
CLOUDFLARE_TUNNEL_TOKEN=
EOF
  chmod 600 .env
  echo "Created $APP_DIR/.env — fill in CONFIG_PASSWORD, API_KEY, and CLOUDFLARE_TUNNEL_TOKEN, then re-run."
  exit 0
fi

echo "[4/4] Starting addon + Cloudflare Tunnel (24/7 cloud mode)..."
docker compose -f docker-compose.yml -f deployment/cloudflare-tunnel/docker-compose.tunnel.yml up -d --build
echo "Done! Open your Cloudflare Tunnel HTTPS URL + /configure to complete setup."
