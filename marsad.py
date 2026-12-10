#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
مرصد — طبقة البيانات المشتركة لكل أدوات محمد.

بيجمع من مصادر مفتوحة (بدون تسجيل دخول)، بيخزن في قاعدة بيانات واحدة محلية،
وبيحسب الأرقام بكود — مش بتخمين — وبيكتب تقرير يومي وصفحة بتتفتح في المتصفح.

كل رقم بيطلع معاه "الأساس": عدد العناصر اللي اتحسب عليها، الفترة، والمصادر.

تشغيل:
    python marsad.py collect --once     # دورة جمع واحدة
    python marsad.py daemon             # يجمع باستمرار (ده اللي run.bat بيعمله)
    python marsad.py report             # يكتب تقرير اليوم
    python marsad.py dashboard          # يبني صفحة الأرقام
    python marsad.py query "SELECT ..." # أي أداة تانية تقرا من المخزن
    python marsad.py export             # تصدير JSON لكل الأدوات التانية
    python marsad.py status             # حالة المصادر
"""

import argparse
import hashlib
import html
import json
import logging
import os
import re
import sqlite3
import statistics
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
REPORTS_DIR = ROOT / "reports"
LOGS_DIR = ROOT / "logs"
DB_PATH = DATA_DIR / "marsad.db"
CONFIG_PATH = ROOT / "config.json"
DASHBOARD_PATH = ROOT / "dashboard.html"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
MIN_N = 5          # أقل عدد عناصر نقدر نبني عليه رقم
try:
    import analyse as analysis
except Exception:          # لو الملف مش موجود، الأداة تكمل من غيره
    analysis = None

SCHEMA_VERSION = 1

# ---------------------------------------------------------------- utilities

def now_utc():
    return datetime.now(timezone.utc)


def iso(dt):
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def parse_iso(s):
    if not s:
        return None
    try:
        v = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if v.tzinfo is None:
            v = v.replace(tzinfo=timezone.utc)
        return v
    except Exception:
        return None


def local_day(dt=None):
    dt = dt or now_utc()
    return dt.astimezone().date().isoformat()


def today_local():
    return datetime.now().astimezone().date()


def setup_logging(verbose=False):
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    logfile = LOGS_DIR / "collector.log"
    if logfile.exists() and logfile.stat().st_size > 4 * 1024 * 1024:
        try:
            logfile.replace(LOGS_DIR / "collector.old.log")
        except Exception:
            pass
    handlers = [logging.FileHandler(logfile, encoding="utf-8")]
    if verbose:
        handlers.append(logging.StreamHandler(sys.stdout))
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=handlers,
        force=True,
    )
    return logging.getLogger("marsad")


AR_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")


def to_western_digits(s):
    return (s or "").translate(AR_DIGITS)


AR_DIACRITICS = re.compile(r"[\u0617-\u061A\u064B-\u0652\u0670\u0640]")


def norm_ar(s):
    """تطبيع بسيط للنص العربي للمطابقة: من غير تشكيل، وألف/يا/تا مربوطة موحدة."""
    s = unicodedata.normalize("NFKC", s or "")
    s = AR_DIACRITICS.sub("", s)
    s = s.replace("أ", "ا").replace("إ", "ا").replace("آ", "ا")
    s = s.replace("ى", "ي").replace("ة", "ه").replace("ؤ", "و").replace("ئ", "ي")
    s = re.sub(r"\s+", " ", s)
    return s.lower().strip()


def parse_count(text):
    """'2,841,034 مشاهدة' / '1.2M views' / '45 ألف مشاهدة' -> int"""
    if text is None:
        return None
    if isinstance(text, (int, float)):
        return int(text)
    s = to_western_digits(str(text)).replace("\u200f", "").replace("\u200e", "")
    m = re.search(r"(\d[\d,\.\s]*)\s*(ألف|الف|مليون|مليار|K|M|B|thousand|million|billion)?", s, re.I)
    if not m:
        return None
    raw = m.group(1).replace(" ", "")
    unit = (m.group(2) or "").lower()
    mult = 1
    if unit in ("ألف", "الف", "k", "thousand"):
        mult = 1_000
    elif unit in ("مليون", "m", "million"):
        mult = 1_000_000
    elif unit in ("مليار", "b", "billion"):
        mult = 1_000_000_000
    # فاصل الآلاف: لو فيه فاصلة وبعدها 3 أرقام بالظبط يبقى فاصل آلاف
    if "," in raw and "." in raw:
        if raw.rfind(",") > raw.rfind("."):
            raw = raw.replace(".", "").replace(",", ".")
        else:
            raw = raw.replace(",", "")
    elif "," in raw:
        parts = raw.split(",")
        if all(len(p) == 3 for p in parts[1:]):
            raw = "".join(parts)
        else:
            raw = raw.replace(",", ".")
    try:
        return int(float(raw) * mult)
    except Exception:
        return None


REL_UNITS_AR = {
    "ثانية": 1 / 86400, "ثواني": 1 / 86400, "دقيقة": 1 / 1440, "دقايق": 1 / 1440,
    "دقائق": 1 / 1440, "ساعة": 1 / 24, "ساعات": 1 / 24, "يوم": 1, "أيام": 1, "ايام": 1,
    "أسبوع": 7, "اسبوع": 7, "أسابيع": 7, "اسابيع": 7, "شهر": 30, "أشهر": 30, "اشهر": 30,
    "شهور": 30, "سنة": 365, "سنوات": 365, "عام": 365, "أعوام": 365,
}
REL_UNITS_EN = {
    "second": 1 / 86400, "seconds": 1 / 86400, "minute": 1 / 1440, "minutes": 1 / 1440,
    "hour": 1 / 24, "hours": 1 / 24, "day": 1, "days": 1, "week": 7, "weeks": 7,
    "month": 30, "months": 30, "year": 365, "years": 365,
}


def parse_relative_date(text, ref=None):
    """'قبل 4 سنوات' / '3 months ago' -> (datetime, approximate=True)"""
    if not text:
        return None, True
    ref = ref or now_utc()
    words = re.findall(r"\d+|[A-Za-z\u0600-\u06FF]+", to_western_digits(text))
    for i, w in enumerate(words):
        key = w if w in REL_UNITS_AR else w.lower()
        days = REL_UNITS_AR.get(key) or REL_UNITS_EN.get(key)
        if days is None:
            continue
        n = 1
        if i > 0 and words[i - 1].isdigit():
            n = int(words[i - 1])
        return ref - timedelta(days=days * n), True
    return None, True


def strip_html(s, limit=None):
    if not s:
        return ""
    s = re.sub(r"<script.*?</script>", " ", s, flags=re.S | re.I)
    s = re.sub(r"<style.*?</style>", " ", s, flags=re.S | re.I)
    s = re.sub(r"<[^>]+>", " ", s)
    s = html.unescape(s)
    s = re.sub(r"\s+", " ", s).strip()
    if limit:
        s = s[:limit]
    return s


def detect_lang(text):
    if not text:
        return None
    ar = len(re.findall(r"[\u0600-\u06FF]", text))
    la = len(re.findall(r"[A-Za-z]", text))
    if ar == 0 and la == 0:
        return None
    return "ar" if ar >= la else "en"


# ---------------------------------------------------------------- config

DEFAULT_CONFIG = {
    "version": 1,
    "collection": {
        "min_host_gap_seconds": 3.0,
        "request_timeout_seconds": 25,
        "max_items_per_source_per_cycle": 120,
        "sleep_between_sources_seconds": 2,
    },
    "thresholds": {"min_items_for_number": MIN_N},
    "tags": [],
    "sources": [],
}


def load_config():
    global MIN_N
    if not CONFIG_PATH.exists():
        return DEFAULT_CONFIG
    with open(CONFIG_PATH, encoding="utf-8") as f:
        cfg = json.load(f)
    for k, v in DEFAULT_CONFIG.items():
        cfg.setdefault(k, v)
    try:
        MIN_N = int(cfg.get("thresholds", {}).get("min_items_for_number", MIN_N))
    except Exception:
        pass
    return cfg


# ---------------------------------------------------------------- http

_HOST_LAST = {}


def polite_wait(url, min_gap):
    host = urllib.parse.urlparse(url).netloc
    last = _HOST_LAST.get(host)
    if last is not None:
        delta = min_gap - (time.monotonic() - last)
        if delta > 0:
            time.sleep(delta)
    _HOST_LAST[host] = time.monotonic()


class FetchError(Exception):
    pass


def http_get(url, cfg, accept_lang=None, referer=None, allow_redirects=True):
    """طلب GET واحد. بيرجع (status, bytes). بيمشي على أصول: مهلة، UA واضح، فاصل بين الطلبات."""
    coll = cfg.get("collection", {})
    min_gap = float(coll.get("min_host_gap_seconds", 3.0))
    timeout = float(coll.get("request_timeout_seconds", 25))
    polite_wait(url, min_gap)
    headers = {
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": accept_lang or "ar,en;q=0.8",
        "Connection": "close",
    }
    if referer:
        headers["Referer"] = referer
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        body = b""
        try:
            body = e.read()
        except Exception:
            pass
        return e.code, body
    except Exception as e:
        raise FetchError(f"{type(e).__name__}: {e}") from e


def http_get_text(url, cfg, **kw):
    status, body = http_get(url, cfg, **kw)
    if status in (403, 429, 401):
        raise FetchError(f"HTTP {status} — المصدر رفض الطلب")
    if status >= 400:
        raise FetchError(f"HTTP {status}")
    for enc in ("utf-8", "utf-8-sig", "cp1256", "latin-1"):
        try:
            return body.decode(enc)
        except UnicodeDecodeError:
            continue
    return body.decode("utf-8", errors="replace")


# ---------------------------------------------------------------- database

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);

CREATE TABLE IF NOT EXISTS sources (
    key TEXT PRIMARY KEY,
    kind TEXT,
    label_ar TEXT,
    enabled INTEGER DEFAULT 1,
    interval_minutes INTEGER DEFAULT 120
);

CREATE TABLE IF NOT EXISTS source_state (
    source_key TEXT PRIMARY KEY,
    last_run_at TEXT,
    last_ok_at TEXT,
    last_error TEXT,
    consecutive_failures INTEGER DEFAULT 0,
    blocked_until TEXT,
    last_warning TEXT,
    total_items INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_key TEXT NOT NULL,
    external_id TEXT NOT NULL,
    kind TEXT,
    url TEXT,
    title TEXT,
    author TEXT,
    published_at TEXT,
    published_approx INTEGER DEFAULT 0,
    collected_at TEXT NOT NULL,
    day_local TEXT NOT NULL,
    lang TEXT,
    text TEXT,
    raw TEXT,
    UNIQUE (source_key, external_id)
);
CREATE INDEX IF NOT EXISTS idx_items_day ON items(day_local);
CREATE INDEX IF NOT EXISTS idx_items_pub ON items(published_at);
CREATE INDEX IF NOT EXISTS idx_items_kind ON items(kind);

CREATE TABLE IF NOT EXISTS metrics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    value REAL,
    unit TEXT,
    measured_at TEXT NOT NULL,
    basis TEXT
);
CREATE INDEX IF NOT EXISTS idx_metrics_item ON metrics(item_id, name, measured_at);

CREATE TABLE IF NOT EXISTS tags (
    item_id INTEGER NOT NULL,
    tag TEXT NOT NULL,
    terms TEXT,
    PRIMARY KEY (item_id, tag)
);
CREATE INDEX IF NOT EXISTS idx_tags_tag ON tags(tag);

CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    source_key TEXT,
    requests INTEGER DEFAULT 0,
    items_seen INTEGER DEFAULT 0,
    items_new INTEGER DEFAULT 0,
    error TEXT
);
"""

