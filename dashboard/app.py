import asyncio
import base64
import csv
import hashlib
import hmac
import io
import ipaddress
import json
import math
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote, urljoin, urlparse
from zoneinfo import ZoneInfo

import fitz
import httpx
import openpyxl
from fastapi import Body, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

BASE_DIR = Path(__file__).resolve().parent
ROOT_DIR = BASE_DIR.parent
if (ROOT_DIR / "env_loader.py").is_file() and str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))
try:
    from env_loader import env_list, load_project_env
    load_project_env(__file__)
except ImportError:
    def env_list(name: str) -> list[str]:
        raw = os.environ.get(name, "").strip()
        return [p.strip() for p in raw.split(",") if p.strip()] if raw else []

app = FastAPI()
DB_PATH = BASE_DIR / "signage.db"
STATIC_DIR = BASE_DIR / "static"
UPLOADS_DIR = STATIC_DIR / "uploads"
UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/static/uploads", StaticFiles(directory=UPLOADS_DIR), name="uploads")

COOKIE_NAME = "signage_session"
SESSION_TTL = 12 * 3600
MAX_SSE_CLIENTS = 25
MAX_API_BYTES = 2 * 1024 * 1024
MAX_UPLOAD_BYTES = 15 * 1024 * 1024
MAX_VIDEO_BYTES = 150 * 1024 * 1024
EXCEL_ROWS_PER_PAGE = 8
LOGIN_WINDOW = 600
MAX_LOGIN_FAILS = 5
USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,32}$")
TOKEN_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{2,40}$")
HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
COLOR_TAG_RE = re.compile(r"^\[([a-zA-Z]+|#[0-9a-fA-F]{3,6})\]\s*(.+)$", re.S)
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
VIDEO_EXTS = {".mp4", ".webm", ".ogg", ".ogv", ".m4v"}
_custom_logo = os.environ.get("DISPLAY_LOGO_PATH", "").strip()
LOGO_CANDIDATES = ([Path(_custom_logo)] if _custom_logo else []) + [
    STATIC_DIR / "prl_logo.png",
    STATIC_DIR / "logo.png",
    Path.home() / "Pictures" / "prl_logo.png",
    Path.home() / "Pictures" / "logo.png",
    STATIC_DIR / "prl.png",
    Path.home() / "Pictures" / "prl.png",
]
IST = ZoneInfo(os.environ.get("TIMEZONE", "Asia/Kolkata") or "Asia/Kolkata")
DEFAULT_WELCOME_BANNER = os.environ.get("WELCOME_BANNER", "Welcome to the Observatory Dashboard")
ADMIN_DEFAULT_USER = os.environ.get("ADMIN_DEFAULT_USER", "admin") or "admin"
ADMIN_DEFAULT_PASSWORD = os.environ.get("ADMIN_DEFAULT_PASSWORD", "ChangeMe123!") or "ChangeMe123!"
DEFAULT_WEATHER_STATION_HOST = os.environ.get("WEATHER_STATION_HOST", "http://weather-station.local:8000") or "http://weather-station.local:8000"

subscribers: set[asyncio.Queue] = set()
login_failures: dict[str, list[float]] = {}

@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    if request.method == "OPTIONS" and request.url.path.startswith("/api/v1/"):
        return Response(
            status_code=204,
            headers={
                "Access-Control-Allow-Origin": "*",
                "Access-Control-Allow-Methods": "GET, OPTIONS",
                "Access-Control-Allow-Headers": "Authorization, X-API-Key, Content-Type",
            },
        )
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    path = request.url.path
    is_embed_frame = (path.startswith("/api/camera/") or path.startswith("/api/webpage/")) and (
        "/page" in path or "/root" in path
    )
    is_v1_html = path.startswith("/api/v1/") and request.query_params.get("format", "json").lower() == "html"
    if not is_v1_html:
        response.headers["X-Frame-Options"] = "SAMEORIGIN" if is_embed_frame else "DENY"
    if path.startswith("/api/v1/"):
        response.headers["Access-Control-Allow-Origin"] = "*"
        response.headers["Access-Control-Allow-Methods"] = "GET, OPTIONS"
        response.headers["Access-Control-Allow-Headers"] = "Authorization, X-API-Key, Content-Type"
    response.headers["Referrer-Policy"] = (
        "strict-origin-when-cross-origin" if (path == "/" or is_v1_html) else "no-referrer"
    )
    return response

def notify_clients():
    for q in list(subscribers):
        try:
            q.put_nowait("refresh")
        except asyncio.QueueFull:
            pass

def is_rate_limited(ip: str) -> bool:
    now = time.time()
    attempts = [t for t in login_failures.get(ip, []) if now - t < LOGIN_WINDOW]
    login_failures[ip] = attempts
    return len(attempts) >= MAX_LOGIN_FAILS

def record_login_failure(ip: str):
    now = time.time()
    attempts = [t for t in login_failures.get(ip, []) if now - t < LOGIN_WINDOW]
    attempts.append(now)
    login_failures[ip] = attempts

def clear_login_failures(ip: str):
    login_failures.pop(ip, None)

def validate_url(url: str) -> bool:
    parsed = urlparse(url.strip())
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)

def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    dk = hashlib.scrypt(password.encode(), salt=salt.encode(), n=16384, r=8, p=1)
    return f"{salt}${dk.hex()}"

def verify_password(password: str, stored: str) -> bool:
    try:
        salt, key_hex = stored.split("$", 1)
        dk = hashlib.scrypt(password.encode(), salt=salt.encode(), n=16384, r=8, p=1)
        return secrets.compare_digest(dk.hex(), key_hex)
    except Exception:
        return False

