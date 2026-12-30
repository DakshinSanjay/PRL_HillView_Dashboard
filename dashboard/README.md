# HillView Signage Dashboard

Local digital signage web app running on a Raspberry Pi. Serves a full-screen dark-mode display on port `8443` (HTTPS) and a password-protected admin panel for managing screens, schedules, and announcements.

## Stack

- Backend: Python, FastAPI, Uvicorn, SQLite (`signage.db`)
- Libraries: `fastapi`, `uvicorn`, `python-multipart`, `openpyxl`, `pymupdf` (`fitz`), `httpx`
- Frontend: Plain HTML/CSS/JS in `static/` (no build step, no frameworks)
- Live updates: Server-Sent Events (`/api/events`)

## Directory Layout

- `/home/pi/PRL_HillView_Dashboard/venv/` — Python virtual environment (one level above the project folder)
- `/home/pi/PRL_HillView_Dashboard/dashboard/` — Project root
  - `app.py` — Entire backend (routes, auth, SQLite schema, Excel/PDF/image uploads, SSE)
  - `signage.db` — SQLite database (auto-created on first run if missing)
  - `key.pem` & `cert.pem` — Self-signed SSL certs for HTTPS
  - `start.sh` — Activates `../venv` and starts `uvicorn` on `0.0.0.0:8443`
  - `kiosk.sh` — Waits for port `8443` and runs Chromium in an auto-restarting kiosk loop
  - `static/display.html` — Public TV display (`/`)
  - `static/admin.html` — Main admin panel (`/admin`): announcements, Pi reboot/shutdown, user management
  - `static/blocks.html` — Display builder (`/admin/blocks`): image library, whole blocks, sub-blocks
  - `static/login.html` & `static/change_password.html` — Auth pages
  - `static/uploads/` — Uploaded images and rendered PDF pages

## How the Display Works

The screen has a fixed top bar (IST date and 24-hour clock), a fixed bottom bar (scrolling announcements), and a middle stage that cycles through **Whole Blocks**.