VIEWS = """
DROP VIEW IF EXISTS v_latest_metrics;
CREATE VIEW v_latest_metrics AS
SELECT m.item_id, m.name, m.value, m.unit, m.measured_at
FROM metrics m
JOIN (SELECT item_id, name, MAX(measured_at) AS mx FROM metrics GROUP BY item_id, name) l
  ON l.item_id = m.item_id AND l.name = m.name AND l.mx = m.measured_at;

DROP VIEW IF EXISTS v_items;
CREATE VIEW v_items AS
SELECT i.id, i.source_key, i.kind, i.url, i.title, i.author,
       i.published_at, i.collected_at, i.day_local, i.lang
FROM items i;

DROP VIEW IF EXISTS v_items_metrics;
CREATE VIEW v_items_metrics AS
SELECT i.id, i.source_key, i.kind, i.url, i.title, i.author, i.published_at,
       i.collected_at, i.day_local, i.lang,
       MAX(CASE WHEN m.name = 'views' THEN m.value END) AS views,
       MAX(CASE WHEN m.name = 'likes' THEN m.value END) AS likes,
       MAX(CASE WHEN m.name = 'comments' THEN m.value END) AS comments,
       MAX(CASE WHEN m.name = 'score' THEN m.value END) AS score
FROM items i LEFT JOIN v_latest_metrics m ON m.item_id = i.id
GROUP BY i.id;

DROP VIEW IF EXISTS v_topic_daily;
CREATE VIEW v_topic_daily AS
SELECT t.tag, i.day_local AS day, COUNT(*) AS n
FROM tags t JOIN items i ON i.id = t.item_id
GROUP BY t.tag, i.day_local;
"""


def connect():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    try:
        conn.execute("ALTER TABLE source_state ADD COLUMN last_warning TEXT")
        conn.commit()
    except Exception:
        pass
    cur = conn.execute("SELECT value FROM meta WHERE key='schema_version'")
    row = cur.fetchone()
    if row is None:
        conn.execute("INSERT INTO meta(key,value) VALUES('schema_version',?)", (str(SCHEMA_VERSION),))
        conn.commit()
    conn.executescript(VIEWS)
    conn.commit()
    return conn


def sync_sources(conn, cfg):
    for src in cfg.get("sources", []):
        conn.execute(
            "INSERT INTO sources(key,kind,label_ar,enabled,interval_minutes) VALUES(?,?,?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET kind=excluded.kind, label_ar=excluded.label_ar, "
            "enabled=excluded.enabled, interval_minutes=excluded.interval_minutes",
            (src["key"], src.get("kind"), src.get("label_ar", src["key"]),
             1 if src.get("enabled", True) else 0, int(src.get("interval_minutes", 120))),
        )
        conn.execute("INSERT OR IGNORE INTO source_state(source_key) VALUES(?)", (src["key"],))
    conn.commit()


def state_of(conn, key):
    row = conn.execute("SELECT * FROM source_state WHERE source_key=?", (key,)).fetchone()
    return dict(row) if row else {}


def is_due(conn, src):
    st = state_of(conn, src["key"])
    if st.get("blocked_until"):
        b = parse_iso(st["blocked_until"])
        if b and b > now_utc():
            return False
    last = parse_iso(st.get("last_run_at"))
    if last is None:
        return True
    return now_utc() - last >= timedelta(minutes=int(src.get("interval_minutes", 120)))


# ---------------------------------------------------------------- tagging

def match_tags(cfg, text):
    """بيرجع [(tag, 'terms')] للموضوعات اللي اتلاقت في النص."""
    if not text:
        return []
    hay = norm_ar(text)
    out = []
    for tag in cfg.get("tags", []):
        hits = []
        for term in tag.get("terms", []):
            t = norm_ar(term)
            if not t:
                continue
            if len(t) <= 4 and re.match(r"^[a-z]+$", t):
                if re.search(r"\b" + re.escape(t) + r"\b", hay):
                    hits.append(term)
            elif t in hay:
                hits.append(term)
        if hits:
            out.append((tag["tag"], ", ".join(sorted(set(hits))[:4])))
    return out


# ---------------------------------------------------------------- storing

def store_item(conn, cfg, source_key, it, log):
    ext = str(it["external_id"])
    collected = iso(now_utc())
    day = local_day()
    row = conn.execute(
        "SELECT id FROM items WHERE source_key=? AND external_id=?", (source_key, ext)
    ).fetchone()
    is_new = row is None
    if is_new:
        cur = conn.execute(
            "INSERT INTO items(source_key,external_id,kind,url,title,author,published_at,"
            "published_approx,collected_at,day_local,lang,text,raw) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (source_key, ext, it.get("kind"), it.get("url"), (it.get("title") or "")[:500],
             (it.get("author") or None), it.get("published_at"),
             1 if it.get("published_approx") else 0, collected, day,
             it.get("lang") or detect_lang((it.get("title") or "") + " " + (it.get("text") or "")),
             (it.get("text") or "")[:8000],
             json.dumps(it.get("raw") or {}, ensure_ascii=False)[:20000]),
        )
        item_id = cur.lastrowid
    else:
        item_id = row["id"]
        conn.execute(
            "UPDATE items SET url=COALESCE(?,url), title=COALESCE(?,title), "
            "published_at=COALESCE(?,published_at) WHERE id=?",
            (it.get("url"), it.get("title"), it.get("published_at"), item_id),
        )
    for m in it.get("metrics") or []:
        if m.get("value") is None:
            continue
        conn.execute(
            "INSERT INTO metrics(item_id,name,value,unit,measured_at,basis) VALUES(?,?,?,?,?,?)",
            (item_id, m["name"], float(m["value"]), m.get("unit", "count"), collected,
             m.get("basis", "")),
        )
    for tag, terms in match_tags(cfg, (it.get("title") or "") + " " + (it.get("text") or "")):
        conn.execute("INSERT OR REPLACE INTO tags(item_id,tag,terms) VALUES(?,?,?)",
                     (item_id, tag, terms))
    return is_new


# ---------------------------------------------------------------- collectors

def parse_feed(text):
    """RSS 2.0 أو Atom -> list of dicts"""
    import xml.etree.ElementTree as ET
    out = []
    try:
        root = ET.fromstring(text.encode("utf-8") if isinstance(text, str) else text)
    except Exception:
        # بعض الملفات فيها بايتات زيادة قبل XML
        m = re.search(r"<(\?xml|rss|feed)", text)
        if not m:
            return out
        try:
            root = ET.fromstring(text[m.start():].encode("utf-8"))
        except Exception:
            return out

    def local(tag):
        return tag.split("}")[-1].lower()

    def child(node, *names):
        for c in node:
            if local(c.tag) in names:
                return c
        return None

    entries = []
    for node in root.iter():
        if local(node.tag) in ("item", "entry"):
            entries.append(node)
    for e in entries:
        d = {}
        for c in e:
            ln = local(c.tag)
            if ln in ("title", "summary", "content", "description"):
                d.setdefault(ln, "").__str__()
                val = "".join(c.itertext()).strip()
                if val:
                    d[ln] = val
            elif ln == "link":
                href = c.get("href") or (c.text or "").strip()
                if href and not d.get("link"):
                    d["link"] = href
            elif ln in ("pubdate", "published", "updated", "date"):
                if not d.get("published"):
                    d["published"] = (c.text or "").strip()
            elif ln in ("creator", "author", "name"):
                if not d.get("author"):
                    d["author"] = "".join(c.itertext()).strip()
            elif ln == "guid":
                d["guid"] = (c.text or "").strip()
            elif ln == "source":
                d["source_name"] = (c.text or "").strip()
            elif ln == "id" and not d.get("guid"):
                d["guid"] = (c.text or "").strip()
        if d.get("title") or d.get("link"):
            out.append(d)
    return out


def parse_feed_date(s):
    if not s:
        return None
    s = s.strip()
    fmts = [
        "%a, %d %b %Y %H:%M:%S %z", "%a, %d %b %Y %H:%M:%S %Z",
        "%a, %d %b %Y %H:%M %z", "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%SZ",
        "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d",
        "%a, %d %b %Y %H:%M:%S",
    ]
    for f in fmts:
        try:
            dt = datetime.strptime(s, f)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt
        except Exception:
            continue
    try:
        return parse_iso(s)
    except Exception:
        return None


def feed_items(cfg, src, url, label, log):
    text = http_get_text(url, cfg)
    entries = parse_feed(text)
    items = []
    for e in entries:
        link = e.get("link") or e.get("guid") or ""
        title = strip_html(e.get("title", ""), 300)
        if not link or not title:
            continue
        pub = parse_feed_date(e.get("published"))
        body = strip_html(e.get("content") or e.get("description") or e.get("summary") or "", 6000)
        ext = e.get("guid") or link
        items.append({
            "external_id": hashlib.sha1(ext.encode("utf-8")).hexdigest()[:24],
            "kind": "article",
            "url": link,
            "title": title,
            "author": (e.get("author") or label or "")[:120] or None,
            "published_at": iso(pub) if pub else None,
            "published_approx": False if pub else True,
            "text": body,
            "lang": detect_lang(title + " " + body[:400]),
            "raw": {"feed": label, "feed_url": url, "source_name": e.get("source_name")},
            "metrics": [],
        })
    return items


def collect_rss(cfg, src, log):
    """كل الـfeeds في المصدر. بيرجع (requests, items, errors)."""
    requests, items, errors = 0, [], []
    for feed in src.get("feeds", []):
        label = feed.get("label", feed["url"])
        try:
            got = feed_items(cfg, src, feed["url"], label, log)
            requests += 1
            items.extend(got)
            log.info("rss %s: %d عنصر", label, len(got))
        except FetchError as e:
            errors.append(f"{label}: {e}")
            log.warning("rss %s فشل: %s", label, e)
        except Exception as e:
            errors.append(f"{label}: {type(e).__name__}: {e}")
            log.warning("rss %s فشل: %s", label, e)
    return requests, items, errors


