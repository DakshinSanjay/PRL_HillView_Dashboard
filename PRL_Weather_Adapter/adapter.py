#!/usr/bin/env python3

from __future__ import annotations

import base64
import csv
import io
import json
import os
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote, urljoin, urlparse
from zoneinfo import ZoneInfo

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import Response

BASE_DIR = Path(__file__).resolve().parent
ROOT_DIR = BASE_DIR.parent
if (ROOT_DIR / "env_loader.py").is_file() and str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))
try:
    from env_loader import env_bool, env_int, env_list, load_project_env
    load_project_env(__file__)
except ImportError:
    def env_bool(name: str, default: bool = False) -> bool:
        raw = os.environ.get(name, "").strip().lower()
        return default if not raw else raw in ("1", "true", "yes", "on")
    def env_int(name: str, default: int) -> int:
        raw = os.environ.get(name, "").strip()
        try:
            return int(raw) if raw else default
        except ValueError:
            return default
    def env_list(name: str) -> list[str]:
        raw = os.environ.get(name, "").strip()
        return [p.strip() for p in raw.split(",") if p.strip()] if raw else []

CONFIG_PATH = BASE_DIR / "config.json"
DASHBOARD_DB_PATH = BASE_DIR.parent / "dashboard" / "signage.db"
IST = ZoneInfo(os.environ.get("TIMEZONE", "Asia/Kolkata") or "Asia/Kolkata")
MAX_BYTES = 8 * 1024 * 1024

app = FastAPI(title="Weather & Sky Local Adapter")
_cached_sky_template: str | None = None
_active_base_url: str | None = None
_last_db_host: str | None = None

def load_config() -> dict[str, Any]:
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    if os.environ.get("WEATHER_ADAPTER_HOST", "").strip():
        cfg["host"] = os.environ["WEATHER_ADAPTER_HOST"].strip()
    if os.environ.get("WEATHER_ADAPTER_PORT", "").strip():
        cfg["port"] = env_int("WEATHER_ADAPTER_PORT", int(cfg.get("port", 8002)))
    if os.environ.get("WEATHER_STATION_HOST", "").strip():
        cfg["weather_base_url"] = os.environ["WEATHER_STATION_HOST"].strip()
    fallbacks = env_list("WEATHER_STATION_FALLBACK_URLS")
    if fallbacks:
        cfg["weather_base_urls"] = fallbacks
    if os.environ.get("WEATHER_BYPASS_PROXY", "").strip():
        cfg["bypass_proxy"] = env_bool("WEATHER_BYPASS_PROXY", True)
    return cfg

def normalize_base_url(raw: str, default_port: int = 8000) -> str:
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

def read_dashboard_station_host() -> str:
    if not DASHBOARD_DB_PATH.is_file():
        return ""
    try:
        conn = sqlite3.connect(f"file:{DASHBOARD_DB_PATH}?mode=ro", uri=True, timeout=1.0)
        try:
            row = conn.execute(
                "SELECT value FROM settings WHERE key = 'weather_station_host'"
            ).fetchone()
        finally:
            conn.close()
        return normalize_base_url(row[0] if row else "")
    except Exception:
        return ""

def candidate_base_urls(cfg: dict[str, Any]) -> list[str]:
    global _active_base_url, _last_db_host
    db_host = read_dashboard_station_host()
    if db_host != _last_db_host:
        _last_db_host = db_host
        _active_base_url = None

    raw_candidates: list[str] = []
    if _active_base_url:
        raw_candidates.append(_active_base_url)
    if db_host:
        raw_candidates.append(db_host)
    if cfg.get("weather_base_url"):
        raw_candidates.append(str(cfg["weather_base_url"]))
    for extra in cfg.get("weather_base_urls", []):
        raw_candidates.append(str(extra))

    out: list[str] = []
    for raw in raw_candidates:
        norm = normalize_base_url(raw)
        if norm and norm not in out:
            out.append(norm)
    return out

def resolve_placeholders(text: str) -> str:
    now_ist = datetime.now(IST)
    today = now_ist.strftime("%Y-%m-%d")
    yesterday = (now_ist - timedelta(days=1)).strftime("%Y-%m-%d")
    return text.replace("{today}", today).replace("{yesterday}", yesterday)

