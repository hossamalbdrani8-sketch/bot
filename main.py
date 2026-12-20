import os
import io
import sys
import json
import time
import random
import urllib.request
import xml.etree.ElementTree as ET
import asyncio
import logging
import math
import sqlite3
from datetime import datetime, timedelta, timezone

import aiohttp
from aiohttp import web
from PIL import Image, ImageDraw, ImageFont

try:
    import arabic_reshaper
    from bidi.algorithm import get_display

    def rtl(text):
        return get_display(arabic_reshaper.reshape(str(text)))
except ImportError:
    def rtl(text):
        return str(text)

# =========================================================
# AI PRO MAX V18.17 - TASI OFFICIAL HISTORICAL FIX
# =========================================================

APP = "AI PRO MAX"
VERSION = "V18.17-TASI-FIX2"

CHAT_ID = os.getenv("CHAT_ID", "").strip()
CRYPTO_TOKEN = os.getenv("CRYPTO_TOKEN", "").strip()
SAHMK_API_KEY = os.getenv("SAHMK_API_KEY", "").strip()
TASI_TOKEN = os.getenv("TASI_TOKEN", "").strip()
TWELVEDATA_API_KEY = os.getenv("TWELVEDATA_API_KEY", "").strip()
US_TOKEN = os.getenv("US_TOKEN", "").strip()

US_MIN_PRICE = float(os.getenv("US_MIN_PRICE", "0.15"))
SPLITS_TTL = 30 * 86400
SCAN_SECONDS = int(os.getenv("SCAN_SECONDS", "180"))
TASI_BATCH_SIZE = 2
TD_CACHE_TTL = 1800
MAX_TD_CALLS_PER_MIN = int(os.getenv("MAX_TD_CALLS_PER_MIN", "7"))
DAILY_TD_SOFT_CAP = int(os.getenv("DAILY_TD_SOFT_CAP", "750"))
CRYPTO_NEWS_TTL = int(os.getenv("CRYPTO_NEWS_TTL", "900"))

DB_PATH = os.getenv("DB_PATH", "/data/ai_pro_max.db")
SAHMK_UNIVERSE_TTL = 30 * 86400

WEB_HOST = "0.0.0.0"
WEB_PORT = int(os.getenv("PORT", "8080"))

ALL_TIMEFRAMES = ["3m", "5m", "15m", "1h", "4h"]
TF_AR_NAMES = {
    "3m": "3 دقائق",
    "5m": "5 دقائق",
    "15m": "15 دقيقة",
    "1h": "1 ساعة",
    "4h": "4 ساعات",
}
TF_AR_SHORT = {
    "3m": "3د",
    "5m": "5د",
    "15m": "15د",
    "1h": "1س",
    "4h": "4س",
}
HIGHER_TF_MAP = {
    "3m": "15m",
    "5m": "1h",
    "15m": "1h",
    "1h": "4h",
    "4h": "4h",
}
STOP_LOSS_PCT = 2.0

TELEGRAM_API = "https://api.telegram.org"
SAHMK_API = "https://api.sahmk.sa/api/v1"
TWELVE_API = "https://api.twelvedata.com"
CRYPTO_RSS_FEEDS = [
    "https://cointelegraph.com/rss",
    "https://www.coindesk.com/arc/outboundfeeds/rss/",
]

WIDTH = 2400
HEIGHT = 3350

logging.basicConfig(
    level=logging.INFO,
    stream=sys.stdout,
    format="%(asctime)s | %(levelname)s | %(message)s",
)
log = logging.getLogger("AIPROMAX")

UNIVERSES_REF = {"US": [], "TASI": [], "CRYPTO": []}
TD_BARS_CACHE = {}
SPLITS_MEM_CACHE = {}
TD_CALL_TIMESTAMPS = []
CRYPTO_NEWS_CACHE = {"ts": 0.0, "items": []}
CRYPTO_VOL_CACHE = {}
SAHMK_BULK_CACHE = {"ts": 0.0, "map": {}}
SAHMK_DIAGNOSTICS = {"last_http": 0, "last_error": "", "quotes_ok": 0, "last_symbol": ""}

POS_KEYWORDS = (
    "partnership", "partner", "invest", "investment", "funding", "backed",
    "listing", "listed", "launch", "mainnet", "adoption", "etf approved",
    "شراكة", "استثمار", "إدراج", "إطلاق",
)
NEG_KEYWORDS = (
    "investigation", "sec", "sued", "lawsuit", "exploit", "hack", "shutdown",
    "delist", "delisted", "halt", "suspend", "whale dump", "whale sell", "rug",
    "تحقيق", "إيقاف", "اختراق", "شطب", "بيع حيتان",
)
MOVE_KEYWORDS = (
    "breaking", "sec", "fed", "etf", "hack", "listing", "unlock", "whale",
    "court", "approval", "court ruling", "merge", "acquisition",
)

def _window_0300_key(now_ts=None):
    dt = datetime.fromtimestamp(now_ts or time.time(), tz=timezone(timedelta(hours=3)))
    shifted = dt - timedelta(hours=3)
    return shifted.strftime("%Y-%m-%d")

def _can_call_td():
    now_ts = time.time()
    global TD_CALL_TIMESTAMPS
    TD_CALL_TIMESTAMPS = [t for t in TD_CALL_TIMESTAMPS if now_ts - t < 60.0]
    if len(TD_CALL_TIMESTAMPS) >= MAX_TD_CALLS_PER_MIN:
        return False
    con = db()
    w_key = _window_0300_key(now_ts)
    row = con.execute("SELECT calls FROM td_quota WHERE window_key=?", (w_key,)).fetchone()
    con.close()
    used = int(row[0]) if row else 0
    return used < DAILY_TD_SOFT_CAP

def _record_td_call():
    now_ts = time.time()
    TD_CALL_TIMESTAMPS.append(now_ts)
    w_key = _window_0300_key(now_ts)
    con = db()
    con.execute("""
        INSERT INTO td_quota VALUES(?, 1)
        ON CONFLICT(window_key) DO UPDATE SET calls = calls + 1
    """, (w_key,))
    con.commit()
    con.close()

def bot_details(market):
    if market == "US":
        return US_TOKEN, CHAT_ID
    if market == "TASI":
        return TASI_TOKEN, CHAT_ID
    return CRYPTO_TOKEN, CHAT_ID

def currency_ar(market):
    return "ريال" if market == "TASI" else "دولار"

def get_us_session_label():
    now_utc = datetime.now(timezone.utc)
    et_offset = -4 if 3 <= now_utc.month <= 11 else -5
    now_et = now_utc + timedelta(hours=et_offset)
    if now_et.weekday() >= 5:
        return "متابعة 7/24"
    mins = now_et.hour * 60 + now_et.minute
    if 240 <= mins < 570:
        return "قبل الافتتاح"
    if 570 <= mins < 960:
        return "أثناء السوق"
    if 960 <= mins < 1200:
        return "بعد الإغلاق"
    return "متابعة 7/24"

def get_tasi_session_label():
    now_ksa = datetime.now(timezone.utc) + timedelta(hours=3)
    if now_ksa.weekday() in (4, 5):
        return "متابعة 5/24"
    mins = now_ksa.hour * 60 + now_ksa.minute
    if 540 <= mins < 600:
        return "مزاد ما قبل الافتتاح"
    if 600 <= mins < 910:
        return "أثناء التداول"
    if 910 <= mins < 930:
        return "مزاد الإغلاق"
    return "متابعة 5/24"

def market_label(market):
    if market == "US":
        return f"السوق الأمريكي - {get_us_session_label()}"
    if market == "TASI":
        return f"السوق السعودي - {get_tasi_session_label()}"
    return "العملات الرقمية - رصد 24/24"

# =========================================================
# DATABASE
# =========================================================

def db():
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.execute("PRAGMA journal_mode=WAL;")
    con.execute("PRAGMA synchronous=NORMAL;")
    con.execute("""
        CREATE TABLE IF NOT EXISTS targets (
            market TEXT, symbol TEXT, timeframe TEXT, target_no INTEGER,
            target_price REAL, hit INTEGER DEFAULT 0, created REAL,
            PRIMARY KEY (market, symbol, timeframe, target_no)
        )
    """)
    con.execute("""
        CREATE TABLE IF NOT EXISTS cursors (
            market TEXT PRIMARY KEY, position INTEGER DEFAULT 0
        )
    """)
    con.execute("""
        CREATE TABLE IF NOT EXISTS universes (
            market TEXT PRIMARY KEY, symbols_json TEXT, updated REAL
        )
    """)
    con.execute("""
        CREATE TABLE IF NOT EXISTS live_ticks (
            market TEXT, symbol TEXT, ts REAL, open REAL, high REAL, low REAL, close REAL, volume REAL,
            PRIMARY KEY (market, symbol, ts)
        )
    """)
    con.execute("""
        CREATE TABLE IF NOT EXISTS us_splits (
            symbol TEXT PRIMARY KEY, ratio_ar TEXT, split_date TEXT, updated REAL
        )
    """)
    con.execute("""
        CREATE TABLE IF NOT EXISTS td_quota (
            window_key TEXT PRIMARY KEY, calls INTEGER DEFAULT 0
        )
    """)
    con.commit()
    return con