def collect_google_news(cfg, src, log):
    """Google News RSS: خلاصة رسمية مفتوحة، من غير مفتاح ولا حساب."""
    requests, items, errors = 0, [], []
    hl = src.get("hl", "ar")
    gl = src.get("gl", "EG")
    ceid = src.get("ceid", gl + ":" + hl)
    queries = list(src.get("queries", []))
    maxq = int(src.get("max_queries_per_cycle", 4))
    if queries:
        off = int(time.time() // 1800) % len(queries)
        queries = (queries[off:] + queries[:off])[:maxq]
    per_query = []
    for q in queries:
        url = ("https://news.google.com/rss/search?q=" + urllib.parse.quote_plus(q) +
               "&hl=" + hl + "&gl=" + gl + "&ceid=" + ceid)
        batch = []
        try:
            text = http_get_text(url, cfg, accept_lang=hl + ",en;q=0.7")
            requests += 1
            entries = parse_feed(text)
            n = 0
            for e in entries:
                link = e.get("link") or ""
                title = strip_html(e.get("title", ""), 300)
                if not link or not title:
                    continue
                src_name = e.get("source_name") or ""
                clean_title = title
                if src_name and title.endswith(" - " + src_name):
                    clean_title = title[: -(len(src_name) + 3)].strip()
                pub = parse_feed_date(e.get("published"))
                body = strip_html(e.get("description") or "", 4000)
                batch.append({
                    "external_id": hashlib.sha1((e.get("guid") or link).encode("utf-8")).hexdigest()[:24],
                    "kind": "news",
                    "url": link,
                    "title": clean_title,
                    "author": src_name or None,
                    "published_at": iso(pub) if pub else None,
                    "published_approx": False if pub else True,
                    "text": body,
                    "lang": detect_lang(clean_title + " " + body[:300]) or hl,
                    "raw": {"query": q, "publisher": src_name},
                    "metrics": [],
                })
                n += 1
            per_query.append(batch)
            log.info("google_news [%s]: %d عنصر", q, n)
        except FetchError as e:
            errors.append(q + ": " + str(e))
            log.warning("google_news [%s] فشل: %s", q, e)
            if "429" in str(e) or "403" in str(e):
                errors.append("وقفت بقية استعلامات جوجل نيوز في الدورة دي بعد الرفض")
                break
        except Exception as e:
            errors.append(f"{q}: {type(e).__name__}: {e}")
            log.warning("google_news [%s] فشل: %s", q, e)
    # توزيع العناصر بين الاستعلامات بدل ما أول استعلام ياكل الحد كله
    seen = set()
    idx = 0
    while per_query:
        progressed = False
        for batch in list(per_query):
            if idx < len(batch):
                progressed = True
                it = batch[idx]
                if it["external_id"] not in seen:
                    seen.add(it["external_id"])
                    items.append(it)
        if not progressed:
            break
        idx += 1
    return requests, items, errors


# ---------- يوتيوب

def _walk(obj, key, out):
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == key:
                out.append(v)
            else:
                _walk(v, key, out)
    elif isinstance(obj, list):
        for v in obj:
            _walk(v, key, out)


def yt_search(cfg, query, hl="ar", gl="EG"):
    url = ("https://www.youtube.com/results?search_query=" + urllib.parse.quote_plus(query) +
           "&sp=EgIQAQ%253D%253D&hl=" + hl + "&gl=" + gl)
    text = http_get_text(url, cfg, accept_lang=hl + ",en;q=0.7")
    m = re.search(r"var ytInitialData\s*=\s*(\{.*?\});\s*</script>", text, re.S)
    if not m:
        raise FetchError("صفحة نتايج يوتيوب جت بشكل مختلف (مفيش ytInitialData)")
    data = json.loads(m.group(1))
    vids = []
    _walk(data, "videoRenderer", vids)
    out = []
    for v in vids:
        vid = v.get("videoId")
        if not vid:
            continue
        try:
            title = v["title"]["runs"][0]["text"]
        except Exception:
            title = (v.get("title") or {}).get("simpleText", "")
        views = None
        vc = v.get("viewCountText") or {}
        if isinstance(vc, dict):
            views = parse_count(vc.get("simpleText") or ((vc.get("runs") or [{}])[0].get("text")))
        channel, channel_url = None, None
        try:
            run = (v.get("longBylineText") or v.get("ownerText"))["runs"][0]
            channel = run["text"]
            channel_url = run.get("navigationEndpoint", {}).get("commandMetadata", {}) \
                .get("webCommandMetadata", {}).get("url")
        except Exception:
            pass
        pub_txt = (v.get("publishedTimeText") or {}).get("simpleText")
        pub, approx = parse_relative_date(pub_txt)
        length = None
        try:
            length = v["lengthText"]["simpleText"]
        except Exception:
            try:
                length = v["lengthText"]["accessibility"]["accessibilityData"]["label"]
            except Exception:
                pass
        out.append({
            "video_id": vid, "title": title, "views_seen": views,
            "channel": channel, "channel_url": channel_url,
            "published_at": iso(pub) if pub else None, "published_approx": approx,
            "published_text": pub_txt, "length": length, "query": query,
        })
    return out


def yt_watch_stats(cfg, video_id, hl="ar"):
    url = "https://www.youtube.com/watch?v=" + video_id + "&hl=" + hl
    text = http_get_text(url, cfg, accept_lang=hl + ",en;q=0.7")
    views = re.search(r'"viewCount":"(\d+)"', text)
    likes = re.search(r'"likeCount":"(\d+)"', text)
    pub = re.search(r'"publishDate":"([^"]+)"', text)
    comments = re.search(r'"commentCount":\{"simpleText":"([^"]+)"', text)
    title = re.search(r"<title>([^<]*)</title>", text)
    if title and title.group(1).strip().endswith("- YouTube"):
        title_text = title.group(1).strip()[:-9].strip()
    else:
        title_text = None
    return {
        "views": int(views.group(1)) if views else None,
        "likes": int(likes.group(1)) if likes else None,
        "comments": parse_count(comments.group(1)) if comments else None,
        "published_at": pub.group(1) if pub else None,
        "title": html.unescape(title_text) if title_text else None,
    }


def collect_youtube(cfg, src, log):
    requests, items, errors = 0, [], []
    max_per_query = int(src.get("max_videos_per_query", 8))
    enrich_top = int(src.get("enrich_top_per_query", 5))
    hl_default = src.get("hl", "ar")
    queries_ar = src.get("queries_ar", [])
    queries_en = src.get("queries_en", [])
    seen_ids = {}
    for q, hl in [(q, "ar") for q in queries_ar] + [(q, "en") for q in queries_en]:
        try:
            vids = yt_search(cfg, q, hl=hl, gl=src.get("gl", "EG"))
            requests += 1
            log.info("youtube [%s]: %d نتيجة", q, len(vids))
        except FetchError as e:
            errors.append("بحث " + q + ": " + str(e))
            log.warning("youtube بحث [%s] فشل: %s", q, e)
            continue
        except Exception as e:
            errors.append("بحث " + q + ": " + type(e).__name__ + ": " + str(e))
            continue
        for v in vids[:max_per_query]:
            if v["video_id"] not in seen_ids:
                seen_ids[v["video_id"]] = v
    enriched = 0
    order = sorted(seen_ids.values(), key=lambda v: (v.get("views_seen") or -1), reverse=True)
    for v in order:
        vid = v["video_id"]
        metrics = []
        stats = {}
        if enriched < enrich_top:
            try:
                stats = yt_watch_stats(cfg, vid, hl=hl_default)
                requests += 1
                enriched += 1
            except Exception as e:
                log.warning("youtube watch %s فشل: %s", vid, e)
                stats = {}
        views = stats.get("views") or v.get("views_seen")
        if views is not None:
            metrics.append({"name": "views", "value": views, "unit": "count",
                            "basis": "صفحة الفيديو على يوتيوب" if stats.get("views") is not None
                            else "نتيجة البحث على يوتيوب (رقم تقريبي)"})
        if stats.get("likes") is not None:
            metrics.append({"name": "likes", "value": stats["likes"], "unit": "count",
                            "basis": "صفحة الفيديو على يوتيوب"})
        if stats.get("comments") is not None:
            metrics.append({"name": "comments", "value": stats["comments"], "unit": "count",
                            "basis": "صفحة الفيديو على يوتيوب"})
        published = stats.get("published_at") or v.get("published_at")
        items.append({
            "external_id": vid,
            "kind": "video",
            "url": "https://www.youtube.com/watch?v=" + vid,
            "title": stats.get("title") or v["title"],
            "author": v.get("channel"),
            "published_at": published,
            "published_approx": bool(v.get("published_approx")) and not stats.get("published_at"),
            "text": "",
            "lang": detect_lang(v["title"]),
            "raw": {k: v.get(k) for k in ("channel", "channel_url", "length", "query",
                                          "published_text", "views_seen")},
            "metrics": metrics,
        })
    return requests, items, errors


# ---------- ريديت

def collect_reddit(cfg, src, log):
    requests, items, errors = 0, [], []
    targets = []
    for sub in src.get("subs", []):
        targets.append(("https://www.reddit.com/r/" + sub + "/new.json?limit=50&raw_json=1",
                        "r/" + sub))
    for q in src.get("queries", []):
        targets.append(("https://www.reddit.com/search.json?q=" + urllib.parse.quote_plus(q) +
                        "&sort=new&limit=50&raw_json=1", "بحث " + q))
    for url, label in targets:
        try:
            text = http_get_text(url, cfg, accept_lang="en")
            requests += 1
            data = json.loads(text)
            children = (data.get("data") or {}).get("children", [])
            n = 0
            for ch in children:
                d = ch.get("data") or {}
                if not d.get("id"):
                    continue
                body = (d.get("selftext") or "")[:4000]
                items.append({
                    "external_id": d["id"],
                    "kind": "post",
                    "url": "https://www.reddit.com" + (d.get("permalink") or ""),
                    "title": (d.get("title") or "")[:500],
                    "author": d.get("author"),
                    "published_at": iso(datetime.fromtimestamp(d["created_utc"], tz=timezone.utc))
                    if d.get("created_utc") else None,
                    "published_approx": False,
                    "text": body,
                    "lang": detect_lang((d.get("title") or "") + " " + body[:300]),
                    "raw": {"subreddit": d.get("subreddit"), "label": label,
                            "upvote_ratio": d.get("upvote_ratio")},
                    "metrics": [
                        {"name": "score", "value": d.get("score"), "unit": "points",
                         "basis": "Reddit JSON"},
                        {"name": "comments", "value": d.get("num_comments"), "unit": "count",
                         "basis": "Reddit JSON"},
                    ],
                })
                n += 1
            log.info("reddit %s: %d بوست", label, n)
        except FetchError as e:
            errors.append(label + ": " + str(e))
            log.warning("reddit %s فشل: %s", label, e)
        except Exception as e:
            errors.append(label + ": " + type(e).__name__ + ": " + str(e))
            log.warning("reddit %s فشل: %s", label, e)
    return requests, items, errors


# ---------- Hacker News (API عام مفتوح)

def collect_hn(cfg, src, log):
    requests, items, errors = 0, [], []
    for q in src.get("queries", []):
        url = ("https://hn.algolia.com/api/v1/search_by_date?tags=story&hitsPerPage=30&query=" +
               urllib.parse.quote_plus(q))
        try:
            text = http_get_text(url, cfg, accept_lang="en")
            requests += 1
            data = json.loads(text)
            n = 0
            for h in data.get("hits", []):
                if not h.get("objectID"):
                    continue
                pub = parse_iso(h.get("created_at"))
                items.append({
                    "external_id": "hn-" + h["objectID"],
                    "kind": "post",
                    "url": h.get("url") or ("https://news.ycombinator.com/item?id=" + h["objectID"]),
                    "title": (h.get("title") or "")[:500],
                    "author": h.get("author"),
                    "published_at": iso(pub) if pub else None,
                    "published_approx": False,
                    "text": strip_html(h.get("story_text") or "", 3000),
                    "lang": "en",
                    "raw": {"query": q, "points": h.get("points")},
                    "metrics": [
                        {"name": "score", "value": h.get("points"), "unit": "points",
                         "basis": "HN Algolia API"},
                        {"name": "comments", "value": h.get("num_comments"), "unit": "count",
                         "basis": "HN Algolia API"},
                    ],
                })
                n += 1
            log.info("hn [%s]: %d عنصر", q, n)
        except FetchError as e:
            errors.append(q + ": " + str(e))
        except Exception as e:
            errors.append(q + ": " + type(e).__name__ + ": " + str(e))
    return requests, items, errors


def _tg_views(txt):
    """«1.2K» من معاينة تليجرام → 1200."""
    t = (txt or "").strip().replace("\u00a0", "").replace(" ", "")
    m = re.match(r"^([\d.,]+)([KkMm]?)$", t)
    if not m:
        return None
    try:
        n = float(m.group(1).replace(",", ""))
    except ValueError:
        return None
    suf = m.group(2).lower()
    if suf == "k":
        n *= 1000
    elif suf == "m":
        n *= 1000000
    return int(n)


def _tg_lang(text):
    for ch in text or "":
        if "\u0600" <= ch <= "\u06ff":
            return "ar"
    return "en"


def parse_telegram_page(page, channel):
    """رسائل صفحة t.me/s/<channel> — معاينة عامة، مفيش حساب ومفيش API."""
    out = []
    for chunk in re.split(r'data-post="', page)[1:]:
        post = chunk.split('"', 1)[0]
        if "/" not in post:
            continue
        msg_id = post.split("/")[-1]
        m = re.search(r'class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>', chunk, re.S)
        if not m:
            continue
        text = strip_html(m.group(1), 3000)
        text = (text or "").strip()
        if len(text) < 15:
            continue
        t = re.search(r'<time datetime="([^"]+)"', chunk)
        pub = parse_iso(t.group(1)) if t else None
        v = re.search(r'class="tgme_widget_message_views">([^<]+)<', chunk)
        views = _tg_views(v.group(1)) if v else None
        first = text.split("\n", 1)[0].strip()
        title = first[:240] if len(first) >= 15 else text[:240]
        out.append({
            "external_id": "tg-%s-%s" % (channel, msg_id),
            "kind": "post",
            "url": "https://t.me/%s/%s" % (channel, msg_id),
            "title": title,
            "author": channel,
            "published_at": iso(pub) if pub else None,
            "published_approx": False,
            "text": text,
            "lang": _tg_lang(text),
            "raw": {"channel": channel, "message_id": msg_id},
            "metrics": ([{"name": "views", "value": views, "unit": "views",
                          "basis": "معاينة قناة تليجرام العامة"}] if views else []),
        })
    return out


def collect_telegram(cfg, src, log):
    requests, items, errors = 0, [], []
    for ch in src.get("channels", []):
        ch = (ch or "").strip().lstrip("@")
        if not ch:
            continue
        url = "https://t.me/s/" + ch
        try:
            page = http_get_text(url, cfg, accept_lang="ar")
            requests += 1
            got = parse_telegram_page(page, ch)
            if not got:
                errors.append(ch + ": الصفحة رجعت من غير رسائل — يمكن المعاينة اتقفلت للقناة دي")
                continue
            items.extend(got)
            log.info("telegram [%s]: %d عنصر", ch, len(got))
        except FetchError as e:
            errors.append(ch + ": " + str(e))
        except Exception as e:
            errors.append(ch + ": " + type(e).__name__ + ": " + str(e))
    return requests, items, errors


COLLECTORS = {
    "rss": collect_rss,
    "google_news": collect_google_news,
    "youtube": collect_youtube,
    "reddit": collect_reddit,
    "hn": collect_hn,
    "telegram": collect_telegram,
}


# ---------------------------------------------------------------- orchestration

def run_source(conn, cfg, src, log):
    key = src["key"]
    kind = src.get("kind")
    started = iso(now_utc())
    cur = conn.execute("INSERT INTO runs(started_at,source_key) VALUES(?,?)", (started, key))
    run_id = cur.lastrowid
    conn.commit()
    if kind == "facebook_public":
        msg = src.get("reason") or "محتاج تسجيل دخول — مش من ضمن المرحلة الأولى"
        conn.execute("UPDATE runs SET finished_at=?,error=? WHERE id=?", (iso(now_utc()), msg, run_id))
        conn.execute("UPDATE source_state SET last_run_at=?, last_error=? WHERE source_key=?",
                     (iso(now_utc()), msg, key))
        conn.commit()
        log.info("%s: متخطى (%s)", key, msg)
        return {"key": key, "seen": 0, "new": 0, "errors": [msg], "skipped": True}

    fn = COLLECTORS.get(kind)
    if fn is None:
        msg = "نوع مصدر مش معروف: " + str(kind)
        conn.execute("UPDATE runs SET finished_at=?,error=? WHERE id=?", (iso(now_utc()), msg, run_id))
        conn.execute("UPDATE source_state SET last_run_at=?, last_error=?, consecutive_failures=consecutive_failures+1 WHERE source_key=?",
                     (iso(now_utc()), msg, key))
        conn.commit()
        return {"key": key, "seen": 0, "new": 0, "errors": [msg]}

    limit = int(cfg.get("collection", {}).get("max_items_per_source_per_cycle", 120))
    requests, items, errors = 0, [], []
    try:
        requests, items, errors = fn(cfg, src, log)
    except Exception as e:
        errors = [type(e).__name__ + ": " + str(e)]
        log.exception("مصدر %s وقع", key)

    items = items[:limit]
    new = 0
    for it in items:
        try:
            if store_item(conn, cfg, key, it, log):
                new += 1
        except Exception as e:
            log.warning("تخزين عنصر من %s فشل: %s", key, e)
    conn.commit()

    finished = iso(now_utc())
    err_text = " | ".join(errors)[:2000] if errors else None
    got_any = len(items) > 0
    conn.execute("UPDATE runs SET finished_at=?, requests=?, items_seen=?, items_new=?, error=? WHERE id=?",
                 (finished, requests, len(items), new, err_text, run_id))
    st = state_of(conn, key)
    if got_any:
        conn.execute(
            "UPDATE source_state SET last_run_at=?, last_ok_at=?, last_error=NULL, last_warning=?, "
            "consecutive_failures=0, blocked_until=NULL, total_items=total_items+? WHERE source_key=?",
            (finished, finished, err_text, new, key))
    else:
        fails = int(st.get("consecutive_failures") or 0) + 1
        blocked = None
        if fails >= 3:
            blocked = iso(now_utc() + timedelta(hours=3))
        conn.execute(
            "UPDATE source_state SET last_run_at=?, last_error=?, consecutive_failures=?, "
            "blocked_until=? WHERE source_key=?",
            (finished, err_text or "مفيش عناصر رجعت", fails, blocked, key))
    conn.commit()
    return {"key": key, "seen": len(items), "new": new, "errors": errors}


def collect_all(cfg, conn, log, only=None, ignore_schedule=False):
    sync_sources(conn, cfg)
    results = []
    for src in cfg.get("sources", []):
        if only and src["key"] != only:
            continue
        if not src.get("enabled", True) and not only:
            continue
        if not ignore_schedule and only is None and not is_due(conn, src):
            continue
        log.info("=== جمع: %s", src["key"])
        res = run_source(conn, cfg, src, log)
        results.append(res)
        print("  %-22s عناصر %3d   جديد %3d%s" % (
            src["key"], res["seen"], res["new"],
            ("   ! " + "; ".join(res["errors"])[:120]) if res["errors"] else ""))
        time.sleep(float(cfg.get("collection", {}).get("sleep_between_sources_seconds", 2)))
    return results


# ---------------------------------------------------------------- analytics
# كل دالة بترجع رقم + أساسه. لو العناصر أقل من الحد، sufficient=False.

def _num(value, unit, n, basis, window=None, min_n=None, note=None):
    threshold = MIN_N if min_n is None else min_n
    ok = value is not None and (n or 0) >= threshold
    return {"value": value, "unit": unit, "n": n, "basis": basis,
            "window": window, "sufficient": ok, "note": note}


def a_source_health(conn):
    rows = conn.execute(
        "SELECT s.key, s.kind, s.label_ar, s.enabled, s.interval_minutes, "
        "       st.last_run_at, st.last_ok_at, st.last_error, st.consecutive_failures, "
        "       st.total_items, st.blocked_until, st.last_warning, "
        "       (SELECT COUNT(*) FROM items i WHERE i.source_key=s.key AND i.day_local=?) AS today "
        "FROM sources s LEFT JOIN source_state st ON st.source_key=s.key ORDER BY s.key",
        (local_day(),)).fetchall()
    return [dict(r) for r in rows]


def a_volume(conn):
    today = local_day()
    week_start = (today_local() - timedelta(days=6)).isoformat()
    today_n = conn.execute("SELECT COUNT(*) n FROM items WHERE day_local=?", (today,)).fetchone()["n"]
    week_n = conn.execute("SELECT COUNT(*) n FROM items WHERE day_local>=?", (week_start,)).fetchone()["n"]
    total = conn.execute("SELECT COUNT(*) n FROM items").fetchone()["n"]
    srcs = conn.execute("SELECT COUNT(DISTINCT source_key) n FROM items WHERE day_local>=?",
                        (week_start,)).fetchone()["n"]
    basis = ("محسوب من جدول items: %d عنصر النهاردة (%s)، %d عنصر من %s لـ%s، %d إجمالي من %d مصدر."
             % (today_n, today, week_n, week_start, today, total, srcs))
    return {"today": today_n, "week": week_n, "total": total, "sources_with_data": srcs,
            "week_start": week_start, "today_date": today, "basis": basis}


def a_topics(conn, cfg, days=7):
    today = today_local()
    start = (today - timedelta(days=days - 1)).isoformat()
    prev_start = (today - timedelta(days=2 * days - 1)).isoformat()
    prev_end = (today - timedelta(days=days)).isoformat()
    out = []
    for tag in cfg.get("tags", []):
        n_now = conn.execute(
            "SELECT COUNT(*) n FROM tags t JOIN items i ON i.id=t.item_id "
            "WHERE t.tag=? AND i.day_local>=?", (tag["tag"], start)).fetchone()["n"]
        n_prev = conn.execute(
            "SELECT COUNT(*) n FROM tags t JOIN items i ON i.id=t.item_id "
            "WHERE t.tag=? AND i.day_local>=? AND i.day_local<=?",
            (tag["tag"], prev_start, prev_end)).fetchone()["n"]
        change = None
        if n_prev >= MIN_N and n_now >= 1:
            change = round((n_now - n_prev) * 100.0 / n_prev)
        sources = conn.execute(
            "SELECT COUNT(DISTINCT i.source_key) n FROM tags t JOIN items i ON i.id=t.item_id "
            "WHERE t.tag=? AND i.day_local>=?", (tag["tag"], start)).fetchone()["n"]
        basis = ("%d عنصر اتوسم بـ«%s» من %d مصدر، الفترة %s إلى %s؛ الفترة اللي قبلها %s إلى %s فيها %d."
                 % (n_now, tag.get("label_ar", tag["tag"]), sources, start, today,
                    prev_start, prev_end, n_prev))
        out.append({
            "tag": tag["tag"], "label_ar": tag.get("label_ar", tag["tag"]),
            "n": n_now, "n_prev": n_prev, "change_pct": change, "sources": sources,
            "basis": basis,
            "sufficient": n_now >= MIN_N,
            "change_sufficient": change is not None,
        })
    return {"window": start + " إلى " + today.isoformat(), "rows": out}


def a_youtube(conn, days=90):
    start = (today_local() - timedelta(days=days)).isoformat()
    rows = conn.execute(
        "SELECT title, author, url, published_at, views, likes, comments, lang FROM v_items_metrics "
        "WHERE kind='video' AND views IS NOT NULL AND day_local>=? ORDER BY views DESC",
        (start,)).fetchall()
    all_n = len(rows)
    ar_rows = [r for r in rows if (r["lang"] or "") == "ar"]
    ar_views = [r["views"] for r in ar_rows]
    median_ar = statistics.median(ar_views) if ar_views else None
    above = len([v for v in ar_views if median_ar and v >= 2 * median_ar]) if median_ar else 0
    top = [dict(r) for r in ar_rows[:5]]
    exact = conn.execute(
        "SELECT COUNT(DISTINCT m.item_id) n FROM metrics m JOIN items i ON i.id=m.item_id "
        "WHERE m.name='views' AND m.basis LIKE 'صفحة الفيديو%' AND i.day_local>=?",
        (start,)).fetchone()["n"]
    basis = ("%d مقطع يوتيوب اتجمع في آخر %d يوم، منهم %d عربي و%d إنجليزي. "
             "الوسيط والأعلى متحسبين على المقاطع العربية بس (%d مقطع) لأن سوقه مصري. "
             "أرقام المشاهدات دقيقة من صفحة الفيديو لـ%d مقطع، والباقي من نتيجة البحث (تقريبي)."
             % (all_n, days, len(ar_rows), all_n - len(ar_rows), len(ar_rows), exact))
    return {
        "n": all_n, "n_ar": len(ar_rows), "n_exact": exact, "median_views": int(median_ar) if median_ar else None,
        "top": top, "above_2x": above, "ar_count": len(ar_rows), "window_days": days,
        "basis": basis, "sufficient": len(ar_rows) >= MIN_N,
        "views": _num(int(median_ar) if median_ar else None, "views", len(ar_rows), basis,
                      window=str(days) + " يوم"),
    }


def a_reddit(conn, days=30):
    start = (today_local() - timedelta(days=days)).isoformat()
    rows = conn.execute(
        "SELECT title, author, url, published_at, score, comments FROM v_items_metrics "
        "WHERE kind='post' AND source_key='reddit' AND score IS NOT NULL AND day_local>=? "
        "ORDER BY score DESC", (start,)).fetchall()
    n = len(rows)
    scores = [r["score"] for r in rows]
    median = statistics.median(scores) if scores else None
    basis = "%d بوست من ريديت في آخر %d يوم. النقاط متقروءة من Reddit JSON وقت الجمع." % (n, days)
    return {"n": n, "median_score": median, "top": [dict(r) for r in rows[:5]],
            "basis": basis, "sufficient": n >= MIN_N}


def a_series(conn, days=14):
    start = (today_local() - timedelta(days=days - 1)).isoformat()
    rows = conn.execute(
        "SELECT day_local day, COUNT(*) n FROM items WHERE day_local>=? GROUP BY day_local ORDER BY day_local",
        (start,)).fetchall()
    got = {r["day"]: r["n"] for r in rows}
    out = []
    for i in range(days):
        d = (today_local() - timedelta(days=days - 1 - i)).isoformat()
        out.append({"day": d, "n": got.get(d, 0)})
    return {"rows": out, "total": sum(x["n"] for x in out)}


def a_segments(conn, cfg, days=7):
    start = (today_local() - timedelta(days=days - 1)).isoformat()
    out = []
    for tag in cfg.get("tags", []):
        if tag.get("segment") not in ("freelancers", "companies"):
            continue
        n = conn.execute(
            "SELECT COUNT(*) n FROM tags t JOIN items i ON i.id=t.item_id "
            "WHERE t.tag=? AND i.day_local>=?", (tag["tag"], start)).fetchone()["n"]
        out.append({"tag": tag["tag"], "label_ar": tag.get("label_ar", tag["tag"]),
                    "segment": tag["segment"], "n": n, "sufficient": n >= MIN_N})
    return {"window": start + " إلى " + today_local().isoformat(), "rows": out}


def collect_numbers(conn, cfg):
    vol = a_volume(conn)
    topics = a_topics(conn, cfg)
    yt = a_youtube(conn)
    rd = a_reddit(conn)
    seg = a_segments(conn, cfg)
    health = a_source_health(conn)
    series = a_series(conn)
    gaps = []
    for row in topics["rows"]:
        if not row["sufficient"]:
            gaps.append("«%s»: %d عنصر بس في 7 أيام (الحد الأدنى %d) — مش كفاية نقول بيزيد ولا بيقل."
                        % (row["label_ar"], row["n"], MIN_N))
        elif not row["change_sufficient"]:
            gaps.append("«%s»: %d عنصر دلوقتي و%d قبل كده — المقارنة محتاجة %d على الأقل في الفترة القديمة."
                        % (row["label_ar"], row["n"], row["n_prev"], MIN_N))
    if not yt["sufficient"]:
        gaps.append("يوتيوب: %d مقطع بس (الحد الأدنى %d) — الأرقام اللي فوق مش تمثيل للسوق." % (yt["n"], MIN_N))
    if not rd["sufficient"]:
        err = next((h["last_error"] for h in health if h["key"] == "reddit"), None)
        gaps.append("ريديت: %d بوست بس%s — مش كفاية لأي رقم."
                    % (rd["n"], ("، وآخر خطأ: " + err) if err else ""))
    for s in seg["rows"]:
        if not s["sufficient"]:
            gaps.append("شريحة %s: %d عنصر بس في 7 أيام — مش كفاية لتوصية." % (s["label_ar"], s["n"]))
    for h in health:
        if h.get("last_error") and h["key"] != "facebook_public":
            gaps.append("مصدر %s فيه خطأ: %s" % (h["label_ar"] or h["key"], h["last_error"][:160]))
        if h["key"] == "facebook_public":
            gaps.append("فيسبوك (صفحات عامة): مش مقروء في المرحلة الأولى — محتاج تسجيل دخول، وده المرحلة التانية.")
    return {"volume": vol, "topics": topics, "youtube": yt, "reddit": rd, "segments": seg,
            "health": health, "series": series, "gaps": gaps,
            "generated_at": iso(now_utc())}


def plural_ar(n, one, two, many):
    n = int(n or 0)
    if n == 1:
        return one
    if n == 2:
        return two
    return many


def fmt_num(v):
    if v is None:
        return "—"
    if isinstance(v, float) and v != int(v):
        return "%.1f" % v
    try:
        return "{:,}".format(int(v))
    except Exception:
        return str(v)


def fmt_when(s):
    dt = parse_iso(s)
    if not dt:
        return "—"
    return dt.astimezone().strftime("%Y-%m-%d %H:%M")


# ---------------------------------------------------------------- report (Markdown)

def write_report(cfg, conn, log, day=None):
    nums = collect_numbers(conn, cfg)
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    day = day or local_day()
    vol = nums["volume"]
    L = []
    add = L.append
    add("# تقرير مرصد — " + day)
    add("")
    add("اتولد: " + fmt_when(nums["generated_at"]) + " (توقيت الجهاز)  ")
    add("المخزن: `data/marsad.db`  ")
    add("ملف الأرقام: `dashboard.html`")
    add("")
    if analysis is not None:
        try:
            section, _res = analysis.report_section(conn, cfg)
            add(section)
        except Exception as exc:
            log.exception("تحليل: فشل")
            add("## اللي بيتحرك في السوق دلوقتي")
            add("")
            add("طبقة التحليل وقعت وهي بتشتغل (%s: %s). الأرقام تحت زي ما هي، ومفيش حكم من غيرها."
                % (type(exc).__name__, exc))
            add("")
    else:
        add("## اللي بيتحرك في السوق دلوقتي")
        add("")
        add("ملف التحليل `analyse.py` مش موجود جنب `marsad.py`، فمفيش قسم حركة السوق في التقرير ده.")
        add("")
    add("## الأرقام")
    add("")
    add("- النهاردة: **%s** عنصر جديد من %d %s." % (
        fmt_num(vol["today"]), vol["sources_with_data"],
        plural_ar(vol["sources_with_data"], "مصدر", "مصدرين", "مصادر")))
    add("- آخر 7 أيام: **%s** عنصر." % fmt_num(vol["week"]))
    add("- إجمالي المخزن: **%s** عنصر." % fmt_num(vol["total"]))
    add("")
    add("الأساس: " + vol["basis"])
    add("")
    add("## المصادر")
    add("")
    add("| المصدر | النهاردة | إجمالي | آخر نجاح | الحالة |")
    add("|---|---|---|---|---|")
    for h in nums["health"]:
        if not h.get("enabled", 1):
            status = "موقوف — المرحلة التانية"
        elif h.get("last_error"):
            status = "وقف: " + h["last_error"][:70]
        elif h.get("last_ok_at") and h.get("last_warning"):
            status = "شغال (تحذير: " + h["last_warning"][:60] + ")"
        elif h.get("last_ok_at"):
            status = "شغال"
        else:
            status = "لسه ما جربش"
        add("| %s | %s | %s | %s | %s |" % (
            h.get("label_ar") or h["key"], fmt_num(h.get("today") or 0),
            fmt_num(h.get("total_items") or 0), fmt_when(h.get("last_ok_at")), status))
    add("")
    add("## الموضوعات (آخر 7 أيام)")
    add("")
    add("| الموضوع | 7 أيام | الأسبوع اللي فات | الفرق | مصادر |")
    add("|---|---|---|---|---|")
    for r in nums["topics"]["rows"]:
        if r["change_sufficient"]:
            diff = ("%+d%%" % r["change_pct"])
        elif r["n"] < MIN_N:
            diff = "مش كفاية بيانات"
        else:
            diff = "مش كفاية للمقارنة"
        add("| %s | %s | %s | %s | %s |" % (
            r["label_ar"], fmt_num(r["n"]), fmt_num(r["n_prev"]), diff, fmt_num(r["sources"])))
    add("")
    add("أساس كل صف:")
    for r in nums["topics"]["rows"]:
        add("- " + r["basis"])
    add("")
    yt = nums["youtube"]
    add("## يوتيوب")
    add("")
    if yt["n"] == 0:
        add("مفيش مقاطع اتجمعت. مفيش رقم أطلع بيه.")
    else:
        add("- المقاطع المرصودة: **%s** (فيهم %s عربي)." % (fmt_num(yt["n"]), fmt_num(yt["ar_count"])))
        add("- وسيط المشاهدات: **%s** مشاهدة." % fmt_num(yt["median_views"]))
        add("- مقاطع فوق ضعف الوسيط: **%s** من %s." % (fmt_num(yt["above_2x"]), fmt_num(yt["n_ar"])))
        add("- أرقام مشاهدات دقيقة (من صفحة الفيديو): **%s** من %s." % (fmt_num(yt.get("n_exact")), fmt_num(yt["n"])))
        add("")
        add("| المقطع | القناة | مشاهدات | لايكات | النشر | لينك |")
        add("|---|---|---|---|---|---|")
        for t in yt["top"]:
            add("| %s | %s | %s | %s | %s | %s |" % (
                (t["title"] or "")[:60].replace("|", "/"), (t["author"] or "—")[:24],
                fmt_num(t["views"]), fmt_num(t["likes"]),
                (t["published_at"] or "")[:10] or "—", t["url"]))
        add("")
        add("الأساس: " + yt["basis"])
    add("")
    rd = nums["reddit"]
    add("## ريديت")
    add("")
    if rd["n"] == 0:
        add("مفيش بوستات رجعت من ريديت في الفترة دي. مفيش رقم أطلع بيه.")
    else:
        add("- بوستات: **%s**، وسيط النقاط: **%s**." % (fmt_num(rd["n"]), fmt_num(rd["median_score"])))
        add("")
        add("| البوست | النقاط | تعليقات | لينك |")
        add("|---|---|---|---|")
        for t in rd["top"]:
            add("| %s | %s | %s | %s |" % ((t["title"] or "")[:70].replace("|", "/"),
                                           fmt_num(t["score"]), fmt_num(t["comments"]), t["url"]))
        add("")
        add("الأساس: " + rd["basis"])
    add("")
    add("## الشرايح اللي بتهمك (آخر 7 أيام)")
    add("")
    for s in nums["segments"]["rows"]:
        add("- %s: **%s** عنصر%s" % (s["label_ar"], fmt_num(s["n"]),
                                     "" if s["sufficient"] else " (مش كفاية)"))
    add("")
    add("## اللي مش بنقدر نقوله دلوقتي")
    add("")
    if nums["gaps"]:
        for g in nums["gaps"]:
            add("- " + g)
    else:
        add("- مفيش فجوات مسجّلة في الدورة دي.")
    add("")
    add("## إزاي تقرا الأرقام دي")
    add("")
    add("- كل رقم فوق متحسوب بكود من قاعدة البيانات، مش تقدير. الأساس مكتوب تحته.")
    add("- الحد الأدنى لأي رقم: %d عنصر. أقل من كده الأداة بتقول «مش كفاية»." % MIN_N)
    add("- الأرقام بتزيد كل دورة جمع؛ التقرير بيتبني من جديد في كل مرة.")
    add("- أي أداة تانية تقرا من نفس المخزن: `python marsad.py query \"SELECT ...\"` أو `python marsad.py export`.")
    add("")
    text = "\n".join(L)
    path = REPORTS_DIR / (day + ".md")
    path.write_text(text, encoding="utf-8")
    latest = REPORTS_DIR / "latest.md"
    latest.write_text(text, encoding="utf-8")
    log.info("تقرير: %s", path)
    return path, nums


# ---------------------------------------------------------------- dashboard (HTML)

CSS = """
:root{--bg:#0f1115;--card:#171a21;--line:#262b36;--tx:#e8eaf0;--dim:#9aa3b2;--acc:#4ade80;--warn:#fbbf24;--bad:#f87171}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--tx);font-family:"Segoe UI","Tahoma",system-ui,sans-serif;direction:rtl}
.wrap{max-width:1080px;margin:0 auto;padding:28px 20px 60px}
h1{font-size:26px;margin:0 0 4px}
h2{font-size:18px;margin:34px 0 10px;border-right:3px solid var(--acc);padding-right:10px}
.sub{color:var(--dim);font-size:13px;line-height:1.7}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:12px;margin-top:18px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px 16px}
.card .k{color:var(--dim);font-size:12px}
.card .v{font-size:26px;font-weight:700;margin:6px 0 2px}
.card .b{color:var(--dim);font-size:11px;line-height:1.5}
table{width:100%;border-collapse:collapse;font-size:13px;background:var(--card);border:1px solid var(--line);border-radius:12px;overflow:hidden}
th,td{padding:8px 10px;text-align:right;border-bottom:1px solid var(--line);vertical-align:top}
th{background:#1d2230;color:var(--dim);font-weight:600;font-size:12px}
tr:last-child td{border-bottom:0}
td a{color:#93c5fd;text-decoration:none;word-break:break-all}
.num{font-variant-numeric:tabular-nums}
.ok{color:var(--acc)}.warn{color:var(--warn)}.bad{color:var(--bad)}
.basis{color:var(--dim);font-size:11px;margin:6px 0 0;line-height:1.6}
.gap{background:#1e1a12;border:1px solid #3a2f16;border-radius:10px;padding:10px 14px;color:#f3d9a4;font-size:13px;margin:8px 0;line-height:1.7}
.bar{display:flex;align-items:flex-end;gap:4px;height:80px;margin-top:8px}
.bar div{flex:1;background:#2d4b3a;border-radius:3px 3px 0 0;min-height:2px}
.bar span{font-size:10px;color:var(--dim);display:block;text-align:center}
.foot{margin-top:40px;color:var(--dim);font-size:12px;line-height:1.8;border-top:1px solid var(--line);padding-top:14px}
"""


def esc(s):
    return html.escape(str(s if s is not None else ""))


def md_to_html(text):
    """تحويل بسيط للنص الماركداون اللي بيطلع من التحليل لعناصر HTML."""
    out = []
    in_list = False

    def close_list():
        if in_list:
            out.append("</ul>")

    for raw in (text or "").splitlines():
        line = raw.rstrip()
        if not line.strip():
            close_list()
            in_list = False
            continue
        body = line
        tag = "p"
        for pref, t in (("### ", "h3"), ("## ", "h2"), ("> ", "gap"), ("- ", "li")):
            if line.startswith(pref):
                body = line[len(pref):]
                tag = t
                break
        body = esc(body)
        body = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", body)
        body = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r"<a href=\"\2\">\1</a>", body)
        if tag in ("h2", "h3"):
            close_list()
            in_list = False
            out.append("<%s>%s</%s>" % (tag, body, tag))
        elif tag == "gap":
            close_list()
            in_list = False
            out.append("<div class='gap'>%s</div>" % body)
        elif tag == "li":
            if not in_list:
                out.append("<ul class='ana'>")
                in_list = True
            out.append("<li>%s</li>" % body)
        else:
            close_list()
            in_list = False
            out.append("<p>%s</p>" % body)
    close_list()
    return "\n".join(out)


