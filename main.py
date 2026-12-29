import os
import io
import re
import sys
import json
import time
import random
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import asyncio
import logging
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
# AI PRO MAX V18.30 - SECTOR TAG + LIVE MOMENTUM TICKER + ZERO EXTERNAL SITES
# =========================================================

APP = "AI PRO MAX"
VERSION = "V18.30"

CHAT_ID = os.getenv("CHAT_ID", "").strip()
CRYPTO_TOKEN = os.getenv("CRYPTO_TOKEN", "").strip()
SAHMK_API_KEY = os.getenv(
    "SAHMK_API_KEY",
    "shmk_test_70491272636d76fe5c23788341a26f97ca6833c3664fe3c8",
).strip()
TASI_TOKEN = os.getenv("TASI_TOKEN", "").strip()
TWELVEDATA_API_KEY = os.getenv("TWELVEDATA_API_KEY", "").strip()
US_TOKEN = os.getenv("US_TOKEN", "").strip()

US_MIN_PRICE = float(os.getenv("US_MIN_PRICE", "0.15"))
US_EXTENDED_HOURS = os.getenv("US_EXTENDED_HOURS", "true").strip().lower() in ("1", "true", "yes", "on")
US_OVERNIGHT_TTL = int(os.getenv("US_OVERNIGHT_TTL", "300"))
US_OVERNIGHT_MIN_MOVE_PCT = float(os.getenv("US_OVERNIGHT_MIN_MOVE_PCT", "2.0"))

BARS_DEPTH = 30
SPLITS_TTL = 30 * 86400
US_NEWS_TTL = int(os.getenv("US_NEWS_TTL", "1800"))
SCAN_SECONDS = int(os.getenv("SCAN_SECONDS", "180"))
TASI_BATCH_SIZE = int(os.getenv("TASI_BATCH_SIZE", "2"))

SAHMK_DAILY_SOFT_CAP = int(os.getenv("SAHMK_DAILY_SOFT_CAP", "90"))
MAX_SAHMK_CALLS_PER_MIN = int(os.getenv("MAX_SAHMK_CALLS_PER_MIN", "8"))
SAHMK_SUMMARY_TTL = int(os.getenv("SAHMK_SUMMARY_TTL", "120"))
SAHMK_QUOTE_TTL = int(os.getenv("SAHMK_QUOTE_TTL", "120"))

TD_CACHE_TTL = int(os.getenv("TD_CACHE_TTL", "300"))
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
HEIGHT = 3760

logging.basicConfig(
    level=logging.INFO,
    stream=sys.stdout,
    format="%(asctime)s | %(levelname)s | %(message)s",
)
log = logging.getLogger("AIPROMAX")

UNIVERSES_REF = {"US": [], "TASI": [], "CRYPTO": []}
TD_BARS_CACHE = {}
SPLITS_MEM_CACHE = {}
US_NEWS_CACHE = {}
TD_CALL_TIMESTAMPS = []
SAHMK_CALL_TIMESTAMPS = []
CRYPTO_NEWS_CACHE = {"ts": 0.0, "items": []}
CRYPTO_VOL_CACHE = {}
SAHMK_SUMMARY_CACHE = {"ts": 0.0, "quotes": {}, "movers": []}
SAHMK_QUOTE_CACHE = {}
US_OVERNIGHT_CACHE = {"ts": 0.0, "symbols": set(), "pct_map": {}}
MOMENTUM_TICKER_STATE = {
    "US": {"symbol": "", "phase": 0, "updated": 0.0},
    "TASI": {"symbol": "", "phase": 0, "updated": 0.0},
    "CRYPTO": {"symbol": "", "phase": 0, "updated": 0.0},
}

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
US_POS_KEYWORDS = (
    "beats", "beat", "surge", "surges", "rally", "rallies", "upgrade",
    "upgraded", "contract", "partnership", "approval", "approved", "record",
    "profit", "growth", "buyback", "dividend", "fda", "bullish", "gains", "gain",
)
US_NEG_KEYWORDS = (
    "miss", "misses", "missed", "plunge", "plunges", "drop", "drops", "fall", "falls",
    "downgrade", "downgraded", "lawsuit", "sec", "investigation", "recall", "warning",
    "loss", "losses", "cut", "cuts", "bankruptcy", "dilution", "offering", "bearish",
)

US_NEWS_PHRASES = [
    (r"\bfive-day\b", "5 أيام"),
    (r"\bfour-day\b", "4 أيام"),
    (r"\bthree-day\b", "3 أيام"),
    (r"\btwo-day\b", "يومين"),
    (r"\bmulti-year\b", "متعدد السنوات"),
    (r"\ball-time high\b", "قمة تاريخية"),
    (r"\bfda approval\b", "موافقة FDA"),
    (r"\bstock buyback\b", "إعادة شراء أسهم"),
    (r"\bshare buyback\b", "إعادة شراء أسهم"),
    (r"\bprice target\b", "مستهدف سعري"),
]

US_NEWS_WORDS = {
    "gains": "مكاسب",
    "gain": "مكسب",
    "surge": "قفزة",
    "surges": "يقفز",
    "rally": "صعود",
    "rallies": "يصعد",
    "beats": "يتجاوز التوقعات",
    "beat": "تجاوز التوقعات",
    "profit": "أرباح",
    "profits": "أرباح",
    "growth": "نمو",
    "upgrade": "ترقية",
    "upgraded": "تمت ترقيته",
    "contract": "عقد",
    "contracts": "عقود",
    "partnership": "شراكة",
    "partnerships": "شراكات",
    "approval": "موافقة",
    "approved": "تمت الموافقة",
    "record": "قياسي",
    "buyback": "إعادة شراء",
    "dividend": "توزيعات",
    "bullish": "إيجابي",
    "launch": "إطلاق",
    "launches": "يطلق",
    "expansion": "توسع",
    "demand": "طلب",
    "revenue": "إيرادات",
    "momentum": "زخم",
    "continues": "يستمر",
    "continuing": "مستمر",
    "shares": "الأسهم",
    "stock": "السهم",
}

TASI_SECTOR_PREFIX = {
    "2222": "طاقة", "2380": "طاقة", "2030": "طاقة", "4200": "طاقة",
    "2010": "بتروكيماويات", "2020": "بتروكيماويات", "2290": "بتروكيماويات",
    "1120": "بنوك", "1180": "بنوك", "1010": "بنوك", "1050": "بنوك", "1150": "بنوك",
    "7010": "اتصالات", "7020": "اتصالات", "7030": "اتصالات",
    "2050": "أغذية", "2280": "أغذية", "6001": "أغذية", "6002": "أغذية",
    "4001": "تجزئة", "4190": "تجزئة", "4240": "تجزئة",
    "4030": "نقل", "4260": "نقل", "4110": "نقل",
    "4090": "رعاية صحية", "4007": "رعاية صحية",
    "4300": "عقار", "4310": "عقار", "4320": "عقار",
}

def infer_sector_ar(market: str, symbol: str, name: str = "") -> str:
    sym = str(symbol or "").upper().strip()
    txt = f"{sym} {str(name or '').lower()}"
    if market == "CRYPTO":
        if any(k in txt for k in ("BTC", "ETH", "SOL", "BNB", "AVAX", "ADA", "DOT", "LINK")):
            return "طبقة أولى"
        if any(k in txt for k in ("UNI", "AAVE", "CAKE", "CRV", "SUSHI", "DYDX")):
            return "تمويل لامركزي"
        if any(k in txt for k in ("FET", "RNDR", "TAO", "NEAR", "AGIX")):
            return "ذكاء اصطناعي"
        return "أصل رقمي"
    if market == "TASI":
        code = sym.replace(".SR", "")
        if code in TASI_SECTOR_PREFIX:
            return TASI_SECTOR_PREFIX[code]
        if code.startswith("1"):
            return "بنوك ومالية"
        if code.startswith("2"):
            return "صناعة وطاقة"
        if code.startswith("3"):
            return "أسمنت ومواد"
        if code.startswith("4"):
            return "خدمات وتجزئة"
        if code.startswith("6"):
            return "أغذية وزراعة"
        if code.startswith("7"):
            return "اتصالات وتقنية"
        if code.startswith("8"):
            return "تأمين"
        return "سوق سعودي"
    if any(k in txt for k in ("ENERGY", "OIL", "GAS", "PETRO", "UTIL", "POWER", "SOLAR", "XOM", "CVX", "NEE", "WTRG")):
        return "طاقة ومرافق"
    if any(k in txt for k in ("BANK", "FIN", "CAP", "BANC", "INS", "JPM", "BAC", "GS", "MS", "V", "MA")):
        return "بنوك ومالية"
    if any(k in txt for k in ("TECH", "SEMI", "CHIP", "SOFT", "CLOUD", "AI", "NVDA", "AAPL", "MSFT", "AMD", "META", "GOOGL")):
        return "تقنية وأشباه"
    if any(k in txt for k in ("BIO", "PHARMA", "HEALTH", "MED", "CLIN", "LLY", "JNJ", "PFE", "UNH")):
        return "رعاية صحية"
    if any(k in txt for k in ("RETAIL", "FOOD", "REST", "HOTEL", "AMZN", "COST", "WMT", "MCD", "YUM")):
        return "استهلاك وتجزئة"
    if any(k in txt for k in ("AIR", "RAIL", "LOGIS", "SHIP", "DEFENSE", "BA", "LMT", "UBER")):
        return "نقل ودفاع"
    return "أسهم متنوعة"