def get_cursor(market):
    con = db()
    row = con.execute("SELECT position FROM cursors WHERE market=?", (market,)).fetchone()
    con.close()
    return row[0] if row else 0

def set_cursor(market, position):
    con = db()
    con.execute("""
        INSERT INTO cursors VALUES(?,?)
        ON CONFLICT(market) DO UPDATE SET position=excluded.position
    """, (market, position))
    con.commit()
    con.close()

def save_universe(market, symbols):
    if not symbols:
        return
    con = db()
    con.execute("""
        INSERT INTO universes VALUES(?,?,?)
        ON CONFLICT(market) DO UPDATE SET symbols_json=excluded.symbols_json, updated=excluded.updated
    """, (market, json.dumps(symbols), time.time()))
    con.commit()
    con.close()

def load_universe_with_age(market):
    con = db()
    row = con.execute("SELECT symbols_json, updated FROM universes WHERE market=?", (market,)).fetchone()
    con.close()
    if not row:
        return [], 0.0
    try:
        data = json.loads(row[0])
        return (data if isinstance(data, list) else []), float(row[1] or 0.0)
    except Exception:
        return [], 0.0

def load_universe(market):
    symbols, _ = load_universe_with_age(market)
    return symbols

def store_live_tick(market, symbol, o, h, l, c, v):
    con = db()
    now_ts = time.time()
    con.execute(
        "INSERT OR REPLACE INTO live_ticks VALUES(?,?,?,?,?,?,?,?)",
        (market, symbol, now_ts, float(o), float(h), float(l), float(c), float(v)),
    )
    con.execute("""
        DELETE FROM live_ticks
        WHERE market=? AND symbol=? AND ts NOT IN (
            SELECT ts FROM live_ticks WHERE market=? AND symbol=? ORDER BY ts DESC LIMIT 240
        )
    """, (market, symbol, market, symbol))
    con.commit()
    con.close()

def get_live_ticks_bars(market, symbol):
    con = db()
    rows = con.execute("""
        SELECT open, high, low, close, volume, ts
        FROM live_ticks WHERE market=? AND symbol=? ORDER BY ts ASC
    """, (market, symbol)).fetchall()
    con.close()
    return [{"open": r[0], "high": r[1], "low": r[2], "close": r[3], "volume": r[4], "time": r[5]} for r in rows]

def get_tasi_latest_pct_map():
    con = db()
    rows = con.execute("""
        SELECT symbol, close FROM live_ticks
        WHERE market='TASI' ORDER BY ts DESC
    """).fetchall()
    con.close()
    by_sym = {}
    for sym, c in rows:
        by_sym.setdefault(str(sym).upper(), []).append(float(c or 0.0))
    pct_map = {}
    for sym, vals in by_sym.items():
        if len(vals) >= 2 and vals[1] > 0:
            pct_map[sym] = ((vals[0] / vals[1]) - 1.0) * 100.0
    return pct_map

def get_targets(market, symbol, tf):
    con = db()
    rows = con.execute(
        "SELECT target_no, target_price, hit FROM targets WHERE market=? AND symbol=? AND timeframe=? ORDER BY target_no",
        (market, symbol, tf),
    ).fetchall()
    con.close()
    return rows

def get_cached_us_split(symbol):
    sym = symbol.upper()
    if sym in SPLITS_MEM_CACHE:
        entry, ts = SPLITS_MEM_CACHE[sym]
        if (time.time() - ts) < SPLITS_TTL:
            return entry
    con = db()
    row = con.execute("SELECT ratio_ar, split_date, updated FROM us_splits WHERE symbol=?", (sym,)).fetchone()
    con.close()
    if row and (time.time() - float(row[2] or 0)) < SPLITS_TTL:
        entry = {"ratio": row[0], "date": row[1]} if row[0] else None
        SPLITS_MEM_CACHE[sym] = (entry, time.time())
        return entry
    return None

def save_us_split(symbol, entry):
    sym = symbol.upper()
    ratio = (entry or {}).get("ratio", "")
    sdate = (entry or {}).get("date", "")
    SPLITS_MEM_CACHE[sym] = (entry if ratio else None, time.time())
    con = db()
    con.execute("""
        INSERT INTO us_splits VALUES(?,?,?,?)
        ON CONFLICT(symbol) DO UPDATE SET ratio_ar=excluded.ratio_ar, split_date=excluded.split_date, updated=excluded.updated
    """, (sym, ratio, sdate, time.time()))
    con.commit()
    con.close()

# =========================================================
# CRYPTO VERIFIED NEWS & FALLBACK VOLUME/TRADES
# =========================================================

async def fetch_crypto_news_feed(session):
    now_ts = time.time()
    if (now_ts - CRYPTO_NEWS_CACHE["ts"]) < CRYPTO_NEWS_TTL and CRYPTO_NEWS_CACHE["items"]:
        return CRYPTO_NEWS_CACHE["items"]
    items = []
    for url in CRYPTO_RSS_FEEDS:
        try:
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=12)) as resp:
                if resp.status != 200:
                    continue
                xml_text = await resp.text()
                root = ET.fromstring(xml_text)
                for node in root.findall(".//item")[:25]:
                    title = (node.findtext("title") or "").strip()
                    if title:
                        items.append({"title": title, "low": title.lower()})
        except Exception:
            continue
    if items:
        CRYPTO_NEWS_CACHE["ts"] = now_ts
        CRYPTO_NEWS_CACHE["items"] = items
    return CRYPTO_NEWS_CACHE["items"]

async def match_crypto_news(session, symbol):
    base = str(symbol).split("/")[0].split("-")[0].replace("USDT", "").replace("USD", "").strip().lower()
    if not base or len(base) < 2:
        return None
    feed = await fetch_crypto_news_feed(session)
    for it in feed:
        low = it["low"]
        if f" {base} " not in f" {low} " and base not in low:
            continue
        title = it["title"]
        if any(k in low for k in NEG_KEYWORDS):
            return {"kind": "neg", "text": f"تحذير: {title[:68]}"}
        if any(k in low for k in POS_KEYWORDS):
            return {"kind": "pos", "text": f"خبر إيجابي موثق: {title[:64]}"}
        if any(k in low for k in MOVE_KEYWORDS):
            return {"kind": "move", "text": f"خبر مؤثر محتمل: {title[:64]}"}
    return None

async def fetch_crypto_fallback_stats(session, symbol):
    base = str(symbol).split("/")[0].split("-")[0].replace("USDT", "").replace("USD", "").strip().upper()
    if not base:
        return 0.0, 0
    cached = CRYPTO_VOL_CACHE.get(base)
    if cached and (time.time() - cached["ts"]) < 900:
        return cached["vol"], cached["trades"]
    vol, trades = 0.0, 0
    try:
        pair = f"{base}USDT"
        async with session.get(f"https://api.binance.com/api/v3/ticker/24hr?symbol={pair}", timeout=aiohttp.ClientTimeout(total=8)) as resp:
            if resp.status == 200:
                d = await resp.json(content_type=None)
                vol = float(d.get("volume") or 0.0)
                trades = int(float(d.get("count") or 0))
    except Exception:
        pass
    CRYPTO_VOL_CACHE[base] = {"ts": time.time(), "vol": vol, "trades": trades}
    return vol, trades

# =========================================================
# FONTS & DRAWING
# =========================================================

_AR_FONT_CACHE, _EN_FONT_CACHE = {}, {}
_AR_FONT_PATH, _EN_FONT_PATH = None, None

def _download_font(target_path, urls):
    for url in urls:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = resp.read()
                if len(data) > 20000:
                    with open(target_path, "wb") as f:
                        f.write(data)
                    return target_path
        except Exception:
            pass
    return None