def write_dashboard(cfg, conn, log):
    nums = collect_numbers(conn, cfg)
    vol = nums["volume"]
    yt = nums["youtube"]
    rd = nums["reddit"]
    series = nums["series"]
    mx = max([r["n"] for r in series["rows"]] or [1]) or 1
    bars = "".join(
        '<div style="height:%dpx" title="%s: %d"></div>' % (
            max(2, int(76 * r["n"] / mx)), r["day"], r["n"])
        for r in series["rows"])
    labels = "".join("<span>%s</span>" % r["day"][5:] for r in series["rows"])

    health_rows = []
    for h in nums["health"]:
        if not h.get("enabled", 1):
            st, cls = "موقوف (المرحلة التانية)", "warn"
        elif h.get("last_error"):
            st, cls = esc("وقف: " + h["last_error"][:90]), "bad"
        elif h.get("last_ok_at") and h.get("last_warning"):
            st, cls = esc("شغال — تحذير: " + h["last_warning"][:80]), "warn"
        elif h.get("last_ok_at"):
            st, cls = "شغال", "ok"
        else:
            st, cls = "لسه ما جربش", "warn"
        health_rows.append(
            "<tr><td>%s</td><td class='num'>%s</td><td class='num'>%s</td><td>%s</td><td class='%s'>%s</td></tr>"
            % (esc(h.get("label_ar") or h["key"]), fmt_num(h.get("today") or 0),
               fmt_num(h.get("total_items") or 0), fmt_when(h.get("last_ok_at")), cls, st))

    topic_rows = []
    for r in nums["topics"]["rows"]:
        if r["change_sufficient"]:
            diff = "%+d%%" % r["change_pct"]
        elif r["n"] < MIN_N:
            diff = "مش كفاية بيانات"
        else:
            diff = "—"
        topic_rows.append(
            "<tr><td>%s</td><td class='num'>%s</td><td class='num'>%s</td><td class='num'>%s</td>"
            "<td class='num'>%s</td></tr>" % (esc(r["label_ar"]), fmt_num(r["n"]),
                                              fmt_num(r["n_prev"]), diff, fmt_num(r["sources"])))
    topic_basis = "".join("<p class='basis'>%s</p>" % esc(r["basis"]) for r in nums["topics"]["rows"][:6])

    yt_rows = "".join(
        "<tr><td>%s</td><td>%s</td><td class='num'>%s</td><td class='num'>%s</td><td>%s</td>"
        "<td><a href='%s' target='_blank'>فتح</a></td></tr>" % (
            esc((t["title"] or "")[:80]), esc((t["author"] or "—")[:28]), fmt_num(t["views"]),
            fmt_num(t["likes"]), esc((t["published_at"] or "")[:10]), esc(t["url"]))
        for t in yt["top"])
    rd_rows = "".join(
        "<tr><td>%s</td><td class='num'>%s</td><td class='num'>%s</td>"
        "<td><a href='%s' target='_blank'>فتح</a></td></tr>" % (
            esc((t["title"] or "")[:90]), fmt_num(t["score"]), fmt_num(t["comments"]), esc(t["url"]))
        for t in rd["top"])

    seg_rows = "".join(
        "<tr><td>%s</td><td class='num'>%s</td><td class='%s'>%s</td></tr>" % (
            esc(s["label_ar"]), fmt_num(s["n"]),
            "ok" if s["sufficient"] else "warn",
            "كفاية" if s["sufficient"] else "مش كفاية")
        for s in nums["segments"]["rows"])

    gaps_html = "".join("<div class='gap'>%s</div>" % esc(g) for g in nums["gaps"]) or \
        "<div class='gap'>مفيش فجوات مسجّلة في الدورة دي.</div>"

    analysis_html = ""
    if analysis is not None:
        try:
            _txt, _res = analysis.report_section(conn, cfg)
            analysis_html = "<div class='analysis'>%s</div>" % md_to_html(_txt)
        except Exception:
            log.exception("dashboard: تحليل فشل")
            analysis_html = ("<div class='gap'>قسم حركة السوق وقع وهو بيشتغل. "
                             "الأرقام تحت زي ما هي.</div>")
    else:
        analysis_html = "<div class='gap'>analyse.py مش موجود جنب marsad.py.</div>"

    html_doc = """<!DOCTYPE html>
<html lang="ar" dir="rtl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>مرصد — أرقام النهاردة</title><style>%s</style></head><body><div class="wrap">
<h1>مرصد — أرقام النهاردة</h1>
<div class="sub">آخر تحديث: %s — كل رقم تحتيه أساسه: عدد العناصر، الفترة، والمصدر.<br>
المصادر المفتوحة بس. مفيش تسجيل دخول، مفيش تخمين.</div>

<!--ANALYSIS-->

<div class="cards">
  <div class="card"><div class="k">عناصر النهاردة</div><div class="v num">%s</div>
    <div class="b">من %s مصدر</div></div>
  <div class="card"><div class="k">آخر 7 أيام</div><div class="v num">%s</div>
    <div class="b">%s إلى %s</div></div>
  <div class="card"><div class="k">إجمالي المخزن</div><div class="v num">%s</div>
    <div class="b">قاعدة البيانات المحلية</div></div>
  <div class="card"><div class="k">وسيط مشاهدات يوتيوب (عربي)</div><div class="v num">%s</div>
    <div class="b">على %s مقطع عربي من %s مرصود</div></div>
</div>

<h2>الجمع آخر 14 يوم</h2>
<div class="bar">%s</div><div class="bar" style="height:auto">%s</div>
<p class="basis">%s</p>

<h2>الموضوعات — آخر 7 أيام</h2>
<table><tr><th>الموضوع</th><th>7 أيام</th><th>الأسبوع اللي فات</th><th>الفرق</th><th>مصادر</th></tr>
%s</table>
%s

<h2>يوتيوب — أعلى 5 عربي بالمشاهدات</h2>
<p class="basis">%s</p>
<table><tr><th>المقطع</th><th>القناة</th><th>مشاهدات</th><th>لايكات</th><th>النشر</th><th></th></tr>
%s</table>

<h2>ريديت</h2>
<p class="basis">%s</p>
%s

<h2>الشرايح اللي بتهمك</h2>
<table><tr><th>الشريحة</th><th>عناصر (7 أيام)</th><th>الحالة</th></tr>%s</table>

<h2>اللي مش بنقدر نقوله</h2>
%s

<h2>حالة المصادر</h2>
<table><tr><th>المصدر</th><th>النهاردة</th><th>إجمالي</th><th>آخر نجاح</th><th>الحالة</th></tr>
%s</table>

<div class="foot">التقرير النصي في فولدر <b>reports</b> (ملف <b>latest.md</b> وملف لكل يوم).<br>
الأرقام بتتحسب بكود من <b>data/marsad.db</b> — كل جدول وكل صف مفتوح لأي أداة تانية تقرا منه.</div>
</div></body></html>""" % (
        CSS, fmt_when(nums["generated_at"]), fmt_num(vol["today"]), fmt_num(vol["sources_with_data"]),
        fmt_num(vol["week"]), vol["week_start"], vol["today_date"], fmt_num(vol["total"]),
        fmt_num(yt["median_views"]), fmt_num(yt["n_ar"]), fmt_num(yt["n"]),
        bars, labels, esc(series["basis"] if "basis" in series else
                          "عدد العناصر اللي اتخزنت في كل يوم، محسوب من جدول items."),
        "".join(topic_rows), topic_basis,
        esc(yt["basis"]), yt_rows or "<tr><td colspan='6'>مفيش مقاطع لسه.</td></tr>",
        esc(rd["basis"]),
        ("<table><tr><th>البوست</th><th>نقاط</th><th>تعليقات</th><th></th></tr>%s</table>" % rd_rows)
        if rd_rows else "<div class='gap'>ريديت مرجّعش بيانات في الفترة دي.</div>",
        seg_rows, gaps_html, "".join(health_rows),
    )
    html_doc = html_doc.replace("<!--ANALYSIS-->", analysis_html)
    DASHBOARD_PATH.write_text(html_doc, encoding="utf-8")
    log.info("داشبورد: %s", DASHBOARD_PATH)
    return DASHBOARD_PATH, nums


