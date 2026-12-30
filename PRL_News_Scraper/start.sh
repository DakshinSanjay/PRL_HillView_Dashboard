#!/bin/bash
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$SCRIPT_DIR"

if [ -f "$ROOT_DIR/env.sh" ] && [ -f "$ROOT_DIR/.env" ]; then
  . "$ROOT_DIR/env.sh"
  load_dotenv_safe "$ROOT_DIR/.env"
fi

if [ -f "$ROOT_DIR/news_venv/bin/activate" ]; then
  . "$ROOT_DIR/news_venv/bin/activate"
elif [ -f "$ROOT_DIR/venv/bin/activate" ]; then
  . "$ROOT_DIR/venv/bin/activate"
elif [ -f "$SCRIPT_DIR/venv/bin/activate" ]; then
  . "$SCRIPT_DIR/venv/bin/activate"
fi

exec python3 scraper.py
