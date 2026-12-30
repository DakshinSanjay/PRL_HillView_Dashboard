#!/usr/bin/env python3

from __future__ import annotations

import asyncio
import hashlib
import html
import json
import os
import re
import sqlite3
import sys
import time
import xml.etree.ElementTree as ET
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus, urljoin, urlparse

import httpx
import qrcode
import uvicorn
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

try:
    import fitz
except ImportError:
    fitz = None

BASE_DIR = Path(__file__).resolve().parent
ROOT_DIR = BASE_DIR.parent
if (ROOT_DIR / "env_loader.py").is_file() and str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))
try:
    from env_loader import env_bool, env_int, load_project_env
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

CONFIG_PATH = BASE_DIR / "config.json"
DB_PATH = BASE_DIR / "news_cache.db"
CACHE_DIR = BASE_DIR / "static_cache"
IMAGES_DIR = CACHE_DIR / "images"
QR_DIR = CACHE_DIR / "qr"

IMAGES_DIR.mkdir(parents=True, exist_ok=True)
QR_DIR.mkdir(parents=True, exist_ok=True)

USER_AGENT = "Mozilla/5.0 (X11; Linux aarch64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
IMAGE_EXT_MAP = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
}
SKIP_IMAGE_TOKENS = ("logo", "favicon", "icon", "sprite", "avatar", "badge", "pixel", "1x1", "blank")
NEWS_URL_HINTS = ("news", "media", "press", "event", "highlight", "workshop", "conference", "lecture", "award", "article", ".pdf")

scrape_lock = asyncio.Lock()
scrape_state: dict[str, Any] = {
    "last_run": None,
    "last_status": "idle",
    "last_error": None,
    "new_items_last_run": 0,
}

def load_config() -> dict[str, Any]:
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    if os.environ.get("NEWS_SCRAPER_HOST", "").strip():
        cfg["host"] = os.environ["NEWS_SCRAPER_HOST"].strip()
    if os.environ.get("NEWS_SCRAPER_PORT", "").strip():
        cfg["port"] = env_int("NEWS_SCRAPER_PORT", int(cfg.get("port", 8001)))
    if os.environ.get("NEWS_SCRAPER_PUBLIC_URL", "").strip():
        cfg["public_base_url"] = os.environ["NEWS_SCRAPER_PUBLIC_URL"].strip()
    llm_cfg = dict(cfg.get("llm") or {})
    if os.environ.get("LLM_ENABLED", "").strip():
        llm_cfg["enabled"] = env_bool("LLM_ENABLED", bool(llm_cfg.get("enabled", True)))
    if os.environ.get("OLLAMA_URL", "").strip():
        llm_cfg["ollama_url"] = os.environ["OLLAMA_URL"].strip()
    if os.environ.get("OLLAMA_MODEL", "").strip():
        llm_cfg["model"] = os.environ["OLLAMA_MODEL"].strip()
    cfg["llm"] = llm_cfg
    return cfg

