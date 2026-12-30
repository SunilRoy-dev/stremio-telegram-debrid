<#
.SYNOPSIS
    Starts an encrypted Cloudflare Tunnel (cloudflared) for stremio-telegram-debrid.
    Zero Render bandwidth is used, and Telegram/rclone credentials stay strictly on this device.

.EXAMPLE
    # Quick temporary HTTPS tunnel (no domain required):
    .\deployment\cloudflare-tunnel\start-tunnel.ps1

.EXAMPLE
    # Permanent Named Tunnel (set token in environment, never commit to git):
    $env:CLOUDFLARE_TUNNEL_TOKEN = "your-token-here"
    .\deployment\cloudflare-tunnel\start-tunnel.ps1
#>

param(
    [int]$Port = 7860
)

$ErrorActionPreference = "Stop"

if (-not (Get-Command cloudflared -ErrorAction SilentlyContinue)) {
    Write-Host "cloudflared is not installed." -ForegroundColor Yellow
    Write-Host "Install it on Windows with:" -ForegroundColor Cyan
    Write-Host "  winget install --id Cloudflare.cloudflared"
    exit 1
}

$token = $env:CLOUDFLARE_TUNNEL_TOKEN
if ($token -and $token.Trim().Length -gt 0) {
    Write-Host "Starting Named Cloudflare Tunnel (permanent HTTPS hostname)..." -ForegroundColor Green
    $prevTunnelToken = $env:TUNNEL_TOKEN
    try {
        $env:TUNNEL_TOKEN = $token.Trim()
        & cloudflared tunnel --no-autoupdate run
    } finally {
        $env:TUNNEL_TOKEN = $prevTunnelToken
    }
} else {
    $scheme = "http"
    $target = "${scheme}://127.0.0.1:${Port}"
    Write-Host "Starting Quick Cloudflare Tunnel -> $target" -ForegroundColor Green
    Write-Host "Tip: Set API_KEY and CONFIG_PASSWORD in /configure so only you can access your addon." -ForegroundColor Cyan
    & cloudflared tunnel --no-autoupdate --url $target
}