# ---------------------------------------------------------------- export / query / status

def export_json(cfg, conn, log):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    rows = conn.execute("SELECT * FROM v_items_metrics ORDER BY collected_at DESC").fetchall()
    items = []
    for r in rows:
        d = dict(r)
        tags = [x["tag"] for x in conn.execute(
            "SELECT tag FROM tags WHERE item_id=?", (d["id"],)).fetchall()]
        d["tags"] = tags
        items.append(d)
    payload = {"generated_at": iso(now_utc()), "count": len(items), "items": items}
    path = DATA_DIR / "export.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    log.info("تصدير: %s (%d عنصر)", path, len(items))
    return path, len(items)


def run_query(conn, sql):
    low = sql.strip().lower()
    if not (low.startswith("select") or low.startswith("with")):
        raise SystemExit("استعلامات القراءة بس (SELECT / WITH).")
    cur = conn.execute(sql)
    rows = cur.fetchall()
    if not rows:
        print("(مفيش صفوف)")
        return
    cols = rows[0].keys()
    widths = {c: max(len(str(c)), *(len(str(r[c])) for r in rows)) for c in cols}
    print(" | ".join(str(c).ljust(widths[c]) for c in cols))
    print("-+-".join("-" * widths[c] for c in cols))
    for r in rows[:200]:
        print(" | ".join(str(r[c]).ljust(widths[c]) for c in cols))
    if len(rows) > 200:
        print("... (%d صف، معروض 200)" % len(rows))


