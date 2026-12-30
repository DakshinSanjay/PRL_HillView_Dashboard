#!/bin/bash

set -u
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
if [ -z "${WAYLAND_DISPLAY:-}" ]; then
  W_SOCK=$(ls "$XDG_RUNTIME_DIR"/wayland-* 2>/dev/null | grep -v '\.lock$' | head -n 1 || true)
  [ -n "$W_SOCK" ] && export WAYLAND_DISPLAY="$(basename "$W_SOCK")"
fi

pkill -f "lwrespawn.*wf-panel-pi" 2>/dev/null || true
pkill -x wf-panel-pi 2>/dev/null || true
sudo systemctl start weather-adapter.service news-scraper.service dashboard.service
command -v wtype >/dev/null 2>&1 && wtype -M alt -M logo h -m alt -m logo 2>/dev/null || true
if ! pgrep -f "$SCRIPT_DIR/kiosk.sh" >/dev/null 2>&1; then
  nohup "$SCRIPT_DIR/kiosk.sh" >/dev/null 2>&1 &
fi
echo "Returned to kiosk mode."