def init_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL,
                must_change_password INTEGER NOT NULL DEFAULT 1,
                session_version INTEGER NOT NULL DEFAULT 1
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS media_library (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tag TEXT UNIQUE NOT NULL,
                image_url TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS whole_blocks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                duration_sec INTEGER NOT NULL DEFAULT 20,
                layout TEXT NOT NULL DEFAULT 'split',
                sort_order INTEGER NOT NULL DEFAULT 0
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS sub_blocks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                whole_block_id INTEGER NOT NULL,
                position INTEGER NOT NULL,
                title TEXT NOT NULL DEFAULT '',
                mode TEXT NOT NULL DEFAULT 'manual',
                item_sec INTEGER NOT NULL DEFAULT 6,
                api_url TEXT NOT NULL DEFAULT '',
                api_auth_type TEXT NOT NULL DEFAULT 'none',
                api_header_name TEXT NOT NULL DEFAULT '',
                api_token TEXT NOT NULL DEFAULT '',
                content_json TEXT NOT NULL DEFAULT '[]'
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS api_tokens (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT UNIQUE NOT NULL,
                token_hash TEXT UNIQUE NOT NULL,
                token_prefix TEXT NOT NULL,
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                last_used_at TEXT NOT NULL DEFAULT ''
            )
        """)
        conn.executemany(
            "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
            [
                ("secret_key", secrets.token_hex(32)),
                ("bottom_mode", "manual"),
                ("bottom_url", ""),
                ("bottom_manual_text", DEFAULT_WELCOME_BANNER),
                ("display_font_scale", "2.0"),
                ("display_bar_font_scale", "2.0"),
                ("display_bg_color", "#000000"),
                ("display_panel_color", "#161616"),
                ("display_text_color", "#ffffff"),
                ("frozen_block_id", ""),
                ("weather_station_host", DEFAULT_WEATHER_STATION_HOST),
            ],
        )
        admin_exists = conn.execute(
            "SELECT 1 FROM users WHERE role = 'super_admin' LIMIT 1"
        ).fetchone()
        if not admin_exists:
            conn.execute(
                "INSERT OR IGNORE INTO users (username, password_hash, role, must_change_password, session_version) VALUES (?, ?, ?, ?, ?)",
                (ADMIN_DEFAULT_USER, hash_password(ADMIN_DEFAULT_PASSWORD), "super_admin", 1, 1),
            )
        block_exists = conn.execute("SELECT 1 FROM whole_blocks LIMIT 1").fetchone()
        if not block_exists:
            cur = conn.execute(
                "INSERT INTO whole_blocks (name, duration_sec, layout, sort_order) VALUES (?, ?, ?, ?)",
                ("Main Overview", 20, "split", 0),
            )
            wb_id = cur.lastrowid
            sample_cards = json.dumps([
                {
                    "title": "Main Instrument",
                    "body": "Topic: Night Observation\nObserver: Primary Observer\nStaff: Duty Team",
                    "image": "",
                }
            ])
            conn.execute(
                """INSERT INTO sub_blocks
                   (whole_block_id, position, title, mode, item_sec, content_json)
                   VALUES (?, 0, 'Equipment Roster', 'manual', 8, ?)""",
                (wb_id, sample_cards),
            )
            conn.execute(
                """INSERT INTO sub_blocks
                   (whole_block_id, position, title, mode, item_sec, api_url)
                   VALUES (?, 1, 'Live Weather', 'api', 10, ?)""",
                (
                    wb_id,
                    "https://api.open-meteo.com/v1/forecast?latitude=24.59&longitude=72.71&current=temperature_2m,wind_speed_10m,relative_humidity_2m&timezone=Asia%2FKolkata",
                ),
            )

init_db()

def get_settings(keys: list[str]) -> dict[str, str]:
    placeholders = ",".join("?" for _ in keys)
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            f"SELECT key, value FROM settings WHERE key IN ({placeholders})", keys
        ).fetchall()
    return dict(rows)

def normalize_appearance(raw: dict[str, Any]) -> dict[str, Any]:
    def clean_scale(key: str, default: float = 2.0) -> float:
        try:
            return round(max(0.5, min(3.5, float(raw.get(key, default)))), 2)
        except (TypeError, ValueError):
            return default

    def clean_hex(key: str, default: str) -> str:
        val = str(raw.get(key, default)).strip()
        return val.lower() if HEX_COLOR_RE.match(val) else default

    return {
        "font_scale": clean_scale("font_scale", 2.0),
        "bar_font_scale": clean_scale("bar_font_scale", 2.0),
        "bg_color": clean_hex("bg_color", "#000000"),
        "panel_color": clean_hex("panel_color", "#161616"),
        "text_color": clean_hex("text_color", "#ffffff"),
    }

def get_display_appearance() -> dict[str, Any]:
    s = get_settings([
        "display_font_scale",
        "display_bar_font_scale",
        "display_bg_color",
        "display_panel_color",
        "display_text_color",
    ])
    return normalize_appearance({
        "font_scale": s.get("display_font_scale", "2.0"),
        "bar_font_scale": s.get("display_bar_font_scale", "2.0"),
        "bg_color": s.get("display_bg_color", "#000000"),
        "panel_color": s.get("display_panel_color", "#161616"),
        "text_color": s.get("display_text_color", "#ffffff"),
    })

def get_secret_key() -> bytes:
    env_key = os.environ.get("DASHBOARD_SECRET_KEY", "").strip()
    if env_key:
        return env_key.encode()
    return get_settings(["secret_key"])["secret_key"].encode()

def create_session_token(user_id: int, session_version: int) -> str:
    payload = base64.urlsafe_b64encode(
        json.dumps({"uid": user_id, "sv": session_version, "exp": int(time.time()) + SESSION_TTL}).encode()
    ).decode()
    sig = hmac.new(get_secret_key(), payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"

def get_current_user(request: Request) -> dict[str, Any] | None:
    token = request.cookies.get(COOKIE_NAME)
    if not token or "." not in token:
        return None
    payload_b64, sig = token.rsplit(".", 1)
    expected = hmac.new(get_secret_key(), payload_b64.encode(), hashlib.sha256).hexdigest()
    if not secrets.compare_digest(sig, expected):
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(payload_b64.encode()).decode())
    except Exception:
        return None
    if time.time() > data.get("exp", 0):
        return None
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM users WHERE id = ?", (data.get("uid"),)).fetchone()
    if not row or row["session_version"] != data.get("sv"):
        return None
    return dict(row)

def require_user(request: Request, allow_password_change: bool = False) -> dict[str, Any]:
    user = get_current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="Not authenticated")
    if user["must_change_password"] and not allow_password_change:
        raise HTTPException(status_code=403, detail="Password change required")
    return user

def require_super_admin(request: Request) -> dict[str, Any]:
    user = require_user(request)
    if user["role"] != "super_admin":
        raise HTTPException(status_code=403, detail="Super admin access required")
    return user

EXCEL_CARD_MODES = ("cards", "cards_split", "cards_split_right")

def normalize_excel_view_mode(raw: Any) -> str:
    val = str(raw or "").strip()
    return val if val in EXCEL_CARD_MODES else "table"

def count_sub_items(mode: str, content: Any) -> int:
    if mode in ("manual", "pdf"):
        return max(1, len(content)) if isinstance(content, list) else 1
    if mode == "excel":
        if not isinstance(content, dict):
            return 1
        if content.get("view_mode") in EXCEL_CARD_MODES:
            sheets = content.get("sheets", [])
            return max(1, len(sheets))
        rows = content.get("rows", [])
        if not rows and content.get("sheets"):
            rows = content["sheets"][0].get("rows", [])
        return max(1, math.ceil(len(rows) / EXCEL_ROWS_PER_PAGE))
    return 1

def load_media_library() -> list[dict[str, Any]]:
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT id, tag, image_url FROM media_library ORDER BY tag ASC").fetchall()
    return [dict(r) for r in rows]

def match_media_image(label: str, media_items: list[dict[str, Any]]) -> str:
    norm_label = re.sub(r"\s+", "", label.lower())
    ranked = sorted(
        media_items,
        key=lambda m: len(re.sub(r"\s+", "", m["tag"].lower())),
        reverse=True,
    )
    for m in ranked:
        norm_tag = re.sub(r"\s+", "", m["tag"].lower())
        if norm_tag and norm_tag in norm_label:
            return m["image_url"]
    return ""

def parse_cell_date(val: str) -> date | None:
    s = val.strip()
    if not s:
        return None
    s_date = s.split(" ")[0]
    for fmt in ("%d/%m/%Y", "%d-%m-%Y", "%Y-%m-%d", "%d/%m/%y", "%d-%m-%y"):
        try:
            return datetime.strptime(s_date, fmt).date()
        except ValueError:
            continue
    return None

def parse_colored_value(raw: str) -> tuple[str, str]:
    s = raw.strip()
    m = COLOR_TAG_RE.match(s)
    if not m:
        return s, ""
    color = m.group(1).strip().lower()
    text = m.group(2).strip()
    return (text or s), color

def is_date_or_day_header(header_lower: str) -> bool:
    return header_lower in ("date", "day", "weekday", "day of week") or header_lower.startswith("day ")

def build_excel_daily_cards(content: dict[str, Any], media_items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    today = datetime.now(IST).date()
    sheets = content.get("sheets", [])
    if not sheets and content.get("headers"):
        sheets = [{"name": "Schedule", "headers": content["headers"], "rows": content.get("rows", [])}]

    cards = []
    for sh in sheets:
        name = sh.get("name", "Schedule")
        orig_headers = [str(h).strip() for h in sh.get("headers", [])]
        headers = [h.lower() for h in orig_headers]
        rows = sh.get("rows", [])

        idx_date = next((i for i, h in enumerate(headers) if "date" in h), 0)

        matched_row = None
        for r in rows:
            if idx_date < len(r):
                d = parse_cell_date(str(r[idx_date]))
                if d == today:
                    matched_row = r
                    break

        image_url = match_media_image(name, media_items)
        if not matched_row:
            cards.append({
                "telescope": name,
                "image": image_url,
                "status": "no_duty",
                "fields": [],
            })
            continue

        fields: list[dict[str, str]] = []
        for i, orig_h in enumerate(orig_headers):
            h_low = headers[i]
            if i == idx_date or is_date_or_day_header(h_low):
                continue
            raw_val = str(matched_row[i]).strip() if i < len(matched_row) else ""
            if not raw_val:
                continue
            clean_val, color = parse_colored_value(raw_val)
            fields.append({
                "label": orig_h or f"Column {i + 1}",
                "value": clean_val,
                "color": color,
            })

        joined = " ".join(str(c) for c in matched_row).lower()
        if "maintenance" in joined:
            status = "maintenance"
            fields = [f for f in fields if f["value"].lower() != "maintenance"]
        elif not fields:
            status = "no_duty"
        else:
            status = "active"

        cards.append({
            "telescope": name,
            "image": image_url,
            "status": status,
            "fields": fields,
        })
    return cards

def load_all_whole_blocks() -> list[dict[str, Any]]:
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        wbs = conn.execute(
            "SELECT * FROM whole_blocks ORDER BY sort_order ASC, id ASC"
        ).fetchall()
        sbs = conn.execute(
            "SELECT * FROM sub_blocks ORDER BY whole_block_id ASC, position ASC"
        ).fetchall()
    by_wb: dict[int, list[dict[str, Any]]] = {}
    for sb in sbs:
        d = dict(sb)
        try:
            d["content"] = json.loads(d.pop("content_json") or "[]")
        except Exception:
            d["content"] = []
        by_wb.setdefault(d["whole_block_id"], []).append(d)
    result = []
    for wb in wbs:
        w = dict(wb)
        limit = 2 if w["layout"] == "split" else 1
        w["sub_blocks"] = by_wb.get(w["id"], [])[:limit]
        result.append(w)
    return result

def build_auth_headers(auth_type: str = "none", header_name: str = "", token: str = "") -> dict[str, str]:
    headers: dict[str, str] = {}
    if auth_type == "bearer" and token.strip():
        headers["Authorization"] = f"Bearer {token.strip()}"
    elif auth_type == "header" and header_name.strip() and token.strip():
        headers[header_name.strip()] = token.strip()
    return headers

def normalize_api_config(raw: Any) -> dict[str, Any]:
    cfg = raw if isinstance(raw, dict) else {}
    try:
        refresh_sec = max(1, min(3600, int(cfg.get("refresh_sec", 10))))
    except (TypeError, ValueError):
        refresh_sec = 10

    raw_hide = cfg.get("hide_fields", [])
    if isinstance(raw_hide, str):
        hide_fields = [x.strip() for x in raw_hide.split(",") if x.strip()][:50]
    elif isinstance(raw_hide, list):
        hide_fields = [str(x).strip() for x in raw_hide if str(x).strip()][:50]
    else:
        hide_fields = []

    raw_labels = cfg.get("label_map", {})
    label_map: dict[str, str] = {}
    if isinstance(raw_labels, dict):
        for k, v in raw_labels.items():
            ks, vs = str(k).strip()[:64], str(v).strip()[:64]
            if ks and vs:
                label_map[ks] = vs

    cam_norm = normalize_camera_config({
        "stream_type": cfg.get("camera_stream_type", "auto"),
        "refresh_sec": cfg.get("camera_refresh_sec", 2),
        "fit_mode": cfg.get("camera_fit_mode", "contain"),
    })
    row_pick = str(cfg.get("row_pick", "none")).strip().lower()
    if row_pick not in ("none", "match_now", "last", "first"):
        row_pick = "none"

    return {
        "refresh_sec": refresh_sec,
        "hide_fields": hide_fields,
        "label_map": label_map,
        "row_pick": row_pick,
        "bypass_proxy": bool(cfg.get("bypass_proxy", False)),
        "camera_url": str(cfg.get("camera_url", "")).strip()[:512],
        "camera_stream_type": cam_norm["stream_type"],
        "camera_refresh_sec": cam_norm["refresh_sec"],
        "camera_fit_mode": cam_norm["fit_mode"],
    }

def normalize_station_base_url(raw: str, default_port: int = 8000) -> str:
    s = str(raw or "").strip().rstrip("/")
    if not s or "<" in s:
        return ""
    if "://" not in s:
        s = f"http://{s}"
    p = urlparse(s)
    if not p.hostname:
        return ""
    scheme = p.scheme if p.scheme in ("http", "https") else "http"
    port = p.port or default_port
    host = f"[{p.hostname}]" if ":" in p.hostname else p.hostname
    return f"{scheme}://{host}:{port}"

def get_weather_station_host() -> str:
    raw = get_settings(["weather_station_host"]).get("weather_station_host", "").strip()
    return normalize_station_base_url(raw) or normalize_station_base_url(DEFAULT_WEATHER_STATION_HOST) or "http://weather-station.local:8000"

def resolve_url_placeholders(url: str) -> str:
    now_ist = datetime.now(IST)
    today_str = now_ist.strftime("%Y-%m-%d")
    yesterday_str = (now_ist - timedelta(days=1)).strftime("%Y-%m-%d")
    resolved = url.replace("{today}", today_str).replace("{yesterday}", yesterday_str)
    if "{weather_base}" in resolved or "{weather_host}" in resolved or "{weather_ip}" in resolved:
        w_base = get_weather_station_host()
        w_host = urlparse(w_base).hostname or "weather-station.local"
        resolved = (
            resolved.replace("{weather_base}", w_base)
            .replace("{weather_host}", w_host)
            .replace("{weather_ip}", w_host)
        )
    return resolved

def parse_record_timestamp_ist(rec: dict[str, Any]) -> datetime | None:
    raw = None
    for key in ("timestamp", "time", "datetime", "date_time", "created_at", "recorded_at"):
        if rec.get(key):
            raw = str(rec[key]).strip()
            break
    if not raw:
        for k, v in rec.items():
            if v and ("time" in str(k).lower() or "date" in str(k).lower()):
                raw = str(v).strip()
                break
    if not raw:
        return None

    iso_candidate = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        dt = datetime.fromisoformat(iso_candidate)
        return dt.astimezone(IST) if dt.tzinfo else dt.replace(tzinfo=IST)
    except ValueError:
        pass

    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%d-%m-%Y %H:%M:%S", "%d/%m/%Y %H:%M:%S", "%d-%m-%Y %H:%M", "%d/%m/%Y %H:%M"):
        try:
            return datetime.strptime(raw, fmt).replace(tzinfo=IST)
        except ValueError:
            continue

    for fmt in ("%H:%M:%S", "%H:%M"):
        try:
            t_only = datetime.strptime(raw, fmt).time()
            return datetime.combine(datetime.now(IST).date(), t_only, tzinfo=IST)
        except ValueError:
            continue
    return None

def extract_records_list(parsed: Any) -> list[dict[str, Any]]:
    if isinstance(parsed, list):
        return [r for r in parsed if isinstance(r, dict)]
    if isinstance(parsed, dict):
        for key in ("data", "rows", "records", "results", "items"):
            val = parsed.get(key)
            if isinstance(val, list):
                dicts = [r for r in val if isinstance(r, dict)]
                if dicts:
                    return dicts
    return []

def pick_row_from_payload(parsed: Any, row_pick: str) -> Any:
    if row_pick == "none":
        return parsed
    records = extract_records_list(parsed)
    if not records:
        return parsed
    if row_pick == "first":
        return records[0]
    if row_pick == "last":
        return records[-1]
    if row_pick == "match_now":
        cutoff = datetime.now(IST) + timedelta(seconds=30)
        best_dt: datetime | None = None
        best_rec: dict[str, Any] | None = None
        earliest_dt: datetime | None = None
        earliest_rec: dict[str, Any] | None = None
        for rec in records:
            dt = parse_record_timestamp_ist(rec)
            if dt is None:
                continue
            if earliest_dt is None or dt < earliest_dt:
                earliest_dt, earliest_rec = dt, rec
            if dt <= cutoff and (best_dt is None or dt >= best_dt):
                best_dt, best_rec = dt, rec
        if best_rec is not None:
            return best_rec
        if earliest_rec is not None:
            return earliest_rec
        return records[-1]
    return parsed

def resolve_camera_source(sb: dict[str, Any] | None) -> tuple[str, dict[str, str]]:
    if not sb:
        raise HTTPException(status_code=404, detail="Sub-block not found")
    if sb["mode"] in ("camera", "webpage"):
        url = resolve_url_placeholders(str(sb.get("api_url", "")).strip())
        headers = build_auth_headers(sb["api_auth_type"], sb["api_header_name"], sb["api_token"])
        return url, headers
    if sb["mode"] == "api" and isinstance(sb.get("content"), dict):
        url = resolve_url_placeholders(str(sb["content"].get("camera_url", "")).strip())
        if url:
            return url, {}
    raise HTTPException(status_code=404, detail="Camera or webpage sub-block not found")

def get_frozen_block_id() -> int | None:
    raw = get_settings(["frozen_block_id"]).get("frozen_block_id", "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        return None

def extract_youtube_target(raw_url: str) -> dict[str, str] | None:
    s = raw_url.strip()
    if not s:
        return None
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", s):
        return {"kind": "video", "id": s}
    p = urlparse(s)
    if p.scheme not in ("http", "https"):
        return None
    host = (p.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if host == "youtu.be":
        vid = p.path.strip("/").split("/")[0]
        return {"kind": "video", "id": vid} if re.fullmatch(r"[A-Za-z0-9_-]{11}", vid) else None
    if host in ("youtube.com", "m.youtube.com", "youtube-nocookie.com"):
        from urllib.parse import parse_qs
        qs = parse_qs(p.query)
        if "v" in qs and re.fullmatch(r"[A-Za-z0-9_-]{11}", qs["v"][0]):
            return {"kind": "video", "id": qs["v"][0]}
        parts = [x for x in p.path.split("/") if x]
        if len(parts) >= 2 and parts[0] in ("embed", "live", "shorts", "v"):
            if re.fullmatch(r"[A-Za-z0-9_-]{11}", parts[1]):
                return {"kind": "video", "id": parts[1]}
        if "list" in qs and re.fullmatch(r"[A-Za-z0-9_-]{10,64}", qs["list"][0]):
            return {"kind": "playlist", "id": qs["list"][0]}
    return None

def _clamp_volume(raw_val: Any, default: int = 50) -> int:
    try:
        return max(0, min(100, int(raw_val)))
    except (TypeError, ValueError):
        return default

def normalize_youtube_config(raw: Any, url: str = "") -> dict[str, Any]:
    cfg = raw if isinstance(raw, dict) else {}
    target = extract_youtube_target(url)
    return {
        "audio_enabled": bool(cfg.get("audio_enabled", True)),
        "keep_playing": bool(cfg.get("keep_playing", True)),
        "volume": _clamp_volume(cfg.get("volume", 50), 50),
        "embed_kind": target["kind"] if target else "",
        "embed_id": target["id"] if target else "",
    }

def normalize_video_config(raw: Any, url: str = "", existing: Any = None) -> dict[str, Any]:
    cfg = raw if isinstance(raw, dict) else {}
    prev = existing if isinstance(existing, dict) else {}
    fit_mode = "cover" if cfg.get("fit_mode") == "cover" else "contain"
    loop = cfg.get("loop", True) is not False
    audio_enabled = bool(cfg.get("audio_enabled", True))
    keep_playing = bool(cfg.get("keep_playing", True))
    volume = _clamp_volume(cfg.get("volume", prev.get("volume", 50)), 50)

    clean_url = url.strip()
    yt = extract_youtube_target(clean_url) if clean_url else None
    if yt:
        return {
            "source_type": "youtube",
            "embed_kind": yt["kind"],
            "embed_id": yt["id"],
            "file_url": "",
            "audio_enabled": audio_enabled,
            "keep_playing": keep_playing,
            "volume": volume,
            "loop": loop,
            "fit_mode": fit_mode,
        }
    if clean_url:
        return {
            "source_type": "url",
            "embed_kind": "",
            "embed_id": "",
            "file_url": "",
            "audio_enabled": audio_enabled,
            "keep_playing": False,
            "volume": volume,
            "loop": loop,
            "fit_mode": fit_mode,
        }
    file_url = str(cfg.get("file_url") or prev.get("file_url") or "").strip()[:256]
    return {
        "source_type": "upload",
        "embed_kind": "",
        "embed_id": "",
        "file_url": file_url,
        "audio_enabled": audio_enabled,
        "keep_playing": False,
        "volume": volume,
        "loop": loop,
        "fit_mode": fit_mode,
    }

def normalize_webpage_config(raw: Any) -> dict[str, Any]:
    cfg = raw if isinstance(raw, dict) else {}
    try:
        refresh_sec = max(0, min(3600, int(cfg.get("refresh_sec", 0))))
    except (TypeError, ValueError):
        refresh_sec = 0
    return {
        "proxy_mode": bool(cfg.get("proxy_mode", False)),
        "refresh_sec": refresh_sec,
    }

def normalize_camera_config(raw: Any) -> dict[str, Any]:
    cfg = raw if isinstance(raw, dict) else {}
    stream_type = str(cfg.get("stream_type", "auto")).strip().lower()
    if stream_type not in ("auto", "mjpeg", "snapshot", "webpage"):
        stream_type = "auto"
    try:
        refresh_sec = max(1, min(300, int(cfg.get("refresh_sec", 2))))
    except (TypeError, ValueError):
        refresh_sec = 2
    fit_mode = "cover" if cfg.get("fit_mode") == "cover" else "contain"
    return {
        "stream_type": stream_type,
        "refresh_sec": refresh_sec,
        "fit_mode": fit_mode,
    }

def is_intranet_url(url: str) -> bool:
    host = (urlparse(url.strip()).hostname or "").strip().lower()
    if not host:
        return False
    if host == "localhost" or host.endswith((".local", ".lan", ".internal")) or "." not in host:
        return True
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_private or ip.is_loopback or ip.is_link_local
    except ValueError:
        return False

def classify_camera_content_type(content_type: str) -> str:
    ct = (content_type or "").split(";")[0].strip().lower()
    if "multipart/x-mixed-replace" in ct or "x-motion-jpeg" in ct:
        return "mjpeg"
    if ct.startswith("image/"):
        return "snapshot"
    if ct == "application/json":
        return "json_image"
    if ct.startswith("video/"):
        return "video"
    if "text/html" in ct:
        return "webpage"
    return "unknown"

def extract_json_image_payload(payload: Any) -> tuple[bytes, str] | str | None:
    if not isinstance(payload, dict):
        return None
    for key in ("image", "frame", "snapshot", "data", "img", "url", "image_url", "path", "src", "file", "filename", "name"):
        val = payload.get(key)
        if not isinstance(val, str) or not val.strip():
            continue
        s = val.strip()
        if s.startswith("data:image/") and "," in s:
            header, b64 = s.split(",", 1)
            mime = header.split(";")[0].replace("data:", "", 1) or "image/jpeg"
            try:
                return base64.b64decode(b64), mime
            except Exception:
                return None
        if validate_url(s) or s.startswith("/"):
            return s
        try:
            decoded = base64.b64decode(s, validate=True)
            if decoded.startswith(b"\xff\xd8\xff"):
                return decoded, "image/jpeg"
            if decoded.startswith(b"\x89PNG"):
                return decoded, "image/png"
        except Exception:
            pass
        if any(s.lower().endswith(ext) for ext in IMAGE_EXTS):
            return s
    return None

def rewrite_camera_html(html_text: str, sub_id: int, route_prefix: str = "camera") -> str:
    root_prefix = f"/api/{route_prefix}/{sub_id}/root/"
    rewritten = re.sub(
        r"""(\b(?:src|href|action)\s*=\s*["'])/(?!/)""",
        rf"\1{root_prefix}",
        html_text,
        flags=re.IGNORECASE,
    )
    shim = (
        "<script>(function(){"
        f"var R='{root_prefix}';"
        f"var A='/api/{route_prefix}/';"
        "function rw(u){"
        "if(typeof u==='string'&&u.startsWith('/')&&!u.startsWith('//')&&!u.startsWith(A))return R+u.slice(1);"
        "return u;}"
        "var of=window.fetch;"
        "if(of){window.fetch=function(i,n){"
        "if(typeof i==='string')i=rw(i);"
        "else if(i&&typeof Request!=='undefined'&&i instanceof Request){var nu=rw(i.url);if(nu!==i.url)i=new Request(nu,i);}"
        "return of.call(this,i,n);};}"
        "if(window.XMLHttpRequest){var xo=XMLHttpRequest.prototype.open;"
        "XMLHttpRequest.prototype.open=function(m,u){"
        "var a=Array.prototype.slice.call(arguments);a[1]=rw(u);return xo.apply(this,a);};}"
        "if(window.EventSource){var OE=window.EventSource;"
        "window.EventSource=function(u,c){return new OE(rw(u),c);};}"
        "})();</script>"
    )
    m = re.search(r"<head[^>]*>", rewritten, flags=re.IGNORECASE)
    if m:
        return rewritten[: m.end()] + shim + rewritten[m.end() :]
    return shim + rewritten

def rewrite_card_asset_url(sub_id: int, base_api_url: str, raw_asset_url: Any) -> str:
    if not isinstance(raw_asset_url, str) or not raw_asset_url.strip():
        return ""
    s = raw_asset_url.strip()
    if s.startswith("data:image/"):
        return s
    abs_url = urljoin(base_api_url.strip(), s)
    if not validate_url(abs_url):
        return ""
    base_p = urlparse(base_api_url.strip())
    asset_p = urlparse(abs_url)
    if (asset_p.scheme, asset_p.netloc) == (base_p.scheme, base_p.netloc):
        return f"/api/sub-blocks/{sub_id}/asset?url={quote(abs_url, safe='')}"
    return abs_url

def rewrite_news_card_assets(sub_id: int, base_api_url: str, data: Any) -> Any:
    if not isinstance(data, dict) or data.get("type") != "news_cards" or not isinstance(data.get("items"), list):
        return data
    updated_items = []
    for item in data["items"]:
        if not isinstance(item, dict):
            continue
        copy_item = dict(item)
        raw_imgs = copy_item.get("images")
        if isinstance(raw_imgs, list):
            copy_item["images"] = [
                u for u in (rewrite_card_asset_url(sub_id, base_api_url, x) for x in raw_imgs) if u
            ]
        elif isinstance(copy_item.get("image"), str) and copy_item["image"].strip():
            single = rewrite_card_asset_url(sub_id, base_api_url, copy_item["image"])
            copy_item["images"] = [single] if single else []
        if copy_item.get("qr_url"):
            copy_item["qr_url"] = rewrite_card_asset_url(sub_id, base_api_url, copy_item["qr_url"])
        updated_items.append(copy_item)
    return {**data, "items": updated_items}

def load_sub_block_by_id(sub_id: int) -> dict[str, Any] | None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM sub_blocks WHERE id = ?", (sub_id,)).fetchone()
    if not row:
        return None
    d = dict(row)
    try:
        d["content"] = json.loads(d.pop("content_json") or "[]")
    except Exception:
        d["content"] = []
    return d

async def fetch_json_url(
    client: httpx.AsyncClient,
    url: str,
    auth_type: str = "none",
    header_name: str = "",
    token: str = "",
    row_pick: str = "none",
) -> tuple[bool, Any]:
    resolved_url = resolve_url_placeholders(url.strip())
    if not validate_url(resolved_url):
        return False, "Invalid API URL"
    headers = build_auth_headers(auth_type, header_name, token)
    try:
        async with client.stream("GET", resolved_url, headers=headers, timeout=8.0, follow_redirects=True) as resp:
            resp.raise_for_status()
            ct = resp.headers.get("content-type", "").lower()
            chunks = []
            total = 0
            async for chunk in resp.aiter_bytes():
                total += len(chunk)
                if total > MAX_API_BYTES:
                    return False, "Response too large"
                chunks.append(chunk)
            text = b"".join(chunks).decode("utf-8", errors="replace").lstrip("\ufeff")
            try:
                parsed: Any = json.loads(text)
            except json.JSONDecodeError:
                if "csv" in ct or "," in text.splitlines()[0] if text.splitlines() else False:
                    parsed = [
                        {str(k).strip(): (v.strip() if isinstance(v, str) else v) for k, v in row.items() if k is not None}
                        for row in csv.DictReader(io.StringIO(text))
                    ]
                    if not parsed:
                        return False, "Empty CSV response"
                else:
                    return False, "Invalid JSON/CSV response"
            return True, pick_row_from_payload(parsed, row_pick)
    except httpx.TimeoutException:
        return False, "Request timed out"
    except Exception as exc:
        return False, f"Source unreachable ({type(exc).__name__})"

@app.get("/")
async def display_page():
    return FileResponse(STATIC_DIR / "display.html")

@app.get("/api/logo")
async def get_logo():
    for candidate in LOGO_CANDIDATES:
        if candidate.is_file():
            return FileResponse(candidate, media_type="image/png")
    raise HTTPException(status_code=404, detail="Logo not found")

@app.get("/login")
async def login_page(request: Request):
    user = get_current_user(request)
    if user:
        return RedirectResponse(
            url="/change-password" if user["must_change_password"] else "/admin",
            status_code=303,
        )
    return FileResponse(STATIC_DIR / "login.html")

@app.post("/login")
async def login_submit(request: Request, username: str = Form(...), password: str = Form(...)):
    client_ip = request.client.host if request.client else "unknown"
    if is_rate_limited(client_ip):
        return RedirectResponse(url="/login?error=locked", status_code=303)
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        user = conn.execute("SELECT * FROM users WHERE username = ?", (username.strip(),)).fetchone()
    if not user or not verify_password(password, user["password_hash"]):
        record_login_failure(client_ip)
        return RedirectResponse(url="/login?error=1", status_code=303)
    clear_login_failures(client_ip)
    target = "/change-password" if user["must_change_password"] else "/admin"
    resp = RedirectResponse(url=target, status_code=303)
    resp.set_cookie(
        key=COOKIE_NAME,
        value=create_session_token(user["id"], user["session_version"]),
        httponly=True,
        samesite="strict",
        secure=request.url.scheme == "https",
        max_age=SESSION_TTL,
    )
    return resp

@app.post("/logout")
async def logout():
    resp = RedirectResponse(url="/login", status_code=303)
    resp.delete_cookie(COOKIE_NAME)
    return resp

@app.get("/change-password")
async def change_password_page(request: Request):
    if not get_current_user(request):
        return RedirectResponse(url="/login", status_code=303)
    return FileResponse(STATIC_DIR / "change_password.html")

@app.post("/change-password")
async def change_password_submit(
    request: Request,
    current_password: str = Form(...),
    new_password: str = Form(...),
    confirm_password: str = Form(...),
):
    user = require_user(request, allow_password_change=True)
    if not verify_password(current_password, user["password_hash"]):
        return RedirectResponse(url="/change-password?error=wrong", status_code=303)
    if len(new_password) < 8 or new_password != confirm_password:
        return RedirectResponse(url="/change-password?error=invalid", status_code=303)
    new_version = user["session_version"] + 1
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "UPDATE users SET password_hash = ?, must_change_password = 0, session_version = ? WHERE id = ?",
            (hash_password(new_password), new_version, user["id"]),
        )
    resp = RedirectResponse(url="/admin?saved=password", status_code=303)
    resp.set_cookie(
        key=COOKIE_NAME,
        value=create_session_token(user["id"], new_version),
        httponly=True,
        samesite="strict",
        secure=request.url.scheme == "https",
        max_age=SESSION_TTL,
    )
    return resp

@app.get("/admin")
async def admin_page(request: Request):
    user = get_current_user(request)
    if not user:
        return RedirectResponse(url="/login", status_code=303)
    if user["must_change_password"]:
        return RedirectResponse(url="/change-password", status_code=303)
    return FileResponse(STATIC_DIR / "admin.html")

@app.get("/admin/blocks")
async def blocks_page(request: Request):
    user = get_current_user(request)
    if not user:
        return RedirectResponse(url="/login", status_code=303)
    if user["must_change_password"]:
        return RedirectResponse(url="/change-password", status_code=303)
    return FileResponse(STATIC_DIR / "blocks.html")

@app.get("/api/events")
async def api_events(request: Request):
    if len(subscribers) >= MAX_SSE_CLIENTS:
        raise HTTPException(status_code=503, detail="Too many active display connections")
    queue: asyncio.Queue = asyncio.Queue(maxsize=10)
    subscribers.add(queue)

    async def event_stream():
        try:
            while True:
                if await request.is_disconnected():
                    break
                try:
                    msg = await asyncio.wait_for(queue.get(), timeout=20.0)
                    yield f"data: {msg}\n\n"
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
        finally:
            subscribers.discard(queue)

    return StreamingResponse(event_stream(), media_type="text/event-stream")

async def build_feed_data() -> dict[str, Any]:
    whole_blocks = load_all_whole_blocks()
    media_items = load_media_library()
    ann = get_settings(["bottom_mode", "bottom_url", "bottom_manual_text"])

    async with httpx.AsyncClient() as proxy_client, httpx.AsyncClient(trust_env=False) as direct_client:
        api_tasks = []
        api_refs = []
        for wb in whole_blocks:
            for sb in wb["sub_blocks"]:
                if sb["mode"] == "api":
                    api_cfg = sb["content"] if isinstance(sb["content"], dict) else {}
                    resolved_url = resolve_url_placeholders(sb["api_url"])
                    use_direct = bool(api_cfg.get("bypass_proxy")) or is_intranet_url(resolved_url)
                    client_to_use = direct_client if use_direct else proxy_client
                    api_refs.append(sb)
                    api_tasks.append(
                        fetch_json_url(
                            client_to_use,
                            sb["api_url"],
                            sb["api_auth_type"],
                            sb["api_header_name"],
                            sb["api_token"],
                            row_pick=api_cfg.get("row_pick", "none"),
                        )
                    )
                elif sb["mode"] == "excel" and isinstance(sb["content"], dict):
                    if sb["content"].get("view_mode") in EXCEL_CARD_MODES:
                        sb["daily_cards"] = build_excel_daily_cards(sb["content"], media_items)

        if ann.get("bottom_mode") == "api":
            ann_url = resolve_url_placeholders(ann.get("bottom_url", ""))
            bottom_client = direct_client if is_intranet_url(ann_url) else proxy_client
            bottom_task = fetch_json_url(bottom_client, ann.get("bottom_url", ""))
        else:
            bottom_task = asyncio.sleep(
                0, result=(True, {"message": ann.get("bottom_manual_text", "").strip() or "No announcements"})
            )

        results = await asyncio.gather(*api_tasks, bottom_task)
        b_ok, b_data = results[-1]
        for sb, (ok, data) in zip(api_refs, results[:-1]):
            sb["api_ok"] = ok
            resolved_base = resolve_url_placeholders(sb["api_url"])
            sb["api_data"] = rewrite_news_card_assets(sb["id"], resolved_base, data) if ok else None
            sb["api_error"] = None if ok else data

    for wb in whole_blocks:
        for sb in wb["sub_blocks"]:
            if sb.get("mode") in ("webpage", "video") and sb.get("api_url"):
                sb["resolved_url"] = resolve_url_placeholders(sb["api_url"])
            sb.pop("api_token", None)
            sb.pop("api_header_name", None)
            sb.pop("api_auth_type", None)

    return {
        "whole_blocks": whole_blocks,
        "bottom": {"ok": b_ok, "data": b_data if b_ok else None, "error": None if b_ok else b_data},
        "appearance": get_display_appearance(),
        "frozen_block_id": get_frozen_block_id(),
    }

def hash_api_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()

def extract_request_api_token(request: Request, query_token: str = "") -> str:
    auth = request.headers.get("authorization", "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    header_key = request.headers.get("x-api-key", "").strip()
    if header_key:
        return header_key
    return query_token.strip()

def require_api_client(request: Request, token: str = "") -> dict[str, Any]:
    raw_token = extract_request_api_token(request, token)
    if raw_token:
        tok_hash = hash_api_token(raw_token)
        with sqlite3.connect(DB_PATH) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT id, name, token_prefix, created_at FROM api_tokens WHERE token_hash = ? AND active = 1",
                (tok_hash,),
            ).fetchone()
            if row:
                now_str = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")
                conn.execute("UPDATE api_tokens SET last_used_at = ? WHERE id = ?", (now_str, row["id"]))
                return {"id": row["id"], "name": row["name"], "auth_type": "token"}
        raise HTTPException(status_code=401, detail="Invalid or revoked API token")
    session_user = get_current_user(request)
    if session_user and not session_user.get("must_change_password"):
        return {"id": session_user["id"], "name": session_user["username"], "auth_type": "session"}
    raise HTTPException(status_code=401, detail="API token required")

def _select_whole_block(blocks: list[dict[str, Any]], block_id: int | None, block_name: str | None) -> dict[str, Any] | None:
    if block_id is not None:
        for wb in blocks:
            if wb["id"] == block_id:
                return wb
        return None
    if block_name is not None:
        needle = block_name.strip().lower()
        if not needle:
            return None
        for wb in blocks:
            if str(wb.get("name", "")).strip().lower() == needle:
                return wb
        matches = [wb for wb in blocks if needle in str(wb.get("name", "")).strip().lower()]
        if len(matches) == 1:
            return matches[0]
        return None
    return None

@app.get("/api/feed")
async def api_feed():
    return await build_feed_data()

@app.get("/api/v1/dashboard")
async def api_v1_dashboard(
    request: Request,
    block_id: int | None = None,
    block: str | None = None,
    sub_id: int | None = None,
    position: int | None = None,
    summary: bool = False,
    format: str = "json",
    token: str = "",
):
    client = require_api_client(request, token)
    if format.strip().lower() == "html":
        if block_id is not None or (block is not None and block.strip()) or sub_id is not None:
            raw_blocks = load_all_whole_blocks()
            if block_id is not None or (block is not None and block.strip()):
                wb_hit = _select_whole_block(raw_blocks, block_id, block)
                if not wb_hit:
                    raise HTTPException(status_code=404, detail="Block not found")
                if sub_id is not None and not any(sb["id"] == sub_id for sb in wb_hit["sub_blocks"]):
                    raise HTTPException(status_code=404, detail="Sub-block not found")
                if position is not None and not any(sb["position"] == position for sb in wb_hit["sub_blocks"]):
                    raise HTTPException(status_code=404, detail="Sub-block position not found")
            elif sub_id is not None:
                if not any(sb["id"] == sub_id for wb in raw_blocks for sb in wb["sub_blocks"]):
                    raise HTTPException(status_code=404, detail="Sub-block not found")
        return FileResponse(STATIC_DIR / "display.html")

    now_ist = datetime.now(IST).isoformat(timespec="seconds")
    if summary:
        raw_blocks = load_all_whole_blocks()
        if block_id is not None or (block is not None and block.strip()):
            wb_hit = _select_whole_block(raw_blocks, block_id, block)
            if not wb_hit:
                raise HTTPException(status_code=404, detail="Block not found")
            target_blocks = [wb_hit]
        else:
            target_blocks = raw_blocks
        compact = [
            {
                "id": wb["id"],
                "name": wb["name"],
                "layout": wb["layout"],
                "duration_sec": wb["duration_sec"],
                "sub_blocks": [
                    {
                        "id": sb["id"],
                        "position": sb["position"],
                        "title": sb["title"],
                        "mode": sb["mode"],
                        "item_sec": sb["item_sec"],
                    }
                    for sb in wb["sub_blocks"]
                ],
            }
            for wb in target_blocks
        ]
        if block_id is not None or (block is not None and block.strip()):
            return {"generated_at": now_ist, "client": client["name"], "block": compact[0]}
        return {"generated_at": now_ist, "client": client["name"], "blocks": compact}

    feed = await build_feed_data()
    blocks = feed["whole_blocks"]

    if block_id is not None or (block is not None and block.strip()):
        wb = _select_whole_block(blocks, block_id, block)
        if not wb:
            raise HTTPException(status_code=404, detail="Block not found")
        if sub_id is not None or position is not None:
            sub = next(
                (
                    sb
                    for sb in wb["sub_blocks"]
                    if (sub_id is not None and sb["id"] == sub_id)
                    or (position is not None and sb["position"] == position)
                ),
                None,
            )
            if not sub:
                raise HTTPException(status_code=404, detail="Sub-block not found")
            return {
                "generated_at": now_ist,
                "client": client["name"],
                "appearance": feed["appearance"],
                "bottom": feed["bottom"],
                "block": {"id": wb["id"], "name": wb["name"], "layout": wb["layout"], "duration_sec": wb["duration_sec"]},
                "sub_block": sub,
            }
        return {
            "generated_at": now_ist,
            "client": client["name"],
            "appearance": feed["appearance"],
            "bottom": feed["bottom"],
            "frozen_block_id": feed["frozen_block_id"],
            "block": wb,
        }

    if sub_id is not None:
        for wb in blocks:
            for sb in wb["sub_blocks"]:
                if sb["id"] == sub_id:
                    return {
                        "generated_at": now_ist,
                        "client": client["name"],
                        "appearance": feed["appearance"],
                        "bottom": feed["bottom"],
                        "block": {"id": wb["id"], "name": wb["name"], "layout": wb["layout"], "duration_sec": wb["duration_sec"]},
                        "sub_block": sb,
                    }
        raise HTTPException(status_code=404, detail="Sub-block not found")

    if position is not None:
        raise HTTPException(status_code=400, detail="Specify block_id or block name when filtering by position")

    return {
        "generated_at": now_ist,
        "client": client["name"],
        "appearance": feed["appearance"],
        "bottom": feed["bottom"],
        "frozen_block_id": feed["frozen_block_id"],
        "blocks": blocks,
    }

@app.get("/api/sub-blocks/{sub_id}/data")
async def api_sub_block_data(sub_id: int):
    sb = load_sub_block_by_id(sub_id)
    if not sb or sb["mode"] != "api":
        raise HTTPException(status_code=404, detail="API sub-block not found")
    api_cfg = sb["content"] if isinstance(sb["content"], dict) else {}
    resolved_url = resolve_url_placeholders(sb["api_url"])
    trust_env = not (bool(api_cfg.get("bypass_proxy", False)) or is_intranet_url(resolved_url))
    async with httpx.AsyncClient(trust_env=trust_env) as client:
        ok, data = await fetch_json_url(
            client,
            sb["api_url"],
            sb["api_auth_type"],
            sb["api_header_name"],
            sb["api_token"],
            row_pick=api_cfg.get("row_pick", "none"),
        )
    safe_data = rewrite_news_card_assets(sb["id"], resolved_url, data) if ok else None
    return {"ok": ok, "data": safe_data, "error": None if ok else data}

@app.get("/api/sub-blocks/{sub_id}/asset")
async def api_sub_block_asset(sub_id: int, url: str):
    sb = load_sub_block_by_id(sub_id)
    if not sb or sb["mode"] != "api":
        raise HTTPException(status_code=404, detail="API sub-block not found")
    resolved_api = resolve_url_placeholders(sb["api_url"])
    if not validate_url(url) or not validate_url(resolved_api):
        raise HTTPException(status_code=400, detail="Invalid asset URL")
    base_p = urlparse(resolved_api.strip())
    asset_p = urlparse(url.strip())
    if (asset_p.scheme, asset_p.netloc) != (base_p.scheme, base_p.netloc):
        raise HTTPException(status_code=403, detail="Asset origin mismatch")

    api_cfg = sb["content"] if isinstance(sb["content"], dict) else {}
    trust_env = not (bool(api_cfg.get("bypass_proxy", False)) or is_intranet_url(url))
    headers = build_auth_headers(sb["api_auth_type"], sb["api_header_name"], sb["api_token"])
    try:
        async with httpx.AsyncClient(trust_env=trust_env, follow_redirects=True) as client:
            async with client.stream("GET", url.strip(), headers=headers, timeout=5.0) as resp:
                resp.raise_for_status()
                ct = resp.headers.get("content-type", "").split(";")[0].strip().lower()
                if not ct.startswith("image/"):
                    raise HTTPException(status_code=415, detail="Asset is not an image")
                chunks = []
                total = 0
                async for chunk in resp.aiter_bytes():
                    total += len(chunk)
                    if total > MAX_UPLOAD_BYTES:
                        raise HTTPException(status_code=502, detail="Asset too large")
                    chunks.append(chunk)
                return Response(content=b"".join(chunks), media_type=ct, headers={"Cache-Control": "max-age=300"})
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Asset unreachable ({type(exc).__name__})")

@app.get("/api/camera/{sub_id}/probe")
async def api_camera_probe(sub_id: int):
    sb = load_sub_block_by_id(sub_id)
    cam_url, headers = resolve_camera_source(sb)
    if not validate_url(cam_url):
        return {"ok": False, "error": "Invalid Camera URL"}

    trust_env = not is_intranet_url(cam_url)
    try:
        async with httpx.AsyncClient(trust_env=trust_env) as client:
            async with client.stream(
                "GET", cam_url, headers=headers, timeout=4.0, follow_redirects=True
            ) as resp:
                resp.raise_for_status()
                ct = resp.headers.get("content-type", "")
                kind = classify_camera_content_type(ct)
                return {"ok": True, "kind": kind, "content_type": ct}
    except httpx.TimeoutException:
        return {"ok": False, "error": "Camera timed out"}
    except Exception as exc:
        return {"ok": False, "error": f"Camera unreachable ({type(exc).__name__})"}

async def _proxy_camera_webpage_request(
    request: Request, sub_id: int, target_url: str, route_prefix: str = "camera"
) -> Response:
    sb = load_sub_block_by_id(sub_id)
    cam_url, auth_headers = resolve_camera_source(sb)
    if not validate_url(cam_url) or not validate_url(target_url):
        raise HTTPException(status_code=400, detail="Invalid Page URL")

    cam_p = urlparse(cam_url)
    tgt_p = urlparse(target_url)
    if (tgt_p.scheme, tgt_p.netloc) != (cam_p.scheme, cam_p.netloc):
        raise HTTPException(status_code=403, detail="Origin mismatch")

    fwd_headers = dict(auth_headers)
    for h_name in ("content-type", "accept"):
        if request.headers.get(h_name):
            fwd_headers[h_name] = request.headers[h_name]
    req_body = await request.body()

    trust_env = not is_intranet_url(target_url)
    try:
        async with httpx.AsyncClient(trust_env=trust_env, follow_redirects=True) as client:
            resp = await client.request(
                request.method,
                target_url,
                headers=fwd_headers,
                content=req_body if req_body else None,
                timeout=10.0,
            )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Page unreachable ({type(exc).__name__})")

    ct = resp.headers.get("content-type", "application/octet-stream")
    out_headers: dict[str, str] = {"Cache-Control": "no-store"}
    for passthrough in ("link", "access-control-allow-origin", "access-control-allow-methods", "access-control-allow-headers"):
        if resp.headers.get(passthrough):
            out_headers[passthrough] = resp.headers[passthrough]

    loc = resp.headers.get("location")
    if loc:
        if loc.startswith("/") and not loc.startswith("//"):
            out_headers["location"] = f"/api/{route_prefix}/{sub_id}/root/{loc.lstrip('/')}"
        else:
            lp = urlparse(loc)
            if (lp.scheme, lp.netloc) == (cam_p.scheme, cam_p.netloc):
                out_headers["location"] = f"/api/{route_prefix}/{sub_id}/root/{lp.path.lstrip('/')}" + (f"?{lp.query}" if lp.query else "")
            else:
                out_headers["location"] = loc

    if "text/html" in ct.lower():
        html_out = rewrite_camera_html(resp.text, sub_id, route_prefix=route_prefix)
        return Response(content=html_out, status_code=resp.status_code, media_type="text/html; charset=utf-8", headers=out_headers)

    return Response(content=resp.content, status_code=resp.status_code, media_type=ct.split(";")[0].strip(), headers=out_headers)

async def _handle_page_proxy(request: Request, sub_id: int, subpath: str, route_prefix: str) -> Response:
    sb = load_sub_block_by_id(sub_id)
    cam_url, _ = resolve_camera_source(sb)
    if not validate_url(cam_url):
        raise HTTPException(status_code=400, detail="Invalid URL")
    base_dir = cam_url if (not subpath or cam_url.endswith("/")) else f"{cam_url}/"
    target = urljoin(base_dir, subpath) if subpath else cam_url
    if request.url.query:
        sep = "&" if "?" in target else "?"
        target = f"{target}{sep}{request.url.query}"
    return await _proxy_camera_webpage_request(request, sub_id, target, route_prefix=route_prefix)

async def _handle_root_proxy(request: Request, sub_id: int, subpath: str, route_prefix: str) -> Response:
    sb = load_sub_block_by_id(sub_id)
    cam_url, _ = resolve_camera_source(sb)
    if not validate_url(cam_url):
        raise HTTPException(status_code=400, detail="Invalid URL")
    p = urlparse(cam_url)
    origin = f"{p.scheme}://{p.netloc}/"
    target = urljoin(origin, subpath.lstrip("/"))
    if request.url.query:
        target = f"{target}?{request.url.query}"
    return await _proxy_camera_webpage_request(request, sub_id, target, route_prefix=route_prefix)

@app.api_route("/api/camera/{sub_id}/page", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"])
@app.api_route("/api/camera/{sub_id}/page/{subpath:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"])
async def api_camera_page_proxy(request: Request, sub_id: int, subpath: str = ""):
    return await _handle_page_proxy(request, sub_id, subpath, "camera")

@app.api_route("/api/camera/{sub_id}/root/{subpath:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"])
async def api_camera_root_proxy(request: Request, sub_id: int, subpath: str = ""):
    return await _handle_root_proxy(request, sub_id, subpath, "camera")