def cmd_status(cfg, conn):
    sync_sources(conn, cfg)
    print("%-22s %-10s %8s %8s  %-16s %s" % ("المصدر", "الحالة", "النهاردة", "إجمالي", "آخر نجاح", "ملاحظة"))
    for h in a_source_health(conn):
        if not h.get("enabled", 1):
            st = "موقوف"
        elif h.get("last_error"):
            st = "وقف"
        elif h.get("last_ok_at"):
            st = "شغال"
        else:
            st = "جديد"
        print("%-22s %-10s %8s %8s  %-16s %s" % (
            (h.get("label_ar") or h["key"])[:22], st, fmt_num(h.get("today") or 0),
            fmt_num(h.get("total_items") or 0), fmt_when(h.get("last_ok_at")),
            (h.get("last_error") or h.get("last_warning") or "")[:60]))
    vol = a_volume(conn)
    print("\n" + vol["basis"])


def cmd_doctor(cfg, conn, log):
    import shutil
    print("مرصد — فحص سريع")
    print("  بايثون: %s" % sys.version.split()[0])
    print("  قاعدة البيانات: %s" % DB_PATH)
    try:
        free = shutil.disk_usage(str(ROOT)).free / (1024 ** 3)
        print("  مساحة فاضية: %.1f جيجا" % free)
    except Exception:
        pass
    vol = a_volume(conn)
    print("  عناصر في المخزن: %s" % fmt_num(vol["total"]))
    print("  آخر جمع: %s" % fmt_when(
        conn.execute("SELECT MAX(finished_at) m FROM runs").fetchone()["m"]))
    print("")
    print("  فحص الوصول للمصادر:")
    for src in cfg.get("sources", []):
        if not src.get("enabled", True):
            print("    %-20s موقوف (%s)" % (src["key"], src.get("reason", "")))
            continue
        try:
            if src.get("kind") == "google_news":
                url = "https://news.google.com/rss"
            elif src.get("kind") == "rss":
                url = src.get("feeds", [{}])[0].get("url")
            elif src.get("kind") == "youtube":
                url = "https://www.youtube.com/"
            elif src.get("kind") == "reddit":
                url = "https://www.reddit.com/r/Egypt/new.json?limit=1"
            elif src.get("kind") == "hn":
                url = "https://hn.algolia.com/api/v1/search?query=test&hitsPerPage=1"
            else:
                url = None
            if not url:
                print("    %-20s (مفيش فحص)" % src["key"])
                continue
            status, _ = http_get(url, cfg)
            print("    %-20s HTTP %s" % (src["key"], status))
        except Exception as e:
            print("    %-20s فشل: %s" % (src["key"], str(e)[:80]))