def parse_timestamp_ist(rec: dict[str, Any]) -> datetime | None:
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

    for fmt in (
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%d-%m-%Y %H:%M:%S",
        "%d/%m/%Y %H:%M:%S",
        "%d-%m-%Y %H:%M",
        "%d/%m/%Y %H:%M",
    ):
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

def extract_records(parsed: Any) -> list[dict[str, Any]]:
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

def pick_current_row(records: list[dict[str, Any]]) -> dict[str, Any]:
    if not records:
        return {}
    cutoff = datetime.now(IST) + timedelta(seconds=30)
    best_dt: datetime | None = None
    best_rec: dict[str, Any] | None = None
    earliest_dt: datetime | None = None
    earliest_rec: dict[str, Any] | None = None

    for rec in records:
        dt = parse_timestamp_ist(rec)
        if dt is None:
            continue
        if earliest_dt is None or dt < earliest_dt:
            earliest_dt, earliest_rec = dt, rec
        if dt <= cutoff and (best_dt is None or dt >= best_dt):
            best_dt, best_rec = dt, rec

    return best_rec or earliest_rec or records[-1]

def parse_export_payload(text: str, content_type: str) -> list[dict[str, Any]]:
    clean_text = text.lstrip("\ufeff")
    try:
        parsed = json.loads(clean_text)
        records = extract_records(parsed)
        if records:
            return records
        if isinstance(parsed, dict):
            return [parsed]
    except json.JSONDecodeError:
        pass

    lines = clean_text.splitlines()
    if "csv" in content_type.lower() or (lines and "," in lines[0]):
        return [
            {str(k).strip(): (v.strip() if isinstance(v, str) else v) for k, v in row.items() if k is not None}
            for row in csv.DictReader(io.StringIO(clean_text))
        ]
    return []

