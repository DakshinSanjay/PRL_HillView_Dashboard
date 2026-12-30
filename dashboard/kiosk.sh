#!/bin/bash
set -u
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

if [ -f "$ROOT_DIR/env.sh" ] && [ -f "$ROOT_DIR/.env" ]; then
  . "$ROOT_DIR/env.sh"
  load_dotenv_safe "$ROOT_DIR/.env"
fi

URL="https://127.0.0.1:${DASHBOARD_PORT:-8443}"

while ! curl -k -s "$URL" > /dev/null; do
  sleep 1
done

BROWSER=$(command -v chromium || command -v chromium-browser)

while true; do
  "$BROWSER" \
    --kiosk \
    --password-store=basic \
    --autoplay-policy=no-user-gesture-required \
    --noerrdialogs \
    --disable-infobars \
    --ignore-certificate-errors \
    --no-first-run \
    --disable-session-crashed-bubble \
    --disable-features=TranslateUI \
    --overscroll-history-navigation=0 \
    --check-for-update-interval=31536000 \
    "$URL"
  sleep 1
done
