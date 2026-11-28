#!/bin/sh
# 前台启动（调试用）；生产使用 systemd: systemctl start openfirefly-next
set -e
cd "$(dirname "$0")/.."
export PYTHONPATH="$(pwd)"
export PYTHONUNBUFFERED=1
exec ./venv/bin/uvicorn app.main:app \
  --host 127.0.0.1 \
  --port 8787 \
  --workers 1 \
  --proxy-headers \
  --forwarded-allow-ips 127.0.0.1 \
  --no-server-header \
  --log-level info