@app.api_route("/api/webpage/{sub_id}/page", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"])
@app.api_route("/api/webpage/{sub_id}/page/{subpath:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"])
async def api_webpage_page_proxy(request: Request, sub_id: int, subpath: str = ""):
    return await _handle_page_proxy(request, sub_id, subpath, "webpage")

@app.api_route("/api/webpage/{sub_id}/root/{subpath:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"])
async def api_webpage_root_proxy(request: Request, sub_id: int, subpath: str = ""):
    return await _handle_root_proxy(request, sub_id, subpath, "webpage")

@app.get("/api/camera/{sub_id}")
async def api_camera_proxy(request: Request, sub_id: int):
    sb = load_sub_block_by_id(sub_id)
    cam_url, headers = resolve_camera_source(sb)
    if not validate_url(cam_url):
        raise HTTPException(status_code=400, detail="Invalid Camera URL")

    trust_env = not is_intranet_url(cam_url)
    client = httpx.AsyncClient(trust_env=trust_env, follow_redirects=True)
    stream_cm = None
    try:
        stream_cm = client.stream("GET", cam_url, headers=headers, timeout=httpx.Timeout(10.0, read=None))
        resp = await stream_cm.__aenter__()
        resp.raise_for_status()
    except Exception as exc:
        if stream_cm is not None:
            await stream_cm.__aexit__(None, None, None)
        await client.aclose()
        raise HTTPException(status_code=502, detail=f"Camera unreachable ({type(exc).__name__})")

    ct = resp.headers.get("content-type", "application/octet-stream")
    kind = classify_camera_content_type(ct)

    if kind in ("mjpeg", "video"):
        async def stream_bytes():
            try:
                async for chunk in resp.aiter_bytes(chunk_size=16384):
                    if await request.is_disconnected():
                        break
                    if chunk:
                        yield chunk
            finally:
                await stream_cm.__aexit__(None, None, None)
                await client.aclose()

        return StreamingResponse(
            stream_bytes(),
            media_type=ct,
            headers={"Cache-Control": "no-store"},
        )

    try:
        chunks = []
        total = 0
        limit = MAX_API_BYTES if kind == "json_image" else MAX_UPLOAD_BYTES
        async for chunk in resp.aiter_bytes():
            total += len(chunk)
            if total > limit:
                raise HTTPException(status_code=502, detail="Camera response too large")
            chunks.append(chunk)
        body = b"".join(chunks)
    finally:
        await stream_cm.__aexit__(None, None, None)
        await client.aclose()

    if kind == "snapshot":
        return Response(content=body, media_type=ct.split(";")[0].strip(), headers={"Cache-Control": "no-store"})

    if kind == "json_image":
        try:
            parsed = json.loads(body.decode())
            extracted = extract_json_image_payload(parsed)
        except Exception:
            extracted = None
        if isinstance(extracted, tuple):
            img_bytes, mime = extracted
            return Response(content=img_bytes, media_type=mime, headers={"Cache-Control": "no-store"})
        if isinstance(extracted, str):
            cp = urlparse(cam_url)
            origin = f"{cp.scheme}://{cp.netloc}/"
            candidates = (
                [extracted] if validate_url(extracted)
                else [urljoin(origin, extracted.lstrip("/"))] if extracted.startswith("/")
                else [
                    urljoin(origin, tpl.format(filename=extracted.lstrip("/")).lstrip("/"))
                    for tpl in ("/api/sky/{filename}", "/sky/{filename}", "/static/sky/{filename}", "/static/{filename}", "/{filename}")
                ]
            )
            async with httpx.AsyncClient(trust_env=trust_env, follow_redirects=True) as img_client:
                for cand in candidates:
                    try:
                        img_resp = await img_client.get(cand, headers=headers, timeout=5.0)
                        img_ct = img_resp.headers.get("content-type", "").split(";")[0].strip().lower()
                        if img_resp.status_code == 200 and img_ct.startswith("image/"):
                            return Response(content=img_resp.content, media_type=img_ct, headers={"Cache-Control": "no-store"})
                    except Exception:
                        continue
            raise HTTPException(status_code=502, detail="Snapshot URL unreachable")
        raise HTTPException(status_code=502, detail="JSON camera endpoint did not contain an image")

    raise HTTPException(status_code=415, detail=f"Unsupported camera content type: {ct}")