# ---------------------------------------------------------------- main

def cmd_collect(cfg, log, only=None, loop=False):
    conn = connect()
    sync_sources(conn, cfg)
    if loop:
        print("مرصد شغال. بيجمع كل مصدر على فترته. سيب النافذة دي مفتوحة، وتقفلها = بيوقف.")
        print("الأرقام في dashboard.html، والتقرير في reports\\latest.md")
        print("")
        while True:
            try:
                t0 = time.time()
                results = collect_all(cfg, conn, log)
                if results:
                    write_report(cfg, conn, log)
                    write_dashboard(cfg, conn, log)
                    print("  خلصت دورة: %d مصدر، %s عنصر جديد — %s" % (
                        len(results), fmt_num(sum(r["new"] for r in results)),
                        datetime.now().astimezone().strftime("%H:%M")))
                for _ in range(60):
                    time.sleep(1)
            except KeyboardInterrupt:
                print("\nوقفت الجمع. المخزن محفوظ زي ما هو.")
                return 0
            except Exception as e:
                log.exception("دورة الجمع وقعت")
                print("  ! خطأ في الدورة: %s — هعيد بعد دقيقة" % e)
                time.sleep(60)
    results = collect_all(cfg, conn, log, only=only, ignore_schedule=True)
    if not results:
        print("مفيش مصادر اشتغلت. شغّل: python marsad.py status")
        return 1
    report_path, nums = write_report(cfg, conn, log)
    dash_path, _ = write_dashboard(cfg, conn, log)
    print("")
    print("خلصت. %s عنصر النهاردة، %s في آخر 7 أيام، %s إجمالي." % (
        fmt_num(nums["volume"]["today"]), fmt_num(nums["volume"]["week"]),
        fmt_num(nums["volume"]["total"])))
    print("التقرير: %s" % report_path)
    print("الأرقام: %s" % dash_path)
    if nums["gaps"]:
        print("فجوات (%d): أول واحدة — %s" % (len(nums["gaps"]), nums["gaps"][0][:100]))
    return 0



# ---------------------------------------------------------------- background / now / tray

def status_snapshot(conn):
    last_run = conn.execute("SELECT MAX(finished_at) m FROM runs").fetchone()["m"]
    last_ok = conn.execute("SELECT MAX(last_ok_at) m FROM source_state").fetchone()["m"]
    row = conn.execute(
        "SELECT last_error FROM source_state WHERE last_error IS NOT NULL "
        "ORDER BY last_run_at DESC LIMIT 1").fetchone()
    today_n = conn.execute("SELECT COUNT(*) n FROM items WHERE day_local=?",
                           (local_day(),)).fetchone()["n"]
    total = conn.execute("SELECT COUNT(*) n FROM items").fetchone()["n"]
    return {"last_run": last_run, "last_ok": last_ok,
            "error": row["last_error"] if row else None,
            "today": today_n, "total": total}


