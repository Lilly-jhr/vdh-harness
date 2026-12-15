#!/usr/bin/env bash
# Expose the local front door (localhost:$PORT) at a public https address via Cloudflare Tunnel.
# PLAN.md P0.5. Usage:
#   scripts/tunnel.sh quick            # ephemeral trycloudflare.com URL (changes every start!)
#   scripts/tunnel.sh named <tunnel>   # stable hostname; needs `cloudflared tunnel login` + a route (see runbook)
# Restarts cloudflared if it exits (watchdog), so a dropped tunnel heals during a shift.
set -euo pipefail
PORT="${PORT:-8080}"
MODE="${1:-quick}"
if ! command -v cloudflared >/dev/null; then
  echo "cloudflared is not installed. On Fedora (x86_64):" >&2
  echo "  sudo dnf install -y https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-x86_64.rpm" >&2
  exit 1
fi
while true; do
  case "$MODE" in
    quick) cloudflared tunnel --no-autoupdate --url "http://localhost:${PORT}" ;;
    named) cloudflared tunnel --no-autoupdate run --url "http://localhost:${PORT}" "${2:?tunnel name}" ;;
    *) echo "usage: $0 quick | named <tunnel>" >&2; exit 2 ;;
  esac
  echo "[tunnel] cloudflared exited ($?); restarting in 2s" >&2
  sleep 2
done