@app.get("/api/me")
async def api_me(request: Request):
    user = require_user(request)
    return {"id": user["id"], "username": user["username"], "role": user["role"]}

@app.get("/api/appearance")
async def api_get_appearance(request: Request):
    require_user(request)
    return get_display_appearance()

@app.post("/api/appearance")
async def api_save_appearance(request: Request, payload: dict[str, Any] = Body(...)):
    require_user(request)
    clean = normalize_appearance(payload)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS api_tokens (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT UNIQUE NOT NULL,
                token_hash TEXT UNIQUE NOT NULL,
                token_prefix TEXT NOT NULL,
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                last_used_at TEXT NOT NULL DEFAULT ''
            )
        """)
        conn.executemany(
            "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
            [
                ("display_font_scale", str(clean["font_scale"])),
                ("display_bar_font_scale", str(clean["bar_font_scale"])),
                ("display_bg_color", clean["bg_color"]),
                ("display_panel_color", clean["panel_color"]),
                ("display_text_color", clean["text_color"]),
            ],
        )
    notify_clients()
    return JSONResponse({"ok": True, **clean})

@app.get("/api/media")
async def api_list_media(request: Request):
    require_user(request)
    return load_media_library()

@app.post("/api/media")
async def api_upload_media(
    request: Request,
    tag: str = Form(...),
    file: UploadFile = File(...),
):
    require_user(request)
    clean_tag = tag.strip()[:48]
    if not clean_tag:
        raise HTTPException(status_code=400, detail="Match tag is required")
    ext = Path(file.filename or "").suffix.lower()
    if ext not in IMAGE_EXTS:
        raise HTTPException(status_code=400, detail="Unsupported image format (use jpg, png, webp, gif)")
    data = await file.read()
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=400, detail="Image too large (max 15 MB)")
    fname = f"media_{int(time.time())}_{secrets.token_hex(4)}{ext}"
    (UPLOADS_DIR / fname).write_bytes(data)
    url = f"/static/uploads/{fname}"
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO media_library (tag, image_url) VALUES (?, ?)",
            (clean_tag, url),
        )
    notify_clients()
    return JSONResponse({"ok": True, "tag": clean_tag, "image_url": url})

@app.delete("/api/media/{media_id}")
async def api_delete_media(request: Request, media_id: int):
    require_user(request)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("DELETE FROM media_library WHERE id = ?", (media_id,))
    notify_clients()
    return JSONResponse({"ok": True})

@app.get("/api/announcements")
async def api_get_announcements(request: Request):
    require_user(request)
    s = get_settings(["bottom_mode", "bottom_url", "bottom_manual_text"])
    return {
        "mode": s.get("bottom_mode", "manual"),
        "url": s.get("bottom_url", ""),
        "manual_text": s.get("bottom_manual_text", ""),
    }

@app.post("/api/announcements")
async def api_save_announcements(
    request: Request,
    mode: str = Form("manual"),
    url: str = Form(""),
    manual_text: str = Form(""),
):
    require_user(request)
    clean_mode = "api" if mode == "api" else "manual"
    if clean_mode == "api" and not validate_url(url):
        raise HTTPException(status_code=400, detail="Invalid announcement API URL")
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS api_tokens (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT UNIQUE NOT NULL,
                token_hash TEXT UNIQUE NOT NULL,
                token_prefix TEXT NOT NULL,
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                last_used_at TEXT NOT NULL DEFAULT ''
            )
        """)
        conn.executemany(
            "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
            [
                ("bottom_mode", clean_mode),
                ("bottom_url", url.strip()),
                ("bottom_manual_text", manual_text[:2000]),
            ],
        )
    notify_clients()
    return JSONResponse({"ok": True})

