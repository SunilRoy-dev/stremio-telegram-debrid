#!/usr/bin/env bash
# Turnkey 24/7 Cloud VPS + Cloudflare Tunnel setup script (Oracle Cloud Always Free / Ubuntu / Debian)
# Streams 24/7 with your local PC turned OFF, using zero Render bandwidth and up to 10 TB/month free on Oracle Cloud.
set -euo pipefail

APP_DIR="${APP_DIR:-$HOME/stremio-telegram-debrid}"

echo "=== Stremio Telegram Addon — 24/7 Cloud VPS + Cloudflare Tunnel Setup ==="

if ! command -v docker >/dev/null 2>&1; then
  echo "[1/4] Installing Docker..."
  sudo apt-get update -y
  sudo apt-get install -y ca-certificates curl gnupg docker.io
  if apt-cache show docker-compose-v2 >/dev/null 2>&1; then
    sudo apt-get install -y docker-compose-v2
  elif apt-cache show docker-compose >/dev/null 2>&1; then
    echo "Note: docker-compose-v2 is unavailable in default repos; installing docker-compose fallback."
    sudo apt-get install -y docker-compose
  else
    echo "Warning: Neither docker-compose-v2 nor docker-compose was found in apt repos."
    echo "Install Docker Compose v2 from Docker's official repository (docker-compose-plugin) and re-run."
  fi
  sudo systemctl enable --now docker
  sudo usermod -aG docker "$USER" || true
  echo "Note: Run 'newgrp docker' or log out and back in so your shell picks up docker group permissions."
else
  echo "[1/4] Docker already installed."
fi

mkdir -p "$APP_DIR/data"
if [[ "$(id -u)" -ne 0 ]] && command -v sudo >/dev/null 2>&1; then
  sudo chown -R 1000:1000 "$APP_DIR/data"
else
  chown -R 1000:1000 "$APP_DIR/data"
fi
cd "$APP_DIR"

if [[ ! -f "docker-compose.yml" ]]; then
  echo "[2/4] Copy or git-clone your stremio-telegram-debrid repository into $APP_DIR first, then re-run this script."
  exit 1
fi

if [[ ! -f ".env" ]]; then
  echo "[3/4] Creating minimal .env template (edit with your own secrets before starting)..."
  (
    umask 077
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
  )
  chmod 600 .env
  echo "Created $APP_DIR/.env — fill in CONFIG_PASSWORD, API_KEY, and CLOUDFLARE_TUNNEL_TOKEN, then re-run."
  exit 0
fi

if docker compose version >/dev/null 2>&1; then
  COMPOSE_CMD=(docker compose)
elif command -v docker-compose >/dev/null 2>&1; then
  COMPOSE_CMD=(docker-compose)
else
  echo "Docker Compose is not installed yet."
  echo "On Ubuntu/Debian install docker-compose-v2 (or docker-compose on Ubuntu 22.04 / Docker's official docker-compose-plugin repo), then re-run."
  exit 1
fi

echo "[4/4] Starting addon + Cloudflare Tunnel (24/7 cloud mode)..."
echo "Reminder: If you just installed Docker and hit a permission error, run 'newgrp docker' or log out and back in before running docker compose."
if ! docker info >/dev/null 2>&1; then
  echo "Current shell cannot access Docker yet. Run 'newgrp docker' (or log out and back in), then re-run this script."
  exit 1
fi
"${COMPOSE_CMD[@]}" -f docker-compose.yml -f deployment/cloudflare-tunnel/docker-compose.tunnel.yml up -d --build
echo "Done! Open your Cloudflare Tunnel HTTPS URL + /configure to complete setup."