def classify_market_move(market: str, change_pct: float):
    pct = float(change_pct or 0.0)
    if market == "TASI":
        if pct >= 9.7:
            return {"badge": "الحد الأعلى +10%", "radar_tag": "نسبة +10%", "direction": "UP", "tone": "UP"}
        if pct >= 7.0:
            return {"badge": f"قرب النسبة +{pct:.1f}%", "radar_tag": f"+{pct:.1f}%", "direction": "UP", "tone": "UP"}
        if pct <= -9.7:
            return {"badge": "الحد الأدنى -10%", "radar_tag": "نسبة -10%", "direction": "DOWN", "tone": "DOWN"}
        if pct <= -7.0:
            return {"badge": f"قرب -10% ({pct:.1f}%)", "radar_tag": f"{pct:.1f}%", "direction": "DOWN", "tone": "DOWN"}
        if pct > 0.25:
            return {"badge": f"صاعد +{pct:.2f}%", "radar_tag": f"+{pct:.1f}%", "direction": "UP", "tone": "UP"}
        if pct < -0.25:
            return {"badge": f"هابط {pct:.2f}%", "radar_tag": f"{pct:.1f}%", "direction": "DOWN", "tone": "DOWN"}
        return {"badge": f"متوازن ({pct:+.2f}%)", "radar_tag": "متوازن", "direction": "UP" if pct >= 0 else "DOWN", "tone": "NEUTRAL"}

    if market == "US":
        if pct >= 100.0:
            return {"badge": f"انفجار +{pct:.0f}%", "radar_tag": f"+{pct:.0f}%", "direction": "UP", "tone": "UP"}
        if pct >= 15.0:
            return {"badge": f"ارتفاع حاد +{pct:.1f}%", "radar_tag": f"+{pct:.1f}%", "direction": "UP", "tone": "UP"}
        if pct >= 3.0:
            return {"badge": f"صعود +{pct:.2f}%", "radar_tag": f"+{pct:.1f}%", "direction": "UP", "tone": "UP"}
        if pct <= -50.0:
            return {"badge": f"انهيار {pct:.0f}%", "radar_tag": f"{pct:.0f}%", "direction": "DOWN", "tone": "DOWN"}
        if pct <= -15.0:
            return {"badge": f"هبوط حاد {pct:.1f}%", "radar_tag": f"{pct:.1f}%", "direction": "DOWN", "tone": "DOWN"}
        if pct <= -3.0:
            return {"badge": f"تراجع {pct:.2f}%", "radar_tag": f"{pct:.1f}%", "direction": "DOWN", "tone": "DOWN"}
        if pct >= 0:
            return {"badge": f"إيجابي +{pct:.2f}%", "radar_tag": f"+{pct:.1f}%", "direction": "UP", "tone": "UP"}
        return {"badge": f"سلبي {pct:.2f}%", "radar_tag": f"{pct:.1f}%", "direction": "DOWN", "tone": "DOWN"}

    if pct >= 100.0:
        return {"badge": f"اندفاع +{pct:.0f}%", "radar_tag": f"+{pct:.0f}%", "direction": "UP", "tone": "UP"}
    if pct >= 20.0:
        return {"badge": f"صعود قوي +{pct:.1f}%", "radar_tag": f"+{pct:.1f}%", "direction": "UP", "tone": "UP"}
    if pct >= 4.0:
        return {"badge": f"صاعد +{pct:.2f}%", "radar_tag": f"+{pct:.1f}%", "direction": "UP", "tone": "UP"}
    if pct <= -50.0:
        return {"badge": f"هبوط عنيف {pct:.0f}%", "radar_tag": f"{pct:.0f}%", "direction": "DOWN", "tone": "DOWN"}
    if pct <= -20.0:
        return {"badge": f"هبوط حاد {pct:.1f}%", "radar_tag": f"{pct:.1f}%", "direction": "DOWN", "tone": "DOWN"}
    if pct <= -4.0:
        return {"badge": f"هابط {pct:.2f}%", "radar_tag": f"{pct:.1f}%", "direction": "DOWN", "tone": "DOWN"}
    if pct >= 0:
        return {"badge": f"إيجابي +{pct:.2f}%", "radar_tag": f"+{pct:.1f}%", "direction": "UP", "tone": "UP"}
    return {"badge": f"سلبي {pct:.2f}%", "radar_tag": f"{pct:.1f}%", "direction": "DOWN", "tone": "DOWN"}

def _clean_headline_text(title: str) -> str:
    txt = re.sub(r"\s+", " ", str(title or "")).strip()
    txt = re.sub(r"\s*[-|–—]\s*(Yahoo Finance|Reuters|Bloomberg|MarketWatch|CNBC|Seeking Alpha).*$", "", txt, flags=re.I)
    return txt.strip()

def translate_us_headline_local(title: str, symbol: str = "") -> str:
    clean = _clean_headline_text(title)
    if not clean:
        return ""
    low = clean.lower()
    pct_match = re.search(r"(\d+(?:\.\d+)?)\s*%", clean)
    pct_txt = f" بنسبة {pct_match.group(1)}%" if pct_match else ""
    days_txt = ""
    for pat, ar_days in US_NEWS_PHRASES[:4]:
        if re.search(pat, low):
            days_txt = f" لـ {ar_days}"
            break
    if any(k in low for k in ("gains", "gain", "surge", "surges", "rally", "rallies")):
        base = f"صعود{pct_txt}{days_txt}".strip()
        if any(k in low for k in ("continue", "continuing", "extends", "amid")):
            base = f"استمرار {base}"
        return base[:46]
    out = clean
    for pat, ar_rep in US_NEWS_PHRASES:
        out = re.sub(pat, ar_rep, out, flags=re.I)
    out = re.sub(r"\b[A-Za-z]+\b", lambda m: US_NEWS_WORDS.get(m.group(0).lower(), m.group(0)), out)
    out = re.sub(r"\s+", " ", out).strip()
    if symbol:
        out = re.sub(rf"\b{re.escape(symbol.upper())}\b", "", out, flags=re.I).strip()
    return out[:46]

def _ksa_now(now_ts=None):
    return datetime.fromtimestamp(now_ts or time.time(), tz=timezone(timedelta(hours=3)))

def _window_0300_key(now_ts=None):
    dt = _ksa_now(now_ts)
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

def _get_sahmk_day_stats(now_ts=None):
    dt = _ksa_now(now_ts)
    day_key = dt.strftime("%Y-%m-%d")
    hour_key = f"{day_key}-{dt.hour:02d}"
    con = db()
    d_row = con.execute("SELECT calls FROM sahmk_quota WHERE day_key=?", (day_key,)).fetchone()
    h_row = con.execute("SELECT calls FROM sahmk_hourly WHERE hour_key=?", (hour_key,)).fetchone()
    con.close()
    return int(d_row[0]) if d_row else 0, int(h_row[0]) if h_row else 0