@app.get("/api/weather-station")
async def api_get_weather_station(request: Request):
    require_user(request)
    raw = get_settings(["weather_station_host"]).get("weather_station_host", "")
    return {"host": raw or DEFAULT_WEATHER_STATION_HOST, "resolved": get_weather_station_host()}

@app.post("/api/weather-station")
async def api_save_weather_station(request: Request, payload: dict[str, Any] = Body(...)):
    require_user(request)
    norm = normalize_station_base_url(str(payload.get("host", "")))
    if not norm:
        raise HTTPException(status_code=400, detail="Enter a valid hostname, IP, or http:// URL (e.g. weather-station.local or 192.168.1.50)")
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('weather_station_host', ?)", (norm,))
    notify_clients()
    return JSONResponse({"ok": True, "host": norm})

@app.post("/api/weather-station/test")
async def api_test_weather_station(request: Request, payload: dict[str, Any] = Body(default={})):
    require_user(request)
    raw_in = str(payload.get("host", "")).strip()
    configured = normalize_station_base_url(raw_in) if raw_in else get_weather_station_host()
    candidates: list[str] = []
    for raw_cand in [configured, DEFAULT_WEATHER_STATION_HOST, *env_list("WEATHER_STATION_FALLBACK_URLS")]:
        cand = normalize_station_base_url(raw_cand)
        if cand and cand not in candidates:
            candidates.append(cand)

    station_results = []
    working_station = ""
    async with httpx.AsyncClient(trust_env=False) as client:
        for base in candidates:
            try:
                r = await client.get(f"{base}/api/sky/latest", timeout=httpx.Timeout(3.0, connect=2.0))
                if r.status_code < 500:
                    working_station = base
                    station_results.append({"url": base, "ok": True, "status": r.status_code})
                    break
                station_results.append({"url": base, "ok": False, "error": f"HTTP {r.status_code}"})
            except Exception as exc:
                station_results.append({"url": base, "ok": False, "error": type(exc).__name__})

        adapter_ok = False
        adapter_info: Any = None
        try:
            ar = await client.get("http://127.0.0.1:8002/api/weather", timeout=4.0)
            adapter_ok = ar.status_code == 200
            adapter_info = ar.json() if ar.status_code == 200 else ar.text[:200]
        except Exception as exc:
            adapter_info = type(exc).__name__

    return {
        "ok": bool(working_station),
        "working_station": working_station,
        "station_checks": station_results,
        "adapter_ok": adapter_ok,
        "adapter_info": adapter_info,
    }