- Each **Whole Block** has a `duration_sec` timer (plus an optional **Freeze** toggle to hold a block on screen until unfrozen) and a layout: `single` (1 full panel) or `split` (2 side-by-side panels).
- Each inner **Sub-Block** has an `item_sec` timer and one of six modes:
  - `manual`: Title, paragraph (auto-scrolls vertically if too long), and optional image.
  - `api`: Fetches JSON or CSV from a URL (supports `{today}`/`{yesterday}` URL placeholders, `match_now`/`last`/`first` row extraction, optional system proxy bypass, optional Bearer/custom-header auth, live in-place refresh, nested `{ value, unit }` weather payloads, custom field labels / hidden fields, optional camera stream above the grid, and cycling `news_cards` feeds).
  - `camera`: Streams an IP/API camera feed (auto-detects MJPEG streams, image snapshots, JSON image endpoints, or web embeds; proxied server-side over HTTPS with optional auth).
  - `youtube`: Clean embedded YouTube video/live/playlist player without sidebars, optional continuous background audio across other blocks, and single-active-audio conflict protection.
  - `pdf`: Converts PDF pages to PNGs and cycles through them.
  - `excel`: Reads `.xlsx` or `.csv`. Supports `table` view (paginated, 8 rows per page) or `cards` view (reads all sheets, filters for today's IST date, and auto-matches sheet names to tags in the Image Library).
- Timing rule: `number_of_items * item_sec` cannot exceed the parent Whole Block's `duration_sec`.

## Database Tables (`signage.db`)

- `users` — Login accounts (`super_admin` or `editor`), scrypt password hashes, `session_version`
- `settings` — `secret_key` (cookie signing), bottom announcement config, display appearance (`display_font_scale`, `display_bar_font_scale`, `display_bg_color`, `display_panel_color`, `display_text_color`), and `frozen_block_id`
- `media_library` — Keyword tags (e.g., `1.2m`, `2.5m`, `50cm`, `43cm`) mapped to uploaded image URLs
- `whole_blocks` — Top-level slides, layout, duration, and `sort_order`
- `sub_blocks` — Inner panels linked to `whole_blocks` with mode, API config, and `content_json`

If `signage.db` is deleted and the server restarts, a default `super_admin` account is created: `admin` / `ChangeMe123!` (forces password change on first login).

## Fresh Setup / Rebuild Steps

### 1. Python Environment & Dependencies

```bash
cd /home/pi/PRL_HillView_Dashboard
python3 -m venv venv
source venv/bin/activate
pip install fastapi uvicorn python-multipart openpyxl pymupdf httpx
mkdir -p /home/pi/PRL_HillView_Dashboard/dashboard/static/uploads
```

### 2. Self-Signed SSL Certificate (if missing)

```bash
cd /home/pi/PRL_HillView_Dashboard/dashboard
openssl req -x509 -newkey rsa:2048 -keyout key.pem -out cert.pem -days 3650 -nodes -subj "/CN=localhost"
```

### 3. Allow Admin Panel Reboot/Shutdown

```bash
echo "pi ALL=(root) NOPASSWD: /sbin/reboot, /sbin/shutdown" | sudo tee /etc/sudoers.d/signage-power
sudo chmod 440 /etc/sudoers.d/signage-power
```

### 4. Backend Startup Script (`start.sh`)

File: `/home/pi/PRL_HillView_Dashboard/dashboard/start.sh`

```bash
#!/bin/bash
cd /home/pi/PRL_HillView_Dashboard/dashboard
source /home/pi/PRL_HillView_Dashboard/venv/bin/activate
exec uvicorn app:app --host 0.0.0.0 --port 8443 --ssl-keyfile key.pem --ssl-certfile cert.pem --timeout-graceful-shutdown 2
```

Make executable:

```bash
chmod +x /home/pi/PRL_HillView_Dashboard/dashboard/start.sh
```

### 5. Systemd Service (`/etc/systemd/system/dashboard.service`)

```ini
[Unit]
Description=HillView Signage Dashboard Backend
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=pi
WorkingDirectory=/home/pi/PRL_HillView_Dashboard/dashboard
ExecStart=/home/pi/PRL_HillView_Dashboard/dashboard/start.sh
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
```

Enable and start:

```bash
sudo systemctl daemon-reload
sudo systemctl enable dashboard.service
sudo systemctl restart dashboard.service
```

### 6. Kiosk Script (`kiosk.sh`) & Autostart

File: `/home/pi/PRL_HillView_Dashboard/dashboard/kiosk.sh`

```bash
#!/bin/bash
URL="[https://127.0.0.1:8443](https://127.0.0.1:8443)"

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
```

Make executable:

```bash
chmod +x /home/pi/PRL_HillView_Dashboard/dashboard/kiosk.sh
```

File: `~/.config/autostart/kiosk.desktop`

```ini
[Desktop Entry]
Type=Application
Name=Signage Kiosk
Exec=/home/pi/PRL_HillView_Dashboard/dashboard/kiosk.sh
X-GNOME-Autostart-enabled=true
```

Disable screen blanking:

```bash
sudo raspi-config
# Display Options -> Screen Blanking -> No
```

## Day-to-Day SSH & Maintenance Commands

Check backend status or restart it:

```bash
sudo systemctl status dashboard.service
sudo systemctl restart dashboard.service
```

View live backend logs:

```bash
journalctl -u dashboard.service -f
```

Run backend manually (stop the service first):

```bash
sudo systemctl stop dashboard.service
/home/pi/PRL_HillView_Dashboard/dashboard/start.sh
```

Exit kiosk mode to use the normal desktop:

```bash
pkill -f kiosk.sh && pkill -f chromium
```

Start kiosk mode again without rebooting:

```bash
DISPLAY=:0 /home/pi/PRL_HillView_Dashboard/dashboard/kiosk.sh &
```

Disable kiosk autostart permanently:

```bash
mv ~/.config/autostart/kiosk.desktop ~/.config/autostart/kiosk.desktop.disabled
```

## Git Workflow

Keep `signage.db`, `key.pem`, `cert.pem`, `__pycache__/`, and `static/uploads/` out of Git via `.gitignore`.

Save and push changes:

```bash
cd /home/pi/PRL_HillView_Dashboard/dashboard
git add .
git commit -m "Describe change"
git push
```
