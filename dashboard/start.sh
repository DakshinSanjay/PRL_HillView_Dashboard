#!/bin/bash
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$SCRIPT_DIR"

if [ -f "$ROOT_DIR/env.sh" ] && [ -f "$ROOT_DIR/.env" ]; then
  . "$ROOT_DIR/env.sh"
  load_dotenv_safe "$ROOT_DIR/.env"
fi

if [ -f "$ROOT_DIR/venv/bin/activate" ]; then
  . "$ROOT_DIR/venv/bin/activate"
elif [ -f "$SCRIPT_DIR/venv/bin/activate" ]; then
  . "$SCRIPT_DIR/venv/bin/activate"
fi

if [ ! -f "$SCRIPT_DIR/key.pem" ] || [ ! -f "$SCRIPT_DIR/cert.pem" ]; then
  openssl req -x509 -newkey rsa:2048 -nodes \
    -keyout "$SCRIPT_DIR/key.pem" \
    -out "$SCRIPT_DIR/cert.pem" \
    -days 3650 \
    -subj "/CN=$(hostname).local"
fi

HOST="${DASHBOARD_HOST:-0.0.0.0}"
PORT="${DASHBOARD_PORT:-8443}"
exec uvicorn app:app --host "$HOST" --port "$PORT" --ssl-keyfile key.pem --ssl-certfile cert.pem --timeout-graceful-shutdown 2