@app.post("/api/system/reboot")
async def api_system_reboot(request: Request):
    require_super_admin(request)
    try:
        subprocess.Popen(["sudo", "-n", "/sbin/reboot"])
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Reboot failed: {exc}")
    return JSONResponse({"ok": True})

@app.post("/api/system/shutdown")
async def api_system_shutdown(request: Request):
    require_super_admin(request)
    try:
        subprocess.Popen(["sudo", "-n", "/sbin/shutdown", "-h", "now"])
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Shutdown failed: {exc}")
    return JSONResponse({"ok": True})

@app.get("/api/users")
async def api_list_users(request: Request):
    require_super_admin(request)
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT id, username, role, must_change_password FROM users ORDER BY id").fetchall()
    return [dict(r) for r in rows]

@app.post("/api/users")
async def api_create_user(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    role: str = Form("editor"),
):
    require_super_admin(request)
    clean_user = username.strip()
    if not USERNAME_RE.match(clean_user):
        raise HTTPException(status_code=400, detail="Username must be 3-32 letters, numbers, or _.-")
    if role not in ("editor", "super_admin"):
        raise HTTPException(status_code=400, detail="Invalid role")
    if len(password) < 8:
        raise HTTPException(status_code=400, detail="Password must be at least 8 characters")
    try:
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute(
                "INSERT INTO users (username, password_hash, role, must_change_password, session_version) VALUES (?, ?, ?, 1, 1)",
                (clean_user, hash_password(password), role),
            )
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=400, detail="Username already exists")
    return JSONResponse({"ok": True})