def write_status_file(conn):
    """ملف صغير بيبان منه إن الأداة شغالة، حتى لو الواجهة مقفولة."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    s = status_snapshot(conn)
    line = ("شغال — آخر جمع: %s — النهاردة: %s عنصر — إجمالي: %s" % (
        fmt_when(s["last_ok"]), fmt_num(s["today"]), fmt_num(s["total"])))
    if s["error"]:
        line += " — آخر تحذير: " + s["error"][:120]
    (ROOT / "status.txt").write_text(line + "\n", encoding="utf-8")
    return s


def cmd_tick(cfg, log):
    """الدورة الخفيفة: بتجمع المصادر اللي فات معادها بس، وبعدين تقفل."""
    conn = connect()
    sync_sources(conn, cfg)
    results = collect_all(cfg, conn, log)
    if results:
        write_report(cfg, conn, log)
        write_dashboard(cfg, conn, log)
    s = write_status_file(conn)
    log.info("tick: %d مصدر، جديد %d، إجمالي %d", len(results),
             sum(r["new"] for r in results), s["total"])
    return 0


def cmd_now(cfg, log):
    """كل حاجة دلوقتي، بأقصى سرعة معقولة."""
    import webbrowser
    fast = json.loads(json.dumps(cfg))
    fast.setdefault("collection", {})
    fast["collection"]["min_host_gap_seconds"] = 1.0
    fast["collection"]["request_timeout_seconds"] = 20
    for src in fast.get("sources", []):
        if src.get("kind") == "youtube":
            src["enrich_top_per_query"] = 4
    conn = connect()
    sync_sources(conn, fast)
    print("بجمع كل المصادر دلوقتي، بسرعة. ده بياخد دقيقة أو اتنين.")
    results = collect_all(fast, conn, log, ignore_schedule=True)
    write_report(cfg, conn, log)
    path, nums = write_dashboard(cfg, conn, log)
    write_status_file(conn)
    print("خلصت: %s عنصر النهاردة، %s إجمالي." % (
        fmt_num(nums["volume"]["today"]), fmt_num(nums["volume"]["total"])))
    try:
        webbrowser.open(path.resolve().as_uri())
    except Exception:
        pass
    return 0


# ---------------------------------------------------------------- المهام المجدولة
# المهمة بتتسجل من XML عشان نقدر نخلي ويندوز يلحق الدورة اللي فاتت أول ما الجهاز يصحى،
# من غير ما نطلب منه يصحّي الجهاز نفسه.
IS_WINDOWS = os.name == "nt"
TASK_COLLECT = "Marsad\\Collect"
TASK_TRAY = "Marsad\\Tray"

TASK_XML_TEMPLATE = "\n".join([
    '<?xml version="1.0" encoding="UTF-16"?>',
    '<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">',
    "  <RegistrationInfo>",
    "    <Description>@DESCRIPTION@</Description>",
    "  </RegistrationInfo>",
    "  <Triggers>",
    "    <CalendarTrigger>",
    "      <StartBoundary>@START@</StartBoundary>",
    "      <Enabled>true</Enabled>",
    "      <ScheduleByDay>",
    "        <DaysInterval>1</DaysInterval>",
    "      </ScheduleByDay>",
    "      <Repetition>",
    "        <Interval>@INTERVAL@</Interval>",
    "        <Duration>P1D</Duration>",
    "        <StopAtDurationEnd>false</StopAtDurationEnd>",
    "      </Repetition>",
    "    </CalendarTrigger>",
    "  </Triggers>",
    "  <Principals>",
    '    <Principal id="Author">',
    "      <UserId>@USERID@</UserId>",
    "      <LogonType>InteractiveToken</LogonType>",
    "      <RunLevel>LeastPrivilege</RunLevel>",
    "    </Principal>",
    "  </Principals>",
    "  <Settings>",
    "    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>",
    "    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>",
    "    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>",
    "    <AllowHardTerminate>true</AllowHardTerminate>",
    "    <StartWhenAvailable>true</StartWhenAvailable>",
    "    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>",
    "    <IdleSettings>",
    "      <StopOnIdleEnd>false</StopOnIdleEnd>",
    "      <RestartOnIdle>false</RestartOnIdle>",
    "    </IdleSettings>",
    "    <AllowStartOnDemand>true</AllowStartOnDemand>",
    "    <Enabled>true</Enabled>",
    "    <Hidden>false</Hidden>",
    "    <RunOnlyIfIdle>false</RunOnlyIfIdle>",
    "    <WakeToRun>false</WakeToRun>",
    "    <ExecutionTimeLimit>PT2H</ExecutionTimeLimit>",
    "    <Priority>7</Priority>",
    "  </Settings>",
    '  <Actions Context="Author">',
    "    <Exec>",
    "      <Command>@COMMAND@</Command>",
    "      <Arguments>@ARGUMENTS@</Arguments>",
    "      <WorkingDirectory>@WORKDIR@</WorkingDirectory>",
    "    </Exec>",
    "  </Actions>",
    "</Task>",
])


def _win_path(value):
    return str(value).replace("/", "\\")


def _xml_escape(text):
    s = str(text or "")
    for a, b in (("&", "&amp;"), ("<", "&lt;"), (">", "&gt;"), ('"', "&quot;"), ("'", "&apos;")):
        s = s.replace(a, b)
    return s


def current_user_id():
    user = os.environ.get("USERNAME") or os.environ.get("USER") or ""
    domain = os.environ.get("USERDOMAIN") or ""
    return ("%s\\%s" % (domain, user)) if domain and user else user


def pythonw_path():
    exe = Path(sys.executable)
    try:
        cand = exe.with_name("pythonw.exe")
        if cand.exists():
            return cand
    except Exception:
        pass
    return exe


def task_xml(pyw, script, args, every_minutes=30, description="Marsad collect"):
    start = (datetime.now() + timedelta(minutes=1)).replace(microsecond=0)
    return (TASK_XML_TEMPLATE
            .replace("@DESCRIPTION@", _xml_escape(description))
            .replace("@START@", start.strftime("%Y-%m-%dT%H:%M:%S"))
            .replace("@INTERVAL@", "PT%dM" % int(every_minutes))
            .replace("@USERID@", _xml_escape(current_user_id()))
            .replace("@COMMAND@", _xml_escape(_win_path(pyw)))
            .replace("@ARGUMENTS@", _xml_escape('"%s" %s' % (_win_path(script), args)))
            .replace("@WORKDIR@", _xml_escape(_win_path(Path(script).resolve().parent))))


def read_task_xml(name):
    import subprocess
    try:
        proc = subprocess.run(["schtasks", "/query", "/tn", name, "/xml"],
                              capture_output=True, timeout=40)
    except Exception:
        return None
    raw = proc.stdout or b""
    if not raw.strip():
        return None
    for enc in ("utf-16", "utf-16-le", "utf-8", "cp1252"):
        try:
            text = raw.decode(enc)
        except Exception:
            continue
        if "<Task" in text:
            i = text.find("<?xml")
            return (text[i:] if i > 0 else text).strip()
    return None


def xml_start_when_available(xml_text):
    if not xml_text:
        return None
    m = re.search(r"<StartWhenAvailable>\s*(true|false)\s*</StartWhenAvailable>",
                  xml_text, re.S | re.I)
    return None if not m else m.group(1).lower() == "true"


def xml_with_start_when_available(xml_text, on=True):
    if not xml_text or "<Settings" not in xml_text or "<Task" not in xml_text:
        return None
    val = "true" if on else "false"
    if re.search(r"<StartWhenAvailable>.*?</StartWhenAvailable>", xml_text, re.S):
        out = re.sub(r"<StartWhenAvailable>.*?</StartWhenAvailable>",
                     "<StartWhenAvailable>%s</StartWhenAvailable>" % val, xml_text, flags=re.S)
    else:
        m = re.search(r"<Settings[^>]*>", xml_text)
        out = (xml_text[:m.end()] + "<StartWhenAvailable>%s</StartWhenAvailable>" % val
               + xml_text[m.end():])
    if re.search(r"<WakeToRun>.*?</WakeToRun>", out, re.S):
        out = re.sub(r"<WakeToRun>.*?</WakeToRun>", "<WakeToRun>false</WakeToRun>", out, flags=re.S)
    else:
        m = re.search(r"<StartWhenAvailable>.*?</StartWhenAvailable>", out, re.S)
        out = out[:m.end()] + "<WakeToRun>false</WakeToRun>" + out[m.end():]
    return out


def register_task_xml(name, xml_text):
    import subprocess
    tmp = Path(os.environ.get("TEMP") or "/tmp") / "marsad-task.xml"
    try:
        tmp.write_bytes(b"\xff\xfe" + xml_text.encode("utf-16-le"))
    except Exception as exc:
        return False, "could not write the task file: %s" % exc
    try:
        proc = subprocess.run(["schtasks", "/Create", "/TN", name, "/XML", str(tmp), "/F"],
                              capture_output=True, text=True, encoding="utf-8", errors="replace")
        return proc.returncode == 0, ((proc.stdout or "") + (proc.stderr or "")).strip()
    except Exception as exc:
        return False, "%s: %s" % (type(exc).__name__, exc)
    finally:
        try:
            tmp.unlink()
        except Exception:
            pass


def task_start_when_available(name):
    xml = read_task_xml(name)
    if not xml:
        return None
    val = xml_start_when_available(xml)
    return bool(val) if val is not None else False


def fix_task(name, create=None):
    rep = {"name": name, "existed": False, "before": None, "after": None, "ok": False, "note": ""}
    xml = read_task_xml(name)
    if not xml:
        if create is None:
            rep["note"] = "not registered on this machine"
            return rep
        ok, out = register_task_xml(name, create)
        rep["after"] = task_start_when_available(name)
        rep["ok"] = bool(ok) and rep["after"] is True
        rep["note"] = "created from the built-in XML" if ok else (out or "create refused")[:200]
        return rep
    rep["existed"] = True
    rep["before"] = xml_start_when_available(xml)
    new = xml_with_start_when_available(xml, True)
    if not new:
        rep["note"] = "the exported task has no Settings block"
        return rep
    ok, out = register_task_xml(name, new)
    rep["after"] = task_start_when_available(name)
    rep["ok"] = bool(ok) and rep["after"] is True
    if not ok:
        rep["note"] = (out or "re-register refused")[:200]
    return rep


def cmd_tasks(cfg=None, log=None):
    """بتسجل مهمة الجمع بحيث تلحق الدورة اللي فاتت أول ما الجهاز يصحى، وتتأكد إنها مسجلة."""
    print("Marsad - scheduled tasks")
    if not IS_WINDOWS:
        print("MISMATCH this runs on Windows only.")
        return 1
    script = Path(__file__).resolve()
    rep = fix_task(TASK_COLLECT, task_xml(pythonw_path(), script, "tick", every_minutes=30))
    bad = []
    if rep["after"] is None:
        print("MISMATCH %-16s could not be registered: %s" % (rep["name"], rep["note"] or "unknown"))
        bad.append(rep["name"])
    else:
        print("%-8s %-16s StartWhenAvailable %s -> %s"
              % ("OK" if rep["ok"] else "MISMATCH", rep["name"], rep["before"], rep["after"]))
        if rep["note"]:
            print("         %s" % rep["note"])
        if not rep["ok"]:
            bad.append(rep["name"])
    # المؤشر: بيتسجل عند الدخول، ومحتاجش لحوق لأن الدخول نفسه هو المشغّل
    cmd = 'schtasks /Create /TN "%s" /TR "\"%s\" \"%s\" tray" /SC ONLOGON /F' % (
        TASK_TRAY, _win_path(pythonw_path()), _win_path(script))
    import subprocess
    proc = subprocess.run(cmd, shell=True, capture_output=True, text=True,
                          encoding="utf-8", errors="replace")
    print("%-8s %-16s at logon" % ("OK" if proc.returncode == 0 else "NOTE", TASK_TRAY))
    print("")
    print("WakeToRun stays false: a missed run starts when the machine wakes, and the task never")
    print("wakes the machine itself.")
    return 0 if not bad else 1


def cmd_tray(cfg, log):
    """مؤشر صغير فوق الشاشة: بيقول شغال ولا لأ، وآخر جمع إمتى. دوس عليه يفتح الأرقام."""
    try:
        import tkinter as tk
        import webbrowser
        import subprocess
    except Exception:
        write_status_file(connect())
        return 0

    conn = connect()

    def snapshot():
        try:
            return status_snapshot(conn)
        except Exception:
            return {"last_run": None, "last_ok": None, "error": None, "today": 0, "total": 0}

    root = tk.Tk()
    root.title("مرصد")
    try:
        root.overrideredirect(True)
        root.attributes("-topmost", True)
    except Exception:
        pass
    root.configure(bg="#12151c")
    w, h = 250, 62
    try:
        sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
        root.geometry("%dx%d+%d+%d" % (w, h, sw - w - 24, sh - h - 70))
    except Exception:
        root.geometry("%dx%d" % (w, h))

    label = tk.Label(root, text="", bg="#12151c", fg="#9aa3b2",
                     font=("Segoe UI", 9), justify="right", anchor="e", padx=10, pady=6)
    label.pack(fill="both", expand=True)

    state = {"x": 0, "y": 0, "moved": False}

    def open_dashboard(event=None):
        try:
            webbrowser.open(DASHBOARD_PATH.resolve().as_uri())
        except Exception:
            pass

    def collect_now(event=None):
        try:
            subprocess.Popen([sys.executable, str(ROOT / "marsad.py"), "now"],
                             creationflags=0x08000000 if os.name == "nt" else 0)
        except Exception:
            pass

    def close(event=None):
        root.destroy()

    menu = tk.Menu(root, tearoff=0)
    menu.add_command(label="افتح الأرقام", command=open_dashboard)
    menu.add_command(label="اجمع دلوقتي", command=collect_now)
    menu.add_separator()
    menu.add_command(label="إغلاق المؤشر", command=close)

    def press(e):
        state["x"], state["y"], state["moved"] = e.x, e.y, False

    def drag(e):
        root.geometry("+%d+%d" % (root.winfo_x() + e.x - state["x"],
                                  root.winfo_y() + e.y - state["y"]))
        state["moved"] = True

    def release(e):
        if not state["moved"]:
            open_dashboard()

    def popup(e):
        try:
            menu.tk_popup(e.x_root, e.y_root)
        except Exception:
            pass

    for wdg in (root, label):
        wdg.bind("<ButtonPress-1>", press)
        wdg.bind("<B1-Motion>", drag)
        wdg.bind("<ButtonRelease-1>", release)
        wdg.bind("<Button-3>", popup)

    def refresh():
        s = snapshot()
        last = parse_iso(s["last_ok"])
        fresh = last and (now_utc() - last) < timedelta(minutes=90)
        if s["error"] and not fresh:
            color, head = "#fbbf24", "● مرصد — فيه تحذير"
        elif fresh:
            color, head = "#4ade80", "● مرصد شغال"
        else:
            color, head = "#9aa3b2", "● مرصد — مستني الدورة الجاية"
        label.config(text="%s\nآخر جمع %s • %s النهاردة" % (
            head, fmt_when(s["last_ok"]), fmt_num(s["today"])), fg=color)
        try:
            root.after(60000, refresh)
        except Exception:
            pass

    refresh()
    try:
        root.mainloop()
    except Exception:
        pass
    return 0


def main(argv=None):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    p = argparse.ArgumentParser(description="مرصد — جمع وتحليل من مصادر مفتوحة")
    sub = p.add_subparsers(dest="cmd")
    pc = sub.add_parser("collect", help="دورة جمع")
    pc.add_argument("--source", default=None, help="مصدر واحد بس")
    pc.add_argument("--once", action="store_true", help="متجاهل الفترات، اجمع الكل دلوقتي")
    sub.add_parser("daemon", help="جمع مستمر في نافذة")
    sub.add_parser("tick", help="دورة خفيفة واحدة (دي اللي بتشتغل في الخلفية)")
    sub.add_parser("now", help="اجمع كل حاجة دلوقتي بسرعة")
    sub.add_parser("tray", help="المؤشر الصغير")
    pr = sub.add_parser("report", help="اكتب تقرير اليوم")
    pr.add_argument("--day", default=None)
    sub.add_parser("dashboard", help="ابني صفحة الأرقام")
    pq = sub.add_parser("query", help="استعلام قراءة على المخزن")
    pq.add_argument("sql")
    sub.add_parser("export", help="تصدير JSON لكل الأدوات")
    sub.add_parser("analyse", help="تحليل حركة السوق وزوايا البوستات")
    sub.add_parser("history", help="لقطات الموضوعات اليومية")
    sub.add_parser("status", help="حالة المصادر")
    sub.add_parser("doctor", help="فحص الجهاز والمصادر")
    sub.add_parser("tasks", help="تسجيل مهام الخلفية بحيث تلحق بعد النوم")
    args = p.parse_args(argv)

    log = setup_logging(verbose=True)
    cfg = load_config()

    if args.cmd == "daemon":
        return cmd_collect(cfg, log, loop=True)
    if args.cmd == "tick":
        return cmd_tick(cfg, log)
    if args.cmd == "now":
        return cmd_now(cfg, log)
    if args.cmd == "tasks":
        return cmd_tasks(cfg, log)
    if args.cmd == "tray":
        return cmd_tray(cfg, log)
    if args.cmd == "collect":
        return cmd_collect(cfg, log, only=args.source, loop=False)
    if args.cmd == "report":
        conn = connect()
        path, nums = write_report(cfg, conn, log, day=args.day)
        print("التقرير: %s" % path)
        return 0
    if args.cmd == "dashboard":
        conn = connect()
        path, nums = write_dashboard(cfg, conn, log)
        print("الأرقام: %s" % path)
        return 0
    if args.cmd == "query":
        conn = connect()
        run_query(conn, args.sql)
        return 0
    if args.cmd == "export":
        conn = connect()
        path, n = export_json(cfg, conn, log)
        print("التصدير: %s (%s عنصر)" % (path, fmt_num(n)))
        return 0
    if args.cmd == "analyse":
        if analysis is None:
            print("MISSING analyse.py next to marsad.py")
            return 1
        conn = connect()
        text, _res = analysis.report_section(conn, cfg)
        print(text)
        return 0
    if args.cmd == "history":
        if analysis is None:
            print("MISSING analyse.py next to marsad.py")
            return 1
        conn = connect()
        for row in analysis.history(conn):
            print(row["day"], row["tag"], row["items"], row["stories"], row["sources"])
        return 0
    if args.cmd == "status":
        conn = connect()
        cmd_status(cfg, conn)
        return 0
    if args.cmd == "doctor":
        conn = connect()
        cmd_doctor(cfg, conn, log)
        return 0
    p.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
