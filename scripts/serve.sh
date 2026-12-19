#!/bin/bash
# Start the harness the way the graded Friday runs used it. Keep these four settings together:
# VDH_BUILD_MODE=kernel (mold -> builder || examiner -> gate), a $30 spend cap per order,
# public product repos, and the apps' ticket reader on OpenRouter (cost reported per call).
# Keys come from .env; nothing secret is set here.
cd "$(dirname "$0")/.." || exit 1
echo "=== $(date -u +%FT%TZ) start: kernel build mode, commit $(git rev-parse --short HEAD)" >> ~/.vdh/work/logs/serve.log
VDH_BUILD_MODE=kernel VDH_MAX_ORDER_USD=30 VDH_PRODUCT_REPOS_PUBLIC=1 VDH_READER_PROVIDER=openrouter \
  setsid nohup systemd-inhibit --what=sleep:idle:handle-lid-switch --who=vdh-harness \
  "--why=Sim Hours run in progress" --mode=block uv run vdh serve --port 8080 \
  >> ~/.vdh/work/logs/serve.log 2>&1 < /dev/null & disown