def extract_sky_reference(payload: Any) -> tuple[str, bytes | None, str]:
    if not isinstance(payload, dict):
        return "", None, ""
    for key in ("image", "data", "frame"):
        val = payload.get(key)
        if isinstance(val, str) and val.startswith("data:image/") and "," in val:
            hdr, b64 = val.split(",", 1)
            mime = hdr.split(";")[0].replace("data:", "", 1) or "image/jpeg"
            try:
                return "", base64.b64decode(b64), mime
            except Exception:
                pass
    for key in ("url", "image_url", "path", "src", "file", "filename", "name"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip(), None, ""
    return "", None, ""

async def fetch_first_reachable(
    client: httpx.AsyncClient, bases: list[str], rel_path: str, timeout_sec: float = 6.0
) -> tuple[str, httpx.Response]:
    global _active_base_url
    last_exc: Exception | None = None
    timeout = httpx.Timeout(timeout_sec, connect=min(2.5, timeout_sec))
    for base in bases:
        url = urljoin(base + "/", rel_path.lstrip("/"))
        try:
            resp = await client.get(url, timeout=timeout)
            resp.raise_for_status()
            _active_base_url = base
            return base, resp
        except Exception as exc:
            last_exc = exc
            continue
    raise HTTPException(
        status_code=502,
        detail=f"Weather station unreachable across {bases} ({type(last_exc).__name__ if last_exc else 'no candidates'})",
    )

def naive_ist_from_sky_payload(payload: dict[str, Any], filename: str) -> str:
    raw_ist = str(payload.get("ist", "")).strip()
    if raw_ist:
        clean = raw_ist.split("+")[0].split("Z")[0][:19]
        if len(clean) >= 16:
            return clean
    if filename.startswith("frame_") and len(filename) >= 21:
        stamp = filename[6:21]
        try:
            return datetime.strptime(stamp, "%Y%m%d_%H%M%S").strftime("%Y-%m-%dT%H:%M:%S")
        except ValueError:
            pass
    return datetime.now(IST).strftime("%Y-%m-%dT%H:%M:%S")

def build_sky_image_candidates(
    cfg: dict[str, Any], base: str, ref: str, payload: dict[str, Any]
) -> list[tuple[str, str]]:
    parsed_ref = urlparse(ref)
    if parsed_ref.scheme in ("http", "https"):
        return [("absolute", ref)]
    if ref.startswith("/"):
        return [("root_rel", urljoin(base + "/", ref.lstrip("/")))]

    clean_ref = ref.lstrip("/")
    p = urlparse(base)
    host = f"[{p.hostname}]" if p.hostname and ":" in p.hostname else (p.hostname or "")
    sky_port = int(cfg.get("sky_http_port", 3000))
    candidates: list[tuple[str, str]] = []
    if host:
        candidates.append(("port_archive", f"{p.scheme}://{host}:{sky_port}/camera_archive/{clean_ref}"))
    for tpl in cfg.get("sky_image_candidates", []):
        candidates.append((tpl, urljoin(base + "/", tpl.format(filename=clean_ref).lstrip("/"))))
    naive_ts = naive_ist_from_sky_payload(payload, clean_ref)
    candidates.append(("snapshot_api", f"{base}/api/snapshot?target_time={quote(naive_ts, safe='')}"))

    if _cached_sky_template:
        candidates.sort(key=lambda pair: 0 if pair[0] == _cached_sky_template else 1)
    return candidates

@app.get("/api/weather")
async def get_weather():
    cfg = load_config()
    bases = candidate_base_urls(cfg)
    if not bases:
        raise HTTPException(status_code=503, detail="Configure weather station host in Dashboard Admin or config.json")

    export_path = resolve_placeholders(
        str(cfg.get("export_path", "/api/export?start_date={today}&end_date={today}&interval=1m"))
    )
    trust_env = not bool(cfg.get("bypass_proxy", True))
    hide_set = {str(x).strip().lower() for x in cfg.get("hide_fields", [])}

    async with httpx.AsyncClient(trust_env=trust_env, follow_redirects=True) as client:
        _, resp = await fetch_first_reachable(client, bases, export_path, timeout_sec=8.0)
        records = parse_export_payload(resp.text, resp.headers.get("content-type", ""))
        if not records:
            raise HTTPException(status_code=502, detail="Weather station returned no parseable rows")
        row = pick_current_row(records)
        return {k: v for k, v in row.items() if str(k).strip().lower() not in hide_set}

@app.get("/api/sky")
async def get_sky_image():
    global _cached_sky_template
    cfg = load_config()
    bases = candidate_base_urls(cfg)
    if not bases:
        raise HTTPException(status_code=503, detail="Configure weather station host in Dashboard Admin or config.json")

    trust_env = not bool(cfg.get("bypass_proxy", True))
    latest_path = str(cfg.get("sky_latest_path", "/api/sky/latest"))

    async with httpx.AsyncClient(trust_env=trust_env, follow_redirects=True) as client:
        active_base, resp = await fetch_first_reachable(client, bases, latest_path, timeout_sec=6.0)
        ct = resp.headers.get("content-type", "").split(";")[0].strip().lower()
        if ct.startswith("image/"):
            return Response(content=resp.content, media_type=ct, headers={"Cache-Control": "no-store"})

        payload = resp.json()
        ref, inline_bytes, inline_mime = extract_sky_reference(payload)
        if inline_bytes:
            return Response(content=inline_bytes, media_type=inline_mime, headers={"Cache-Control": "no-store"})
        if not ref:
            raise HTTPException(status_code=502, detail="Could not find image filename/URL in /api/sky/latest")

        candidates = build_sky_image_candidates(cfg, active_base, ref, payload if isinstance(payload, dict) else {})
        timeout = httpx.Timeout(6.0, connect=2.5)
        for strategy, cand in candidates:
            try:
                img_resp = await client.get(cand, timeout=timeout)
                img_ct = img_resp.headers.get("content-type", "").split(";")[0].strip().lower()
                if img_resp.status_code == 200 and img_ct.startswith("image/") and len(img_resp.content) <= MAX_BYTES:
                    _cached_sky_template = strategy
                    return Response(content=img_resp.content, media_type=img_ct, headers={"Cache-Control": "no-store"})
            except Exception:
                continue

    raise HTTPException(status_code=502, detail=f"Found sky reference '{ref}', but could not fetch image")

@app.get("/health")
async def health():
    cfg = load_config()
    return {
        "ok": True,
        "active_base_url": _active_base_url,
        "candidate_base_urls": candidate_base_urls(cfg),
        "cached_sky_template": _cached_sky_template,
    }

if __name__ == "__main__":
    cfg = load_config()
    uvicorn.run("adapter:app", host=cfg.get("host", "127.0.0.1"), port=int(cfg.get("port", 8002)))
