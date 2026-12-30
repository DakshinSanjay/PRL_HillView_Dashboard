# PRL News Scraper Service

Standalone news scraper and condenser for `PRL_HillView_Dashboard`. Runs as a separate service on port `8001` so `dashboard.service` never blocks on external websites or LLM summarization.

## Features
- Scrapes configured `prl.res.in` pages and Google News RSS queries for Physical Research Laboratory mentions.
- Extracts text, images, and PDF page previews (`pymupdf`), filtering out small icons/logos.
- Condenses unseen articles into a crisp Title + 2–3 sentence abstract using a local offline LLM via **Ollama** (`qwen2.5:1.5b` by default, unloading immediately via `keep_alive: 0`), with an automatic extractive fallback if Ollama isn't installed or times out.
- Generates local PNG QR codes pointing to each article's original source URL.
- Caches results in `news_cache.db` and serves the latest 5 items at `GET /api/news`.

## Setup on Raspberry Pi 5

```bash
cd /home/pi/PRL_HillView_Dashboard
python3 -m venv news_venv
source news_venv/bin/activate
pip install -r PRL_News_Scraper/requirements.txt
chmod +x PRL_News_Scraper/start.sh
```

### Optional: Local Offline LLM (Ollama)
```bash
curl -fsSL https://ollama.com/install.sh | sh
ollama pull qwen2.5:1.5b
```
If Ollama is not installed, `scraper.py` automatically falls back to rule-based summarizing.

### Systemd Service
```bash
sudo cp PRL_News_Scraper/news-scraper.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable news-scraper.service
sudo systemctl start news-scraper.service
```

## Connect to `PRL_HillView_Dashboard`
In `/admin/blocks`, set a sub-block's **Content Type** to `API URL (JSON / Weather)` and set:
- **API / Stream URL:** `http://127.0.0.1:8001/api/news`
- **Item / Page Timing (sec):** `8` (or `10` — make sure `5 × item_sec <= Whole-Block Timing`)
- **Live Refresh Interval (sec):** `300`