def ensure_fonts():
    global _AR_FONT_PATH, _EN_FONT_PATH
    script_dir = os.path.dirname(os.path.abspath(__file__))
    if not (_AR_FONT_PATH and os.path.exists(_AR_FONT_PATH)):
        for p in [
            os.path.join(script_dir, "NotoSansArabic-Bold.ttf"),
            os.path.join(script_dir, "NotoNaskhArabic-Bold.ttf"),
            "/tmp/NotoSansArabic-Bold.ttf",
            "/usr/share/fonts/truetype/noto/NotoSansArabic-Bold.ttf",
        ]:
            if p and os.path.exists(p) and os.path.getsize(p) > 10000:
                _AR_FONT_PATH = p
                break
        if not _AR_FONT_PATH:
            _AR_FONT_PATH = _download_font(
                "/tmp/NotoSansArabic-Bold.ttf",
                [
                    "https://raw.githubusercontent.com/notofonts/arabic/main/fonts/NotoSansArabic/hinted/ttf/NotoSansArabic-Bold.ttf",
                    "https://github.com/googlefonts/noto-fonts/raw/main/hinted/ttf/NotoSansArabic/NotoSansArabic-Bold.ttf",
                ],
            )
    if not (_EN_FONT_PATH and os.path.exists(_EN_FONT_PATH)):
        for p in [
            os.path.join(script_dir, "Roboto-Bold.ttf"),
            "/tmp/Roboto-Bold.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        ]:
            if p and os.path.exists(p) and os.path.getsize(p) > 10000:
                _EN_FONT_PATH = p
                break
        if not _EN_FONT_PATH:
            _EN_FONT_PATH = _download_font(
                "/tmp/Roboto-Bold.ttf",
                ["https://github.com/googlefonts/roboto/raw/main/src/hinted/Roboto-Bold.ttf"],
            )

def load_ar_font(size):
    if size in _AR_FONT_CACHE:
        return _AR_FONT_CACHE[size]
    ensure_fonts()
    if _AR_FONT_PATH:
        try:
            fnt = ImageFont.truetype(_AR_FONT_PATH, size)
            _AR_FONT_CACHE[size] = fnt
            return fnt
        except Exception:
            pass
    return load_en_font(size)

def load_en_font(size):
    if size in _EN_FONT_CACHE:
        return _EN_FONT_CACHE[size]
    ensure_fonts()
    if _EN_FONT_PATH:
        try:
            fnt = ImageFont.truetype(_EN_FONT_PATH, size)
            _EN_FONT_CACHE[size] = fnt
            return fnt
        except Exception:
            pass
    fnt = ImageFont.load_default()
    _EN_FONT_CACHE[size] = fnt
    return fnt

def _is_arabic_char(ch):
    code = ord(ch)
    return (
        (0x0600 <= code <= 0x06FF)
        or (0x0750 <= code <= 0x077F)
        or (0x08A0 <= code <= 0x08FF)
        or (0xFB50 <= code <= 0xFDFF)
        or (0xFE70 <= code <= 0xFEFF)
    )

def draw_smart(draw, xy, text, size, fill, anchor="ra", use_rtl=True):
    s = rtl(text) if use_rtl else str(text)
    if not s:
        return
    ar_f, en_f = load_ar_font(size), load_en_font(size)
    runs, cur_chars, cur_is_ar = [], [], None
    for ch in s:
        is_ar = cur_is_ar if (ch == " " and cur_is_ar is not None) else _is_arabic_char(ch)
        if cur_is_ar is None or is_ar == cur_is_ar:
            cur_chars.append(ch)
            cur_is_ar = is_ar
        else:
            runs.append(("".join(cur_chars), ar_f if cur_is_ar else en_f))
            cur_chars, cur_is_ar = [ch], is_ar
    if cur_chars:
        runs.append(("".join(cur_chars), ar_f if cur_is_ar else en_f))
    measured = [(seg, fnt, draw.textlength(seg, font=fnt)) for seg, fnt in runs]
    total_w = sum(w for _, _, w in measured)
    x, y = xy
    h_align = anchor[0] if len(anchor) >= 1 else "l"
    v_align = anchor[1] if len(anchor) >= 2 else "a"
    cur_x = (x - total_w) if h_align == "r" else ((x - total_w / 2.0) if h_align == "m" else x)
    for seg, fnt, w in measured:
        draw.text((cur_x, y), seg, font=fnt, fill=fill, anchor=f"l{v_align}")
        cur_x += w

def fmt_num(value):
    if value is None:
        return "--"
    v = float(value)
    if abs(v) >= 100:
        return f"{v:,.2f}"
    if abs(v) >= 1:
        return f"{v:,.4f}"
    if abs(v) >= 0.01:
        return f"{v:,.5f}"
    return f"{v:,.6f}"

def fmt_exact_integer(value):
    if value is None or value <= 0:
        return "0"
    v = float(value)
    return f"{int(round(v)):,}" if v >= 1 else f"{v:,.4f}"

def money_ar(value, market):
    return f"{fmt_num(value)} {currency_ar(market)}"

# =========================================================
# DASHBOARD & RADAR
# =========================================================

def create_arabic_dashboard(market, item, tf, result, hits):
    image = Image.new("RGB", (WIDTH, HEIGHT), "#06101E")
    draw = ImageDraw.Draw(image)

    is_up = result["change"] >= 0
    score = result["score"]
    strong_liq = result.get("strong_liquidity", False)
    htf_confirmed = result.get("htf_confirmed", False)
    htf_label = result.get("htf_status_ar", "قيد التأكيد")
    risk_level = result.get("risk_level", 2)

    white = "#F7FAFF"
    green, green_soft, green_border = "#18E082", "#0E3126", "#22D480"
    red, red_soft, red_border = "#FF4D64", "#36111C", "#F54960"
    blue, blue_soft, blue_border = "#38BDF8", "#0E2942", "#38BDF8"
    navy_header, navy_panel, navy_card, navy_border = "#0E2340", "#0C1A2F", "#122642", "#26456C"
    muted, gold, gold_soft = "#B2C6DE", "#FFD15C", "#2E2510"

    accent_main = green if is_up else red
    accent_bg = green_soft if is_up else red_soft
    accent_border = green_border if is_up else red_border
    tf_ar = TF_AR_NAMES.get(tf, tf)
    price = result["price"]
    symbol = str(item["symbol"])

    def panel_box(x1, y1, x2, y2, fill=navy_panel, outline=navy_border, width=3):
        draw.rounded_rectangle((x1, y1, x2, y2), radius=32, fill=fill, outline=outline, width=width)

    panel_box(50, 30, WIDTH - 50, 185, fill=navy_header, outline=accent_border, width=4)
    draw_smart(draw, (WIDTH - 95, 108), "رادار الذكاء الاصطناعي المتقدم", 64, white, anchor="rm", use_rtl=True)
    draw_smart(draw, (95, 108), f"{market_label(market)}  |  فريم {tf_ar}", 42, accent_main, anchor="lm", use_rtl=True)

    panel_box(50, 205, WIDTH - 50, 815, fill=navy_panel, outline=accent_border, width=4)
    draw_smart(draw, (WIDTH - 95, 295), symbol, 74, white, anchor="rm", use_rtl=False)
    draw.rounded_rectangle((95, 255, 595, 355), radius=22, fill=accent_bg, outline=accent_border, width=3)
    draw_smart(draw, (345, 305), "الأكثر ارتفاعا" if is_up else "الأكثر انخفاضا", 44, accent_main, anchor="mm", use_rtl=True)
    draw.rounded_rectangle((620, 255, 1140, 355), radius=22, fill=gold_soft, outline=gold, width=3)
    draw_smart(draw, (880, 305), f"أولوية السهم: {score} من 100", 44, gold, anchor="mm", use_rtl=True)

    draw_smart(draw, (WIDTH // 2, 465), f"{fmt_num(price)} {currency_ar(market)}", 104, accent_main, anchor="mm", use_rtl=True)

    risk_txt = "مخاطرة منخفضة" if risk_level == 1 else ("مخاطرة متوسطة" if risk_level == 2 else "مخاطرة عالية")
    risk_txt_color = green if risk_level == 1 else (gold if risk_level == 2 else red)
    draw_smart(draw, (WIDTH - 95, 565), f"درجة المخاطرة: {risk_txt}", 42, risk_txt_color, anchor="rm", use_rtl=True)

    dot_colors = (
        [green, green, green] if risk_level == 1
        else ([green, green, red] if risk_level == 2 else [red, red, red])
    )
    for d_i, d_col in enumerate(dot_colors):
        cx = 1260 - d_i * 65
        draw.ellipse((cx - 22, 543, cx + 22, 587), fill=d_col, outline="#FFFFFF", width=2)

    active_alerts = []
    news_info = result.get("crypto_news") if market == "CRYPTO" else None
    if market == "CRYPTO" and news_info:
        active_alerts.append(news_info["text"])
    if market == "US" and result.get("reverse_split"):
        sp = result["reverse_split"]
        active_alerts.append(f"تقسيم عكسي: {sp.get('ratio', '')} | {sp.get('date', '')}")
    if result.get("accumulation"):
        active_alerts.append("رصد تجميع سعري")
    if result.get("breakout_detected"):
        active_alerts.append(result["breakout_label_ar"])
    if hits:
        active_alerts.append("تحقق هدف " + "، ".join(f"{n}" for n, _ in hits))

    alert_banner = "  |  ".join(active_alerts[:2]) if active_alerts else f"مقاومة أسبوعية: {fmt_num(result['weekly_resistance'])} {currency_ar(market)}"
    is_danger = (market == "US" and bool(result.get("reverse_split"))) or (news_info and news_info["kind"] == "neg")
    is_pos_news = bool(news_info and news_info["kind"] == "pos")
    banner_bg = red_soft if is_danger else (green_soft if (is_pos_news or result.get("breakout_detected") or hits) else navy_card)
    banner_outline = red_border if is_danger else (green_border if (is_pos_news or result.get("breakout_detected") or hits) else navy_border)
    banner_color = red if is_danger else (green if (is_pos_news or result.get("breakout_detected") or hits) else gold)
    draw.rounded_rectangle((95, 620, WIDTH - 95, 705), radius=18, fill=banner_bg, outline=banner_outline, width=2)
    draw_smart(draw, (WIDTH // 2, 662), alert_banner, 44, banner_color, anchor="mm", use_rtl=True)

    draw_smart(draw, (WIDTH - 95, 760), f"تأكيد الفريم الأكبر: {htf_label}", 44, green if htf_confirmed else gold, anchor="rm", use_rtl=True)
    draw_smart(draw, (95, 760), f"مقاومة أسبوعية: {fmt_num(result['weekly_resistance'])}", 44, gold, anchor="lm", use_rtl=True)

    panel_box(50, 835, WIDTH - 50, 1390, fill=navy_panel, outline=navy_border, width=3)
    draw_smart(draw, (WIDTH - 95, 890), "رصد حجم التداول والسيولة بالأرقام والتجميع والاختراقات", 56, gold, anchor="rm", use_rtl=True)

    if market == "CRYPTO":
        metrics = [
            ("الحجم (رقمي)", fmt_exact_integer(result["volume"]), green if strong_liq else white),
            ("الصفقات (رقمي)", fmt_exact_integer(result.get("deals_count", 0)), white),
            ("متوسط حجم التداول (رقمي)", fmt_exact_integer(result["avg_volume"]), white),
            ("حالة التجميع السعري", "تجميع نشط" if result["accumulation"] else "حركة طبيعية", green if result["accumulation"] else muted),
            ("رصد الأخبار", news_info["kind"].upper() if news_info else "لا يوجد خبر موثق", green if is_pos_news else (red if is_danger else muted)),
            ("متوسط السيولة السعري", f"{fmt_num(result['vwap'])} {currency_ar(market)}" if result["vwap"] is not None else "غير متاح", white),
        ]
    else:
        metrics = [
            ("حجم التداول الفعلي (رقمي)", fmt_exact_integer(result["volume"]), green if strong_liq else white),
            ("قيمة السيولة المتدفقة (رقمي)", f"{fmt_exact_integer(result['liquidity_value'])} {currency_ar(market)}", green if strong_liq else white),
            ("متوسط حجم التداول (رقمي)", fmt_exact_integer(result["avg_volume"]), white),
            ("حالة التجميع السعري", "تجميع نشط" if result["accumulation"] else "حركة طبيعية", green if result["accumulation"] else muted),
            ("رصد الاختراقات", result["breakout_label_ar"] if result["breakout_detected"] else "لا يوجد اختراق حالي", green if result["breakout_detected"] else muted),
            ("متوسط السيولة السعري", f"{fmt_num(result['vwap'])} {currency_ar(market)}" if result["vwap"] is not None else "غير متاح", white),
        ]
    for idx, (label, val_str, val_color) in enumerate(metrics):
        row, col = idx // 3, idx % 3
        box_x2 = (WIDTH - 95) - col * 747
        box_x1 = box_x2 - 716
        box_y1 = 945 + row * 210
        draw.rounded_rectangle((box_x1, box_y1, box_x2, box_y1 + 185), radius=22, fill=navy_card, outline=navy_border, width=2)
        draw_smart(draw, (box_x2 - 24, box_y1 + 42), label, 40, muted, anchor="rm", use_rtl=True)
        draw_smart(draw, ((box_x1 + box_x2) // 2, box_y1 + 132), str(val_str), 42, val_color, anchor="mm", use_rtl=True)

    panel_box(50, 1410, WIDTH - 50, 2010, fill=navy_panel, outline=navy_border, width=3)
    draw_smart(draw, (WIDTH - 95, 1463), "تأكيد الدخول ووقف الخسارة ومناطق العرض والطلب", 56, gold, anchor="rm", use_rtl=True)

    entry_title = "تأكيد دخول (مؤكد)" if result.get("entry_confirmed") else "منطقة الدخول المقترحة"
    draw.rounded_rectangle((1235, 1520, WIDTH - 95, 1630), radius=20, fill=blue_soft, outline=blue_border, width=3)
    draw.ellipse((WIDTH - 155, 1555, WIDTH - 115, 1595), fill="#2563EB", outline="#93C5FD", width=3)
    draw_smart(draw, (WIDTH - 175, 1575), f"{entry_title}: {fmt_num(result['entry_low'])} - {fmt_num(result['entry_high'])}", 42, blue, anchor="rm", use_rtl=True)

    draw.rounded_rectangle((95, 1520, 1205, 1630), radius=20, fill=red_soft, outline=red_border, width=3)
    draw.ellipse((1145, 1555, 1185, 1595), fill="#DC2626", outline="#FCA5A5", width=3)
    draw_smart(draw, (1125, 1575), f"وقف خسارة 2%: {fmt_num(result['stop_loss'])} {currency_ar(market)}", 42, red, anchor="rm", use_rtl=True)

    draw.rounded_rectangle((1235, 1650, WIDTH - 95, 1760), radius=20, fill=green_soft, outline=green_border, width=2)
    draw_smart(draw, (WIDTH - 125, 1705), f"منطقة الطلب: {fmt_num(result['demand_low'])} - {fmt_num(result['demand_high'])}", 42, green, anchor="rm", use_rtl=True)

    draw.rounded_rectangle((95, 1650, 1205, 1760), radius=20, fill=red_soft, outline=red_border, width=2)
    draw_smart(draw, (1175, 1705), f"منطقة العرض: {fmt_num(result['supply_low'])} - {fmt_num(result['supply_high'])}", 42, red, anchor="rm", use_rtl=True)

    emas = result.get("ema", {})
    ema_line = f"متوسط 10: {fmt_num(emas.get(10))}  |  متوسط 14: {fmt_num(emas.get(14))}  |  متوسط 25: {fmt_num(emas.get(25))}  |  متوسط 50: {fmt_num(emas.get(50))}"
    draw_smart(draw, (WIDTH // 2, 1830), ema_line, 42, white, anchor="mm", use_rtl=True)

    htf_name_ar = TF_AR_NAMES.get(HIGHER_TF_MAP.get(tf, "1h"), "1 ساعة")
    draw.rounded_rectangle((95, 1885, WIDTH - 95, 1975), radius=18, fill=green_soft if htf_confirmed else navy_card, outline=green_border if htf_confirmed else navy_border, width=2)
    draw_smart(draw, (WIDTH // 2, 1930), f"حالة الفريم الأكبر ({htf_name_ar}): {htf_label}", 44, green if htf_confirmed else gold, anchor="mm", use_rtl=True)

    panel_box(50, 2030, WIDTH - 50, 3200, fill=navy_panel, outline=navy_border, width=3)
    draw_smart(draw, (WIDTH - 95, 2087), "الأهداف من 1 إلى 20", 62, gold, anchor="rm", use_rtl=True)
    targets = get_targets(market, symbol, tf)
    for idx, (number, target_price, hit) in enumerate(targets[:20]):
        col, row = idx // 10, idx % 10
        x2 = (WIDTH - 95) - col * 1120
        x1 = x2 - 1090
        y1 = 2155 + row * 98
        draw.rounded_rectangle((x1, y1, x2, y1 + 84), radius=16, fill=green_soft if hit else navy_card, outline=green_border if hit else navy_border, width=2)
        mark = "تم تحقيق هدف" if hit else "هدف"
        draw_smart(draw, (x2 - 24, y1 + 42), f"{mark} {number:02d}: {money_ar(target_price, market)}", 45, green if hit else white, anchor="rm", use_rtl=True)

    draw.line((65, 3225, WIDTH - 65, 3225), fill=navy_border, width=3)
    draw_smart(draw, (WIDTH - 95, 3280), "تحليل فني آلي بالذكاء الاصطناعي", 46, accent_main, anchor="rm", use_rtl=True)
    draw_smart(draw, (95, 3280), datetime.now().strftime("%Y-%m-%d  %H:%M:%S"), 44, muted, anchor="lm", use_rtl=False)

    out = io.BytesIO()
    image.save(out, format="PNG", optimize=False, compress_level=3)
    out.seek(0)
    out.name = f"{symbol}_{tf}.png"
    return out

def create_arabic_radar(market, rows_data):
    rows_to_draw = rows_data[:6]
    W, H = 1600, 380 + max(1, len(rows_to_draw)) * 210
    img = Image.new("RGB", (W, H), "#12172A")
    draw = ImageDraw.Draw(img)
    draw_smart(draw, (W // 2, 65), "رادار الفريمات - الأكثر ارتفاعا ثم الأكثر انخفاضا", 48, "#F7FAFF", anchor="mm", use_rtl=True)
    draw_smart(draw, (W // 2, 128), market_label(market), 38, "#18E082", anchor="mm", use_rtl=True)

    for idx, entry in enumerate(rows_to_draw):
        row_y = 350 + idx * 210
        item, tf_map, best_res = entry["item"], entry["tf_results"], entry["best"]
        liq_num = fmt_exact_integer(best_res.get("liquidity_value", 0))
        tag = "صاعد" if best_res.get("change", 0) >= 0 else "هابط"
        draw_smart(draw, (1530, row_y - 24), f"{item['symbol']} [{tag}]", 36, "#FFFFFF", anchor="rm", use_rtl=False)
        if market == "CRYPTO":
            deals_num = fmt_exact_integer(best_res.get("deals_count", 0))
            draw_smart(draw, (1530, row_y + 24), f"حجم: {fmt_exact_integer(best_res.get('volume', 0))} | صفقات: {deals_num}", 27, "#18E082", anchor="rm", use_rtl=True)
        else:
            draw_smart(draw, (1530, row_y + 24), f"سيولة: {liq_num} {currency_ar(market)}", 29, "#18E082", anchor="rm", use_rtl=True)

        if market == "US" and best_res.get("reverse_split"):
            sp = best_res["reverse_split"]
            draw_smart(draw, (1320, row_y - 16), f"تقسيم عكسي ({sp.get('date', '')})", 26, "#FF4D64", anchor="rm", use_rtl=True)
            draw_smart(draw, (1320, row_y + 22), f"نسبة التقسيم: {sp.get('ratio', '')}", 26, "#FFD15C", anchor="rm", use_rtl=True)

        for f_idx, tf_name in enumerate(ALL_TIMEFRAMES):
            cx = 920 - f_idx * 135
            r_obj = tf_map.get(tf_name)
            c_fill = "#18E082" if (r_obj and r_obj["change"] >= 0) else "#FF4D64"
            draw.ellipse((cx - 42, row_y - 42, cx + 42, row_y + 42), fill=c_fill, outline="#CBD5E1", width=3)
            draw_smart(draw, (cx, row_y + 60), TF_AR_SHORT.get(tf_name, tf_name), 24, "#E2E8F0", anchor="mm", use_rtl=True)

    out = io.BytesIO()
    img.save(out, format="PNG", optimize=False, compress_level=3)
    out.seek(0)
    out.name = f"{market}_RADAR.png"
    return out

# =========================================================
# HTTP, TELEGRAM, SAHMK, US SPLITS & GAINERS/LOSERS ORDER
# =========================================================

async def get_json(session, url, headers=None, params=None, count_td=False):
    if count_td:
        if not _can_call_td():
            return None
        _record_td_call()
    try:
        async with session.get(url, headers=headers, params=params, timeout=aiohttp.ClientTimeout(total=15)) as resp:
            if resp.status != 200:
                return None
            return await resp.json(content_type=None)
    except Exception:
        return None


def _sahmk_rows(payload):
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    if not isinstance(payload, dict):
        return []
    for key in ("results", "companies", "items", "data"):
        value = payload.get(key)
        if isinstance(value, list):
            return [x for x in value if isinstance(x, dict)]
        if isinstance(value, dict):
            nested = _sahmk_rows(value)
            if nested:
                return nested
    return [payload]


def _to_positive_float(value):
    try:
        if value is None or isinstance(value, bool):
            return None
        number = float(str(value).replace(",", "").strip())
        return number if math.isfinite(number) and number > 0 else None
    except (TypeError, ValueError):
        return None


def _extract_sahmk_quote_obj(qdata):
    price_keys = (
        "price", "close", "last_price", "current_price", "last",
        "trade_price", "previous_close", "open", "lastPrice",
        "closePrice", "currentPrice", "lastTradePrice", "regularMarketPrice",
    )
    candidates = _sahmk_rows(qdata)
    if isinstance(qdata, dict):
        for key in ("data", "quote", "company", "result", "stock"):
            value = qdata.get(key)
            if isinstance(value, dict):
                candidates.extend(_sahmk_rows(value))
            elif isinstance(value, list):
                candidates.extend(_sahmk_rows(value))

    seen = set()
    for obj in candidates:
        if id(obj) in seen:
            continue
        seen.add(id(obj))
        nested = [obj]
        for key in ("quote", "prices", "market_data", "marketData", "data", "result"):
            value = obj.get(key)
            if isinstance(value, dict):
                nested.append(value)
            elif isinstance(value, list):
                nested.extend(x for x in value if isinstance(x, dict))
        for row in nested:
            for key in price_keys:
                price = _to_positive_float(row.get(key))
                if price is not None:
                    return row, price
    return None


async def _sahmk_get(session, path, params=None):
    if not SAHMK_API_KEY:
        SAHMK_DIAGNOSTICS["last_error"] = "SAHMK_API_KEY غير مضبوط في Environment"
        return None, 0
    headers_list = [
        {"X-API-Key": SAHMK_API_KEY, "Accept": "application/json"},
        {"Authorization": f"Bearer {SAHMK_API_KEY}", "X-API-Key": SAHMK_API_KEY,
         "Accept": "application/json"},
    ]
    last_status, last_error = 0, ""
    for hdrs in headers_list:
        try:
            async with session.get(
                f"{SAHMK_API}{path}", headers=hdrs, params=params,
                timeout=aiohttp.ClientTimeout(total=15),
            ) as resp:
                last_status = resp.status
                SAHMK_DIAGNOSTICS["last_http"] = resp.status
                if resp.status == 200:
                    try:
                        payload = await resp.json(content_type=None)
                        SAHMK_DIAGNOSTICS["last_error"] = ""
                        return payload, 200
                    except Exception as exc:
                        last_error = f"JSON decode: {type(exc).__name__}: {exc}"
                else:
                    last_error = f"HTTP {resp.status}: {(await resp.text())[:300]}"
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {exc}"
    SAHMK_DIAGNOSTICS["last_error"] = last_error or f"HTTP {last_status}"
    log.warning("SAHMK request failed path=%s status=%s error=%s",
                path, last_status, SAHMK_DIAGNOSTICS["last_error"])
    return None, last_status


async def fetch_us_reverse_split(session, symbol):
    sym = symbol.upper()
    cached = get_cached_us_split(sym)
    if cached is not None:
        return cached
    if not TWELVEDATA_API_KEY or not _can_call_td():
        return None
    data = await get_json(session, f"{TWELVE_API}/splits", params={"symbol": sym, "apikey": TWELVEDATA_API_KEY}, count_td=True)
    rows = data.get("splits") if isinstance(data, dict) else (data if isinstance(data, list) else [])
    found = None
    for r in rows or []:
        ratio_raw = str(r.get("ratio") or "")
        sdate = str(r.get("date") or r.get("ex_date") or "")
        try:
            ratio_val = float(ratio_raw)
        except Exception:
            ratio_val = 1.0
        if 0 < ratio_val < 1.0:
            inv = int(round(1.0 / ratio_val))
            found = {"ratio": f"{inv} دمج 1", "date": sdate}
            break
    save_us_split(sym, found or {})
    return found

def order_movers_top_gainers_then_losers(market, universe):
    if not universe:
        return []
    pct_map = {}
    if market == "TASI":
        pct_map = get_tasi_latest_pct_map()
    else:
        for k, entry in TD_BARS_CACHE.items():
            if not k.startswith(f"{market}:"):
                continue
            sym = k.split(":", 1)[1]
            bars = (entry.get("tfs") or {}).get("5m") or []
            if len(bars) >= 2 and bars[-2]["close"]:
                pct_map[sym] = ((bars[-1]["close"] / bars[-2]["close"]) - 1.0) * 100.0
    if not pct_map:
        return universe
    gainers = sorted(
        [x for x in universe if pct_map.get(str(x["symbol"]).upper(), 0.0) >= 0],
        key=lambda item: pct_map.get(str(item["symbol"]).upper(), -999999.0),
        reverse=True,
    )
    losers = sorted(
        [x for x in universe if pct_map.get(str(x["symbol"]).upper(), 0.0) < 0],
        key=lambda item: pct_map.get(str(item["symbol"]).upper(), 999999.0),
    )
    return gainers + losers

async def telegram_text(session, token, chat, message):
    if not token or not chat:
        return False
    try:
        async with session.post(
            f"{TELEGRAM_API}/bot{token}/sendMessage",
            json={"chat_id": chat, "text": message, "disable_web_page_preview": True},
            timeout=aiohttp.ClientTimeout(total=15),
        ) as resp:
            data = await resp.json(content_type=None)
            return resp.status == 200 and bool(data.get("ok"))
    except Exception:
        return False

async def telegram_photo(session, token, chat, photo, symbol_text=""):
    if not token or not chat:
        return False
    form = aiohttp.FormData()
    form.add_field("chat_id", str(chat))
    if symbol_text:
        form.add_field("caption", f"<code>{symbol_text}</code>")
        form.add_field("parse_mode", "HTML")
    form.add_field("photo", photo, filename="AI_PRO_MAX.png", content_type="image/png")
    try:
        async with session.post(f"{TELEGRAM_API}/bot{token}/sendPhoto", data=form, timeout=aiohttp.ClientTimeout(total=25)) as resp:
            data = await resp.json(content_type=None)
            return resp.status == 200 and bool(data.get("ok"))
    except Exception:
        return False

async def start_webhook_server(http_session):
    app = web.Application()
    app["http_session"] = http_session
    app.router.add_get("/", lambda req: web.json_response({"status": "ok", "version": VERSION}))
    for m in ("us", "tasi", "crypto"):
        async def _cb(req, market=m.upper()):
            payload = await req.json() if req.can_read_body else {}
            msg = payload.get("message") or {}
            txt = (msg.get("text") or "").strip()
            cid = (msg.get("chat") or {}).get("id")
            if txt.startswith("/start") and cid:
                tok, _ = bot_details(market)
                cnt = len(UNIVERSES_REF.get(market, []))
                pos = get_cursor(market)
                asyncio.create_task(
                    telegram_text(req.app["http_session"], tok, cid, f"⚡ {APP} {VERSION}\nالسوق: {market} | الرموز: {cnt:,} | المؤشر: {pos:,}")
                )
            return web.json_response({"ok": True})
        app.router.add_post(f"/telegram/{m}", _cb)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    await web.TCPSite(runner, WEB_HOST, WEB_PORT).start()
    return runner

# =========================================================
# UNIVERSES (EXCLUDE OTC / PINK)
# =========================================================

def is_otc_or_pink(symbol, exchange="", mic="", name=""):
    s = str(symbol).upper()
    ex = f"{exchange} {mic} {name}".upper()
    if any(k in ex for k in ("OTC", "PINK", "OTCMKTS", "GREY", "EXPERT")):
        return True
    if s.endswith(("Q", "F", "Y")) and len(s) >= 5:
        return True
    return False

def order_z_to_a_random(items):
    if not items:
        return []
    rev_sorted = sorted(items, key=lambda x: str(x.get("symbol", "")).upper(), reverse=True)
    chunk_size = max(10, len(rev_sorted) // 12)
    mixed = []
    for i in range(0, len(rev_sorted), chunk_size):
        chunk = rev_sorted[i : i + chunk_size]
        random.shuffle(chunk)
        mixed.extend(chunk)
    return mixed

async def get_us_symbols(session):
    cached, updated_at = load_universe_with_age("US")
    if cached and (time.time() - updated_at < 30 * 86400):
        return cached
    if not TWELVEDATA_API_KEY:
        return cached
    data = await get_json(session, f"{TWELVE_API}/stocks", params={"country": "United States", "apikey": TWELVEDATA_API_KEY, "format": "JSON"}, count_td=True)
    rows = data if isinstance(data, list) else (data.get("data", []) if isinstance(data, dict) else [])
    symbols, seen = [], set()
    for it in rows:
        sym = str(it.get("symbol", "")).strip().upper()
        if not sym or sym in seen:
            continue
        if is_otc_or_pink(sym, it.get("exchange", ""), it.get("mic_code", ""), it.get("name", "")):
            continue
        seen.add(sym)
        symbols.append({"symbol": sym, "name": str(it.get("name") or sym)})
    if symbols:
        ordered = order_z_to_a_random(symbols)
        save_universe("US", ordered)
        return ordered
    return cached

async def get_sa_symbols(session):
    cached, updated_at = load_universe_with_age("TASI")
    if cached and (time.time() - updated_at < SAHMK_UNIVERSE_TTL):
        return cached
    if not SAHMK_API_KEY:
        return cached
    data, _ = await _sahmk_get(session, "/companies/", params={"market": "TASI", "limit": 500})
    rows = _sahmk_rows(data) if data is not None else []
    symbols, seen = [], set()
    for it in rows:
        sym = str(it.get("symbol") or it.get("ticker") or it.get("code") or it.get("symbol_code") or "").replace(".SR", "").strip().upper()
        if sym and sym not in seen:
            seen.add(sym)
            symbols.append({"symbol": sym, "name": str(it.get("name_ar") or it.get("name") or sym)})
    if symbols:
        ordered = order_z_to_a_random(symbols)
        save_universe("TASI", ordered)
        return ordered
    return cached

async def get_crypto_symbols(session):
    cached, updated_at = load_universe_with_age("CRYPTO")
    if cached and (time.time() - updated_at < 30 * 86400):
        return cached
    if not TWELVEDATA_API_KEY:
        return cached
    data = await get_json(session, f"{TWELVE_API}/cryptocurrencies", params={"apikey": TWELVEDATA_API_KEY, "format": "JSON"}, count_td=True)
    rows = data if isinstance(data, list) else (data.get("data", []) if isinstance(data, dict) else [])
    symbols, seen = [], set()
    for it in rows:
        sym = str(it.get("symbol", "")).strip().upper()
        if sym and sym not in seen and ("USDT" in sym or sym.endswith("USD")):
            seen.add(sym)
            symbols.append({"symbol": sym, "name": str(it.get("name") or sym)})
    if symbols:
        ordered = order_z_to_a_random(symbols)
        save_universe("CRYPTO", ordered)
        return ordered
    return cached

# =========================================================
# BARS FETCHING & ANALYSIS
# =========================================================

def aggregate_bars(bars, factor):
    if factor <= 1 or not bars:
        return bars
    merged = []
    for i in range(0, len(bars), factor):
        chunk = bars[i : i + factor]
        if len(chunk) < factor:
            break
        merged.append({
            "open": chunk[0]["open"],
            "high": max(x["high"] for x in chunk),
            "low": min(x["low"] for x in chunk),
            "close": chunk[-1]["close"],
            "volume": sum(x["volume"] for x in chunk),
            "time": chunk[-1]["time"],
        })
    return merged

def ensure_min_bars(bars, min_len=30):
    if not bars:
        return []
    if len(bars) >= min_len:
        return bars
    return [dict(bars[0]) for _ in range(min_len - len(bars))] + list(bars)

def _build_multi_tf_from_bars(bars_base):
    if not bars_base:
        return {}
    return {
        "3m": ensure_min_bars(bars_base, 30),
        "5m": ensure_min_bars(bars_base, 30),
        "15m": ensure_min_bars(aggregate_bars(bars_base, 3) or bars_base, 30),
        "1h": ensure_min_bars(aggregate_bars(bars_base, 12) or bars_base, 30),
        "4h": ensure_min_bars(aggregate_bars(bars_base, 48) or bars_base, 30),
    }

async def td_fetch_multi_tf_batch(session, market, symbols_list):
    out = {sym: {} for sym in symbols_list}
    now_ts = time.time()
    missing = []
    for sym in symbols_list:
        c = TD_BARS_CACHE.get(f"{market}:{sym}")
        if c and (now_ts - c["ts"]) < TD_CACHE_TTL:
            out[sym] = c["tfs"]
        else:
            missing.append(sym)
    if not missing or not TWELVEDATA_API_KEY or not _can_call_td():
        return out

    joined = ",".join(missing)
    data = await get_json(
        session,
        f"{TWELVE_API}/time_series",
        params={"symbol": joined, "interval": "15min", "outputsize": 30, "apikey": TWELVEDATA_API_KEY},
        count_td=True,
    )
    raw_map = (
        {missing[0]: data}
        if (isinstance(data, dict) and "values" in data and len(missing) == 1)
        else (data if isinstance(data, dict) else {})
    )
    for sym in missing:
        entry = raw_map.get(sym)
        vals = entry.get("values") if isinstance(entry, dict) else None
        bars = []
        for x in reversed(vals or []):
            try:
                bars.append({
                    "open": float(x["open"]),
                    "high": float(x["high"]),
                    "low": float(x["low"]),
                    "close": float(x["close"]),
                    "volume": float(x.get("volume", 0) or 0),
                    "time": x.get("datetime"),
                })
            except Exception:
                continue
        if bars:
            tfs = _build_multi_tf_from_bars(bars)
            out[sym] = tfs
            TD_BARS_CACHE[f"{market}:{sym}"] = {"ts": now_ts, "tfs": tfs}
    return out

async def _sahmk_historical_bars(session, symbol, interval, limit=200):
    """Fetch genuine OHLCV candles from the documented SAHMK historical endpoint."""
    payload, status = await _sahmk_get(
        session,
        f"/historical/{symbol}/",
        params={"interval": interval, "limit": limit, "offset": 0},
    )
    if status != 200 or not isinstance(payload, dict):
        return []

    rows = payload.get("data") or payload.get("results") or payload.get("bars") or []
    if isinstance(rows, dict):
        rows = rows.get("data") or rows.get("results") or []
    if not isinstance(rows, list):
        return []

    bars = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            o = _to_positive_float(row.get("open"))
            h = _to_positive_float(row.get("high"))
            l = _to_positive_float(row.get("low"))
            c = _to_positive_float(row.get("close"))
            if not all((o, h, l, c)):
                continue
            if h < max(o, c, l) or l > min(o, c, h):
                continue
            volume = row.get("volume", 0)
            try:
                volume = max(0.0, float(str(volume or 0).replace(",", "")))
            except (TypeError, ValueError):
                volume = 0.0
            bars.append({
                "open": o, "high": h, "low": l, "close": c,
                "volume": volume, "time": row.get("date") or row.get("datetime") or row.get("timestamp"),
            })
        except Exception:
            continue

    # API documentation returns chronological rows; sort defensively when timestamps are strings.
    bars.sort(key=lambda x: str(x.get("time") or ""))
    return bars


async def sa_bars_all_tf(session, symbol):
    """TASI candles via official /historical endpoint; never manufacture candles from one quote."""
    clean_sym = str(symbol).replace(".SR", "").strip().upper()
    SAHMK_DIAGNOSTICS["last_symbol"] = clean_sym
    out = {}

    if not SAHMK_API_KEY:
        SAHMK_DIAGNOSTICS["last_error"] = "SAHMK_API_KEY غير مضبوط في Railway Variables"
        log.error("TASI missing SAHMK_API_KEY symbol=%s", clean_sym)
        return out

    # 15-minute history is Pro+; 60-minute history is also supported on Pro+.
    # Each timeframe is built only from genuine OHLCV candles.
    bars_15m = await _sahmk_historical_bars(session, clean_sym, "15min", 200)
    if len(bars_15m) >= 30:
        out["15m"] = bars_15m
        bars_1h_from_15m = aggregate_bars(bars_15m, 4)
        bars_4h_from_15m = aggregate_bars(bars_15m, 16)
        if len(bars_1h_from_15m) >= 30:
            out["1h"] = bars_1h_from_15m
        if len(bars_4h_from_15m) >= 30:
            out["4h"] = bars_4h_from_15m

    # A direct 60-minute series can provide enough valid 1h/4h candles when 15m is unavailable.
    bars_60m = await _sahmk_historical_bars(session, clean_sym, "60min", 200)
    if len(bars_60m) >= 30:
        out["1h"] = bars_60m
        bars_4h = aggregate_bars(bars_60m, 4)
        if len(bars_4h) >= 30:
            out["4h"] = bars_4h

    if out:
        SAHMK_DIAGNOSTICS["quotes_ok"] += 1
        SAHMK_DIAGNOSTICS["last_error"] = ""
        log.info("TASI historical OK symbol=%s | 15m=%s | 1h=%s | 4h=%s",
                 clean_sym, len(out.get("15m", [])), len(out.get("1h", [])), len(out.get("4h", [])))
        return out

    # Quote is a connectivity/data-entitlement diagnostic only. A single quote is not an OHLC history.
    quote_payload, quote_status = await _sahmk_get(session, f"/quote/{clean_sym}/")
    quote = _extract_sahmk_quote_obj(quote_payload) if quote_status == 200 else None
    if quote:
        _, price = quote
        log.warning("TASI quote available but no analyzable history symbol=%s price=%s; historical access/coverage required",
                    clean_sym, price)
        SAHMK_DIAGNOSTICS["last_error"] = (
            "تم جلب السعر، لكن لا توجد شموع تاريخية كافية. واجهة /historical تتطلب Starter+، "
            "والفواصل اللحظية 15min/60min تتطلب Pro حسب وثائق SAHMK."
        )
    else:
        log.warning("TASI no quote/history symbol=%s http=%s error=%s",
                    clean_sym, quote_status, SAHMK_DIAGNOSTICS.get("last_error", ""))
    return out

def ema(values, period):
    if len(values) < period:
        return None
    alpha = 2 / (period + 1)
    res = sum(values[:period]) / period
    for v in values[period:]:
        res = alpha * v + (1 - alpha) * res
    return res

def atr(bars, period=14):
    if len(bars) < period + 1:
        return None
    trs = [
        max(bars[i]["high"] - bars[i]["low"], abs(bars[i]["high"] - bars[i - 1]["close"]), abs(bars[i]["low"] - bars[i - 1]["close"]))
        for i in range(1, len(bars))
    ]
    return sum(trs[-period:]) / min(period, len(trs))

def vwap(bars):
    recent = bars[-32:]
    tv = sum(x["volume"] for x in recent)
    if tv <= 0:
        return None
    return sum(((x["high"] + x["low"] + x["close"]) / 3) * x["volume"] for x in recent) / tv

def analyze(bars, market="CRYPTO", tf="15m", higher_tf_bars=None, us_split=None, crypto_news=None, crypto_stats=None):
    bars = ensure_min_bars(bars, 30)
    closes = [x["close"] for x in bars]
    vols = [x["volume"] for x in bars]
    price, prev = closes[-1], closes[-2]
    cur_atr = atr(bars)
    cur_vwap = vwap(bars)
    emas = {p: ema(closes, p) for p in (10, 14, 25, 50)}
    raw_vol = vols[-1]
    avg_vol = sum(vols[-21:-1]) / 20
    deals_count = sum(1 for v in vols[-30:] if v > 0)

    if market == "CRYPTO" and crypto_stats:
        fb_vol, fb_trades = crypto_stats
        if raw_vol <= 0 and fb_vol > 0:
            raw_vol = fb_vol
            avg_vol = fb_vol * 0.85
        if deals_count == 0 and fb_trades > 0:
            deals_count = fb_trades

    vol_ratio = (raw_vol / avg_vol) if (avg_vol > 0 and raw_vol > 0) else 1.0
    liq_val = price * raw_vol if raw_vol > 0 else 0.0
    change_pct = ((price / prev) - 1) * 100 if prev else 0
    support, resistance = min(x["low"] for x in bars[-30:]), max(x["high"] for x in bars[-30:])
    pad = (cur_atr * 0.30) if cur_atr else (price * 0.005)
    weekly_res = max(x["high"] for x in bars[:-1]) if len(bars) > 5 else resistance
    htf_ok = bool(higher_tf_bars and len(higher_tf_bars) >= 20 and higher_tf_bars[-1]["close"] >= higher_tf_bars[-2]["close"])
    split_info = us_split if market == "US" else None
    news_info = crypto_news if market == "CRYPTO" else None
    risk_lvl = 3 if ((market == "US" and split_info) or (news_info and news_info["kind"] == "neg")) else (1 if htf_ok else 2)
    return {
        "price": price,
        "previous": prev,
        "change": change_pct,
        "atr": cur_atr,
        "vwap": cur_vwap,
        "ema": emas,
        "volume": raw_vol,
        "deals_count": deals_count,
        "avg_volume": avg_vol,
        "liquidity_value": liq_val,
        "support": support,
        "resistance": resistance,
        "demand_low": support,
        "demand_high": support + pad,
        "supply_low": max(support + pad, resistance - pad),
        "supply_high": resistance,
        "weekly_resistance": weekly_res,
        "breakout_detected": price >= weekly_res * 0.99,
        "breakout_label_ar": "قرب اختراق مقاومة أسبوعية",
        "accumulation": vol_ratio >= 1.0,
        "strong_liquidity": vol_ratio >= 1.25,
        "htf_confirmed": htf_ok,
        "htf_status_ar": "مؤكد صاعد بقوة" if htf_ok else "هابط على الفريم الأكبر",
        "entry_low": min(support, price),
        "entry_high": price,
        "entry_confirmed": price >= prev,
        "stop_loss": price * (1 - STOP_LOSS_PCT / 100),
        "risk_level": risk_lvl,
        "reverse_split": split_info,
        "crypto_news": news_info,
        "score": min(100, max(20, int(55 + change_pct * 2 + (15 if htf_ok else 0)))),
    }

def create_targets(market, symbol, tf, price, cur_atr):
    step = (cur_atr * 0.5) if (cur_atr and cur_atr > 0) else (price * 0.01)
    if step <= 0:
        return
    con = db()
    if con.execute("SELECT COUNT(*) FROM targets WHERE market=? AND symbol=? AND timeframe=?", (market, symbol, tf)).fetchone()[0] == 0:
        for n in range(1, 21):
            con.execute("INSERT OR IGNORE INTO targets VALUES(?,?,?,?,?,?,?)", (market, symbol, tf, n, price + step * n, 0, time.time()))
        con.commit()
    con.close()


async def process_market(session, market, symbols):
    if not symbols:
        log.warning("%s_EMPTY_UNIVERSE", market)
        if market == "TASI":
            token, chat = bot_details("TASI")
            await telegram_text(session, token, chat,
                "⚠️ رادار تاسي: قائمة الشركات فارغة. تحقق من SAHMK_API_KEY واستجابة /companies/.")
        return

    batch_len = TASI_BATCH_SIZE if market == "TASI" else 1
    start = get_cursor(market)
    end = min(start + batch_len, len(symbols))
    batch = symbols[start:end]
    if not batch:
        start, end = 0, min(batch_len, len(symbols))
        batch = symbols[start:end]

    radar_rows, reports = [], []
    tasi_quote_count = 0
    tasi_error_count = 0

    if market in ("US", "CRYPTO"):
        batch_bars = await td_fetch_multi_tf_batch(session, market, [x["symbol"] for x in batch])
        for item in batch:
            tfs = batch_bars.get(item["symbol"], {})
            us_split = await fetch_us_reverse_split(session, item["symbol"]) if market == "US" else None
            crypto_news = await match_crypto_news(session, item["symbol"]) if market == "CRYPTO" else None
            crypto_stats = await fetch_crypto_fallback_stats(session, item["symbol"]) if market == "CRYPTO" else None
            tf_res, best = {}, None
            for tf in ALL_TIMEFRAMES:
                if tfs.get(tf):
                    res = analyze(tfs[tf], market, tf, tfs.get(HIGHER_TF_MAP[tf]),
                                  us_split=us_split, crypto_news=crypto_news, crypto_stats=crypto_stats)
                    if market == "US" and res["price"] < US_MIN_PRICE:
                        continue
                    tf_res[tf] = res
                    create_targets(market, item["symbol"], tf, res["price"], res["atr"])
                    cand = (item, tf, res)
                    if best is None or res["liquidity_value"] > best[2]["liquidity_value"]:
                        best = cand
            if best:
                reports.append(best)
                radar_rows.append({"item": item, "tf_results": tf_res, "best": best[2]})
    else:
        for item in batch:
            try:
                before = SAHMK_DIAGNOSTICS["quotes_ok"]
                tfs = await sa_bars_all_tf(session, item["symbol"])
                if SAHMK_DIAGNOSTICS["quotes_ok"] > before:
                    tasi_quote_count += 1
                tf_res, best = {}, None
                for tf in ALL_TIMEFRAMES:
                    if tfs.get(tf):
                        res = analyze(tfs[tf], market, tf, tfs.get(HIGHER_TF_MAP[tf]))
                        tf_res[tf] = res
                        create_targets(market, item["symbol"], tf, res["price"], res["atr"])
                        cand = (item, tf, res)
                        if best is None or res["liquidity_value"] > best[2]["liquidity_value"]:
                            best = cand
                if best:
                    reports.append(best)
                    radar_rows.append({"item": item, "tf_results": tf_res, "best": best[2]})
                else:
                    log.warning("TASI no analyzable bars symbol=%s", item["symbol"])
            except Exception:
                tasi_error_count += 1
                log.exception("TASI symbol processing failed symbol=%s", item.get("symbol", "?"))

    set_cursor(market, 0 if end >= len(symbols) else end)
    token, chat = bot_details(market)
    sent = 0
    if radar_rows:
        p_rad = await asyncio.to_thread(create_arabic_radar, market, radar_rows)
        tag0 = "💹" if radar_rows[0]["best"].get("change", 0) >= 0 else "📈"
        if await telegram_photo(session, token, chat, p_rad, f"{tag0} {radar_rows[0]['item']['symbol']}"):
            sent += 1
    if reports:
        it, tf, res = reports[0]
        p_dash = await asyncio.to_thread(create_arabic_dashboard, market, it, tf, res, [])
        tag1 = "💹" if res.get("change", 0) >= 0 else "📈"
        if await telegram_photo(session, token, chat, p_dash, f"{tag1} {it['symbol']}"):
            sent += 1

    if market == "TASI" and not radar_rows:
        diag = SAHMK_DIAGNOSTICS
        status_msg = (
            "🛰️ تقرير تشخيص رادار تاسي\n"
            f"الشركات في القائمة: {len(symbols)}\n"
            f"تم فحصها في هذه الدورة: {len(batch)}\n"
            f"رموز لها شموع تاريخية: {tasi_quote_count}\n"
            f"آخر رمز: {diag.get('last_symbol') or '-'}\n"
            f"آخر HTTP: {diag.get('last_http') or 0}\n"
            f"أخطاء المعالجة: {tasi_error_count}\n"
            f"آخر خطأ SAHMK: {diag.get('last_error') or 'لم يتم رصد خطأ HTTP؛ قد تكون بنية السعر غير معروفة'}"
        )
        await telegram_text(session, token, chat, status_msg)

    log.info("%s scanned %s/%s | batch=%s | reports=%s | sent=%s",
             market, end, len(symbols), len(batch), len(reports), sent)

async def main():
    db()
    await asyncio.to_thread(ensure_fonts)
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(limit=30), timeout=aiohttp.ClientTimeout(total=25)) as session:
        runner = await start_webhook_server(session)
        universes = {"US": load_universe("US"), "TASI": load_universe("TASI"), "CRYPTO": load_universe("CRYPTO")}
        UNIVERSES_REF.update(universes)
        try:
            while True:
                t0 = time.monotonic()
                if not universes["US"] or not universes["CRYPTO"] or not universes["TASI"]:
                    u_us, u_sa, u_cr = await asyncio.gather(get_us_symbols(session), get_sa_symbols(session), get_crypto_symbols(session))
                    if u_us: universes["US"] = u_us
                    if u_sa: universes["TASI"] = u_sa
                    if u_cr: universes["CRYPTO"] = u_cr
                    UNIVERSES_REF.update(universes)

                for m_key in ("US", "CRYPTO", "TASI"):
                    if universes[m_key]:
                        universes[m_key] = order_movers_top_gainers_then_losers(m_key, universes[m_key])
                UNIVERSES_REF.update(universes)

                market_results = await asyncio.gather(
                    process_market(session, "US", universes["US"]),
                    process_market(session, "CRYPTO", universes["CRYPTO"]),
                    process_market(session, "TASI", universes["TASI"]),
                    return_exceptions=True,
                )
                for market_name, result in zip(("US", "CRYPTO", "TASI"), market_results):
                    if isinstance(result, Exception):
                        log.error("%s market task crashed: %s", market_name, result,
                                  exc_info=(type(result), result, result.__traceback__))
                await asyncio.sleep(max(30, SCAN_SECONDS - int(time.monotonic() - t0)))
        finally:
            await runner.cleanup()

if __name__ == "__main__":
    asyncio.run(main())