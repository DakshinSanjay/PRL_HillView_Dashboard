# PRL HillView Dashboard

Modular digital signage system for Raspberry Pi featuring a fullscreen kiosk display, web-based block builder (`/admin/blocks`), local weather/sky adapter, and Inshorts-style news condenser with optional offline LLM summarization via Ollama.

## Components

- **`dashboard/`** — FastAPI + SQLite web app (`port 8443`, proxied on `80`/`443` via nginx). Supports manual cards, Excel/CSV schedules (table or daily cards + image matching), PDF slides, YouTube/MP4 playback with per-block volume/audio control, IP camera streams, webpage embeds, and live API/news cards.
- **`PRL_Weather_Adapter/`** — Lightweight adapter (`127.0.0.1:8002`) normalizing intranet weather station exports (`/api/weather`) and sky camera frames (`/api/sky`), bypassing system proxies for local LAN endpoints.
- **`PRL_News_Scraper/`** — Standalone background scraper (`port 8001`) fetching configured RSS feeds and web/PDF pages, deduplicating/ranking across outlets, generating QR codes, and condensing articles via local Ollama (`qwen2.5:1.5b`) with thermal throttling and extractive fallback.
- **`configs/`** — Reference systemd unit templates, nginx site config, and desktop kiosk autostart file.

## Quick Start

1. Copy the example environment file and fill in your site settings (Wi-Fi networks, optional static intranet IP, weather station URL, proxy if needed):
   ```bash
   cp .env.example .env
   nano .env
   ```
2. Run the bootstrap script on the Raspberry Pi:
   ```bash
   chmod +x setup_pi.sh
   ./setup_pi.sh
   ```
3. Open `https://<pi-hostname>.local/admin` and change the default admin password on first login.

## Useful Scripts (`dashboard/`)

- **`desktop_mode.sh`** — Temporarily exit Chromium kiosk mode and restore the desktop panel for maintenance (rebooting returns straight to kiosk mode).
- **`kiosk_mode.sh`** — Re-enter kiosk mode immediately without rebooting.

## External Read / Embed API

Super admins can generate and revoke per-client API tokens under `/admin` (`External API & Embed Access Tokens`). Authenticate requests via `Authorization: Bearer <token>`, `X-API-Key: <token>`, or `?token=<token>`:

- `GET /api/v1/dashboard` — Full dashboard JSON payload (all blocks, appearance, bottom announcement).
- `GET /api/v1/dashboard?summary=1` — Lightweight index of existing block IDs, names, layouts, and sub-blocks.
- `GET /api/v1/dashboard?block_id=<id>` or `?block=<name>` — Single whole block.
- `GET /api/v1/dashboard?sub_id=<id>` or `?block_id=<id>&position=0|1` — Single sub-block.
- `GET /api/v1/dashboard?format=html&chrome=0&token=<token>` — Embeddable HTML view for `<iframe>` widgets (supports optional `&block_id=`, `&block=`, `&sub_id=`, `&position=`).