def _can_call_sahmk(reserve_for_summary=False):
    if not SAHMK_API_KEY:
        return False
    now_ts = time.time()
    global SAHMK_CALL_TIMESTAMPS
    SAHMK_CALL_TIMESTAMPS = [t for t in SAHMK_CALL_TIMESTAMPS if now_ts - t < 60.0]
    if len(SAHMK_CALL_TIMESTAMPS) >= MAX_SAHMK_CALLS_PER_MIN:
        return False
    dt = _ksa_now(now_ts)
    day_used, hour_used = _get_sahmk_day_stats(now_ts)
    if day_used >= SAHMK_DAILY_SOFT_CAP:
        return False
    remaining_day = SAHMK_DAILY_SOFT_CAP - day_used
    hours_left = max(1, 24 - dt.hour)
    hourly_target = max(1, (remaining_day + hours_left - 1) // hours_left)
    if not reserve_for_summary and remaining_day <= 2:
        return False
    if hour_used >= max(hourly_target + 2, 3):
        return False
    return True

def _record_sahmk_call():
    now_ts = time.time()
    SAHMK_CALL_TIMESTAMPS.append(now_ts)
    dt = _ksa_now(now_ts)
    day_key = dt.strftime("%Y-%m-%d")
    hour_key = f"{day_key}-{dt.hour:02d}"
    con = db()
    con.execute("""
        INSERT INTO sahmk_quota VALUES(?, 1)
        ON CONFLICT(day_key) DO UPDATE SET calls = calls + 1
    """, (day_key,))
    con.execute("""
        INSERT INTO sahmk_hourly VALUES(?, 1)
        ON CONFLICT(hour_key) DO UPDATE SET calls = calls + 1
    """, (hour_key,))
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

def get_us_session_info():
    now_utc = datetime.now(timezone.utc)
    et_offset = -4 if 3 <= now_utc.month <= 11 else -5
    now_et = now_utc + timedelta(hours=et_offset)
    if now_et.weekday() >= 5:
        return {"code": "OVERNIGHT", "label": "التداول الليلي 🟣", "is_night": True}
    mins = now_et.hour * 60 + now_et.minute
    if 240 <= mins < 570:
        return {"code": "PRE", "label": "قبل الافتتاح 🟠", "is_night": False}
    if 570 <= mins < 960:
        return {"code": "REGULAR", "label": "التداول 🟢", "is_night": False}
    if 960 <= mins < 1200:
        return {"code": "AFTER", "label": "بعد الإغلاق 🔵", "is_night": False}
    return {"code": "OVERNIGHT", "label": "التداول الليلي 🟣", "is_night": True}

def get_us_session_label():
    return get_us_session_info()["label"]

def get_tasi_session_label():
    now_ksa = _ksa_now()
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
            direction TEXT DEFAULT 'UP',
            PRIMARY KEY (market, symbol, timeframe, target_no)
        )
    """)
    cols = [r[1] for r in con.execute("PRAGMA table_info(targets)").fetchall()]
    if "direction" not in cols:
        con.execute("ALTER TABLE targets ADD COLUMN direction TEXT DEFAULT 'UP'")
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
    con.execute("""
        CREATE TABLE IF NOT EXISTS sahmk_quota (
            day_key TEXT PRIMARY KEY, calls INTEGER DEFAULT 0
        )
    """)
    con.execute("""
        CREATE TABLE IF NOT EXISTS sahmk_hourly (
            hour_key TEXT PRIMARY KEY, calls INTEGER DEFAULT 0
        )
    """)
    con.execute("""
        CREATE TABLE IF NOT EXISTS momentum_leader (
            market TEXT PRIMARY KEY, symbol TEXT, sector TEXT, pct REAL,
            liquidity REAL, score REAL, active INTEGER DEFAULT 1, updated REAL
        )
    """)
    con.execute("""
        CREATE TABLE IF NOT EXISTS migrations (
            key TEXT PRIMARY KEY, done REAL
        )
    """)
    con.commit()
    return con

def purge_stale_tasi_seeded_ticks():
    con = db()
    row = con.execute("SELECT done FROM migrations WHERE key='purge_v1818_tasi'").fetchone()
    if not row:
        con.execute("DELETE FROM live_ticks WHERE market='TASI'")
        con.execute("DELETE FROM targets WHERE market='TASI'")
        con.execute("INSERT INTO migrations VALUES('purge_v1818_tasi', ?)", (time.time(),))
        con.commit()
    con.close()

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
    if float(c or 0) <= 0:
        return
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
    pct_map = {}
    for sym, q in SAHMK_SUMMARY_CACHE.get("quotes", {}).items():
        if q.get("change_percent") is not None:
            pct_map[sym] = float(q["change_percent"])
    if pct_map:
        return pct_map
    con = db()
    rows = con.execute("SELECT symbol, close FROM live_ticks WHERE market='TASI' ORDER BY ts DESC").fetchall()
    con.close()
    by_sym = {}
    for sym, c in rows:
        by_sym.setdefault(str(sym).upper(), []).append(float(c or 0.0))
    for sym, vals in by_sym.items():
        if len(vals) >= 2 and vals[1] > 0:
            pct_map[sym] = ((vals[0] / vals[1]) - 1.0) * 100.0
    return pct_map

def get_tasi_session_change_pct(symbol: str, current_price: float, fallback_bar_pct: float = 0.0) -> float:
    sym = str(symbol).replace(".SR", "").strip().upper()
    q_sum = (SAHMK_SUMMARY_CACHE.get("quotes") or {}).get(sym)
    if isinstance(q_sum, dict) and q_sum.get("change_percent") is not None:
        return float(q_sum["change_percent"])
    q_cache = SAHMK_QUOTE_CACHE.get(sym)
    if isinstance(q_cache, dict):
        ext = q_cache.get("extracted")
        if ext and isinstance(ext[0], dict) and ext[0].get("change_percent") is not None:
            return float(ext[0]["change_percent"])
    con = db()
    rows = con.execute(
        "SELECT close FROM live_ticks WHERE market='TASI' AND symbol=? ORDER BY ts DESC LIMIT 240",
        (sym,),
    ).fetchall()
    con.close()
    if len(rows) >= 2:
        first_c = float(rows[-1][0] or 0.0)
        last_c = float(rows[0][0] or current_price or 0.0)
        if first_c > 0 and last_c > 0 and abs(last_c - first_c) > 1e-9:
            return ((last_c / first_c) - 1.0) * 100.0
    return float(fallback_bar_pct or 0.0)

def get_targets(market, symbol, tf):
    con = db()
    rows = con.execute(
        "SELECT target_no, target_price, hit FROM targets WHERE market=? AND symbol=? AND timeframe=? ORDER BY target_no",
        (market, symbol, tf),
    ).fetchall()
    con.close()
    return rows

def sync_targets_for_direction(market, symbol, tf, price, cur_atr, change_pct):
    direction = "UP" if float(change_pct or 0.0) >= 0 else "DOWN"
    step = (cur_atr * 0.5) if (cur_atr and cur_atr > 0) else (price * 0.01)
    if step <= 0 or price <= 0:
        return direction
    con = db()
    rows = con.execute(
        "SELECT direction, target_price, hit FROM targets WHERE market=? AND symbol=? AND timeframe=?",
        (market, symbol, tf),
    ).fetchall()
    dirs = {str(r[0] or "UP") for r in rows}
    needs_reset = (not rows) or (dirs != {direction})
    if not needs_reset:
        for d_old, tp_old, h_old in rows:
            if int(h_old or 0):
                tp_val = float(tp_old or 0.0)
                if direction == "UP" and price < tp_val * 0.995:
                    needs_reset = True
                    break
                if direction == "DOWN" and price > tp_val * 1.005:
                    needs_reset = True
                    break
    if needs_reset:
        con.execute("DELETE FROM targets WHERE market=? AND symbol=? AND timeframe=?", (market, symbol, tf))
        for n in range(1, 21):
            target_price = (price + step * n) if direction == "UP" else max(0.0001, price - step * n)
            con.execute(
                "INSERT OR REPLACE INTO targets (market, symbol, timeframe, target_no, target_price, hit, created, direction) VALUES(?,?,?,?,?,?,?,?)",
                (market, symbol, tf, n, target_price, 0, time.time(), direction),
            )
        con.commit()
    con.close()
    return direction

def evaluate_targets_hits(market, symbol, tf, price, direction, high=None, low=None):
    if price is None or float(price) <= 0:
        return []
    p = float(price)
    h_val = float(high) if high is not None and float(high) > 0 else p
    l_val = float(low) if low is not None and float(low) > 0 else p
    eps = max(1e-9, p * 1e-6)
    con = db()
    rows = con.execute(
        "SELECT target_no, target_price, hit FROM targets WHERE market=? AND symbol=? AND timeframe=? ORDER BY target_no",
        (market, symbol, tf),
    ).fetchall()
    hits = []
    updated = False
    for target_no, target_price, hit in rows:
        tp = float(target_price or 0.0)
        reached = (max(p, h_val) + eps >= tp) if direction == "UP" else (min(p, l_val) - eps <= tp)
        if reached and not int(hit or 0):
            con.execute(
                "UPDATE targets SET hit=1 WHERE market=? AND symbol=? AND timeframe=? AND target_no=?",
                (market, symbol, tf, target_no),
            )
            hits.append((int(target_no), tp))
            updated = True
        elif int(hit or 0):
            hits.append((int(target_no), tp))
    if updated:
        con.commit()
    con.close()
    return hits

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

def update_momentum_leader(market: str, radar_rows: list):
    candidates = []
    for entry in radar_rows:
        item = entry["item"]
        res = entry["best"]
        sym = str(item.get("symbol") or "").upper()
        pct = float(res.get("session_change_pct", res.get("change", 0.0)) or 0.0)
        liq = float(res.get("liquidity_value", 0.0) or 0.0)
        rsi_v = float(res.get("rsi_14") or 50.0)
        vol_ok = 1.0 if res.get("strong_liquidity") else (0.5 if res.get("accumulation") else 0.0)
        momentum_active = (pct > 0.0) and (rsi_v >= 48.0) and (res.get("accumulation") or res.get("strong_liquidity"))
        score = (max(0.0, pct) * 12.0) + (vol_ok * 20.0) + (max(0.0, rsi_v - 40.0) * 0.4) + (min(liq, 50_000_000) / 2_000_000.0)
        candidates.append({
            "symbol": sym,
            "sector": res.get("sector_ar") or infer_sector_ar(market, sym, item.get("name", "")),
            "pct": pct,
            "liq": liq,
            "score": score,
            "active": 1 if momentum_active else 0,
        })

    con = db()
    prev_row = con.execute("SELECT symbol, sector, pct, liquidity, score, active FROM momentum_leader WHERE market=?", (market,)).fetchone()

    active_cands = [c for c in candidates if c["active"] == 1]
    chosen = None
    status_flag = "GREEN"

    if active_cands:
        active_cands.sort(key=lambda x: x["score"], reverse=True)
        chosen = active_cands[0]
        status_flag = "GREEN"
    elif prev_row and prev_row[5] == 1:
        prev_sym = prev_row[0]
        matched_prev = next((c for c in candidates if c["symbol"] == prev_sym), None)
        if matched_prev and matched_prev["pct"] <= 0:
            status_flag = "EXHAUSTED_RED"
            chosen = matched_prev
            chosen["active"] = 0
            # اختيار التالي تلقائياً بعد إظهار انتهاء الزخم الأحمر
            next_cands = [c for c in candidates if c["symbol"] != prev_sym]
            if next_cands:
                next_cands.sort(key=lambda x: x["score"], reverse=True)
                nxt = next_cands[0]
                con.execute(
                    "INSERT OR REPLACE INTO momentum_leader VALUES(?,?,?,?,?,?,?,?)",
                    (market, nxt["symbol"], nxt["sector"], nxt["pct"], nxt["liq"], nxt["score"], 1 if nxt["pct"] > 0 else 0, time.time()),
                )
                con.commit()
                con.close()
                state = MOMENTUM_TICKER_STATE[market]
                state["phase"] = (state["phase"] + 1) % 4
                return {
                    "prev_symbol": prev_sym,
                    "prev_pct": matched_prev["pct"],
                    "symbol": nxt["symbol"],
                    "sector": nxt["sector"],
                    "pct": nxt["pct"],
                    "active": nxt["pct"] > 0,
                    "exhausted_prev": True,
                    "phase": state["phase"],
                }

    if not chosen and candidates:
        candidates.sort(key=lambda x: x["score"], reverse=True)
        chosen = candidates[0]

    if chosen:
        con.execute(
            "INSERT OR REPLACE INTO momentum_leader VALUES(?,?,?,?,?,?,?,?)",
            (market, chosen["symbol"], chosen["sector"], chosen["pct"], chosen["liq"], chosen["score"], chosen["active"], time.time()),
        )
        con.commit()
    con.close()

    state = MOMENTUM_TICKER_STATE[market]
    state["phase"] = (state["phase"] + 1) % 4
    if chosen:
        return {
            "prev_symbol": prev_row[0] if prev_row else "",
            "prev_pct": prev_row[2] if prev_row else 0.0,
            "symbol": chosen["symbol"],
            "sector": chosen["sector"],
            "pct": chosen["pct"],
            "active": bool(chosen["active"]),
            "exhausted_prev": status_flag == "EXHAUSTED_RED",
            "phase": state["phase"],
        }
    return None

# =========================================================
# CRYPTO & US NEWS + OVERNIGHT MOVERS + FALLBACK STATS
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
            return {"kind": "neg", "text": f"🔴 خبر سلبي: {title[:64]}"}
        if any(k in low for k in POS_KEYWORDS):
            return {"kind": "pos", "text": f"🟢 خبر إيجابي: {title[:64]}"}
        if any(k in low for k in MOVE_KEYWORDS):
            return {"kind": "move", "text": f"خبر مؤثر: {title[:64]}"}
    return None

async def fetch_us_news(session, symbol):
    sym = str(symbol).upper().strip()
    now_ts = time.time()
    cached = US_NEWS_CACHE.get(sym)
    if cached and (now_ts - cached["ts"]) < US_NEWS_TTL:
        return cached["item"]
    feed_urls = [
        f"https://feeds.finance.yahoo.com/rss/2.0/headline?s={urllib.parse.quote(sym)}&region=US&lang=en-US",
        f"https://news.google.com/rss/search?q={urllib.parse.quote(f'{sym} stock news')}&hl=en-US&gl=US&ceid=US:en",
    ]
    picked = None
    for feed_url in feed_urls:
        try:
            async with session.get(feed_url, timeout=aiohttp.ClientTimeout(total=10)) as resp:
                if resp.status != 200:
                    continue
                xml_text = await resp.text()
                root = ET.fromstring(xml_text)
                for node in root.findall(".//item")[:12]:
                    title = (node.findtext("title") or "").strip()
                    pub_date = (node.findtext("pubDate") or "").strip()
                    low = title.lower()
                    if not title:
                        continue
                    if any(k in low for k in US_NEG_KEYWORDS):
                        ar_title = translate_us_headline_local(title, sym)
                        picked = {"kind": "neg", "title": title, "title_ar": ar_title, "date": pub_date[:16], "text": f"🔴 خبر سلبي: {ar_title}"}
                        break
                    if any(k in low for k in US_POS_KEYWORDS):
                        ar_title = translate_us_headline_local(title, sym)
                        picked = {"kind": "pos", "title": title, "title_ar": ar_title, "date": pub_date[:16], "text": f"🟢 خبر إيجابي: {ar_title}"}
                        break
            if picked:
                break
        except Exception:
            continue
    US_NEWS_CACHE[sym] = {"ts": now_ts, "item": picked}
    return picked

async def fetch_us_overnight_movers(session):
    now_ts = time.time()
    if (now_ts - US_OVERNIGHT_CACHE["ts"]) < US_OVERNIGHT_TTL and US_OVERNIGHT_CACHE["symbols"]:
        return US_OVERNIGHT_CACHE
    symbols_set = set()
    pct_map = {}
    for key, entry in TD_BARS_CACHE.items():
        if not key.startswith("US:"):
            continue
        sym = key.split(":", 1)[1].upper()
        bars = (entry.get("tfs") or {}).get("15m") or []
        if len(bars) >= 2 and bars[-2]["close"]:
            pct = ((bars[-1]["close"] / bars[-2]["close"]) - 1.0) * 100.0
            if abs(pct) >= US_OVERNIGHT_MIN_MOVE_PCT:
                symbols_set.add(sym)
                pct_map.setdefault(sym, pct)
    US_OVERNIGHT_CACHE["ts"] = now_ts
    US_OVERNIGHT_CACHE["symbols"] = symbols_set
    US_OVERNIGHT_CACHE["pct_map"] = pct_map
    return US_OVERNIGHT_CACHE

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
# DASHBOARD & RADAR (WITH LIVE MOMENTUM TICKER)
# =========================================================

def draw_sparkline_panel(image, draw, x1, y1, x2, y2, result, is_up, accent_main, navy_panel, navy_border, gold, muted, white):
    draw.rounded_rectangle((x1, y1, x2, y2), radius=32, fill=navy_panel, outline=navy_border, width=3)
    tf_ar = TF_AR_NAMES.get(result.get("tf", "1h"), "1 ساعة")
    rsi_val = result.get("rsi_14")
    rsi_txt = f"{rsi_val:.1f}" if rsi_val is not None else "--"
    mom_label = result.get("momentum_label_ar", "زخم متصاعد" if is_up else "زخم هابط")
    rr_ratio = result.get("rr_ratio")
    rr_txt = f"1:{rr_ratio:.1f}" if rr_ratio is not None else "--"

    draw_smart(draw, (x2 - 45, y1 + 56), f"مسار حركة 30 شمعة الأخيرة ({tf_ar}) مع VWAP", 50, gold, anchor="rm", use_rtl=True)
    draw_smart(draw, (x1 + 45, y1 + 48), f"RSI (14): {rsi_txt} ({mom_label})", 36, accent_main, anchor="lm", use_rtl=True)
    draw_smart(draw, (x1 + 45, y1 + 98), f"العائد/المخاطرة R:R: {rr_txt}", 34, white, anchor="lm", use_rtl=True)

    closes = result.get("closes_30") or []
    if len(closes) < 2:
        draw_smart(draw, ((x1 + x2) // 2, (y1 + y2) // 2 + 30), "لا توجد بيانات كافية لرسم المنحنى", 38, muted, anchor="mm", use_rtl=True)
        return

    chart_x1, chart_x2 = x1 + 90, x2 - 90
    chart_y1, chart_y2 = y1 + 195, y2 - 75
    vals = [float(v) for v in closes[-30:]]
    vwap_val = result.get("vwap")
    ref_line = float(result.get("weekly_resistance") or max(vals))
    min_v = min(vals + ([float(vwap_val)] if vwap_val else []))
    max_v = max(vals + ([ref_line] if ref_line else []))
    span = max(1e-9, max_v - min_v)

    def _to_y(val):
        return int(chart_y2 - ((float(val) - min_v) / span) * (chart_y2 - chart_y1))

    ref_y = _to_y(ref_line)
    for gx in range(chart_x1, chart_x2, 26):
        draw.line((gx, ref_y, min(chart_x2, gx + 14), ref_y), fill="#7A3854", width=2)

    if vwap_val is not None:
        vw_y = _to_y(vwap_val)
        for gx in range(chart_x1, chart_x2, 22):
            draw.line((gx, vw_y, min(chart_x2, gx + 12), vw_y), fill="#3B6EA5", width=2)

    n_pts = len(vals)
    pts = [
        (
            chart_x1 if n_pts == 1 else int(chart_x1 + (i / (n_pts - 1)) * (chart_x2 - chart_x1)),
            _to_y(val),
        )
        for i, val in enumerate(vals)
    ]

    overlay = Image.new("RGBA", image.size, (0, 0, 0, 0))
    odraw = ImageDraw.Draw(overlay)
    poly = pts + [(pts[-1][0], chart_y2), (pts[0][0], chart_y2)]
    odraw.polygon(poly, fill=(24, 224, 130, 36) if is_up else (255, 77, 100, 36))
    image.paste(Image.alpha_composite(image.convert("RGBA"), overlay).convert("RGB"))

    draw.line(pts, fill=accent_main, width=6)
    for px, py in pts:
        r = 9 if (px, py) == pts[-1] else 6
        draw.ellipse((px - r, py - r, px + r, py + r), fill=accent_main, outline="#06101E", width=2)

    min_idx = vals.index(min(vals))
    draw_smart(draw, (pts[min_idx][0], min(chart_y2 - 12, pts[min_idx][1] + 34)), fmt_num(vals[min_idx]), 30, muted, anchor="mm", use_rtl=False)
    draw_smart(draw, (pts[-1][0] - 10, max(chart_y1 - 12, pts[-1][1] - 32)), fmt_num(vals[-1]), 34, white, anchor="rm", use_rtl=False)

def create_arabic_dashboard(market, item, tf, result, hits, tf_results=None):
    image = Image.new("RGB", (WIDTH, HEIGHT), "#06101E")
    draw = ImageDraw.Draw(image)

    direction = result.get("direction", "UP" if result["change"] >= 0 else "DOWN")
    is_up = direction == "UP"
    move_pct_for_badge = result.get("session_change_pct", result.get("change", 0.0)) if market == "TASI" else result.get("change", 0.0)
    move_info = classify_market_move(market, move_pct_for_badge)
    tone = move_info.get("tone", "UP" if is_up else "DOWN")
    score = result["score"]
    strong_liq = result.get("strong_liquidity", False)
    htf_confirmed = result.get("htf_confirmed", False)
    htf_label = result.get("htf_status_ar", "قيد التأكيد")
    risk_level = result.get("risk_level", 2)

    white = "#F7FAFF"
    green, green_soft, green_border = "#18E082", "#0E3126", "#22D480"
    red, red_soft, red_border = "#FF4D64", "#36111C", "#F54960"
    blue, blue_soft, blue_border = "#38BDF8", "#0E2942", "#38BDF8"
    purple, purple_soft, purple_border = "#C084FC", "#2D1642", "#A855F7"
    navy_header, navy_panel, navy_card, navy_border = "#0E2340", "#0C1A2F", "#122642", "#26456C"
    muted, gold, gold_soft = "#B2C6DE", "#FFD15C", "#2E2510"

    accent_main = green if is_up else red
    accent_border = green_border if is_up else red_border
    badge_bg = green_soft if tone == "UP" else (red_soft if tone == "DOWN" else navy_card)
    badge_border = green_border if tone == "UP" else (red_border if tone == "DOWN" else navy_border)
    badge_color = green if tone == "UP" else (red if tone == "DOWN" else gold)

    tf_ar = TF_AR_NAMES.get(tf, tf)
    price = result["price"]
    symbol = str(item["symbol"])
    name_str = str(item.get("name") or "").strip()
    sector_ar = result.get("sector_ar") or infer_sector_ar(market, symbol, name_str)

    def panel_box(x1, y1, x2, y2, fill=navy_panel, outline=navy_border, width=3):
        draw.rounded_rectangle((x1, y1, x2, y2), radius=32, fill=fill, outline=outline, width=width)

    panel_box(50, 30, WIDTH - 50, 185, fill=navy_header, outline=accent_border, width=4)
    tf_map = tf_results or {}
    for f_idx, tf_name in enumerate(ALL_TIMEFRAMES):
        bx2 = (WIDTH - 95) - f_idx * 195
        bx1 = bx2 - 175
        r_obj = tf_map.get(tf_name)
        tf_up = (r_obj.get("change", 0) >= 0) if r_obj else is_up
        is_active = (tf_name == tf)
        pill_bg = (green_soft if tf_up else red_soft) if is_active else navy_card
        pill_out = (green_border if tf_up else red_border) if is_active else navy_border
        pill_txt = (green if tf_up else red) if is_active else muted
        draw.rounded_rectangle((bx1, 66, bx2, 148), radius=18, fill=pill_bg, outline=pill_out, width=3 if is_active else 2)
        draw_smart(draw, ((bx1 + bx2) // 2, 108), TF_AR_SHORT.get(tf_name, tf_name), 40, pill_txt, anchor="mm", use_rtl=True)
    header_color = purple if (market == "US" and (result.get("us_session") or {}).get("is_night")) else accent_main
    draw_smart(draw, (95, 108), f"{market_label(market)}  |  {tf_ar}", 40, header_color, anchor="lm", use_rtl=True)

    panel_box(50, 205, WIDTH - 50, 815, fill=navy_panel, outline=accent_border, width=4)
    # اسم السهم + شارة النشاط/القطاع بجانبه يمين
    draw_smart(draw, (WIDTH - 95, 285), symbol, 74, white, anchor="rm", use_rtl=False)
    sector_x2 = WIDTH - 115 - int(draw.textlength(symbol, font=load_en_font(74))) - 24
    sector_x1 = max(1170, sector_x2 - 260)
    draw.rounded_rectangle((sector_x1, 250, sector_x2, 326), radius=16, fill=navy_card, outline=gold, width=2)
    draw_smart(draw, ((sector_x1 + sector_x2) // 2, 288), sector_ar, 34, gold, anchor="mm", use_rtl=True)

    if name_str and name_str != symbol:
        draw_smart(draw, (WIDTH - 95, 362), name_str[:36], 34, muted, anchor="rm", use_rtl=True)

    draw.rounded_rectangle((95, 255, 595, 355), radius=22, fill=badge_bg, outline=badge_border, width=3)
    draw_smart(draw, (345, 305), move_info["badge"], 40, badge_color, anchor="mm", use_rtl=True)
    draw.rounded_rectangle((620, 255, 1140, 355), radius=22, fill=gold_soft, outline=gold, width=3)
    draw_smart(draw, (880, 305), f"أولوية السهم: {score} من 100", 44, gold, anchor="mm", use_rtl=True)

    draw_smart(draw, (WIDTH // 2 + 120, 465), f"{fmt_num(price)} {currency_ar(market)}", 96, accent_main, anchor="mm", use_rtl=True)
    liq_right_txt = (
        f"الحجم: {fmt_exact_integer(result['volume'])}"
        if market == "CRYPTO"
        else f"السيولة: {fmt_exact_integer(result['liquidity_value'])} {currency_ar(market)}"
    )
    draw.rounded_rectangle((WIDTH - 760, 412, WIDTH - 95, 518), radius=20, fill=navy_card, outline=accent_border, width=2)
    draw_smart(draw, (WIDTH - 125, 465), liq_right_txt, 38, green if strong_liq else white, anchor="rm", use_rtl=True)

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
    if market == "US" and result.get("overnight_mover"):
        active_alerts.append("متحرك ليلي 🟣")
    if market == "US" and result.get("reverse_split"):
        sp = result["reverse_split"]
        sp_date = sp.get("date", "")
        active_alerts.append(f"تقسيم عكسي: {sp.get('ratio', '')}" + (f" ({sp_date})" if sp_date else ""))
    news_info = result.get("crypto_news") if market == "CRYPTO" else (result.get("us_news") if market == "US" else None)
    if news_info:
        active_alerts.append(news_info["text"])
    if result.get("accumulation"):
        active_alerts.append("تجميع سعري")
    if result.get("breakout_detected"):
        active_alerts.append(result["breakout_label_ar"])
    if hits:
        active_alerts.append("تحقق هدف " + "، ".join(f"{n:02d}" for n, _ in hits[:5]))

    alert_banner = "  |  ".join(active_alerts[:2]) if active_alerts else f"مقاومة أسبوعية: {fmt_num(result['weekly_resistance'])} {currency_ar(market)}"
    is_danger = (market == "US" and bool(result.get("reverse_split"))) or (news_info and news_info["kind"] == "neg")
    is_pos_news = bool(news_info and news_info["kind"] == "pos")
    is_night_alert = market == "US" and bool(result.get("overnight_mover"))
    hit_bg = green_soft if is_up else red_soft
    hit_border = green_border if is_up else red_border
    hit_text_color = green if is_up else red
    banner_bg = red_soft if is_danger else (purple_soft if is_night_alert else (hit_bg if (is_pos_news or result.get("breakout_detected") or hits) else navy_card))
    banner_outline = red_border if is_danger else (purple_border if is_night_alert else (hit_border if (is_pos_news or result.get("breakout_detected") or hits) else navy_border))
    banner_color = red if is_danger else (purple if is_night_alert else (hit_text_color if (is_pos_news or result.get("breakout_detected") or hits) else gold))
    draw.rounded_rectangle((95, 620, WIDTH - 95, 705), radius=18, fill=banner_bg, outline=banner_outline, width=2)
    draw_smart(draw, (WIDTH // 2, 662), alert_banner[:86], 40, banner_color, anchor="mm", use_rtl=True)

    draw_smart(draw, (WIDTH - 95, 760), f"تأكيد الفريم الأكبر: {htf_label}", 44, green if htf_confirmed else gold, anchor="rm", use_rtl=True)
    draw_smart(draw, (95, 760), f"مقاومة أسبوعية: {fmt_num(result['weekly_resistance'])}", 44, gold, anchor="lm", use_rtl=True)

    draw_sparkline_panel(image, draw, 50, 835, WIDTH - 50, 1245, result, is_up, accent_main, navy_panel, navy_border, gold, muted, white)

    panel_box(50, 1265, WIDTH - 50, 1820, fill=navy_panel, outline=navy_border, width=3)
    draw_smart(draw, (WIDTH - 95, 1320), "حجم التداول والسيولة والتجميع والاختراقات", 56, gold, anchor="rm", use_rtl=True)

    if market == "CRYPTO":
        metrics = [
            ("الحجم", fmt_exact_integer(result["volume"]), green if strong_liq else white),
            ("الصفقات", fmt_exact_integer(result.get("deals_count", 0)), white),
            ("متوسط الحجم", fmt_exact_integer(result["avg_volume"]), white),
            ("التجميع السعري", "تجميع نشط" if result["accumulation"] else "حركة طبيعية", green if result["accumulation"] else muted),
            ("الأخبار", news_info["text"] if news_info else "لا يوجد خبر", green if is_pos_news else (red if is_danger else muted)),
            ("متوسط السيولة السعري", f"{fmt_num(result['vwap'])} {currency_ar(market)}" if result["vwap"] is not None else "غير متاح", white),
        ]
    else:
        metrics = [
            ("حجم التداول", fmt_exact_integer(result["volume"]), green if strong_liq else white),
            ("السيولة المتدفقة", f"{fmt_exact_integer(result['liquidity_value'])} {currency_ar(market)}", green if strong_liq else white),
            ("متوسط الحجم", fmt_exact_integer(result["avg_volume"]), white),
            ("التجميع السعري", "تجميع نشط" if result["accumulation"] else "حركة طبيعية", green if result["accumulation"] else muted),
            ("الاختراقات", result["breakout_label_ar"] if result["breakout_detected"] else "لا يوجد اختراق", green if result["breakout_detected"] else muted),
            ("متوسط السيولة السعري", f"{fmt_num(result['vwap'])} {currency_ar(market)}" if result["vwap"] is not None else "غير متاح", white),
        ]
    for idx, (label, val_str, val_color) in enumerate(metrics):
        row, col = idx // 3, idx % 3
        box_x2 = (WIDTH - 95) - col * 747
        box_x1 = box_x2 - 716
        box_y1 = 1375 + row * 210
        draw.rounded_rectangle((box_x1, box_y1, box_x2, box_y1 + 185), radius=22, fill=navy_card, outline=navy_border, width=2)
        draw_smart(draw, (box_x2 - 24, box_y1 + 42), label, 40, muted, anchor="rm", use_rtl=True)
        draw_smart(draw, ((box_x1 + box_x2) // 2, box_y1 + 132), str(val_str)[:36], 38, val_color, anchor="mm", use_rtl=True)

    panel_box(50, 1840, WIDTH - 50, 2440, fill=navy_panel, outline=navy_border, width=3)
    draw_smart(draw, (WIDTH - 95, 1893), "تأكيد الدخول ووقف الخسارة ومناطق العرض والطلب", 56, gold, anchor="rm", use_rtl=True)

    entry_title = "تأكيد دخول (مؤكد)" if result.get("entry_confirmed") else "منطقة الدخول المقترحة"
    draw.rounded_rectangle((1235, 1950, WIDTH - 95, 2060), radius=20, fill=blue_soft, outline=blue_border, width=3)
    draw.ellipse((WIDTH - 155, 1985, WIDTH - 115, 2025), fill="#2563EB", outline="#93C5FD", width=3)
    draw_smart(draw, (WIDTH - 175, 2005), f"{entry_title}: {fmt_num(result['entry_low'])} - {fmt_num(result['entry_high'])}", 42, blue, anchor="rm", use_rtl=True)

    draw.rounded_rectangle((95, 1950, 1205, 2060), radius=20, fill=red_soft, outline=red_border, width=3)
    draw.ellipse((1145, 1985, 1185, 2025), fill="#DC2626", outline="#FCA5A5", width=3)
    draw_smart(draw, (1125, 2005), f"وقف خسارة 2%: {fmt_num(result['stop_loss'])} {currency_ar(market)}", 42, red, anchor="rm", use_rtl=True)

    draw.rounded_rectangle((1235, 2080, WIDTH - 95, 2190), radius=20, fill=green_soft, outline=green_border, width=2)
    draw_smart(draw, (WIDTH - 125, 2135), f"منطقة الطلب: {fmt_num(result['demand_low'])} - {fmt_num(result['demand_high'])}", 42, green, anchor="rm", use_rtl=True)

    draw.rounded_rectangle((95, 2080, 1205, 2190), radius=20, fill=red_soft, outline=red_border, width=2)
    draw_smart(draw, (1175, 2135), f"منطقة العرض: {fmt_num(result['supply_low'])} - {fmt_num(result['supply_high'])}", 42, red, anchor="rm", use_rtl=True)

    emas = result.get("ema", {})
    ema_line = f"متوسط 10: {fmt_num(emas.get(10))}  |  متوسط 14: {fmt_num(emas.get(14))}  |  متوسط 25: {fmt_num(emas.get(25))}  |  متوسط 50: {fmt_num(emas.get(50))}"
    draw_smart(draw, (WIDTH // 2, 2260), ema_line, 42, white, anchor="mm", use_rtl=True)

    htf_name_ar = TF_AR_NAMES.get(HIGHER_TF_MAP.get(tf, "1h"), "1 ساعة")
    draw.rounded_rectangle((95, 2315, WIDTH - 95, 2405), radius=18, fill=green_soft if htf_confirmed else navy_card, outline=green_border if htf_confirmed else navy_border, width=2)
    draw_smart(draw, (WIDTH // 2, 2360), f"حالة الفريم الأكبر ({htf_name_ar}): {htf_label}", 44, green if htf_confirmed else gold, anchor="mm", use_rtl=True)

    panel_box(50, 2460, WIDTH - 50, 3630, fill=navy_panel, outline=navy_border, width=3)
    targets_title = "الأهداف الصاعدة من 1 إلى 20" if is_up else "الأهداف الهبوطية من 1 إلى 20"
    draw_smart(draw, (WIDTH - 95, 2517), targets_title, 62, gold, anchor="rm", use_rtl=True)
    targets = get_targets(market, symbol, tf)
    for idx, (number, target_price, hit) in enumerate(targets[:20]):
        col, row = idx // 10, idx % 10
        x2 = (WIDTH - 95) - col * 1120
        x1 = x2 - 1090
        y1 = 2585 + row * 98
        is_hit = bool(hit)
        box_bg = hit_bg if is_hit else navy_card
        box_outline = hit_border if is_hit else navy_border
        txt_color = hit_text_color if is_hit else white
        draw.rounded_rectangle((x1, y1, x2, y1 + 84), radius=16, fill=box_bg, outline=box_outline, width=2)
        mark = "تم تحقيق هدف" if is_hit else ("هدف صاعد" if is_up else "هدف هابط")
        draw_smart(draw, (x2 - 24, y1 + 42), f"{mark} {number:02d}: {money_ar(target_price, market)}", 45, txt_color, anchor="rm", use_rtl=True)

    draw.line((65, 3655, WIDTH - 65, 3655), fill=navy_border, width=3)
    draw_smart(draw, (WIDTH - 95, 3710), f"{APP} {VERSION}", 46, accent_main, anchor="rm", use_rtl=True)
    draw_smart(draw, (95, 3710), datetime.now().strftime("%Y-%m-%d  %H:%M:%S"), 44, muted, anchor="lm", use_rtl=False)

    out = io.BytesIO()
    image.save(out, format="PNG", optimize=False, compress_level=3)
    out.seek(0)
    out.name = f"{symbol}_{tf}.png"
    return out

def create_arabic_radar(market, rows_data, ticker_info=None):
    rows_to_draw = rows_data[:6]
    W, H = 1600, 455 + max(1, len(rows_to_draw)) * 210
    img = Image.new("RGB", (W, H), "#12172A")
    draw = ImageDraw.Draw(img)

    title_txt = "رادار الفريمات - رمز مستقل" if len(rows_to_draw) == 1 else "ترتيب الحركة حسب نسبة السوق"
    draw_smart(draw, (W // 2, 62), title_txt, 48, "#F7FAFF", anchor="mm", use_rtl=True)
    lbl_color = "#C084FC" if (market == "US" and get_us_session_info()["is_night"]) else "#18E082"
    draw_smart(draw, (W // 2, 122), market_label(market), 38, lbl_color, anchor="mm", use_rtl=True)

    # شريط متحرك لتحديث أفضل سهم عليه قوة تداول وزخم (🟢 -> 🔴 -> التالي تلقائياً)
    t_info = ticker_info or {}
    t_sym = t_info.get("symbol") or (str(rows_to_draw[0]["item"]["symbol"]) if rows_to_draw else "--")
    t_sec = t_info.get("sector") or infer_sector_ar(market, t_sym)
    t_pct = float(t_info.get("pct") or 0.0)
    t_active = bool(t_info.get("active", t_pct > 0))
    t_exhausted = bool(t_info.get("exhausted_prev"))
    phase = int(t_info.get("phase") or 0)

    bar_bg = "#36111C" if t_exhausted else ("#0E3126" if t_active else "#1E293B")
    bar_bd = "#FF4D64" if t_exhausted else ("#18E082" if t_active else "#64748B")
    bar_fg = "#FF4D64" if t_exhausted else ("#18E082" if t_active else "#FFD15C")
    draw.rounded_rectangle((45, 168, W - 45, 240), radius=18, fill=bar_bg, outline=bar_bd, width=3)

    if t_exhausted:
        prev_s = t_info.get("prev_symbol") or ""
        ticker_txt = f"🔴 انتهى زخم {prev_s}  |  تجديد تلقائي -> 🟢 {t_sym} ({t_sec}) {t_pct:+.2f}%"
    elif t_active:
        ticker_txt = f"🟢 زخم نشط: {t_sym}  [{t_sec}]  {t_pct:+.2f}%  |  تحديث تلقائي"
    else:
        ticker_txt = f"🟡 مراقبة الزخم: {t_sym}  [{t_sec}]  {t_pct:+.2f}%"

    # حركة إزاحة أفقية خفيفة لمحاكاة الشريط المتحرك داخل الإطار
    shift_x = (phase - 1) * 42
    draw_smart(draw, (W // 2 + shift_x, 204), ticker_txt, 30, bar_fg, anchor="mm", use_rtl=True)

    for idx, entry in enumerate(rows_to_draw):
        row_y = 415 + idx * 210
        item, tf_map, best_res = entry["item"], entry["tf_results"], entry["best"]
        liq_num = fmt_exact_integer(best_res.get("liquidity_value", 0))
        pct_val = best_res.get("session_change_pct", best_res.get("change", 0.0)) if market == "TASI" else best_res.get("change", 0.0)
        move_info = classify_market_move(market, pct_val)
        tone = move_info.get("tone", "UP")

        tag_text = move_info["radar_tag"]
        tag_color = "#18E082" if tone == "UP" else ("#FF4D64" if tone == "DOWN" else "#FFD15C")
        tag_bg = "#0E3126" if tone == "UP" else ("#36111C" if tone == "DOWN" else "#2E2510")

        sym_str = str(item["symbol"])
        name_str = str(item.get("name") or "").strip()
        sec_str = best_res.get("sector_ar") or infer_sector_ar(market, sym_str, name_str)

        # اسم السهم + نشاطه/قطاعه يمين
        draw_smart(draw, (1530, row_y - 46), sym_str, 40, "#FFFFFF", anchor="rm", use_rtl=False)
        sec_x2 = 1530 - int(draw.textlength(sym_str, font=load_en_font(40))) - 18
        sec_x1 = max(1250, sec_x2 - 175)
        draw.rounded_rectangle((sec_x1, row_y - 70, sec_x2, row_y - 22), radius=10, fill="#1E293B", outline="#FFD15C", width=2)
        draw_smart(draw, ((sec_x1 + sec_x2) // 2, row_y - 46), sec_str, 22, "#FFD15C", anchor="mm", use_rtl=True)

        if name_str and name_str != sym_str:
            draw_smart(draw, (1530, row_y - 2), name_str[:24], 24, "#B2C6DE", anchor="rm", use_rtl=True)
        draw.rounded_rectangle((1085, row_y - 68, 1240, row_y - 12), radius=12, fill=tag_bg, outline=tag_color, width=2)
        draw_smart(draw, (1162, row_y - 40), tag_text, 25, tag_color, anchor="mm", use_rtl=True)

        if market == "CRYPTO":
            deals_num = fmt_exact_integer(best_res.get("deals_count", 0))
            draw_smart(draw, (1530, row_y + 38), f"حجم: {fmt_exact_integer(best_res.get('volume', 0))} | صفقات: {deals_num}", 27, "#18E082", anchor="rm", use_rtl=True)
        else:
            extra_night = " | ليلي 🟣" if (market == "US" and best_res.get("overnight_mover")) else ""
            draw_smart(draw, (1530, row_y + 38), f"سيولة: {liq_num} {currency_ar(market)}{extra_night}", 29, "#C084FC" if extra_night else "#18E082", anchor="rm", use_rtl=True)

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
# HTTP, TELEGRAM, SAHMK, US SPLITS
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

async def _sahmk_get(session, path, params=None, reserve_for_summary=False, force=False):
    if not SAHMK_API_KEY:
        return None, 0
    if not force and not _can_call_sahmk(reserve_for_summary=reserve_for_summary):
        return None, 429
    _record_sahmk_call()
    try:
        async with session.get(
            f"{SAHMK_API}{path}",
            headers={"X-API-Key": SAHMK_API_KEY},
            params=params,
            timeout=aiohttp.ClientTimeout(total=15),
        ) as resp:
            if resp.status == 200:
                return await resp.json(content_type=None), 200
            return None, resp.status
    except Exception:
        return None, 0

def _extract_sahmk_quote_obj(qdata):
    if not isinstance(qdata, dict):
        return None
    q = qdata.get("data") if isinstance(qdata.get("data"), dict) else qdata
    if isinstance(q, list) and q:
        q = q[0]
    if not isinstance(q, dict):
        return None
    for k in ("price", "close", "last_price", "current_price", "last"):
        v = q.get(k)
        if v is not None:
            try:
                fv = float(v)
                if fv > 0:
                    prev_c = q.get("previous_close") or q.get("prev_close") or q.get("open")
                    chg_pct = q.get("change_percent") if q.get("change_percent") is not None else q.get("pct_change")
                    if chg_pct is None and prev_c:
                        try:
                            pc = float(prev_c)
                            if pc > 0:
                                chg_pct = ((fv / pc) - 1.0) * 100.0
                        except Exception:
                            chg_pct = None
                    normalized = dict(q)
                    if chg_pct is not None:
                        normalized["change_percent"] = float(chg_pct)
                    if prev_c is not None:
                        normalized["previous_close"] = float(prev_c)
                    return normalized, fv
            except Exception:
                pass
    return None

async def refresh_sahmk_summary(session, force=False):
    now_ts = time.time()
    if SAHMK_SUMMARY_CACHE["quotes"] and (now_ts - SAHMK_SUMMARY_CACHE["ts"]) < SAHMK_SUMMARY_TTL:
        return SAHMK_SUMMARY_CACHE["quotes"]
    data, _ = await _sahmk_get(session, "/market/summary/", reserve_for_summary=True, force=force)
    if not isinstance(data, dict):
        return SAHMK_SUMMARY_CACHE["quotes"]
    quotes, movers = {}, []
    for bucket in ("gainers", "losers"):
        for item in data.get(bucket) or []:
            if not isinstance(item, dict):
                continue
            sym = str(item.get("symbol") or "").replace(".SR", "").strip().upper()
            ext = _extract_sahmk_quote_obj(item)
            if sym and ext:
                q_norm, _ = ext
                quotes[sym] = q_norm
                movers.append({"symbol": sym, "name": str(q_norm.get("name_ar") or q_norm.get("name") or q_norm.get("name_en") or sym)})
    if quotes:
        SAHMK_SUMMARY_CACHE["ts"] = now_ts
        SAHMK_SUMMARY_CACHE["quotes"] = quotes
        SAHMK_SUMMARY_CACHE["movers"] = movers
    return SAHMK_SUMMARY_CACHE["quotes"]

async def fetch_us_reverse_split(session, symbol):
    sym = symbol.upper()
    cached = get_cached_us_split(sym)
    if cached is not None:
        entry = dict(cached)
        if entry.get("ratio") and "➗" not in str(entry["ratio"]):
            entry["ratio"] = f"➗ {entry['ratio']}"
        return entry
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
            found = {"ratio": f"➗ {inv} دمج 1", "date": sdate}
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
                extra = ""
                if market == "TASI":
                    d_used, h_used = _get_sahmk_day_stats()
                    extra = f" | SAHMK: {d_used}/{SAHMK_DAILY_SOFT_CAP} (الساعة: {h_used})"
                asyncio.create_task(
                    telegram_text(req.app["http_session"], tok, cid, f"⚡ {APP} {VERSION}\nالسوق: {market} | الرموز: {cnt:,} | المؤشر: {pos:,}{extra}")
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

def is_usdt_or_usd_pair(symbol: str) -> bool:
    s = str(symbol).upper().strip()
    if not s or "USDC" in s:
        return False
    if "/" in s:
        return s.split("/", 1)[1] in ("USDT", "USD")
    if "-" in s:
        return s.split("-", 1)[1] in ("USDT", "USD")
    return s.endswith("USDT") or s.endswith("USD")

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
        if not sym or sym in seen or is_otc_or_pink(sym, it.get("exchange", ""), it.get("mic_code", ""), it.get("name", "")):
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
    data, _ = await _sahmk_get(session, "/companies/", params={"market": "TASI", "limit": 500}, reserve_for_summary=True)
    rows = data if isinstance(data, list) else ((data.get("results") or data.get("data") or []) if isinstance(data, dict) else [])
    symbols, seen = [], set()
    for it in rows:
        sym = str(it.get("symbol") or it.get("ticker") or it.get("code") or "").replace(".SR", "").strip()
        if sym and sym not in seen:
            seen.add(sym)
            symbols.append({"symbol": sym, "name": str(it.get("name_ar") or it.get("name") or sym)})
    if symbols:
        ordered = order_z_to_a_random(symbols)
        save_universe("TASI", ordered)
        return ordered
    await refresh_sahmk_summary(session)
    return SAHMK_SUMMARY_CACHE["movers"] or cached

async def get_crypto_symbols(session):
    cached, updated_at = load_universe_with_age("CRYPTO")
    filtered_cached = [x for x in cached if is_usdt_or_usd_pair(x.get("symbol", ""))]
    if filtered_cached and (time.time() - updated_at < 30 * 86400):
        return filtered_cached
    if not TWELVEDATA_API_KEY:
        return filtered_cached
    data = await get_json(session, f"{TWELVE_API}/cryptocurrencies", params={"apikey": TWELVEDATA_API_KEY, "format": "JSON"}, count_td=True)
    rows = data if isinstance(data, list) else (data.get("data", []) if isinstance(data, dict) else [])
    symbols, seen = [], set()
    for it in rows:
        sym = str(it.get("symbol", "")).strip().upper()
        if sym and sym not in seen and is_usdt_or_usd_pair(sym):
            seen.add(sym)
            symbols.append({"symbol": sym, "name": str(it.get("name") or sym)})
    if symbols:
        ordered = order_z_to_a_random(symbols)
        save_universe("CRYPTO", ordered)
        return ordered
    return filtered_cached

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

def ensure_min_bars(bars, min_len=BARS_DEPTH):
    if not bars:
        return []
    if len(bars) >= min_len:
        return bars[-min_len:]
    return [dict(bars[0]) for _ in range(min_len - len(bars))] + list(bars)

def _build_multi_tf_from_bars(bars_base):
    if not bars_base:
        return {}
    return {
        "3m": ensure_min_bars(bars_base, BARS_DEPTH),
        "5m": ensure_min_bars(bars_base, BARS_DEPTH),
        "15m": ensure_min_bars(aggregate_bars(bars_base, 3) or bars_base, BARS_DEPTH),
        "1h": ensure_min_bars(aggregate_bars(bars_base, 12) or bars_base, BARS_DEPTH),
        "4h": ensure_min_bars(aggregate_bars(bars_base, 48) or bars_base, BARS_DEPTH),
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
    req_params = {
        "symbol": ",".join(missing),
        "interval": "15min",
        "outputsize": BARS_DEPTH,
        "apikey": TWELVEDATA_API_KEY,
    }
    if market == "US":
        req_params["extended_hours"] = "true" if US_EXTENDED_HOURS else "false"
    data = await get_json(session, f"{TWELVE_API}/time_series", params=req_params, count_td=True)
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

async def sa_bars_all_tf(session, symbol):
    clean_sym = symbol.replace(".SR", "").strip().upper()
    now_ts = time.time()
    extracted = None
    cached_q = SAHMK_QUOTE_CACHE.get(clean_sym)
    if cached_q and (now_ts - cached_q["ts"]) < SAHMK_QUOTE_TTL:
        extracted = cached_q["extracted"]
    if not extracted and SAHMK_API_KEY:
        sum_quotes = SAHMK_SUMMARY_CACHE.get("quotes") or {}
        if clean_sym in sum_quotes:
            extracted = _extract_sahmk_quote_obj(sum_quotes[clean_sym])
        if not extracted and _can_call_sahmk(reserve_for_summary=False):
            qdata, _ = await _sahmk_get(session, f"/quote/{clean_sym}/")
            extracted = _extract_sahmk_quote_obj(qdata)
            if extracted:
                SAHMK_QUOTE_CACHE[clean_sym] = {"ts": now_ts, "extracted": extracted}
    if extracted:
        q, p = extracted
        chg = float(q.get("change") or 0.0)
        prev_p = float(q.get("previous_close") or (p - chg if chg else p))
        vol = float(q.get("volume") or 0.0)
        if prev_p > 0 and abs(prev_p - p) > 1e-9:
            store_live_tick("TASI", clean_sym, prev_p, max(prev_p, p), min(prev_p, p), prev_p, vol * 0.8)
        store_live_tick("TASI", clean_sym, float(q.get("open") or prev_p or p), float(q.get("high") or max(prev_p, p)), float(q.get("low") or min(prev_p, p)), p, vol)
    ticks = get_live_ticks_bars("TASI", clean_sym)
    if not ticks:
        return {}
    return _build_multi_tf_from_bars(ensure_min_bars(ticks, BARS_DEPTH))

def ema(values, period):
    if len(values) < period:
        return None
    alpha = 2 / (period + 1)
    res = sum(values[:period]) / period
    for v in values[period:]:
        res = alpha * v + (1 - alpha) * res
    return res

def rsi(values, period=14):
    if len(values) < period + 1:
        return None
    gains = [max(0.0, values[i] - values[i - 1]) for i in range(1, len(values))]
    losses = [max(0.0, values[i - 1] - values[i]) for i in range(1, len(values))]
    avg_g = sum(gains[-period:]) / period
    avg_l = sum(losses[-period:]) / period
    if avg_l == 0:
        return 100.0
    return 100.0 - (100.0 / (1.0 + (avg_g / avg_l)))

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

def analyze(bars, market="CRYPTO", tf="15m", higher_tf_bars=None, us_split=None, us_news=None, crypto_news=None, crypto_stats=None, symbol="", name=""):
    bars = ensure_min_bars(bars, BARS_DEPTH)
    closes = [x["close"] for x in bars]
    vols = [x["volume"] for x in bars]
    price, prev = closes[-1], closes[-2]
    last_high = max(x["high"] for x in bars[-3:])
    last_low = min(x["low"] for x in bars[-3:])
    cur_atr = atr(bars)
    cur_vwap = vwap(bars)
    cur_rsi = rsi(closes, 14)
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
    session_change_pct = get_tasi_session_change_pct(symbol, price, change_pct) if market == "TASI" else change_pct
    move_info = classify_market_move(market, session_change_pct)
    direction = move_info["direction"]
    us_sess = get_us_session_info() if market == "US" else None
    is_overnight_mover = (
        market == "US"
        and (
            str(symbol).upper() in US_OVERNIGHT_CACHE.get("symbols", set())
            or (us_sess and us_sess["is_night"] and abs(change_pct) >= US_OVERNIGHT_MIN_MOVE_PCT)
        )
    )
    support, resistance = min(x["low"] for x in bars[-30:]), max(x["high"] for x in bars[-30:])
    pad = (cur_atr * 0.30) if cur_atr else (price * 0.005)
    weekly_res = max(x["high"] for x in bars[:-1]) if len(bars) > 5 else resistance
    htf_ok = bool(higher_tf_bars and len(higher_tf_bars) >= 20 and higher_tf_bars[-1]["close"] >= higher_tf_bars[-2]["close"])
    split_info = us_split if market == "US" else None
    risk_lvl = 3 if ((market == "US" and split_info) or (crypto_news and crypto_news["kind"] == "neg") or (us_news and us_news["kind"] == "neg")) else (1 if htf_ok else 2)

    stop_loss = price * (1 - STOP_LOSS_PCT / 100)
    step = (cur_atr * 0.5) if (cur_atr and cur_atr > 0) else (price * 0.01)
    target_1 = (price + step) if direction == "UP" else max(0.0001, price - step)
    risk_dist = abs(price - stop_loss)
    reward_dist = abs(target_1 - price)
    rr_ratio = (reward_dist / risk_dist) if risk_dist > 0 else None

    if cur_rsi is None:
        mom_label = "زخم متصاعد" if direction == "UP" else "زخم هابط"
    elif cur_rsi >= 70:
        mom_label = "تشبع شرائي"
    elif cur_rsi <= 30:
        mom_label = "تشبع بيعي"
    elif direction == "UP":
        mom_label = "زخم متصاعد"
    else:
        mom_label = "زخم هابط"

    return {
        "tf": tf,
        "sector_ar": infer_sector_ar(market, symbol, name),
        "closes_30": closes[-30:],
        "rsi_14": cur_rsi,
        "momentum_label_ar": mom_label,
        "rr_ratio": rr_ratio,
        "price": price,
        "high": last_high,
        "low": last_low,
        "previous": prev,
        "change": change_pct,
        "session_change_pct": session_change_pct,
        "direction": direction,
        "move_badge": move_info["badge"],
        "us_session": us_sess,
        "overnight_mover": is_overnight_mover,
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
        "stop_loss": stop_loss,
        "risk_level": risk_lvl,
        "reverse_split": split_info,
        "us_news": us_news if market == "US" else None,
        "crypto_news": crypto_news if market == "CRYPTO" else None,
        "score": min(100, max(20, int(55 + max(-25.0, min(25.0, session_change_pct)) * 1.2 + (15 if htf_ok else 0)))),
    }

async def process_market(session, market, symbols):
    if not symbols:
        log.warning("%s_EMPTY_UNIVERSE", market)
        return
    batch_len = TASI_BATCH_SIZE if market == "TASI" else 1
    start = get_cursor(market)
    end = min(start + batch_len, len(symbols))
    batch = symbols[start:end]
    if not batch:
        start, end = 0, min(batch_len, len(symbols))
        batch = symbols[start:end]

    radar_rows, reports = [], []
    if market in ("US", "CRYPTO"):
        batch_bars = await td_fetch_multi_tf_batch(session, market, [x["symbol"] for x in batch])
        for item in batch:
            tfs = batch_bars.get(item["symbol"], {})
            us_split = await fetch_us_reverse_split(session, item["symbol"]) if market == "US" else None
            us_news = await fetch_us_news(session, item["symbol"]) if market == "US" else None
            crypto_news = await match_crypto_news(session, item["symbol"]) if market == "CRYPTO" else None
            crypto_stats = await fetch_crypto_fallback_stats(session, item["symbol"]) if market == "CRYPTO" else None
            tf_res, best = {}, None
            for tf in ALL_TIMEFRAMES:
                if tfs.get(tf):
                    res = analyze(
                        tfs[tf], market, tf, tfs.get(HIGHER_TF_MAP[tf]),
                        us_split=us_split, us_news=us_news, crypto_news=crypto_news,
                        crypto_stats=crypto_stats, symbol=item["symbol"], name=item.get("name", ""),
                    )
                    if market == "US" and res["price"] < US_MIN_PRICE:
                        continue
                    tf_res[tf] = res
                    direction = sync_targets_for_direction(market, item["symbol"], tf, res["price"], res["atr"], res["session_change_pct"])
                    res["hits"] = evaluate_targets_hits(
                        market, item["symbol"], tf, res["price"], direction,
                        high=res.get("high"), low=res.get("low"),
                    )
                    cand = (item, tf, res, tf_res)
                    if best is None or res["liquidity_value"] > best[2]["liquidity_value"]:
                        best = cand
            if best:
                reports.append(best)
                radar_rows.append({"item": item, "tf_results": tf_res, "best": best[2]})
    else:
        for item in batch:
            tfs = await sa_bars_all_tf(session, item["symbol"])
            tf_res, best = {}, None
            for tf in ALL_TIMEFRAMES:
                if tfs.get(tf):
                    res = analyze(tfs[tf], market, tf, tfs.get(HIGHER_TF_MAP[tf]), symbol=item["symbol"], name=item.get("name", ""))
                    tf_res[tf] = res
                    direction = sync_targets_for_direction(market, item["symbol"], tf, res["price"], res["atr"], res["session_change_pct"])
                    res["hits"] = evaluate_targets_hits(
                        market, item["symbol"], tf, res["price"], direction,
                        high=res.get("high"), low=res.get("low"),
                    )
                    cand = (item, tf, res, tf_res)
                    if best is None or res["liquidity_value"] > best[2]["liquidity_value"]:
                        best = cand
            if best:
                reports.append(best)
                radar_rows.append({"item": item, "tf_results": tf_res, "best": best[2]})

    set_cursor(market, 0 if end >= len(symbols) else end)
    token, chat = bot_details(market)
    sent = 0
    ticker_info = update_momentum_leader(market, radar_rows)

    if market == "TASI":
        for entry, rep in zip(radar_rows, reports):
            it, tf, res, tf_res = rep
            tag = "💹" if res.get("session_change_pct", 0) >= 0 else "📈"
            p_rad = await asyncio.to_thread(create_arabic_radar, market, [entry], ticker_info)
            if await telegram_photo(session, token, chat, p_rad, f"{tag} {it['symbol']} - رادار"):
                sent += 1
            p_dash = await asyncio.to_thread(create_arabic_dashboard, market, it, tf, res, res.get("hits", []), tf_res)
            if await telegram_photo(session, token, chat, p_dash, f"{tag} {it['symbol']}"):
                sent += 1
    else:
        if radar_rows:
            p_rad = await asyncio.to_thread(create_arabic_radar, market, radar_rows, ticker_info)
            tag0 = "🟣" if (market == "US" and radar_rows[0]["best"].get("overnight_mover")) else ("💹" if radar_rows[0]["best"].get("change", 0) >= 0 else "📈")
            if await telegram_photo(session, token, chat, p_rad, f"{tag0} {radar_rows[0]['item']['symbol']}"):
                sent += 1
        if reports:
            it, tf, res, tf_res = reports[0]
            p_dash = await asyncio.to_thread(create_arabic_dashboard, market, it, tf, res, res.get("hits", []), tf_res)
            tag1 = "🟣" if (market == "US" and res.get("overnight_mover")) else ("💹" if res.get("change", 0) >= 0 else "📈")
            if await telegram_photo(session, token, chat, p_dash, f"{tag1} {it['symbol']}"):
                sent += 1

    log.info("%s scanned %s/%s | sent=%s", market, end, len(symbols), sent)

async def main():
    db()
    purge_stale_tasi_seeded_ticks()
    await asyncio.to_thread(ensure_fonts)
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(limit=30), timeout=aiohttp.ClientTimeout(total=25)) as session:
        runner = await start_webhook_server(session)
        universes = {
            "US": load_universe("US"),
            "TASI": load_universe("TASI"),
            "CRYPTO": [x for x in load_universe("CRYPTO") if is_usdt_or_usd_pair(x.get("symbol", ""))],
        }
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

                if universes["TASI"]:
                    await refresh_sahmk_summary(session)

                if universes["US"] and get_us_session_info()["code"] in ("OVERNIGHT", "PRE", "AFTER"):
                    await fetch_us_overnight_movers(session)

                for m_key in ("US", "CRYPTO", "TASI"):
                    if universes[m_key]:
                        universes[m_key] = order_movers_top_gainers_then_losers(m_key, universes[m_key])
                UNIVERSES_REF.update(universes)

                await asyncio.gather(
                    process_market(session, "US", universes["US"]),
                    process_market(session, "CRYPTO", universes["CRYPTO"]),
                    process_market(session, "TASI", universes["TASI"]),
                    return_exceptions=True,
                )
                await asyncio.sleep(max(30, SCAN_SECONDS - int(time.monotonic() - t0)))
        finally:
            await runner.cleanup()

if __name__ == "__main__":
    asyncio.run(main())