# Runbook: public https front door via Cloudflare Tunnel (PLAN.md P0.5)

Sim Hours must reach the front door at an **https** address for the Wednesday and Friday runs. The
sandbox run (Final 2) does not need this, because Sim Hours runs our image.

## Install (Fedora, x86_64)
```
sudo dnf install -y https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-x86_64.rpm
```

## Option A: quick tunnel (no account; URL changes on every restart)
```
PORT=8080 scripts/tunnel.sh quick      # prints https://<random>.trycloudflare.com
```
Good for testing. **Risky for a real run**: if cloudflared restarts, the URL changes and the
registration in Sim Hours is stale.

## Option B: named tunnel (stable hostname; needs a domain on Cloudflare)
```
cloudflared tunnel login                      # browser
cloudflared tunnel create vdh
cloudflared tunnel route dns vdh vdh.<your-domain>
PORT=8080 scripts/tunnel.sh named vdh         # watchdog restarts it if it drops
```
Register `https://vdh.<your-domain>/mcp` in Sim Hours (OQ-1: the front door serves both `/` and `/mcp`).

## Check
```
curl -s https://<host>/healthz      # → {"ok":true} once Phase 1 is running
```