@app.post("/api/users/{user_id}/reset-password")
async def api_reset_user_password(request: Request, user_id: int, new_password: str = Form(...)):
    require_super_admin(request)
    if len(new_password) < 8:
        raise HTTPException(status_code=400, detail="Password must be at least 8 characters")
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "UPDATE users SET password_hash = ?, must_change_password = 1, session_version = session_version + 1 WHERE id = ?",
            (hash_password(new_password), user_id),
        )
    return JSONResponse({"ok": True})

@app.delete("/api/users/{user_id}")
async def api_delete_user(request: Request, user_id: int):
    me = require_super_admin(request)
    if me["id"] == user_id:
        raise HTTPException(status_code=400, detail="Cannot delete your own account")
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
    return JSONResponse({"ok": True})

@app.get("/api/tokens")
async def api_list_tokens(request: Request):
    require_super_admin(request)
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT id, name, token_prefix, active, created_at, last_used_at FROM api_tokens ORDER BY id DESC"
        ).fetchall()
    return [dict(r) for r in rows]

@app.post("/api/tokens")
async def api_create_token(request: Request, payload: dict[str, Any] = Body(...)):
    require_super_admin(request)
    name = str(payload.get("name", "")).strip()
    if not TOKEN_NAME_RE.match(name):
        raise HTTPException(status_code=400, detail="Token client name must be 2-40 characters (letters, numbers, _, ., -)")
    raw_token = f"hv_{secrets.token_urlsafe(24)}"
    tok_hash = hash_api_token(raw_token)
    tok_prefix = raw_token[:10]
    created_at = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")
    try:
        with sqlite3.connect(DB_PATH) as conn:
            cur = conn.execute(
                "INSERT INTO api_tokens (name, token_hash, token_prefix, active, created_at) VALUES (?, ?, ?, 1, ?)",
                (name, tok_hash, tok_prefix, created_at),
            )
            token_id = cur.lastrowid
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=400, detail="A token with that client name already exists")
    return JSONResponse({
        "ok": True,
        "id": token_id,
        "name": name,
        "token": raw_token,
        "token_prefix": tok_prefix,
        "created_at": created_at,
    })

@app.delete("/api/tokens/{token_id}")
async def api_delete_token(request: Request, token_id: int):
    require_super_admin(request)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("DELETE FROM api_tokens WHERE id = ?", (token_id,))
    return JSONResponse({"ok": True})

@app.get("/api/blocks")
async def api_get_blocks(request: Request):
    require_user(request)
    return load_all_whole_blocks()

@app.post("/api/blocks")
async def api_create_block(
    request: Request,
    payload: dict[str, Any] = Body(...),
):
    require_user(request)
    name = str(payload.get("name", "New Block")).strip()[:64] or "New Block"
    duration_sec = int(payload.get("duration_sec", 20))
    layout = "split" if payload.get("layout") == "split" else "single"
    if duration_sec < 1:
        raise HTTPException(status_code=400, detail="Whole block timing must be at least 1 second")
    with sqlite3.connect(DB_PATH) as conn:
        max_order = conn.execute("SELECT COALESCE(MAX(sort_order), -1) FROM whole_blocks").fetchone()[0]
        cur = conn.execute(
            "INSERT INTO whole_blocks (name, duration_sec, layout, sort_order) VALUES (?, ?, ?, ?)",
            (name, duration_sec, layout, max_order + 1),
        )
        wb_id = cur.lastrowid
        default_item = min(6, duration_sec)
        for pos in (0, 1):
            conn.execute(
                "INSERT INTO sub_blocks (whole_block_id, position, title, mode, item_sec, content_json) VALUES (?, ?, '', 'manual', ?, '[]')",
                (wb_id, pos, default_item),
            )
    notify_clients()
    return JSONResponse({"ok": True, "id": wb_id})

@app.put("/api/blocks/{block_id}")
async def api_update_block(
    request: Request,
    block_id: int,
    payload: dict[str, Any] = Body(...),
):
    require_user(request)
    name = str(payload.get("name", "")).strip()[:64] or "Block"
    duration_sec = int(payload.get("duration_sec", 20))
    layout = "split" if payload.get("layout") == "split" else "single"
    if duration_sec < 1:
        raise HTTPException(status_code=400, detail="Whole block timing must be at least 1 second")

    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        sbs = conn.execute(
            "SELECT * FROM sub_blocks WHERE whole_block_id = ? ORDER BY position", (block_id,)
        ).fetchall()
        active_sbs = sbs[:2] if layout == "split" else sbs[:1]
        for sb in active_sbs:
            content = json.loads(sb["content_json"] or "[]")
            total_needed = count_sub_items(sb["mode"], content) * sb["item_sec"]
            if total_needed > duration_sec:
                raise HTTPException(
                    status_code=400,
                    detail=f"Cannot lower Whole Block timing to {duration_sec}s: inner block '{sb['title'] or 'Untitled'}' needs {total_needed}s.",
                )
        conn.execute(
            "UPDATE whole_blocks SET name = ?, duration_sec = ?, layout = ? WHERE id = ?",
            (name, duration_sec, layout, block_id),
        )
        if layout == "split" and len(sbs) < 2:
            conn.execute(
                "INSERT INTO sub_blocks (whole_block_id, position, title, mode, item_sec, content_json) VALUES (?, 1, '', 'manual', ?, '[]')",
                (block_id, min(6, duration_sec)),
            )
    notify_clients()
    return JSONResponse({"ok": True})

@app.post("/api/blocks/{block_id}/move")
async def api_move_block(
    request: Request,
    block_id: int,
    payload: dict[str, Any] = Body(...),
):
    require_user(request)
    direction = payload.get("direction")
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute("SELECT id FROM whole_blocks ORDER BY sort_order ASC, id ASC").fetchall()
        ids = [r[0] for r in rows]
        if block_id not in ids:
            raise HTTPException(status_code=404, detail="Block not found")
        idx = ids.index(block_id)
        if direction == "up" and idx > 0:
            ids[idx - 1], ids[idx] = ids[idx], ids[idx - 1]
        elif direction == "down" and idx < len(ids) - 1:
            ids[idx + 1], ids[idx] = ids[idx], ids[idx + 1]
        for order, bid in enumerate(ids):
            conn.execute("UPDATE whole_blocks SET sort_order = ? WHERE id = ?", (order, bid))
    notify_clients()
    return JSONResponse({"ok": True})

@app.get("/api/freeze")
async def api_get_freeze(request: Request):
    require_user(request)
    return {"frozen_block_id": get_frozen_block_id()}

@app.post("/api/freeze")
async def api_set_freeze(request: Request, payload: dict[str, Any] = Body(...)):
    require_user(request)
    raw_id = payload.get("block_id")
    if raw_id is None or raw_id == "":
        val = ""
    else:
        bid = int(raw_id)
        with sqlite3.connect(DB_PATH) as conn:
            exists = conn.execute("SELECT 1 FROM whole_blocks WHERE id = ?", (bid,)).fetchone()
        if not exists:
            raise HTTPException(status_code=404, detail="Block not found")
        val = str(bid)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('frozen_block_id', ?)", (val,))
    notify_clients()
    return JSONResponse({"ok": True, "frozen_block_id": int(val) if val else None})

@app.post("/api/audio/select")
async def api_select_audio_source(request: Request, payload: dict[str, Any] = Body(...)):
    require_user(request)
    target_id = payload.get("sub_id")
    target_int = int(target_id) if target_id not in (None, "") else None
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT id, content_json FROM sub_blocks WHERE mode IN ('youtube', 'video')").fetchall()
        for r in rows:
            try:
                cfg = json.loads(r["content_json"] or "{}")
            except Exception:
                cfg = {}
            if not isinstance(cfg, dict):
                cfg = {}
            cfg["audio_enabled"] = (target_int is not None and r["id"] == target_int)
            conn.execute("UPDATE sub_blocks SET content_json = ? WHERE id = ?", (json.dumps(cfg), r["id"]))
    notify_clients()
    return JSONResponse({"ok": True, "audio_sub_id": target_int})

@app.delete("/api/blocks/{block_id}")
async def api_delete_block(request: Request, block_id: int):
    require_user(request)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("DELETE FROM sub_blocks WHERE whole_block_id = ?", (block_id,))
        conn.execute("DELETE FROM whole_blocks WHERE id = ?", (block_id,))
        if get_frozen_block_id() == block_id:
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('frozen_block_id', '')")
    notify_clients()
    return JSONResponse({"ok": True})

