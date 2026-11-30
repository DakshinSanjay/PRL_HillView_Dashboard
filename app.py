import asyncio
import sqlite3
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, Form
from fastapi.responses import FileResponse, RedirectResponse

app = FastAPI()
DB_PATH = Path("signage.db")
STATIC_DIR = Path("static")


def init_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS blocks (
                slot TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                api_url TEXT NOT NULL
            )
        """)
        defaults = [
            ("left", "Equipment Roster", "https://jsonplaceholder.typicode.com/users"),
            ("right", "Live Weather", "https://api.open-meteo.com/v1/forecast?latitude=24.59&longitude=72.71&current=temperature_2m,wind_speed_10m,relative_humidity_2m"),
            ("bottom", "Announcements", "https://jsonplaceholder.typicode.com/posts?_limit=5"),
        ]
        conn.executemany(
            "INSERT OR IGNORE INTO blocks (slot, title, api_url) VALUES (?, ?, ?)",
            defaults,
        )


init_db()


def get_blocks() -> dict[str, dict[str, str]]:
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute("SELECT slot, title, api_url FROM blocks").fetchall()
    return {slot: {"title": title, "api_url": url} for slot, title, url in rows}


async def fetch_source(client: httpx.AsyncClient, slot: str, cfg: dict[str, str]) -> tuple[str, dict[str, Any]]:
    url = cfg["api_url"].strip()
    if not url:
        return slot, {"title": cfg["title"], "ok": False, "error": "No API URL configured"}
    try:
        resp = await client.get(url, timeout=5.0)
        resp.raise_for_status()
        return slot, {"title": cfg["title"], "ok": True, "data": resp.json()}
    except httpx.TimeoutException:
        return slot, {"title": cfg["title"], "ok": False, "error": "Request timed out"}
    except Exception as exc:
        return slot, {"title": cfg["title"], "ok": False, "error": f"Source unreachable ({type(exc).__name__})"}


@app.get("/")
async def display_page():
    return FileResponse(STATIC_DIR / "display.html")


@app.get("/admin")
async def admin_page():
    return FileResponse(STATIC_DIR / "admin.html")


@app.get("/api/config")
async def api_get_config():
    return get_blocks()


@app.post("/api/config")
async def api_update_config(
    left_title: str = Form(...),
    left_url: str = Form(...),
    right_title: str = Form(...),
    right_url: str = Form(...),
    bottom_title: str = Form(...),
    bottom_url: str = Form(...),
):
    updates = [
        (left_title, left_url, "left"),
        (right_title, right_url, "right"),
        (bottom_title, bottom_url, "bottom"),
    ]
    with sqlite3.connect(DB_PATH) as conn:
        conn.executemany("UPDATE blocks SET title = ?, api_url = ? WHERE slot = ?", updates)
    return RedirectResponse(url="/admin?saved=1", status_code=303)


@app.get("/api/feed")
async def api_feed():
    blocks = get_blocks()
    async with httpx.AsyncClient() as client:
        results = await asyncio.gather(
            *(fetch_source(client, slot, cfg) for slot, cfg in blocks.items())
        )
    return dict(results)