def init_db() -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS news_items (
                url_hash TEXT PRIMARY KEY,
                source_url TEXT NOT NULL,
                source_name TEXT NOT NULL DEFAULT '',
                published_at TEXT NOT NULL DEFAULT '',
                fetched_at TEXT NOT NULL,
                raw_title TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL,
                summary TEXT NOT NULL,
                images_json TEXT NOT NULL DEFAULT '[]',
                qr_filename TEXT NOT NULL DEFAULT '',
                relevant INTEGER NOT NULL DEFAULT 1,
                hidden INTEGER NOT NULL DEFAULT 0,
                priority INTEGER NOT NULL DEFAULT 1
            )
        """)
        try:
            conn.execute("ALTER TABLE news_items ADD COLUMN priority INTEGER NOT NULL DEFAULT 1")
        except sqlite3.OperationalError:
            pass
        conn.execute("CREATE INDEX IF NOT EXISTS idx_fetched_at ON news_items(fetched_at DESC)")

init_db()

class LinkDiscoveryParser(HTMLParser):

    def __init__(self, base_url: str) -> None:
        super().__init__()
        self.base_url = base_url
        self.links: list[tuple[str, str]] = []
        self._in_a = False
        self._href = ""
        self._text_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() == "a":
            attr_dict = dict(attrs)
            href = (attr_dict.get("href") or "").strip()
            if href and not href.startswith(("#", "javascript:", "mailto:", "tel:")):
                self._in_a = True
                self._href = urljoin(self.base_url, href)
                self._text_parts = []

    def handle_data(self, data: str) -> None:
        if self._in_a:
            self._text_parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "a" and self._in_a:
            text = re.sub(r"\s+", " ", "".join(self._text_parts)).strip()
            if self._href and len(text) >= 12:
                self.links.append((self._href, text))
            self._in_a = False
            self._href = ""
            self._text_parts = []

class ArticleHTMLParser(HTMLParser):

    def __init__(self, base_url: str) -> None:
        super().__init__()
        self.base_url = base_url
        self.meta: dict[str, str] = {}
        self.title_parts: list[str] = []
        self.paragraphs: list[str] = []
        self.fallback_blocks: list[str] = []
        self.images: list[str] = []
        self._in_title = False
        self._block_tag = ""
        self._skip_depth = 0
        self._block_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_dict = {k.lower(): (v or "") for k, v in attrs}
        if t in ("script", "style", "noscript", "nav", "footer", "header", "aside", "form", "dialog", "button"):
            self._skip_depth += 1
            return
        if t == "meta":
            key = (attr_dict.get("property") or attr_dict.get("name") or "").strip().lower()
            val = attr_dict.get("content", "").strip()
            if key and val and key not in self.meta:
                self.meta[key] = val
        elif t == "title":
            self._in_title = True
        elif t in ("p", "li", "td", "blockquote") and self._skip_depth == 0:
            self._block_tag = t
            self._block_parts = []
        elif t == "img" and self._skip_depth == 0:
            src = (
                attr_dict.get("src")
                or attr_dict.get("data-src")
                or attr_dict.get("data-lazy-src")
                or attr_dict.get("data-original")
                or ""
            ).strip()
            if src and not src.startswith("data:"):
                abs_url = urljoin(self.base_url, src)
                if urlparse(abs_url).scheme in ("http", "https"):
                    self.images.append(abs_url)

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        if self._in_title:
            self.title_parts.append(data)
        if self._block_tag:
            self._block_parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in ("script", "style", "noscript", "nav", "footer", "header", "aside", "form", "dialog", "button"):
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if t == "title":
            self._in_title = False
        elif t == self._block_tag:
            text = re.sub(r"\s+", " ", "".join(self._block_parts)).strip()
            if t == "p" and len(text) >= 40:
                self.paragraphs.append(text)
            elif len(text) >= 55 and text not in self.fallback_blocks:
                self.fallback_blocks.append(text)
            self._block_tag = ""
            self._block_parts = []

def strip_html_tags(raw: str) -> str:
    text = re.sub(r"<[^>]+>", " ", raw or "")
    return re.sub(r"\s+", " ", html.unescape(text)).strip()

def url_hash(url: str) -> str:
    return hashlib.sha256(url.encode("utf-8")).hexdigest()[:20]

def clean_title_text(raw_title: str) -> str:
    t = re.sub(r"\s+", " ", html.unescape(raw_title or "")).strip()
    for sep in (" | ", " - ", " – ", " — "):
        if sep in t:
            left, right = t.rsplit(sep, 1)
            if len(left) >= 15 and len(right) <= 45:
                t = left.strip()
                break
    return t[:140]

def format_date_str(raw_date: str) -> str:
    if not raw_date:
        return datetime.now().strftime("%Y-%m-%d")
    try:
        dt = parsedate_to_datetime(raw_date)
        return dt.strftime("%Y-%m-%d")
    except Exception:
        pass
    m = re.search(r"\d{4}-\d{2}-\d{2}", raw_date)
    return m.group(0) if m else datetime.now().strftime("%Y-%m-%d")

def is_excluded(title: str, url: str, exclude_keywords: list[str]) -> bool:
    hay = f"{title} {url}".lower()
    return any(kw.lower() in hay for kw in exclude_keywords)

def is_relevant_item(title: str, text: str, url: str, keywords: list[str]) -> bool:
    hay = f"{title} {text} {url}".lower()
    if "prl.res.in" in url.lower():
        return True
    return any(kw.lower() in hay for kw in keywords)

def clean_noise_sentences(text: str, noise_phrases: list[str]) -> str:
    if not text:
        return ""
    raw = re.sub(r"\s+", " ", text).strip()
    if not raw:
        return ""
    lowered_phrases = [str(p).strip().lower() for p in (noise_phrases or []) if str(p).strip()]
    sentences = re.split(r"(?<=[.!?])\s+", raw)
    kept: list[str] = []
    for s in sentences:
        s_clean = s.strip()
        if not s_clean:
            continue
        low = s_clean.lower()
        if any(phrase in low for phrase in lowered_phrases):
            continue
        kept.append(s_clean)
    return " ".join(kept).strip()

def compute_priority_score(
    title: str,
    text: str,
    url: str,
    published_at: str = "",
    base_priority: int = 1,
    rules: dict[str, Any] | None = None,
) -> int:
    rcfg = rules if isinstance(rules, dict) else {}
    prl_tier = int(rcfg.get("prl_tier", 4))
    national_tier = int(rcfg.get("national_tier", 3))
    regional_tier = int(rcfg.get("regional_tier", 2))
    prl_kws = [str(k).lower() for k in rcfg.get("prl_keywords", ["prl", "physical research laboratory", "prl.res.in"])]
    reg_kws = [str(k).lower() for k in rcfg.get("regional_keywords", ["gujarat", "rajasthan", "ahmedabad", "jaipur"])]

    hay = f"{title} {text} {url}".lower()
    is_prl = any(
        (bool(re.search(r"\bprl\b", hay)) if kw == "prl" else kw in hay)
        for kw in prl_kws
    )
    if is_prl:
        today_str = datetime.now().strftime("%Y-%m-%d")
        return prl_tier + 1 if published_at == today_str else prl_tier

    if base_priority == regional_tier or (
        base_priority < national_tier and any(kw in hay for kw in reg_kws)
    ):
        return regional_tier

    return max(1, int(base_priority))

def summarize_fallback(
    raw_title: str,
    text: str,
    fallback_snippet: str = "",
    noise_phrases: list[str] | None = None,
) -> tuple[str, str]:
    title = clean_title_text(raw_title) or "News Update"
    cleaned_primary = clean_noise_sentences(text or "", noise_phrases or [])
    cleaned_fallback = clean_noise_sentences(fallback_snippet or "", noise_phrases or [])
    source_text = cleaned_primary or cleaned_fallback
    source_text = re.sub(r"(?:Read more|Click here|First Published|Published\s*:|Also Read)\b.*$", "", source_text, flags=re.IGNORECASE).strip()
    if not source_text:
        return title, ""
    sentences = re.split(r"(?<=[.!?])\s+", source_text)
    selected: list[str] = []
    word_total = 0
    for s in sentences:
        s = s.strip()
        if len(s) < 25:
            continue
        words = s.split()
        if selected and word_total + len(words) > 68:
            break
        selected.append(s)
        word_total += len(words)
        if len(selected) >= 3 or word_total >= 55:
            break
    summary = " ".join(selected) if selected else source_text[:400]
    if len(summary) > 420:
        summary = summary[:417].rsplit(" ", 1)[0].rstrip(" ,;:-") + "..."
    elif summary and summary[-1] not in ".!?\"'”’":
        summary += "."
    return title, summary

def get_cpu_temp_c() -> float | None:
    try:
        raw = Path("/sys/class/thermal/thermal_zone0/temp").read_text(encoding="utf-8").strip()
        return round(int(raw) / 1000.0, 1)
    except Exception:
        return None

async def wait_for_safe_thermal(llm_cfg: dict[str, Any]) -> bool:
    max_temp = float(llm_cfg.get("max_temp_c", 70.0))
    crit_temp = float(llm_cfg.get("critical_temp_c", 76.0))
    cooldown = max(0.0, float(llm_cfg.get("cooldown_sec", 2.0)))

    temp = get_cpu_temp_c()
    if temp is None:
        return True
    if temp >= max_temp:
        for _ in range(4):
            await asyncio.sleep(10.0)
            temp = get_cpu_temp_c()
            if temp is None or temp < max_temp:
                return True
        return temp < crit_temp
    if cooldown > 0:
        await asyncio.sleep(cooldown)
    return True

async def summarize_with_llm(
    _client: httpx.AsyncClient,
    llm_cfg: dict[str, Any],
    raw_title: str,
    text: str,
    source_name: str,
    noise_phrases: list[str] | None = None,
) -> tuple[bool | None, str, str]:
    if not llm_cfg.get("enabled") or len(text.strip()) < 120:
        return None, "", ""

    if not await wait_for_safe_thermal(llm_cfg):
        return None, "", ""

    strict_prl = bool(llm_cfg.get("strict_prl_only", False))
    max_chars = max(400, int(llm_cfg.get("max_input_chars", 1500)))
    num_threads = max(1, min(4, int(llm_cfg.get("num_threads", 2))))
    num_predict = max(80, min(300, int(llm_cfg.get("num_predict", 180))))

    if strict_prl:
        prompt = (
            "Return ONLY valid JSON with keys: relevant (boolean), title (string, <= 90 chars), "
            "summary (string, 2-3 clear sentences <= 320 chars).\n"
            "Set relevant=false if NOT about Physical Research Laboratory (PRL) in India.\n"
            f"Source: {source_name}\nTitle: {raw_title}\nText:\n{text[:max_chars]}"
        )
    else:
        prompt = (
            "Rewrite this news article into an Inshorts-style factual summary using ONLY facts stated below.\n"
            "Return ONLY valid JSON with keys: title (string, <= 90 chars) and "
            "summary (string, one factual paragraph of 2-3 complete sentences, 40-60 words, ending with a period).\n"
            "Ignore any login, cookie, subscription, comment, or navigation text. Never invent facts.\n"
            f"Source: {source_name}\nTitle: {raw_title}\nText:\n{text[:max_chars]}"
        )

    try:
        async with httpx.AsyncClient(trust_env=False) as llm_client:
            resp = await llm_client.post(
                llm_cfg.get("ollama_url", "http://127.0.0.1:11434/api/generate"),
                json={
                    "model": llm_cfg.get("model", "qwen2.5:1.5b"),
                    "prompt": prompt,
                    "stream": False,
                    "format": "json",
                    "keep_alive": llm_cfg.get("keep_alive", "45s"),
                    "options": {
                        "temperature": 0.15,
                        "num_predict": num_predict,
                        "num_thread": num_threads,
                        "num_ctx": 2048,
                    },
                },
                timeout=float(llm_cfg.get("timeout_sec", 90)),
            )
        resp.raise_for_status()
        raw_out = resp.json().get("response", "").strip()
        parsed = json.loads(raw_out)
        rel = bool(parsed.get("relevant", True)) if strict_prl else True
        title = clean_title_text(str(parsed.get("title", "")).strip())[:140] or clean_title_text(raw_title)
        raw_sum = str(parsed.get("summary", "")).strip()
        summary = clean_noise_sentences(raw_sum, noise_phrases or [])[:420]
        if summary and summary[-1] not in ".!?\"'”’":
            last_end = max(summary.rfind("."), summary.rfind("!"), summary.rfind("?"))
            if last_end >= 40:
                summary = summary[: last_end + 1]
            else:
                summary += "."
        if title and summary:
            return rel, title, summary
    except Exception:
        pass
    return None, "", ""

SKIP_PRL_PATH_PARTS = ("/photos/", "/opportunities/", "/discourses/", "/outreach/", "/awards/", "newsletter")

def extract_rss_item_images(item_el: ET.Element, raw_desc: str, base_url: str) -> list[str]:
    found: list[str] = []
    for child in item_el.iter():
        tag_low = child.tag.lower()
        if tag_low.endswith(("content", "thumbnail")):
            u = (child.attrib.get("url") or "").strip()
            if u:
                found.append(urljoin(base_url, u))
        elif tag_low.endswith("enclosure"):
            u = (child.attrib.get("url") or "").strip()
            tp = (child.attrib.get("type") or "").lower()
            if u and (tp.startswith("image/") or any(u.lower().endswith(ext) for ext in (".jpg", ".jpeg", ".png", ".webp"))):
                found.append(urljoin(base_url, u))
    for m in re.finditer(r"""<img[^>]+src=["']([^"']+)["']""", raw_desc or "", flags=re.IGNORECASE):
        src = html.unescape(m.group(1)).strip()
        if src and not src.startswith("data:"):
            found.append(urljoin(base_url, src))
    return found

async def fetch_direct_rss(
    client: httpx.AsyncClient, feed_cfg: dict[str, Any], timeout_sec: float
) -> list[dict[str, Any]]:
    feed_url = str(feed_cfg.get("url", "")).strip()
    source_name = str(feed_cfg.get("name", "India News")).strip() or "India News"
    limit = max(1, min(15, int(feed_cfg.get("max_entries", 5))))
    if not feed_url:
        return []

    items: list[dict[str, Any]] = []
    try:
        resp = await client.get(feed_url, timeout=timeout_sec, follow_redirects=True)
        resp.raise_for_status()
        root = ET.fromstring(resp.text)

        rss_nodes = root.findall("./channel/item")
        if rss_nodes:
            for item in rss_nodes[:limit]:
                title = (item.findtext("title") or "").strip()
                link = (item.findtext("link") or "").strip()
                pub_date = format_date_str(item.findtext("pubDate") or "")
                raw_desc = item.findtext("description") or ""
                for child in item:
                    if child.tag.lower().endswith("encoded") and child.text:
                        raw_desc = child.text
                        break
                desc = strip_html_tags(raw_desc)
                if link and title:
                    items.append({
                        "url": link,
                        "raw_title": title,
                        "source_name": source_name,
                        "published_at": pub_date,
                        "snippet": desc,
                        "seed_images": extract_rss_item_images(item, raw_desc, link),
                        "from_direct_feed": True,
                        "base_priority": int(feed_cfg.get("priority", 1)),
                    })
            return items

        for entry in [c for c in root if c.tag.lower().endswith("entry")][:limit]:
            title = ""
            link = ""
            pub_raw = ""
            raw_desc = ""
            for c in entry:
                tl = c.tag.lower()
                if tl.endswith("title") and c.text:
                    title = c.text.strip()
                elif tl.endswith("link") and not link:
                    link = (c.attrib.get("href") or (c.text or "")).strip()
                elif tl.endswith(("published", "updated")) and c.text and not pub_raw:
                    pub_raw = c.text.strip()
                elif tl.endswith(("summary", "content")) and c.text:
                    raw_desc = c.text
            if link and title:
                items.append({
                    "url": link,
                    "raw_title": title,
                    "source_name": source_name,
                    "published_at": format_date_str(pub_raw),
                    "snippet": strip_html_tags(raw_desc),
                    "seed_images": extract_rss_item_images(entry, raw_desc, link),
                    "from_direct_feed": True,
                    "base_priority": int(feed_cfg.get("priority", 1)),
                })
    except Exception:
        pass
    return items

async def discover_prl_links(client: httpx.AsyncClient, page_url: str, timeout_sec: float) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    try:
        resp = await client.get(page_url, timeout=timeout_sec, follow_redirects=True)
        if resp.status_code != 200 or "text/html" not in resp.headers.get("content-type", ""):
            return []
        parser = LinkDiscoveryParser(str(resp.url))
        parser.feed(resp.text)
        seen: set[str] = set()
        pdfs: list[dict[str, Any]] = []
        pages: list[dict[str, Any]] = []
        for href, text in parser.links:
            low = f"{href} {text}".lower()
            if href in seen or href.rstrip("/") == page_url.rstrip("/"):
                continue
            if any(part in href.lower() for part in SKIP_PRL_PATH_PARTS):
                continue
            if not any(h in low for h in NEWS_URL_HINTS):
                continue
            seen.add(href)
            item = {
                "url": href,
                "raw_title": text,
                "source_name": "PRL",
                "published_at": datetime.now().strftime("%Y-%m-%d"),
                "snippet": "",
                "seed_images": [],
                "from_direct_feed": False,
            }
            if href.lower().endswith(".pdf"):
                pdfs.append(item)
            else:
                pages.append(item)
        candidates = pdfs[:5] + pages[:10]
    except Exception:
        pass
    return candidates

async def fetch_google_news_rss(client: httpx.AsyncClient, query: str, timeout_sec: float) -> list[dict[str, Any]]:
    rss_url = f"https://news.google.com/rss/search?q={quote_plus(query)}&hl=en-IN&gl=IN&ceid=IN:en"
    items: list[dict[str, Any]] = []
    try:
        resp = await client.get(rss_url, timeout=timeout_sec, follow_redirects=True)
        resp.raise_for_status()
        root = ET.fromstring(resp.text)
        for item in root.findall("./channel/item")[:10]:
            title = (item.findtext("title") or "").strip()
            link = (item.findtext("link") or "").strip()
            pub_date = format_date_str(item.findtext("pubDate") or "")
            raw_desc = item.findtext("description") or ""
            desc = strip_html_tags(raw_desc)
            source_el = item.find("source")
            source_name = (source_el.text or "").strip() if source_el is not None else "News"
            if link and title:
                items.append({
                    "url": link,
                    "raw_title": title,
                    "source_name": source_name,
                    "published_at": pub_date,
                    "snippet": desc,
                    "seed_images": extract_rss_item_images(item, raw_desc, link),
                    "from_direct_feed": False,
                })
    except Exception:
        pass
    return items

async def extract_article(
    client: httpx.AsyncClient,
    url: str,
    item_hash: str,
    timeout_sec: float,
    seed_images: list[str] | None = None,
) -> tuple[str, str, str, list[str]]:
    seeds = list(seed_images or [])
    try:
        resp = await client.get(url, timeout=timeout_sec, follow_redirects=True)
        if resp.status_code != 200:
            return url, "", "", seeds
        final_url = str(resp.url)
        ct = resp.headers.get("content-type", "").lower()

        if "application/pdf" in ct or final_url.lower().endswith(".pdf"):
            if fitz is None:
                return final_url, "", "", seeds
            doc = fitz.open(stream=resp.content, filetype="pdf")
            text_parts = [doc[i].get_text() for i in range(min(3, len(doc)))]
            local_imgs: list[str] = []
            if len(doc) > 0:
                pix = doc[0].get_pixmap(dpi=150)
                fname = f"{item_hash}_pdf0.png"
                pix.save(IMAGES_DIR / fname)
                local_imgs.append(f"__LOCAL__:{fname}")
            doc.close()
            clean_pdf_text = re.sub(r"\s+", " ", " ".join(text_parts)).strip()
            return final_url, "", clean_pdf_text, local_imgs + seeds

        if "text/html" not in ct:
            return final_url, "", "", seeds

        parser = ArticleHTMLParser(final_url)
        parser.feed(resp.text)
        title = parser.meta.get("og:title") or parser.meta.get("twitter:title") or "".join(parser.title_parts).strip()
        if title.strip().lower() == "google news":
            return final_url, "", "", []

        desc = parser.meta.get("og:description") or parser.meta.get("description") or ""
        if "comprehensive, up-to-date news coverage" in desc.lower():
            desc = ""
        body_text = " ".join(parser.paragraphs[:12]) if parser.paragraphs else " ".join(parser.fallback_blocks[:8])
        combined_text = f"{desc} {body_text}".strip()

        raw_imgs: list[str] = []
        for k in ("og:image", "twitter:image", "twitter:image:src"):
            if parser.meta.get(k):
                raw_imgs.append(urljoin(final_url, parser.meta[k]))
        raw_imgs.extend(seeds)
        raw_imgs.extend(parser.images)

        dedup_imgs: list[str] = []
        seen_img: set[str] = set()
        for img_url in raw_imgs:
            low = img_url.lower()
            if img_url in seen_img or low.endswith(".svg") or any(tok in low for tok in SKIP_IMAGE_TOKENS):
                continue
            seen_img.add(img_url)
            dedup_imgs.append(img_url)

        return final_url, title, combined_text, dedup_imgs[:10]
    except Exception:
        return url, "", "", seeds

async def cache_images(
    client: httpx.AsyncClient,
    candidates: list[str],
    item_hash: str,
    max_images: int,
    timeout_sec: float,
) -> list[str]:
    saved: list[str] = []
    for idx, src in enumerate(candidates):
        if len(saved) >= max_images:
            break
        if src.startswith("__LOCAL__:"):
            saved.append(src.split(":", 1)[1])
            continue
        try:
            resp = await client.get(src, timeout=timeout_sec, follow_redirects=True)
            if resp.status_code != 200:
                continue
            ct = resp.headers.get("content-type", "").split(";")[0].strip().lower()
            ext = IMAGE_EXT_MAP.get(ct)
            if not ext:
                continue
            if len(resp.content) < 3500 or len(resp.content) > 5 * 1024 * 1024:
                continue
            fname = f"{item_hash}_{idx}{ext}"
            (IMAGES_DIR / fname).write_bytes(resp.content)
            saved.append(fname)
        except Exception:
            continue
    return saved

def generate_qr_png(target_url: str, item_hash: str) -> str:
    fname = f"{item_hash}.png"
    out_path = QR_DIR / fname
    if not out_path.exists():
        qr = qrcode.QRCode(version=None, error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=6, border=2)
        qr.add_data(target_url)
        qr.make(fit=True)
        img = qr.make_image(fill_color="black", back_color="white")
        img.save(out_path)
    return fname

async def run_scrape_cycle() -> dict[str, Any]:
    if scrape_lock.locked():
        return {"status": "already_running"}

    async with scrape_lock:
        cfg = load_config()
        timeout_sec = float(cfg.get("request_timeout_sec", 12))
        max_images = int(cfg.get("max_images_per_item", 4))
        rel_keywords = cfg.get("relevance_keywords", [])
        excl_keywords = cfg.get("exclude_keywords", [])
        require_kw = bool(cfg.get("require_keyword_filter", True))
        prefer_rss = bool(cfg.get("prefer_rss_summary", True))
        noise_phrases = list(cfg.get("noise_phrases", []))
        priority_rules = cfg.get("priority_rules", {})
        llm_cfg = cfg.get("llm", {})

        new_count = 0
        try:
            async with httpx.AsyncClient(headers={"User-Agent": USER_AGENT}) as client:
                discovered: list[dict[str, Any]] = []
                for feed_cfg in cfg.get("direct_rss_feeds", []):
                    if isinstance(feed_cfg, dict):
                        discovered.extend(await fetch_direct_rss(client, feed_cfg, timeout_sec))
                for page_url in cfg.get("prl_pages", []):
                    discovered.extend(await discover_prl_links(client, page_url, timeout_sec))
                for q in cfg.get("rss_queries", []):
                    discovered.extend(await fetch_google_news_rss(client, q, timeout_sec))

                unique_batch: list[dict[str, Any]] = []
                seen_batch: set[str] = set()
                for entry in discovered:
                    u = entry["url"].strip()
                    if u in seen_batch or is_excluded(entry["raw_title"], u, excl_keywords):
                        continue
                    seen_batch.add(u)
                    unique_batch.append(entry)

                with sqlite3.connect(DB_PATH) as conn:
                    conn.execute(
                        """DELETE FROM news_items
                           WHERE (summary LIKE 'Open the QR link%' AND images_json = '[]')
                              OR LOWER(title) = 'google news'
                              OR LOWER(source_url) LIKE '%newsletter%'
                              OR LOWER(title) LIKE '%prl newsletter%'"""
                    )
                    existing_hashes = {
                        r[0] for r in conn.execute("SELECT url_hash FROM news_items").fetchall()
                    }

                unique_batch.sort(
                    key=lambda e: (
                        compute_priority_score(
                            e.get("raw_title", ""),
                            e.get("snippet", ""),
                            e.get("url", ""),
                            e.get("published_at", ""),
                            base_priority=int(e.get("base_priority", 1)),
                            rules=priority_rules,
                        ),
                        e.get("published_at", ""),
                    ),
                    reverse=True,
                )
                batch_limit = max(5, min(30, int(cfg.get("max_new_per_run", 14))))
                for entry in unique_batch[:batch_limit]:
                    u = entry["url"]
                    h = url_hash(u)
                    if h in existing_hashes:
                        continue

                    clean_snippet = clean_noise_sentences(entry["snippet"], noise_phrases)
                    if entry.get("from_direct_feed") and prefer_rss and len(clean_snippet) >= 60 and entry.get("seed_images"):
                        final_url, ext_title, body_text, img_candidates = (
                            u,
                            entry["raw_title"],
                            clean_snippet,
                            list(entry.get("seed_images") or []),
                        )
                    else:
                        final_url, ext_title, body_text, img_candidates = await extract_article(
                            client, u, h, timeout_sec, seed_images=entry.get("seed_images")
                        )
                    raw_title = (
                        entry["raw_title"]
                        if entry.get("from_direct_feed") and len(entry["raw_title"]) >= 12
                        else (ext_title or entry["raw_title"])
                    )
                    if require_kw and not entry.get("from_direct_feed"):
                        if not is_relevant_item(raw_title, f"{body_text} {clean_snippet}", final_url, rel_keywords):
                            continue

                    clean_body = clean_noise_sentences(body_text, noise_phrases)
                    if entry.get("from_direct_feed") and prefer_rss and len(clean_snippet) >= 60:
                        primary_text, fallback_text = clean_snippet, clean_body
                    else:
                        primary_text, fallback_text = clean_body, clean_snippet

                    best_text = primary_text if len(primary_text) >= len(fallback_text) else fallback_text
                    rel_llm, llm_title, llm_summary = await summarize_with_llm(
                        client, llm_cfg, raw_title, best_text, entry["source_name"], noise_phrases=noise_phrases
                    )
                    if rel_llm is False:
                        with sqlite3.connect(DB_PATH) as conn:
                            conn.execute(
                                """INSERT OR IGNORE INTO news_items
                                   (url_hash, source_url, source_name, published_at, fetched_at, raw_title, title, summary, relevant)
                                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)""",
                                (h, final_url, entry["source_name"], entry["published_at"], datetime.now(timezone.utc).isoformat(), raw_title, raw_title, ""),
                            )
                        continue

                    if llm_title and llm_summary:
                        final_title, final_summary = llm_title, llm_summary
                    else:
                        final_title, final_summary = summarize_fallback(
                            raw_title, primary_text, fallback_text, noise_phrases=noise_phrases
                        )

                    cached_imgs = await cache_images(client, img_candidates, h, max_images, timeout_sec)
                    if not final_summary and not cached_imgs:
                        continue
                    if not final_summary:
                        final_summary = "Scan the QR code to read the full story."
                    qr_fname = generate_qr_png(final_url or u, h)
                    prio = compute_priority_score(
                        final_title,
                        final_summary,
                        final_url or u,
                        entry["published_at"],
                        base_priority=int(entry.get("base_priority", 1)),
                        rules=priority_rules,
                    )

                    with sqlite3.connect(DB_PATH) as conn:
                        conn.execute(
                            """INSERT OR IGNORE INTO news_items
                               (url_hash, source_url, source_name, published_at, fetched_at, raw_title, title, summary, images_json, qr_filename, relevant, priority)
                               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)""",
                            (
                                h,
                                final_url or u,
                                entry["source_name"],
                                entry["published_at"],
                                datetime.now(timezone.utc).isoformat(),
                                raw_title,
                                final_title,
                                final_summary,
                                json.dumps(cached_imgs),
                                qr_fname,
                                prio,
                            ),
                        )
                    new_count += 1
                    existing_hashes.add(h)

            scrape_state["last_run"] = datetime.now().isoformat()
            scrape_state["last_status"] = "ok"
            scrape_state["last_error"] = None
            scrape_state["new_items_last_run"] = new_count
            return {"status": "ok", "new_items": new_count}
        except Exception as exc:
            scrape_state["last_run"] = datetime.now().isoformat()
            scrape_state["last_status"] = "error"
            scrape_state["last_error"] = str(exc)
            return {"status": "error", "detail": str(exc)}

async def scheduler_loop() -> None:
    await asyncio.sleep(20)
    consecutive_empty = 0
    while True:
        res = await run_scrape_cycle()
        cfg = load_config()
        interval_min = max(15, int(cfg.get("scrape_interval_minutes", 120)))
        if res.get("status") != "ok" or (res.get("new_items", 0) == 0 and consecutive_empty < 3):
            consecutive_empty += 1
            await asyncio.sleep(180)
        else:
            consecutive_empty = 0
            await asyncio.sleep(interval_min * 60)

@asynccontextmanager
async def lifespan(_app: FastAPI):
    task = asyncio.create_task(scheduler_loop())
    try:
        yield
    finally:
        task.cancel()

app = FastAPI(title="PRL News Scraper Service", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)
app.mount("/media", StaticFiles(directory=IMAGES_DIR), name="media")
app.mount("/qr", StaticFiles(directory=QR_DIR), name="qr")

@app.get("/api/news")
async def get_news():
    cfg = load_config()
    limit = max(1, min(30, int(cfg.get("max_items", 10))))
    base_url = str(cfg.get("public_base_url", f"http://127.0.0.1:{cfg.get('port', 8001)}")).rstrip("/")
    priority_rules = cfg.get("priority_rules", {})
    feed_prio_map = {
        str(f.get("name", "")).strip().lower(): int(f.get("priority", 1))
        for f in cfg.get("direct_rss_feeds", [])
        if isinstance(f, dict) and f.get("name")
    }

    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """SELECT * FROM news_items
               WHERE relevant = 1 AND hidden = 0
                 AND LOWER(source_url) NOT LIKE '%newsletter%'
                 AND LOWER(title) NOT LIKE '%prl newsletter%'
               ORDER BY published_at DESC, fetched_at DESC
               LIMIT 300"""
        ).fetchall()

    ranked = []
    for r in rows:
        src = (r["source_name"] or "").strip()
        base_p = feed_prio_map.get(src.lower(), int(r["priority"] or 1))
        score = compute_priority_score(
            r["title"], r["summary"], r["source_url"], r["published_at"], base_priority=base_p, rules=priority_rules
        )
        ranked.append((score, r["published_at"] or "", r["fetched_at"] or "", r))
    ranked.sort(key=lambda tup: (tup[0], tup[1], tup[2]), reverse=True)

    max_per_source = max(1, int(cfg.get("max_per_source", 3)))
    source_counts: dict[str, int] = {}
    selected: list[tuple[int, str, str, sqlite3.Row]] = []
    overflow: list[tuple[int, str, str, sqlite3.Row]] = []
    for entry in ranked:
        src_key = (entry[3]["source_name"] or "").strip().lower()
        if source_counts.get(src_key, 0) < max_per_source:
            source_counts[src_key] = source_counts.get(src_key, 0) + 1
            selected.append(entry)
        else:
            overflow.append(entry)
    final_rows = (selected + overflow)[:limit]

    items = []
    for score, _, _, r in final_rows:
        imgs = json.loads(r["images_json"] or "[]")
        items.append({
            "id": r["url_hash"],
            "title": r["title"],
            "summary": r["summary"],
            "source": r["source_name"],
            "published": r["published_at"],
            "priority": score,
            "source_url": r["source_url"],
            "images": [f"{base_url}/media/{fn}" for fn in imgs],
            "qr_url": f"{base_url}/qr/{r['qr_filename']}" if r["qr_filename"] else "",
        })

    return {
        "type": "news_cards",
        "updated_at": scrape_state["last_run"],
        "items": items,
    }

@app.post("/api/refresh")
async def trigger_refresh():
    if not scrape_lock.locked():
        asyncio.create_task(run_scrape_cycle())
        return {"ok": True, "started": True}
    return {"ok": True, "started": False, "detail": "Scrape already in progress"}

@app.post("/api/reset-cache")
async def reset_and_refresh():
    if scrape_lock.locked():
        return {"ok": False, "detail": "Scrape already in progress"}
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("DELETE FROM news_items")
    asyncio.create_task(run_scrape_cycle())
    return {"ok": True, "started": True}

@app.get("/health")
async def health():
    with sqlite3.connect(DB_PATH) as conn:
        total = conn.execute("SELECT COUNT(*) FROM news_items WHERE relevant = 1 AND hidden = 0").fetchone()[0]
    return {"ok": True, "cached_items": total, "cpu_temp_c": get_cpu_temp_c(), **scrape_state}

if __name__ == "__main__":
    cfg = load_config()
    uvicorn.run("scraper:app", host=cfg.get("host", "0.0.0.0"), port=int(cfg.get("port", 8001)))