@app.put("/api/sub-blocks/{sub_id}")
async def api_update_sub_block(
    request: Request,
    sub_id: int,
    payload: dict[str, Any] = Body(...),
):
    require_user(request)
    title = str(payload.get("title", "")).strip()[:64]
    mode = payload.get("mode", "manual")
    if mode not in ("api", "camera", "youtube", "video", "webpage", "manual", "pdf", "excel"):
        raise HTTPException(status_code=400, detail="Invalid content mode")
    item_sec = int(payload.get("item_sec", 6))
    if item_sec < 1:
        raise HTTPException(status_code=400, detail="Item timing must be at least 1 second")

    api_url = str(payload.get("api_url", "")).strip()
    resolved_api_url = resolve_url_placeholders(api_url) if api_url else ""
    api_auth_type = payload.get("api_auth_type", "none")
    if api_auth_type not in ("none", "bearer", "header"):
        api_auth_type = "none"
    api_header_name = str(payload.get("api_header_name", "")).strip()[:64]
    api_token = str(payload.get("api_token", "")).strip()[:512]
    if mode in ("api", "camera", "webpage") and not validate_url(resolved_api_url):
        raise HTTPException(status_code=400, detail="Invalid URL (must start with http:// or https://)")
    if mode == "youtube" and not extract_youtube_target(api_url):
        raise HTTPException(status_code=400, detail="Invalid YouTube URL (use watch, youtu.be, live, or embed link)")

    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        sb = conn.execute("SELECT * FROM sub_blocks WHERE id = ?", (sub_id,)).fetchone()
        if not sb:
            raise HTTPException(status_code=404, detail="Sub-block not found")
        wb = conn.execute("SELECT duration_sec FROM whole_blocks WHERE id = ?", (sb["whole_block_id"],)).fetchone()
        max_sec = wb["duration_sec"]

        if mode == "manual":
            raw_cards = payload.get("content", [])
            content: Any = []
            if isinstance(raw_cards, list):
                for c in raw_cards:
                    if isinstance(c, dict):
                        content.append({
                            "title": str(c.get("title", "")).strip()[:120],
                            "body": str(c.get("body", "")).strip()[:4000],
                            "image": str(c.get("image", "")).strip()[:256],
                        })
        elif mode == "excel":
            existing = json.loads(sb["content_json"] or "{}")
            if not isinstance(existing, dict):
                existing = {"headers": [], "rows": [], "sheets": []}
            view_mode = normalize_excel_view_mode(payload.get("excel_view_mode"))
            existing["view_mode"] = view_mode
            content = existing
        elif mode == "api":
            content = normalize_api_config(payload.get("api_config"))
            resolved_cam = resolve_url_placeholders(content["camera_url"]) if content["camera_url"] else ""
            if content["camera_url"] and not validate_url(resolved_cam):
                raise HTTPException(
                    status_code=400,
                    detail="Invalid optional Camera URL (must start with http:// or https://)",
                )
        elif mode == "camera":
            content = normalize_camera_config(payload.get("camera_config"))
        elif mode == "webpage":
            content = normalize_webpage_config(payload.get("webpage_config"))
        elif mode in ("youtube", "video"):
            existing_cfg = json.loads(sb["content_json"] or "{}")
            if mode == "youtube":
                content = normalize_youtube_config(payload.get("youtube_config"), api_url)
            else:
                content = normalize_video_config(
                    payload.get("video_config") or payload.get("youtube_config"),
                    api_url,
                    existing=existing_cfg,
                )
                if content["source_type"] == "url" and not validate_url(resolved_api_url):
                    raise HTTPException(
                        status_code=400,
                        detail="Invalid video URL (must start with http:// or https://)",
                    )
                if content["source_type"] == "upload" and not content.get("file_url"):
                    raise HTTPException(
                        status_code=400,
                        detail="Enter a YouTube/video URL or upload an MP4/WebM video file first",
                    )

            if content.get("audio_enabled"):
                others = conn.execute(
                    """SELECT s.id, s.title, s.position, s.content_json, w.name AS wb_name, w.layout AS wb_layout
                       FROM sub_blocks s
                       JOIN whole_blocks w ON w.id = s.whole_block_id
                       WHERE s.id != ? AND s.mode IN ('youtube', 'video')""",
                    (sub_id,),
                ).fetchall()
                conflicts = []
                for o in others:
                    active_pos = (o["position"] < 2) if o["wb_layout"] == "split" else (o["position"] == 0)
                    if not active_pos:
                        continue
                    try:
                        ocfg = json.loads(o["content_json"] or "{}")
                    except Exception:
                        ocfg = {}
                    if isinstance(ocfg, dict) and ocfg.get("audio_enabled", True):
                        conflicts.append((o["id"], ocfg, o["wb_name"], o["title"]))
                if conflicts:
                    if payload.get("switch_audio"):
                        for cid, ocfg, _, _ in conflicts:
                            ocfg["audio_enabled"] = False
                            conn.execute("UPDATE sub_blocks SET content_json = ? WHERE id = ?", (json.dumps(ocfg), cid))
                    else:
                        _, _, cwb, csb = conflicts[0]
                        label = f"{cwb} ({csb or 'Video'})"
                        raise HTTPException(
                            status_code=409,
                            detail=f"Audio is already active on {label}. Switch audio to this block or mute one of them.",
                        )
        else:
            content = json.loads(sb["content_json"] or "[]")

        total_sec = count_sub_items(mode, content) * item_sec
        if total_sec > max_sec:
            raise HTTPException(
                status_code=400,
                detail=f"Total content time ({total_sec}s) exceeds Whole Block timing ({max_sec}s). Increase the Whole Block timing first.",
            )

        conn.execute(
            """UPDATE sub_blocks
               SET title = ?, mode = ?, item_sec = ?, api_url = ?, api_auth_type = ?, api_header_name = ?, api_token = ?, content_json = ?
               WHERE id = ?""",
            (title, mode, item_sec, api_url, api_auth_type, api_header_name, api_token, json.dumps(content), sub_id),
        )
    notify_clients()
    return JSONResponse({"ok": True})

@app.post("/api/sub-blocks/{sub_id}/upload-video")
async def api_upload_sub_video(request: Request, sub_id: int, file: UploadFile = File(...)):
    require_user(request)
    ext = Path(file.filename or "").suffix.lower()
    if ext not in VIDEO_EXTS:
        raise HTTPException(status_code=400, detail="Unsupported video format (use .mp4, .webm, .ogg, or .m4v)")

    chunks = []
    total = 0
    while True:
        chunk = await file.read(1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > MAX_VIDEO_BYTES:
            raise HTTPException(status_code=400, detail="Video too large (max 150 MB)")
        chunks.append(chunk)

    fname = f"vid_{sub_id}_{int(time.time())}_{secrets.token_hex(4)}{ext}"
    (UPLOADS_DIR / fname).write_bytes(b"".join(chunks))
    file_url = f"/static/uploads/{fname}"

    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        sb = conn.execute("SELECT * FROM sub_blocks WHERE id = ?", (sub_id,)).fetchone()
        if not sb:
            raise HTTPException(status_code=404, detail="Sub-block not found")
        try:
            existing = json.loads(sb["content_json"] or "{}")
        except Exception:
            existing = {}
        if not isinstance(existing, dict):
            existing = {}
        cfg = {
            "source_type": "upload",
            "embed_kind": "",
            "embed_id": "",
            "file_url": file_url,
            "audio_enabled": bool(existing.get("audio_enabled", False)),
            "keep_playing": False,
            "volume": _clamp_volume(existing.get("volume", 50), 50),
            "loop": existing.get("loop", True) is not False,
            "fit_mode": "cover" if existing.get("fit_mode") == "cover" else "contain",
        }
        conn.execute(
            "UPDATE sub_blocks SET mode = 'video', api_url = '', content_json = ? WHERE id = ?",
            (json.dumps(cfg), sub_id),
        )
    notify_clients()
    return JSONResponse({"ok": True, "url": file_url})

@app.post("/api/upload/image")
async def api_upload_image(request: Request, file: UploadFile = File(...)):
    require_user(request)
    ext = Path(file.filename or "").suffix.lower()
    if ext not in IMAGE_EXTS:
        raise HTTPException(status_code=400, detail="Unsupported image format (use jpg, png, webp, gif)")
    data = await file.read()
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=400, detail="Image too large (max 15 MB)")
    fname = f"img_{int(time.time())}_{secrets.token_hex(4)}{ext}"
    (UPLOADS_DIR / fname).write_bytes(data)
    return JSONResponse({"ok": True, "url": f"/static/uploads/{fname}"})

@app.post("/api/sub-blocks/{sub_id}/upload-pdf")
async def api_upload_sub_pdf(request: Request, sub_id: int, file: UploadFile = File(...)):
    require_user(request)
    data = await file.read()
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=400, detail="PDF too large (max 15 MB)")
    try:
        doc = fitz.open(stream=data, filetype="pdf")
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid PDF: {exc}")

    stamp = f"pdf_{sub_id}_{int(time.time())}"
    pages = []
    for i, page in enumerate(doc):
        pix = page.get_pixmap(dpi=140)
        fname = f"{stamp}_{i + 1}.png"
        pix.save(UPLOADS_DIR / fname)
        pages.append(f"/static/uploads/{fname}")
    doc.close()

    warning = ""
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        sb = conn.execute("SELECT * FROM sub_blocks WHERE id = ?", (sub_id,)).fetchone()
        if not sb:
            raise HTTPException(status_code=404, detail="Sub-block not found")
        wb = conn.execute("SELECT duration_sec FROM whole_blocks WHERE id = ?", (sb["whole_block_id"],)).fetchone()
        total_sec = len(pages) * sb["item_sec"]
        if total_sec > wb["duration_sec"]:
            warning = f"Uploaded {len(pages)} pages ({total_sec}s total), which exceeds Whole Block timing ({wb['duration_sec']}s). Increase Whole Block timing or lower Item Timing."
        conn.execute(
            "UPDATE sub_blocks SET mode = 'pdf', content_json = ? WHERE id = ?",
            (json.dumps(pages), sub_id),
        )
    notify_clients()
    return JSONResponse({"ok": True, "pages": len(pages), "warning": warning})

@app.post("/api/sub-blocks/{sub_id}/upload-excel")
async def api_upload_sub_excel(
    request: Request,
    sub_id: int,
    file: UploadFile = File(...),
    view_mode: str = Form("table"),
):
    require_user(request)
    ext = Path(file.filename or "").suffix.lower()
    if ext not in (".xlsx", ".csv"):
        raise HTTPException(status_code=400, detail="Please upload an .xlsx or .csv file")
    data = await file.read()
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=400, detail="File too large (max 15 MB)")

    sheets: list[dict[str, Any]] = []
    try:
        if ext == ".csv":
            raw_rows = []
            reader = csv.reader(io.StringIO(data.decode("utf-8", errors="replace")))
            for row in reader:
                cleaned = [c.strip() for c in row[:12]]
                if any(cleaned):
                    raw_rows.append(cleaned)
                if len(raw_rows) >= 201:
                    break
            if raw_rows:
                sheets.append({"name": Path(file.filename or "Sheet1").stem, "headers": raw_rows[0], "rows": raw_rows[1:]})
        else:
            wb_xl = openpyxl.load_workbook(io.BytesIO(data), data_only=True, read_only=True)
            for sheet_name in wb_xl.sheetnames:
                ws = wb_xl[sheet_name]
                raw_rows = []
                for row in ws.iter_rows(values_only=True):
                    cleaned = ["" if c is None else str(c).strip() for c in row[:12]]
                    if any(cleaned):
                        raw_rows.append(cleaned)
                    if len(raw_rows) >= 201:
                        break
                if raw_rows:
                    sheets.append({"name": sheet_name, "headers": raw_rows[0], "rows": raw_rows[1:]})
            wb_xl.close()
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Failed to parse spreadsheet: {exc}")

    if not sheets:
        raise HTTPException(status_code=400, detail="Spreadsheet is empty")

    clean_view = normalize_excel_view_mode(view_mode)
    content = {
        "view_mode": clean_view,
        "sheets": sheets,
        "headers": sheets[0]["headers"],
        "rows": sheets[0]["rows"],
    }
    item_count = count_sub_items("excel", content)

    warning = ""
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        sb = conn.execute("SELECT * FROM sub_blocks WHERE id = ?", (sub_id,)).fetchone()
        if not sb:
            raise HTTPException(status_code=404, detail="Sub-block not found")
        wb = conn.execute("SELECT duration_sec FROM whole_blocks WHERE id = ?", (sb["whole_block_id"],)).fetchone()
        total_sec = item_count * sb["item_sec"]
        if total_sec > wb["duration_sec"]:
            warning = f"Spreadsheet has {item_count} slide(s) ({total_sec}s total), which exceeds Whole Block timing ({wb['duration_sec']}s). Increase Whole Block timing or lower Item Timing."
        conn.execute(
            "UPDATE sub_blocks SET mode = 'excel', content_json = ? WHERE id = ?",
            (json.dumps(content), sub_id),
        )
    notify_clients()
    return JSONResponse({"ok": True, "sheets": len(sheets), "rows": len(sheets[0]["rows"]), "items": item_count, "warning": warning})
