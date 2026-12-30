#!/bin/bash

set -u
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
if [ -z "${WAYLAND_DISPLAY:-}" ]; then
  W_SOCK=$(ls "$XDG_RUNTIME_DIR"/wayland-* 2>/dev/null | grep -v '\.lock$' | head -n 1 || true)
  [ -n "$W_SOCK" ] && export WAYLAND_DISPLAY="$(basename "$W_SOCK")"
fi

echo "[1/4] Stopping kiosk restart loop and fullscreen browser..."
pkill -f "$SCRIPT_DIR/kiosk.sh" 2>/dev/null || true
pkill -f "chromium.*--kiosk" 2>/dev/null || true

echo "[2/4] Temporarily stopping dashboard background services (enabled on reboot)..."
sudo systemctl stop dashboard.service weather-adapter.service news-scraper.service 2>/dev/null || true

echo "[3/4] Restoring top desktop panel for this session..."
if ! pgrep -x wf-panel-pi >/dev/null 2>&1; then
  nohup /usr/bin/lwrespawn /usr/bin/wf-panel-pi >/dev/null 2>&1 &
fi

echo "[4/4] Done -- Pi is now in regular desktop mode. Reboot ('sudo reboot') anytime to return to kiosk mode."
