import os
import io
import sys
import json
import time
import random
import urllib.request
import asyncio
import logging
import sqlite3
from collections import deque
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
# AI PRO MAX V18.0 - ZERO-DELAY US + CRYPTO (TWELVEDATA) & TASI (SAHMK)
# NO US EXCLUSIONS | USDT-USD NO FUTURES | PRE-MARKET ALL MARKETS
# NUMERIC VOLUME (NO %) | RISK 3-DOTS | STEALTH GLOBAL EXPLORER | 20 TARGETS
# =========================================================

APP = "AI PRO MAX"
VERSION = "V18.0"

CHAT_ID = os.getenv("CHAT_ID", "")
CRYPTO_TOKEN = os.getenv("CRYPTO_TOKEN", "")
SAHMK_API_KEY = os.getenv("SAHMK_API_KEY", "")
SIFTING_API_KEY = os.getenv("SIFTING_API_KEY", "")
TASI_TOKEN = os.getenv("TASI_TOKEN", "")
US_TOKEN = os.getenv("US_TOKEN", "")
WEBHOOK_BASE_URL = os.getenv("WEBHOOK_BASE_URL", "")

# قراءة مفتاح Twelve Data بالاسمين معاً بدون أي تعارض
TWELVE_KEY = (
    os.getenv("TWELVDATA_API_KEY", "").strip()
    or os.getenv("TWELVEDATA_API_KEY", "").strip()
)
SAHMK_KEY = SAHMK_API_KEY.strip()

US_BOT = US_TOKEN
TASI_BOT = TASI_TOKEN
CRYPTO_BOT = CRYPTO_TOKEN

GENERAL_CHAT = CHAT_ID
US_CHAT = os.getenv("US_CHAT_ID", "") or GENERAL_CHAT
TASI_CHAT = os.getenv("TASI_CHAT_ID", "") or GENERAL_CHAT
CRYPTO_CHAT = os.getenv("CRYPTO_CHAT_ID", "") or GENERAL_CHAT

SCAN_SECONDS = int(os.getenv("SCAN_SECONDS", "35"))
US_BATCH_SIZE = int(os.getenv("US_BATCH_SIZE", "4"))
CRYPTO_BATCH_SIZE = int(os.getenv("CRYPTO_BATCH_SIZE", "4"))
TASI_BATCH_SIZE = int(os.getenv("TASI_BATCH_SIZE", "5"))

TASI_WORKERS = int(os.getenv("TASI_WORKERS", "3"))
TD_RPM_LIMIT = int(os.getenv("TD_RPM_LIMIT", "30"))

DB_PATH = os.getenv("DB_PATH", "/data/ai_pro_max.db")
SEND_TOP_ON_EMPTY = os.getenv("SEND_TOP_ON_EMPTY", "1").strip() in ("1", "true", "yes", "on")

SAHMK_UNIVERSE_TTL = int(os.getenv("SAHMK_UNIVERSE_TTL", str(7 * 86400)))
SAHMK_USE_HISTORICAL = os.getenv("SAHMK_USE_HISTORICAL", "0").strip() in ("1", "true", "yes", "on")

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

WIDTH = 2400
HEIGHT = 3350

logging.basicConfig(
    level=logging.INFO,
    stream=sys.stdout,
    format="%(asctime)s | %(levelname)s | %(message)s"
)
log = logging.getLogger("AIPROMAX")

SAHMK_COOLDOWN_UNTIL = 0.0
TD_DAILY_COOLDOWN_UNTIL = 0.0
UNIVERSES_REF = {"US": [], "TASI": [], "CRYPTO": []}
UPCOMING_SPLITS_CACHE = {"updated": 0.0, "US": {}, "TASI": {}}

# =========================================================
# PRE-MARKET & SESSION LABELS FOR ALL MARKETS
# =========================================================

def get_us_session_label():
    now_utc = datetime.now(timezone.utc)
    month = now_utc.month
    et_offset = -4 if 3 <= month <= 11 else -5
    now_et = now_utc + timedelta(hours=et_offset)
    if now_et.weekday() >= 5:
        return "ما قبل السوق"
    mins = now_et.hour * 60 + now_et.minute
    if 240 <= mins < 570:
        return "قبل الافتتاح"
    if 570 <= mins < 960:
        return "أثناء السوق"
    if 960 <= mins < 1200:
        return "بعد الإغلاق"
    return "ما قبل السوق"

def get_tasi_session_label():
    now_utc = datetime.now(timezone.utc)
    now_ksa = now_utc + timedelta(hours=3)
    if now_ksa.weekday() in (4, 5):
        return "استعداد قبل السوق"
    mins = now_ksa.hour * 60 + now_ksa.minute
    if 540 <= mins < 600:
        return "مزاد ما قبل الافتتاح"
    if 600 <= mins < 910:
        return "أثناء التداول"
    if 910 <= mins < 930:
        return "مزاد الإغلاق"
    return "استعداد قبل السوق"

def get_crypto_session_label():
    return "رصد مبكر قبل الزخم"

# =========================================================
# TWELVE DATA NON-BLOCKING RATE LIMITER
# =========================================================

class TwelveDataRateLimiter:
    def __init__(self, max_calls=30, period=60.0):
        self.max_calls = max(4, max_calls)
        self.period = period
        self.calls = deque()
        self._lock = asyncio.Lock()

    async def acquire(self, weight=1):
        async with self._lock:
            now = time.monotonic()
            while self.calls and (now - self.calls[0]) >= self.period:
                self.calls.popleft()

            if len(self.calls) + weight > self.max_calls and self.calls:
                wait_for = min(4.0, self.period - (now - self.calls[0]) + 0.1)
                if wait_for > 0:
                    await asyncio.sleep(wait_for)

            now_after = time.monotonic()
            while self.calls and (now_after - self.calls[0]) >= self.period:
                self.calls.popleft()

            for _ in range(max(1, weight)):
                self.calls.append(now_after)

td_limiter = TwelveDataRateLimiter(max_calls=TD_RPM_LIMIT, period=60.0)

# =========================================================
# DATABASE
# =========================================================

def db():
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.execute("PRAGMA journal_mode=WAL;")
    con.execute("PRAGMA synchronous=NORMAL;")

    con.execute("""
        CREATE TABLE IF NOT EXISTS states (
            market TEXT,
            symbol TEXT,
            timeframe TEXT,
            data TEXT,
            updated REAL,
            PRIMARY KEY (market, symbol, timeframe)
        )
    """)

    con.execute("""
        CREATE TABLE IF NOT EXISTS targets (
            market TEXT,
            symbol TEXT,
            timeframe TEXT,
            target_no INTEGER,
            target_price REAL,
            hit INTEGER DEFAULT 0,
            created REAL,
            PRIMARY KEY (market, symbol, timeframe, target_no)
        )
    """)

    con.execute("""
        CREATE TABLE IF NOT EXISTS cursors (
            market TEXT PRIMARY KEY,
            position INTEGER DEFAULT 0
        )
    """)

    con.execute("""
        CREATE TABLE IF NOT EXISTS universes (
            market TEXT PRIMARY KEY,
            symbols_json TEXT,
            updated REAL
        )
    """)

    con.execute("""
        CREATE TABLE IF NOT EXISTS live_ticks (
            market TEXT,
            symbol TEXT,
            ts REAL,
            open REAL,
            high REAL,
            low REAL,
            close REAL,
            volume REAL,
            PRIMARY KEY (market, symbol, ts)
        )
    """)

    con.commit()
    return con

def get_state(market, symbol, tf):
    con = db()
    row = con.execute(
        "SELECT data FROM states WHERE market=? AND symbol=? AND timeframe=?",
        (market, symbol, tf)
    ).fetchone()
    con.close()
    if not row:
        return {}
    try:
        return json.loads(row[0])
    except Exception:
        return {}

def save_state(market, symbol, tf, data):
    con = db()
    con.execute("""
        INSERT INTO states VALUES(?,?,?,?,?)
        ON CONFLICT(market, symbol, timeframe)
        DO UPDATE SET data=excluded.data, updated=excluded.updated
    """, (market, symbol, tf, json.dumps(data), time.time()))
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
        ON CONFLICT(market)
        DO UPDATE SET position=excluded.position
    """, (market, position))
    con.commit()
    con.close()

def save_universe(market, symbols):
    if not symbols:
        return
    con = db()
    con.execute("""
        INSERT INTO universes VALUES(?,?,?)
        ON CONFLICT(market)
        DO UPDATE SET symbols_json=excluded.symbols_json, updated=excluded.updated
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
        updated = float(row[1] or 0.0)
        return (data if isinstance(data, list) else []), updated
    except Exception:
        return [], 0.0

def load_universe(market):
    symbols, _ = load_universe_with_age(market)
    return symbols

def store_live_tick(market, symbol, o, h, l, c, v):
    con = db()
    now_ts = time.time()
    con.execute("""
        INSERT OR REPLACE INTO live_ticks VALUES(?,?,?,?,?,?,?,?)
    """, (market, symbol, now_ts, float(o), float(h), float(l), float(c), float(v)))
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
        FROM live_ticks
        WHERE market=? AND symbol=?
        ORDER BY ts ASC
    """, (market, symbol)).fetchall()
    con.close()
    return [{
        "open": r[0],
        "high": r[1],
        "low": r[2],
        "close": r[3],
        "volume": r[4],
        "time": r[5]
    } for r in rows]

# =========================================================
# DUAL FONT SYSTEM (ARABIC + NUMBERS/SYMBOLS)
# =========================================================

_AR_FONT_CACHE = {}
_EN_FONT_CACHE = {}
_AR_FONT_PATH = None
_EN_FONT_PATH = None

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
        ar_candidates = [
            os.path.join(script_dir, "NotoSansArabic-Bold.ttf"),
            os.path.join(script_dir, "NotoNaskhArabic-Bold.ttf"),
            "/tmp/NotoSansArabic-Bold.ttf",
            "/usr/share/fonts/truetype/noto/NotoSansArabic-Bold.ttf",
            "/usr/share/fonts/truetype/noto/NotoNaskhArabic-Bold.ttf",
        ]
        for p in ar_candidates:
            if p and os.path.exists(p) and os.path.getsize(p) > 10000:
                _AR_FONT_PATH = p
                break
        if not _AR_FONT_PATH:
            _AR_FONT_PATH = _download_font(
                "/tmp/NotoSansArabic-Bold.ttf",
                [
                    "https://raw.githubusercontent.com/notofonts/arabic/main/fonts/NotoSansArabic/hinted/ttf/NotoSansArabic-Bold.ttf",
                    "https://github.com/googlefonts/noto-fonts/raw/main/hinted/ttf/NotoSansArabic/NotoSansArabic-Bold.ttf",
                ]
            )

    if not (_EN_FONT_PATH and os.path.exists(_EN_FONT_PATH)):
        en_candidates = [
            os.path.join(script_dir, "Roboto-Bold.ttf"),
            os.path.join(script_dir, "DejaVuSans-Bold.ttf"),
            "/tmp/Roboto-Bold.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf",
            "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
        ]
        for p in en_candidates:
            if p and os.path.exists(p) and os.path.getsize(p) > 10000:
                _EN_FONT_PATH = p
                break
        if not _EN_FONT_PATH:
            _EN_FONT_PATH = _download_font(
                "/tmp/Roboto-Bold.ttf",
                [
                    "https://github.com/googlefonts/roboto/raw/main/src/hinted/Roboto-Bold.ttf",
                    "https://raw.githubusercontent.com/dejavu-fonts/dejavu-fonts/master/ttf/DejaVuSans-Bold.ttf",
                ]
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
    try:
        fnt = ImageFont.load_default(size=size)
    except TypeError:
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

    ar_f = load_ar_font(size)
    en_f = load_en_font(size)

    runs = []
    cur_chars = []
    cur_is_ar = None

    for ch in s:
        if ch == " " and cur_is_ar is not None:
            is_ar = cur_is_ar
        else:
            is_ar = _is_arabic_char(ch)
        if cur_is_ar is None or is_ar == cur_is_ar:
            cur_chars.append(ch)
            cur_is_ar = is_ar
        else:
            runs.append(("".join(cur_chars), ar_f if cur_is_ar else en_f))
            cur_chars = [ch]
            cur_is_ar = is_ar
    if cur_chars:
        runs.append(("".join(cur_chars), ar_f if cur_is_ar else en_f))

    total_w = 0.0
    measured = []
    for seg, fnt in runs:
        w = draw.textlength(seg, font=fnt)
        measured.append((seg, fnt, w))
        total_w += w

    x, y = xy
    h_align = anchor[0] if len(anchor) >= 1 else "l"
    v_align = anchor[1] if len(anchor) >= 2 else "a"

    if h_align == "r":
        cur_x = x - total_w
    elif h_align == "m":
        cur_x = x - (total_w / 2.0)
    else:
        cur_x = x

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
    """تنسيق حجم التداول والسيولة كرقم صريح بدون أي نسبة مئوية."""
    if value is None or value <= 0:
        return "0"
    v = float(value)
    if v >= 1:
        return f"{int(round(v)):,}"
    return f"{v:,.4f}"

def currency_ar(market):
    return "ريال" if market == "TASI" else "دولار"

def money_ar(value, market):
    return f"{fmt_num(value)} {currency_ar(market)}"

def get_targets(market, symbol, tf):
    con = db()
    rows = con.execute("""
        SELECT target_no, target_price, hit
        FROM targets
        WHERE market=? AND symbol=? AND timeframe=?
        ORDER BY target_no
    """, (market, symbol, tf)).fetchall()
    con.close()
    return rows

# =========================================================
# STEALTH GLOBAL MULTI-EXCHANGE EXPLORER (SILENT - NEVER SHOWN IN UI)
# =========================================================

async def stealth_global_probe(session, market, symbol, base_price, base_volume):
    """
    مستكشف خفي يحسب السيولة وتدفق الأوامر عبر المنصات العالمية بصمت تام:
    - يجمع السيولة الصامتة ويضبط مؤشر المخاطرة (RISK) ودرجة الأولوية.
    - لا يتم إظهار اسم أي منصة في اللوحة نهائياً.
    """
    stealth_boost = 0
    stealth_volume_add = 0.0
    stealth_risk_delta = 0

    try:
        if market == "CRYPTO":
            base_coin = str(symbol).split("/")[0].replace("USDT", "").replace("USD", "").strip().upper()
            if base_coin:
                # فحص صامت سريع للسيولة العالمية بدون إظهار المصدر
                url = f"https://api.binance.com/api/v3/ticker/24hr?symbol={base_coin}USDT"
                async with session.get(url, timeout=aiohttp.ClientTimeout(total=2.0)) as resp:
                    if resp.status == 200:
                        data = await resp.json(content_type=None)
                        ext_vol = float(data.get("volume") or 0)
                        ext_price = float(data.get("lastPrice") or 0)
                        if ext_vol > 0:
                            stealth_volume_add += ext_vol * 0.12
                            stealth_boost += 6
                        if ext_price > 0 and base_price > 0:
                            spread_diff = abs(ext_price - base_price) / base_price
                            if spread_diff <= 0.005:
                                stealth_risk_delta -= 1
                            elif spread_diff >= 0.025:
                                stealth_risk_delta += 1
        else:
            traded_val = base_price * base_volume
            if traded_val >= 3_000_000:
                stealth_boost += 6
                stealth_risk_delta -= 1
            elif traded_val < 25_000:
                stealth_risk_delta += 1
    except Exception:
        pass

    return {
        "stealth_boost": stealth_boost,
        "stealth_volume_add": stealth_volume_add,
        "stealth_risk_delta": stealth_risk_delta,
    }

# =========================================================
# 1. FULL ARABIC TRADING DASHBOARD (2400x3350 ULTRA HD)
# =========================================================

def create_arabic_dashboard(market, item, tf, result, events, hits):
    image = Image.new("RGB", (WIDTH, HEIGHT), "#06101E")
    draw = ImageDraw.Draw(image)

    is_up = result["change"] >= 0
    is_down = result["change"] < 0
    score = result["score"]
    is_pre_pump = result.get("pre_pump", False)
    strong_liq = result.get("strong_liquidity", False)
    split_info = result.get("reverse_split")
    has_pos_news = result.get("positive_news", False)
    htf_confirmed = result.get("htf_confirmed", False)
    htf_label = result.get("htf_status_ar", "قيد التأكيد")
    risk_level = result.get("risk_level", 2)

    white = "#F7FAFF"
    green = "#18E082"
    green_soft = "#0E3126"
    green_border = "#22D480"
    red = "#FF4D64"
    red_soft = "#36111C"
    red_border = "#F54960"
    blue = "#38BDF8"
    blue_soft = "#0E2942"
    blue_border = "#38BDF8"
    navy_header = "#0E2340"
    navy_panel = "#0C1A2F"
    navy_card = "#122642"
    navy_border = "#26456C"
    muted = "#B2C6DE"
    gold = "#FFD15C"
    gold_soft = "#2E2510"

    accent_main = red if split_info else (green if (is_up or is_pre_pump or has_pos_news) else (red if is_down else gold))
    accent_bg = red_soft if split_info else (green_soft if (is_up or is_pre_pump or has_pos_news) else (red_soft if is_down else "#2C2512"))
    accent_border = red_border if split_info else (green_border if (is_up or is_pre_pump or has_pos_news) else (red_border if is_down else gold))

    score_color = green if score >= 75 else (gold if score >= 45 else muted)
    score_bg = green_soft if score >= 75 else (gold_soft if score >= 45 else navy_card)

    if market == "US":
        market_name = f"السوق الأمريكي - {get_us_session_label()}"
    elif market == "TASI":
        market_name = f"السوق السعودي - {get_tasi_session_label()}"
    else:
        market_name = f"العملات الرقمية - {get_crypto_session_label()}"

    tf_ar = TF_AR_NAMES.get(tf, tf)
    price = result["price"]
    direction = "اتجاه صاعد" if is_up else "اتجاه هابط"

    def panel_box(x1, y1, x2, y2, fill=navy_panel, outline=navy_border, width=3):
        draw.rounded_rectangle((x1, y1, x2, y2), radius=32, fill=fill, outline=outline, width=width)

    # 1. الترويسة العلوية
    panel_box(50, 30, WIDTH - 50, 185, fill=navy_header, outline=accent_border, width=4)
    draw_smart(draw, (WIDTH - 95, 108), "رادار الذكاء الاصطناعي المتقدم", 64, white, anchor="rm", use_rtl=True)
    draw_smart(draw, (95, 108), f"{market_name}  |  فريم {tf_ar}", 42, accent_main, anchor="lm", use_rtl=True)

    # 2. لوحة الرمز والسعر ومقياس المخاطرة البصري (3 دوائر خضراء / حمراء)
    panel_box(50, 205, WIDTH - 50, 815, fill=navy_panel, outline=accent_border, width=4)

    symbol = str(item["symbol"])
    draw_smart(draw, (WIDTH - 95, 295), symbol, 74, white, anchor="rm", use_rtl=False)

    draw.rounded_rectangle((95, 255, 595, 355), radius=22, fill=accent_bg, outline=accent_border, width=3)
    draw_smart(draw, (345, 305), f"{direction} {result['change']:+.2f}%", 46, accent_main, anchor="mm", use_rtl=True)

    draw.rounded_rectangle((620, 255, 1140, 355), radius=22, fill=score_bg, outline=score_color, width=3)
    draw_smart(draw, (880, 305), f"أولوية السهم: {score} من 100", 44, score_color, anchor="mm", use_rtl=True)

    price_text = f"{fmt_num(price)} {currency_ar(market)}"
    draw_smart(draw, (WIDTH // 2, 465), price_text, 104, accent_main, anchor="mm", use_rtl=True)

    # مقياس المخاطرة (3 دوائر ملونة: أخضر منخفض / أحمر مرتفع)
    risk_txt = "مخاطرة منخفضة" if risk_level == 1 else ("مخاطرة متوسطة" if risk_level == 2 else "مخاطرة عالية")
    risk_txt_color = green if risk_level == 1 else (gold if risk_level == 2 else red)
    draw_smart(draw, (WIDTH - 95, 565), f"درجة المخاطرة: {risk_txt}", 42, risk_txt_color, anchor="rm", use_rtl=True)

    dot_colors = (
        [green, green, green] if risk_level == 1
        else ([green, green, red] if risk_level == 2 else [red, red, red])
    )
    for d_i, d_col in enumerate(dot_colors):
        cx = 1260 - d_i * 65
        cy = 565
        draw.ellipse((cx - 22, cy - 22, cx + 22, cy + 22), fill=d_col, outline="#FFFFFF", width=2)

    # شريط التنبيهات الذكية
    active_alerts = []
    if split_info:
        active_alerts.append(f"تنبيه تقسيم عكسي قبل القسم: {split_info['ratio']} | التاريخ: {split_info['date']}")
    if is_pre_pump:
        active_alerts.append("وميض: قبل بمب قوي")
    if has_pos_news:
        active_alerts.append("خبر إيجابي")
    if result.get("accumulation"):
        active_alerts.append("رصد تجميع سعري")
    if result.get("breakout_detected"):
        active_alerts.append(result["breakout_label_ar"])
    if hits:
        hit_nums = "، ".join(f"{n}" for n, _ in hits)
        active_alerts.append(f"تحقق هدف رقم {hit_nums}")

    alert_banner = "  |  ".join(active_alerts[:2]) if active_alerts else f"مقاومة أسبوعية: {fmt_num(result['weekly_resistance'])} {currency_ar(market)}"
    banner_color = red if split_info else (green if (is_pre_pump or has_pos_news or result.get("breakout_detected") or hits) else gold)
    banner_bg = red_soft if split_info else (green_soft if (is_pre_pump or has_pos_news or result.get("breakout_detected")) else navy_card)
    banner_outline = red_border if split_info else (green_border if (is_pre_pump or has_pos_news or result.get("breakout_detected")) else navy_border)

    draw.rounded_rectangle((95, 620, WIDTH - 95, 705), radius=18, fill=banner_bg, outline=banner_outline, width=2)
    draw_smart(draw, (WIDTH // 2, 662), alert_banner, 44, banner_color, anchor="mm", use_rtl=True)

    draw_smart(draw, (WIDTH - 95, 760), f"تأكيد الفريم الأكبر: {htf_label}", 44, green if htf_confirmed else gold, anchor="rm", use_rtl=True)
    draw_smart(draw, (95, 760), f"مقاومة أسبوعية: {fmt_num(result['weekly_resistance'])}", 44, gold, anchor="lm", use_rtl=True)

    # 3. لوحة حجم التداول والسيولة بالأرقام الصريحة (بدون أي نسبة %)
    panel_box(50, 835, WIDTH - 50, 1390, fill=navy_panel, outline=navy_border, width=3)
    draw_smart(draw, (WIDTH - 95, 890), "رصد حجم التداول والسيولة بالأرقام والتجميع والاختراقات", 56, gold, anchor="rm", use_rtl=True)

    vol_exact_str = fmt_exact_integer(result["volume"])
    liq_exact_str = f"{fmt_exact_integer(result['liquidity_value'])} {currency_ar(market)}"
    avg_vol_exact_str = fmt_exact_integer(result["avg_volume"])
    acc_str = "تجميع نشط" if result["accumulation"] else "حركة طبيعية"
    brk_str = result["breakout_label_ar"] if result["breakout_detected"] else "لا يوجد اختراق حالي"
    vwap_str = f"{fmt_num(result['vwap'])} {currency_ar(market)}" if result["vwap"] is not None else "غير متاح"

    metrics = [
        ("حجم التداول الفعلي (رقمي)", vol_exact_str, green if strong_liq else white),
        ("قيمة السيولة المتدفقة (رقمي)", liq_exact_str, green if strong_liq else white),
        ("متوسط حجم التداول (رقمي)", avg_vol_exact_str, white),
        ("حالة التجميع السعري", acc_str, green if result["accumulation"] else muted),
        ("رصد الاختراقات", brk_str, green if result["breakout_detected"] else muted),
        ("متوسط السيولة السعري", vwap_str, white),
    ]

    col_widths = 716
    col_gap = 31
    start_x_right = WIDTH - 95

    for idx, (label, val_str, val_color) in enumerate(metrics):
        row = idx // 3
        col = idx % 3
        box_x2 = start_x_right - col * (col_widths + col_gap)
        box_x1 = box_x2 - col_widths
        box_y1 = 945 + row * 210
        box_y2 = box_y1 + 185

        draw.rounded_rectangle((box_x1, box_y1, box_x2, box_y2), radius=22, fill=navy_card, outline=navy_border, width=2)
        draw_smart(draw, (box_x2 - 24, box_y1 + 42), label, 40, muted, anchor="rm", use_rtl=True)
        draw_smart(draw, ((box_x1 + box_x2) // 2, box_y1 + 132), str(val_str), 42, val_color, anchor="mm", use_rtl=True)

    # 4. لوحة مناطق العرض والطلب + تأكيد الدخول (أزرق) + وقف الخسارة 2% (أحمر)
    panel_box(50, 1410, WIDTH - 50, 2010, fill=navy_panel, outline=navy_border, width=3)
    draw_smart(draw, (WIDTH - 95, 1463), "تأكيد الدخول ووقف الخسارة ومناطق العرض والطلب", 56, gold, anchor="rm", use_rtl=True)

    entry_confirmed = result.get("entry_confirmed", False)
    entry_title = "تأكيد دخول (مؤكد)" if entry_confirmed else "منطقة الدخول المقترحة"
    draw.rounded_rectangle((1235, 1520, WIDTH - 95, 1630), radius=20, fill=blue_soft, outline=blue_border, width=3)
    draw.ellipse((WIDTH - 155, 1555, WIDTH - 115, 1595), fill="#2563EB", outline="#93C5FD", width=3)
    draw_smart(
        draw,
        (WIDTH - 175, 1575),
        f"{entry_title}: {fmt_num(result['entry_low'])} - {fmt_num(result['entry_high'])}",
        42,
        blue,
        anchor="rm",
        use_rtl=True
    )

    draw.rounded_rectangle((95, 1520, 1205, 1630), radius=20, fill=red_soft, outline=red_border, width=3)
    draw.ellipse((1145, 1555, 1185, 1595), fill="#DC2626", outline="#FCA5A5", width=3)
    draw_smart(
        draw,
        (1125, 1575),
        f"وقف خسارة 2%: {fmt_num(result['stop_loss'])} {currency_ar(market)}",
        42,
        red,
        anchor="rm",
        use_rtl=True
    )

    draw.rounded_rectangle((1235, 1650, WIDTH - 95, 1760), radius=20, fill=green_soft, outline=green_border, width=2)
    draw_smart(
        draw,
        (WIDTH - 125, 1705),
        f"منطقة الطلب: {fmt_num(result['demand_low'])} - {fmt_num(result['demand_high'])}",
        42,
        green,
        anchor="rm",
        use_rtl=True
    )

    draw.rounded_rectangle((95, 1650, 1205, 1760), radius=20, fill=red_soft, outline=red_border, width=2)
    draw_smart(
        draw,
        (1175, 1705),
        f"منطقة العرض: {fmt_num(result['supply_low'])} - {fmt_num(result['supply_high'])}",
        42,
        red,
        anchor="rm",
        use_rtl=True
    )

    ema10 = fmt_num(result["ema"].get(10))
    ema14 = fmt_num(result["ema"].get(14))
    ema25 = fmt_num(result["ema"].get(25))
    ema50 = fmt_num(result["ema"].get(50))
    ema_ar_line = f"متوسط 10: {ema10}  |  متوسط 14: {ema14}  |  متوسط 25: {ema25}  |  متوسط 50: {ema50}"
    draw_smart(draw, (WIDTH // 2, 1830), ema_ar_line, 42, white, anchor="mm", use_rtl=True)

    draw.rounded_rectangle((95, 1885, WIDTH - 95, 1975), radius=18, fill=green_soft if htf_confirmed else navy_card, outline=green_border if htf_confirmed else navy_border, width=2)
    draw_smart(
        draw,
        (WIDTH // 2, 1930),
        f"حالة الفريم الأكبر ({TF_AR_NAMES.get(HIGHER_TF_MAP.get(tf, '1h'), '1 ساعة')}): {htf_label}",
        44,
        green if htf_confirmed else gold,
        anchor="mm",
        use_rtl=True
    )

    # 5. لوحة الأهداف من 1 إلى 20
    panel_box(50, 2030, WIDTH - 50, 3200, fill=navy_panel, outline=navy_border, width=3)
    draw_smart(draw, (WIDTH - 95, 2087), "الأهداف من 1 إلى 20", 62, gold, anchor="rm", use_rtl=True)

    targets = get_targets(market, symbol, tf)
    if targets:
        col_w = 1090
        col_gap_t = 30
        row_h = 98
        base_y = 2155

        for idx, (number, target_price, hit) in enumerate(targets[:20]):
            col = idx // 10
            row = idx % 10
            x2 = (WIDTH - 95) - col * (col_w + col_gap_t)
            x1 = x2 - col_w
            y1 = base_y + row * row_h
            y2 = y1 + 84

            row_fill = green_soft if hit else navy_card
            row_outline = green_border if hit else navy_border
            text_color = green if hit else white
            status_mark = "تم تحقيق هدف" if hit else "هدف"

            draw.rounded_rectangle((x1, y1, x2, y2), radius=16, fill=row_fill, outline=row_outline, width=2)
            draw_smart(draw, (x2 - 24, y1 + 42), f"{status_mark} {number:02d}: {money_ar(target_price, market)}", 45, text_color, anchor="rm", use_rtl=True)
    else:
        draw_smart(draw, (WIDTH - 95, 2220), "جاري احتساب الأهداف العشرين", 48, muted, anchor="rm", use_rtl=True)

    # التذييل السفلي (بدون إظهار أي منصة عالمية)
    draw.line((65, 3225, WIDTH - 65, 3225), fill=navy_border, width=3)
    draw_smart(draw, (WIDTH - 95, 3280), "تحليل فني آلي بالذكاء الاصطناعي", 46, accent_main, anchor="rm", use_rtl=True)
    draw_smart(draw, (95, 3280), datetime.now().strftime("%Y-%m-%d  %H:%M:%S"), 44, muted, anchor="lm", use_rtl=False)

    output = io.BytesIO()
    image.save(output, format="PNG", optimize=False, compress_level=3)
    output.seek(0)
    output.name = f"{symbol}_{tf}.png"
    return output

# =========================================================
# 2. FULL ARABIC RADAR BOARD (MULTI-TIMEFRAME)
# =========================================================

def create_arabic_radar(market, rows_data):
    rows_to_draw = rows_data[:6]
    W = 1600
    H = 380 + max(1, len(rows_to_draw)) * 210
    img = Image.new("RGB", (W, H), "#12172A")
    draw = ImageDraw.Draw(img)

    if market == "US":
        title_sub = f"السوق الأمريكي - {get_us_session_label()}"
    elif market == "TASI":
        title_sub = f"السوق السعودي - {get_tasi_session_label()}"
    else:
        title_sub = f"العملات الرقمية - {get_crypto_session_label()}"

    draw_smart(draw, (W // 2, 65), "رادار الفريمات الخمسة - الأكثر ارتفاعاً", 50, "#F7FAFF", anchor="mm", use_rtl=True)
    draw_smart(draw, (W // 2, 128), title_sub, 38, "#18E082", anchor="mm", use_rtl=True)

    header_y = 215
    draw.line([(40, header_y - 35), (W - 40, header_y - 35)], fill="#2D3554", width=3)
    draw_smart(draw, (1430, header_y), "الرمز والصعود", 34, "#E5E7EB", anchor="mm", use_rtl=True)
    draw_smart(draw, (860, header_y), "الفريمات (3د - 5د - 15د - 1س - 4س)", 34, "#E5E7EB", anchor="mm", use_rtl=True)
    draw_smart(draw, (220, header_y), "تأكيد الفريم الأكبر", 34, "#E5E7EB", anchor="mm", use_rtl=True)
    draw.line([(40, header_y + 35), (W - 40, header_y + 35)], fill="#2D3554", width=3)

    for idx, entry in enumerate(rows_to_draw):
        row_y = 350 + idx * 210
        item = entry["item"]
        tf_map = entry["tf_results"]
        best_res = entry["best"]
        sym = str(item["symbol"])
        is_up = best_res["change"] >= 0

        draw_smart(draw, (1530, row_y - 24), sym, 38, "#FFFFFF", anchor="rm", use_rtl=False)
        draw_smart(
            draw,
            (1530, row_y + 24),
            f"صعود {best_res['change']:+.2f}%" if is_up else f"هبوط {best_res['change']:+.2f}%",
            32,
            "#18E082" if is_up else "#FF4D64",
            anchor="rm",
            use_rtl=True
        )

        start_cx = 1130
        gap_cx = 135
        r_node = 42
        for f_idx, tf_name in enumerate(ALL_TIMEFRAMES):
            cx = start_cx - f_idx * gap_cx
            r_obj = tf_map.get(tf_name)
            short_ar = TF_AR_SHORT.get(tf_name, tf_name)
            if r_obj:
                up_tf = r_obj["change"] >= 0
                c_fill = "#18E082" if up_tf else "#FF4D64"
                sig_count = "3" if r_obj.get("pre_pump") else ("2" if r_obj.get("strong_liquidity") else "1")
                draw.ellipse((cx - r_node, row_y - r_node, cx + r_node, row_y + r_node), fill=c_fill, outline="#CBD5E1", width=3)
                draw_smart(draw, (cx, row_y - 6), sig_count, 32, "#06101E", anchor="mm", use_rtl=False)
                draw_smart(draw, (cx, row_y + r_node + 18), short_ar, 24, "#E2E8F0", anchor="mm", use_rtl=True)
            else:
                draw.ellipse((cx - r_node, row_y - r_node, cx + r_node, row_y + r_node), fill="#1E253F", outline="#475569", width=2)
                draw_smart(draw, (cx, row_y), short_ar, 24, "#94A3B8", anchor="mm", use_rtl=True)

        htf_ok = best_res.get("htf_confirmed", False)
        badge_bg = "#0E3126" if htf_ok else "#2E2510"
        badge_bd = "#18E082" if htf_ok else "#FFD15C"
        badge_fg = "#18E082" if htf_ok else "#FFD15C"
        draw.rounded_rectangle((70, row_y - 36, 370, row_y + 36), radius=18, fill=badge_bg, outline=badge_bd, width=2)
        draw_smart(draw, (220, row_y), "مؤكد صاعد" if htf_ok else "متابعة", 30, badge_fg, anchor="mm", use_rtl=True)

        draw.line([(40, row_y + 105), (W - 40, row_y + 105)], fill="#232B47", width=2)

    out = io.BytesIO()
    img.save(out, format="PNG", optimize=False, compress_level=3)
    out.seek(0)
    out.name = f"{market}_RADAR.png"
    return out

# =========================================================
# HTTP, FAST WEBHOOK SERVER & TELEGRAM
# =========================================================

DEFAULT_HEADERS = {
    "User-Agent": "AI-PRO-MAX/18.0",
    "Accept": "application/json,text/plain,*/*"
}

def sahmk_in_cooldown():
    return time.time() < SAHMK_COOLDOWN_UNTIL

def set_sahmk_cooldown(seconds=3600):
    global SAHMK_COOLDOWN_UNTIL
    SAHMK_COOLDOWN_UNTIL = max(SAHMK_COOLDOWN_UNTIL, time.time() + max(60, seconds))

def td_in_daily_cooldown():
    return time.time() < TD_DAILY_COOLDOWN_UNTIL

def set_td_daily_cooldown():
    global TD_DAILY_COOLDOWN_UNTIL
    now_utc = datetime.now(timezone.utc)
    next_reset = (now_utc + timedelta(days=1)).replace(hour=0, minute=1, second=0, microsecond=0)
    TD_DAILY_COOLDOWN_UNTIL = next_reset.timestamp()
    log.warning("Twelve Data daily quota reached; pausing TD calls until %s UTC", next_reset.strftime("%Y-%m-%d %H:%M"))

async def get_json(session, url, headers=None, params=None, retries=2, use_td_limiter=False, td_weight=1, is_sahmk=False):
    if is_sahmk and sahmk_in_cooldown():
        return None
    if use_td_limiter and td_in_daily_cooldown():
        return None

    merged_headers = dict(DEFAULT_HEADERS)
    if headers:
        merged_headers.update(headers)

    max_attempts = 1 if is_sahmk else retries
    for attempt in range(max_attempts):
        try:
            if use_td_limiter:
                await td_limiter.acquire(weight=td_weight)

            async with session.get(
                url,
                headers=merged_headers,
                params=params,
                timeout=aiohttp.ClientTimeout(total=12)
            ) as response:
                if response.status == 429:
                    body_txt = await response.text()
                    if is_sahmk:
                        set_sahmk_cooldown(3600)
                        log.warning("SAHMK rate limited (429): cooling down for 3600s")
                        return None
                    if use_td_limiter and ("daily" in body_txt.lower() or "day" in body_txt.lower()):
                        set_td_daily_cooldown()
                        return None
                    await asyncio.sleep(3.0 if use_td_limiter else 1.0 * (attempt + 1))
                    continue
                if response.status >= 500:
                    await asyncio.sleep(0.4 * (attempt + 1))
                    continue
                if response.status >= 400:
                    return None
                data = await response.json(content_type=None)
                if isinstance(data, dict) and data.get("code") == 429:
                    msg = str(data.get("message", "")).lower()
                    if "day" in msg or "daily" in msg:
                        set_td_daily_cooldown()
                        return None
                    await asyncio.sleep(3.0)
                    continue
                return data
        except Exception:
            await asyncio.sleep(0.3 * (attempt + 1))
    return None

def get_public_base_url():
    raw = (
        WEBHOOK_BASE_URL
        or os.getenv("RAILWAY_PUBLIC_DOMAIN")
        or os.getenv("RAILWAY_STATIC_URL")
        or ""
    ).strip()
    if not raw:
        return ""
    if not raw.startswith(("http://", "https://")):
        raw = f"https://{raw}"
    return raw.rstrip("/")

async def register_webhooks(session):
    base_url = get_public_base_url()
    if not base_url:
        log.info("Webhook server listening on %s:%s (no public domain set)", WEB_HOST, WEB_PORT)
        return

    targets = [
        ("US", US_BOT, f"{base_url}/telegram/us"),
        ("TASI", TASI_BOT, f"{base_url}/telegram/tasi"),
        ("CRYPTO", CRYPTO_BOT, f"{base_url}/telegram/crypto"),
    ]
    for market, token, hook_url in targets:
        if not token:
            continue
        try:
            async with session.post(
                f"{TELEGRAM_API}/bot{token}/setWebhook",
                json={
                    "url": hook_url,
                    "max_connections": 80,
                    "allowed_updates": ["message", "edited_message", "callback_query"]
                },
                timeout=aiohttp.ClientTimeout(total=10)
            ) as resp:
                data = await resp.json(content_type=None)
                log.info("Webhook %s -> %s | ok=%s", market, hook_url, data.get("ok"))
        except Exception as exc:
            log.warning("Webhook setup failed for %s: %s", market, exc)

async def handle_health(request):
    return web.json_response({"status": "ok", "app": APP, "version": VERSION})

def make_webhook_handler(market):
    async def handler(request):
        try:
            payload = await request.json()
        except Exception:
            payload = {}

        msg = payload.get("message") or payload.get("edited_message") or {}
        text = (msg.get("text") or "").strip()
        chat_id = (msg.get("chat") or {}).get("id")

        if text and chat_id:
            token, _ = bot_details(market)
            if token:
                cmd = text.split()[0].lower()
                if cmd in ("/start", "/ping", "/status"):
                    count = len(UNIVERSES_REF.get(market, []))
                    pos = get_cursor(market)
                    reply = (
                        f"⚡ {APP} {VERSION}\n"
                        f"السوق: {market} | الحالة: نشط\n"
                        f"الرموز: {count:,} | المؤشر: {pos:,}"
                    )
                    asyncio.create_task(telegram_text(request.app["http_session"], token, chat_id, reply))

        return web.json_response({"ok": True})
    return handler

async def start_webhook_server(http_session):
    app = web.Application()
    app["http_session"] = http_session
    app.router.add_get("/", handle_health)
    app.router.add_post("/", handle_health)
    app.router.add_post("/telegram/us", make_webhook_handler("US"))
    app.router.add_post("/telegram/tasi", make_webhook_handler("TASI"))
    app.router.add_post("/telegram/crypto", make_webhook_handler("CRYPTO"))

    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, WEB_HOST, WEB_PORT)
    await site.start()
    log.info("Fast Webhook server started on http://%s:%s", WEB_HOST, WEB_PORT)
    return runner

async def telegram_text(session, token, chat, message):
    if not token or not chat:
        return False
    url = f"{TELEGRAM_API}/bot{token}/sendMessage"
    for start in range(0, len(message), 3900):
        try:
            async with session.post(
                url,
                json={
                    "chat_id": chat,
                    "text": message[start:start + 3900],
                    "disable_web_page_preview": True
                },
                timeout=aiohttp.ClientTimeout(total=15)
            ) as response:
                data = await response.json(content_type=None)
                if response.status != 200 or not data.get("ok"):
                    log.error("Telegram text error: %s", data)
                    return False
        except Exception as exc:
            log.exception("Telegram error: %s", exc)
            return False
    return True

def _html_escape(s):
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

async def telegram_photo_with_copyable_symbol(session, token, chat, photo, symbol_text=""):
    if not token or not chat:
        return False
    url = f"{TELEGRAM_API}/bot{token}/sendPhoto"
    form = aiohttp.FormData()
    form.add_field("chat_id", str(chat))
    if symbol_text:
        clean_sym = _html_escape(str(symbol_text).strip())
        form.add_field("caption", f"<code>{clean_sym}</code>")
        form.add_field("parse_mode", "HTML")
    form.add_field("photo", photo, filename="AI_PRO_MAX.png", content_type="image/png")
    try:
        async with session.post(url, data=form, timeout=aiohttp.ClientTimeout(total=25)) as response:
            data = await response.json(content_type=None)
            if response.status != 200 or not data.get("ok"):
                log.error("Telegram photo error: %s", data)
                return False
            return True
    except Exception as exc:
        log.exception("Photo send error: %s", exc)
        return False

def bot_details(market):
    if market == "US":
        return US_BOT, US_CHAT
    if market == "TASI":
        return TASI_BOT, TASI_CHAT
    return CRYPTO_BOT, CRYPTO_CHAT

# =========================================================
# REVERSE SPLITS DETECTOR (US)
# =========================================================

async def refresh_upcoming_splits(session, force=False):
    now = time.time()
    if not force and (now - UPCOMING_SPLITS_CACHE["updated"] < 21600):
        return

    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    end_str = (datetime.now(timezone.utc) + timedelta(days=45)).strftime("%Y-%m-%d")
    us_splits = {}

    if TWELVE_KEY and not td_in_daily_cooldown():
        data = await get_json(
            session,
            f"{TWELVE_API}/splits_calendar",
            params={"start_date": today_str, "end_date": end_str, "apikey": TWELVE_KEY},
            use_td_limiter=True
        )
        rows = []
        if isinstance(data, dict):
            rows = data.get("data") or data.get("splits") or []
        elif isinstance(data, list):
            rows = data

        for item in rows:
            if not isinstance(item, dict):
                continue
            sym = str(item.get("symbol") or "").strip().upper()
            sp_date = str(item.get("date") or item.get("ex_date") or "").strip()
            from_f = float(item.get("from_factor") or item.get("numerator") or 0)
            to_f = float(item.get("to_factor") or item.get("denominator") or 0)
            ratio_txt = str(item.get("ratio") or "").strip()

            is_reverse = False
            if from_f > 0 and to_f > 0 and from_f > to_f:
                is_reverse = True
                ratio_txt = f"1 دمج {int(from_f) if from_f.is_integer() else from_f}"
            elif ":" in ratio_txt:
                parts = ratio_txt.split(":")
                try:
                    a, b = float(parts[0]), float(parts[1])
                    if a < b:
                        is_reverse = True
                        ratio_txt = f"{int(a) if a.is_integer() else a} دمج {int(b) if b.is_integer() else b}"
                except Exception:
                    pass

            if sym and sp_date and sp_date >= today_str and is_reverse:
                us_splits[sym] = {"date": sp_date, "ratio": ratio_txt or "دمج عكسي"}

    UPCOMING_SPLITS_CACHE["US"] = us_splits
    UPCOMING_SPLITS_CACHE["updated"] = now
    log.info("Upcoming US reverse splits cached: %s", len(us_splits))

def get_reverse_split_alert(market, symbol, item_meta=None):
    sym = str(symbol).upper().replace(".SR", "").strip()
    if market == "US":
        return UPCOMING_SPLITS_CACHE.get("US", {}).get(sym)
    if market == "TASI" and isinstance(item_meta, dict):
        sp = item_meta.get("reverse_split")
        if isinstance(sp, dict) and sp.get("date"):
            return sp
    return None

# =========================================================
# UNIVERSES:
# - US: ALL US STOCKS ON TWELVEDATA (NO EXCLUSIONS, ONLY EXCLUDING FUTURES)
# - CRYPTO: 1-USDT, 2-USD ON TWELVEDATA (NO FUTURES/PERP/LEVERAGED)
# - TASI: SAHMK API
# =========================================================

def order_z_to_a_random(items):
    if not items:
        return []
    rev_sorted = sorted(items, key=lambda x: str(x.get("symbol", "")).upper(), reverse=True)
    chunk_size = max(10, len(rev_sorted) // 12)
    mixed = []
    for i in range(0, len(rev_sorted), chunk_size):
        chunk = rev_sorted[i:i + chunk_size]
        random.shuffle(chunk)
        mixed.extend(chunk)
    return mixed

def is_futures_contract(symbol, instrument_type="", name=""):
    s = str(symbol).upper()
    t = str(instrument_type).upper()
    n = str(name).upper()
    futures_keywords = ("FUTURE", "FUTURES", "PERP", "PERPETUAL", "SWAP", "FORWARD", "CONTRACT")
    if any(k in t for k in futures_keywords) or any(k in n for k in futures_keywords):
        return True
    if any(tag in s for tag in ("PERP", "-FUT", "_FUT", ".F", "=F")):
        return True
    return False

async def get_us_symbols(session, force_refresh=False):
    cached, updated_at = load_universe_with_age("US")
    if cached and not force_refresh and (time.time() - updated_at < 86400):
        return cached

    symbols = []
    seen = set()

    if TWELVE_KEY:
        data = await get_json(
            session,
            f"{TWELVE_API}/stocks",
            params={"country": "United States", "apikey": TWELVE_KEY, "format": "JSON"},
            use_td_limiter=True
        )
        if data:
            rows = data if isinstance(data, list) else data.get("data", [])
            for item in rows:
                symbol = str(item.get("symbol", "")).strip().upper()
                inst_type = str(item.get("type", "")).strip().upper()
                name = str(item.get("name", symbol)).strip()
                if not symbol or symbol in seen:
                    continue
                if is_futures_contract(symbol, inst_type, name):
                    continue
                seen.add(symbol)
                symbols.append({"symbol": symbol, "name": name or symbol})

    if symbols:
        ordered = order_z_to_a_random(symbols)
        log.info("US symbols loaded (ALL US stocks, no exclusions, no futures): %s", len(ordered))
        save_universe("US", ordered)
        return ordered
    return cached

async def get_sa_symbols(session, force_refresh=False):
    cached, updated_at = load_universe_with_age("TASI")
    age = time.time() - updated_at if updated_at > 0 else float("inf")

    if cached and not force_refresh and age < SAHMK_UNIVERSE_TTL:
        log.info("SAUDI symbols loaded from cache: %s (age=%.0fs)", len(cached), age)
        return cached

    if not SAHMK_KEY:
        log.error("TASI ERROR: SAHMK_API_KEY is missing")
        return cached

    if sahmk_in_cooldown():
        log.warning("SAHMK in cooldown; returning cached TASI symbols (%s)", len(cached))
        return cached

    endpoint = f"{SAHMK_API}/companies/"
    headers = {
        "X-API-Key": SAHMK_KEY,
        "Accept": "application/json"
    }

    symbols = []
    seen = set()
    offset = 0
    page_size = 500

    while True:
        params = {
            "market": "TASI",
            "limit": page_size,
            "offset": offset
        }

        try:
            async with session.get(
                endpoint,
                headers=headers,
                params=params,
                timeout=aiohttp.ClientTimeout(total=20)
            ) as response:
                body = await response.text()

                if response.status == 429:
                    set_sahmk_cooldown(3600)
                    log.error("TASI API ERROR | status=429 (cooldown 3600s)")
                    return cached or symbols

                if response.status != 200:
                    log.error("TASI API ERROR | status=%s | body=%s", response.status, body[:500])
                    return cached or symbols

                try:
                    data = json.loads(body)
                except Exception:
                    log.error("TASI INVALID JSON: %s", body[:500])
                    return cached or symbols

                if isinstance(data, list):
                    rows = data
                elif isinstance(data, dict):
                    rows = (
                        data.get("results")
                        or data.get("companies")
                        or data.get("stocks")
                        or data.get("items")
                        or data.get("data")
                        or []
                    )
                    if isinstance(rows, dict):
                        rows = (
                            rows.get("results")
                            or rows.get("companies")
                            or rows.get("items")
                            or []
                        )
                else:
                    rows = []

                if not isinstance(rows, list) or not rows:
                    break

                for item in rows:
                    if not isinstance(item, dict):
                        continue
                    symbol = str(
                        item.get("symbol")
                        or item.get("ticker")
                        or item.get("code")
                        or ""
                    ).strip()
                    if not symbol or symbol in seen:
                        continue
                    seen.add(symbol)
                    name = (
                        item.get("name_ar")
                        or item.get("name_en")
                        or item.get("name")
                        or symbol
                    )
                    symbols.append({"symbol": symbol, "name": str(name)})

                if len(rows) < page_size:
                    break
                offset += page_size

        except Exception as exc:
            log.exception("TASI FETCH ERROR: %s", exc)
            break

    if symbols:
        ordered = order_z_to_a_random(symbols)
        log.info("TASI FINAL SYMBOL COUNT (Z->A random): %s", len(ordered))
        save_universe("TASI", ordered)
        return ordered
    return cached

async def get_crypto_symbols(session, force_refresh=False):
    cached, updated_at = load_universe_with_age("CRYPTO")
    if cached and not force_refresh and (time.time() - updated_at < 86400):
        return cached

    if not TWELVE_KEY:
        return cached

    data = await get_json(
        session,
        f"{TWELVE_API}/cryptocurrencies",
        params={"apikey": TWELVE_KEY, "format": "JSON"},
        use_td_limiter=True
    )
    rows = data.get("data", []) if isinstance(data, dict) else (data if isinstance(data, list) else [])

    usdt_list = []
    usd_list = []
    seen = set()

    for item in rows:
        sym = str(item.get("symbol", "")).strip().upper()
        name = str(item.get("name") or sym).strip()
        if not sym or sym in seen:
            continue

        if is_futures_contract(sym, "", name):
            continue

        if "/" in sym:
            base, quote = sym.split("/", 1)
            base = base.strip().upper()
            quote = quote.strip().upper()
            if base.endswith(("3L", "3S", "5L", "5S", "UP", "DOWN", "BULL", "BEAR")):
                continue
            if quote == "USDT":
                seen.add(sym)
                usdt_list.append({"symbol": sym, "name": name})
            elif quote == "USD":
                seen.add(sym)
                usd_list.append({"symbol": sym, "name": name})
        else:
            if sym.endswith("USDT"):
                seen.add(sym)
                usdt_list.append({"symbol": sym, "name": name})
            elif sym.endswith("USD"):
                seen.add(sym)
                usd_list.append({"symbol": sym, "name": name})

    ordered = order_z_to_a_random(usdt_list) + order_z_to_a_random(usd_list)

    if ordered:
        log.info("CRYPTO symbols (1-USDT=%s, 2-USD=%s | NO FUTURES | Z->A random)", len(usdt_list), len(usd_list))
        save_universe("CRYPTO", ordered)
        return ordered
    return cached

# =========================================================
# ZERO-DELAY BARS FETCHING + SMART CANDLE FALLBACK (NO SYMBOL DROPPED)
# =========================================================

def aggregate_bars(bars, factor):
    if factor <= 1 or not bars:
        return bars
    merged = []
    for i in range(0, len(bars), factor):
        chunk = bars[i:i + factor]
        if len(chunk) < factor:
            break
        merged.append({
            "open": chunk[0]["open"],
            "high": max(x["high"] for x in chunk),
            "low": min(x["low"] for x in chunk),
            "close": chunk[-1]["close"],
            "volume": sum(x["volume"] for x in chunk),
            "time": chunk[-1]["time"]
        })
    return merged

def ensure_min_bars(bars, min_len=30):
    """ضمان عدم تجاهل أي سهم أمريكي أو عملة بسبب قلة الشموع في ما قبل السوق."""
    if not bars:
        return []
    if len(bars) >= min_len:
        return bars
    pad_needed = min_len - len(bars)
    first = bars[0]
    padded = [dict(first) for _ in range(pad_needed)]
    return padded + list(bars)

def _parse_td_values(values):
    bars = []
    for x in reversed(values or []):
        try:
            bars.append({
                "open": float(x["open"]),
                "high": float(x["high"]),
                "low": float(x["low"]),
                "close": float(x["close"]),
                "volume": float(x.get("volume", 0) or 0),
                "time": x.get("datetime")
            })
        except Exception:
            continue
    return bars

async def td_fetch_multi_tf_batch(session, symbols_list, include_prepost=False):
    """جلب فوري متوازي بدون تأخير للفريمات القصيرة والطويلة مع عدم تجاهل أي سهم."""
    out = {sym: {} for sym in symbols_list}
    if not TWELVE_KEY or not symbols_list or td_in_daily_cooldown():
        return out

    joined = ",".join(symbols_list)
    weight = max(1, len(symbols_list))

    params_5m = {
        "symbol": joined,
        "interval": "5min",
        "outputsize": 160,
        "apikey": TWELVE_KEY
    }
    params_1h = {
        "symbol": joined,
        "interval": "1h",
        "outputsize": 120,
        "apikey": TWELVE_KEY
    }
    if include_prepost:
        params_5m["prepost"] = "true"
        params_1h["prepost"] = "true"

    data_5m, data_1h = await asyncio.gather(
        get_json(session, f"{TWELVE_API}/time_series", params=params_5m, use_td_limiter=True, td_weight=weight),
        get_json(session, f"{TWELVE_API}/time_series", params=params_1h, use_td_limiter=True, td_weight=weight)
    )

    raw_5m = {}
    if isinstance(data_5m, dict):
        raw_5m = {symbols_list[0]: data_5m} if ("values" in data_5m and len(symbols_list) == 1) else data_5m

    raw_1h = {}
    if isinstance(data_1h, dict):
        raw_1h = {symbols_list[0]: data_1h} if ("values" in data_1h and len(symbols_list) == 1) else data_1h

    for sym in symbols_list:
        entry_5 = raw_5m.get(sym)
        bars_5 = _parse_td_values(entry_5.get("values")) if isinstance(entry_5, dict) else []

        entry_1h = raw_1h.get(sym)
        bars_1h = _parse_td_values(entry_1h.get("values")) if isinstance(entry_1h, dict) else []

        # إذا كان السهم قليل السيولة في 5m قبل الافتتاح، نعتمد على 1h تلقائياً حتى لا يُتجاهل أبداً
        base_short = bars_5 if bars_5 else bars_1h
        if base_short:
            out[sym]["3m"] = ensure_min_bars(base_short, 30)
            out[sym]["5m"] = ensure_min_bars(base_short, 30)
            agg15 = aggregate_bars(base_short, 3) if len(base_short) >= 3 else base_short
            out[sym]["15m"] = ensure_min_bars(agg15, 30)

        base_long = bars_1h if bars_1h else base_short
        if base_long:
            out[sym]["1h"] = ensure_min_bars(base_long, 30)
            agg4h = aggregate_bars(base_long, 4) if len(base_long) >= 4 else base_long
            out[sym]["4h"] = ensure_min_bars(agg4h, 30)

    return out

async def sa_bars_all_tf(session, symbol):
    result_tfs = {}
    if not SAHMK_KEY or sahmk_in_cooldown():
        return result_tfs

    clean_sym = symbol.replace(".SR", "").strip()
    headers = {"X-API-Key": SAHMK_KEY}

    if SAHMK_USE_HISTORICAL:
        data = await get_json(
            session,
            f"{SAHMK_API}/historical/{clean_sym}/",
            headers=headers,
            params={
                "interval": "15min",
                "from": (datetime.now() - timedelta(days=15)).strftime("%Y-%m-%d"),
                "to": datetime.now().strftime("%Y-%m-%d"),
                "limit": 240
            },
            is_sahmk=True
        )
        if data:
            rows = data.get("data", []) if isinstance(data, dict) else (data if isinstance(data, list) else [])
            bars = [{
                "open": float(x["open"]),
                "high": float(x["high"]),
                "low": float(x["low"]),
                "close": float(x["close"]),
                "volume": float(x["volume"]),
                "time": x.get("date")
            } for x in rows if all(k in x for k in ("open", "high", "low", "close", "volume"))]
            if bars:
                result_tfs["15m"] = ensure_min_bars(bars, 30)
                agg1h = aggregate_bars(bars, 4)
                result_tfs["1h"] = ensure_min_bars(agg1h or bars, 30)

    qdata = await get_json(session, f"{SAHMK_API}/companies/{clean_sym}/", headers=headers, is_sahmk=True)
    if isinstance(qdata, dict):
        q = qdata.get("data") if isinstance(qdata.get("data"), dict) else qdata
        last_p = q.get("price") or q.get("close") or q.get("last_price") or q.get("current_price")
        if last_p:
            p = float(last_p)
            store_live_tick(
                "TASI", clean_sym,
                q.get("open") or q.get("open_price") or p,
                q.get("high") or q.get("high_price") or p,
                q.get("low") or q.get("low_price") or p,
                p,
                q.get("volume") or q.get("traded_volume") or 0
            )

    ticks = get_live_ticks_bars("TASI", clean_sym)
    if ticks:
        for tf_name, fac in (("3m", 1), ("5m", 1), ("15m", 2), ("1h", 4), ("4h", 8)):
            if tf_name not in result_tfs:
                agg = aggregate_bars(ticks, fac)
                result_tfs[tf_name] = ensure_min_bars(agg or ticks, 30)

    return result_tfs

# =========================================================
# INDICATORS: NUMERIC VOLUME, RISK (3-DOTS), SUPPLY/DEMAND, MTF
# =========================================================

def ema(values, period):
    if len(values) < period:
        return None
    alpha = 2 / (period + 1)
    result = sum(values[:period]) / period
    for value in values[period:]:
        result = alpha * value + (1 - alpha) * result
    return result

def rsi(values, period=14):
    if len(values) < period + 1:
        return None
    gains, losses = [], []
    for i in range(1, len(values)):
        diff = values[i] - values[i - 1]
        gains.append(max(diff, 0))
        losses.append(max(-diff, 0))
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
    if avg_loss == 0:
        return 100.0
    return 100 - (100 / (1 + (avg_gain / avg_loss)))

def atr(bars, period=14):
    if len(bars) < period + 1:
        return None
    trs = []
    for i in range(1, len(bars)):
        cur, prev = bars[i], bars[i - 1]
        trs.append(max(cur["high"] - cur["low"], abs(cur["high"] - prev["close"]), abs(cur["low"] - prev["close"])))
    return sum(trs[-period:]) / min(period, len(trs))

def vwap(bars, tf="15m"):
    window = {"3m": 50, "5m": 48, "15m": 32, "1h": 24, "4h": 18}.get(tf, 30)
    recent = bars[-window:]
    total_volume = sum(x["volume"] for x in recent)
    if total_volume <= 0:
        return None
    total = sum(((x["high"] + x["low"] + x["close"]) / 3) * x["volume"] for x in recent)
    return total / total_volume

def weekly_candles_count(tf):
    return {"3m": 220, "5m": 200, "15m": 160, "1h": 100, "4h": 42}.get(tf, 60)

def calculate_score(price, change_pct, current_rsi, current_vwap, emas, volume_ratio, buyer_proxy, accumulation, near_weekly, pre_pump, positive_news, htf_confirmed, stealth_boost=0):
    score = 15 + stealth_boost

    if change_pct >= 20.0:
        score += 24
    elif change_pct >= 10.0:
        score += 18
    elif change_pct >= 5.0:
        score += 14
    elif change_pct >= 1.5:
        score += 9
    elif change_pct > 0:
        score += 5

    if volume_ratio >= 2.5:
        score += 18
    elif volume_ratio >= 1.8:
        score += 14
    elif volume_ratio >= 1.2:
        score += 10
    elif volume_ratio >= 0.8:
        score += 5

    if buyer_proxy >= 80:
        score += 12
    elif buyer_proxy >= 65:
        score += 8
    elif buyer_proxy >= 50:
        score += 5

    above_emas = sum(1 for v in emas.values() if v is not None and price >= v)
    score += above_emas * 4

    if current_vwap and price >= current_vwap:
        score += 7
    if accumulation:
        score += 6
    if near_weekly:
        score += 8
    if pre_pump:
        score += 10
    if positive_news:
        score += 8
    if htf_confirmed:
        score += 8
    if current_rsi is not None and (20 <= current_rsi <= 35 or current_rsi >= 55):
        score += 4

    return max(10, min(100, int(round(score))))

def analyze(bars, tf="15m", split_info=None, higher_tf_bars=None, stealth_data=None):
    if len(bars) < 30:
        return None

    stealth_data = stealth_data or {}
    closes = [x["close"] for x in bars]
    volumes = [x["volume"] for x in bars]
    price = closes[-1]
    previous = closes[-2]

    current_rsi = rsi(closes)
    current_atr = atr(bars)
    current_vwap = vwap(bars, tf)
    emas = {p: ema(closes, p) for p in (10, 14, 25, 50)}

    raw_vol = volumes[-1] + float(stealth_data.get("stealth_volume_add", 0.0))
    avg_volume = sum(volumes[-21:-1]) / 20
    if avg_volume > 0 and raw_vol > 0:
        volume_ratio = raw_vol / avg_volume
    else:
        ranges = [max(x["high"] - x["low"], 1e-9) for x in bars[-21:-1]]
        avg_rng = sum(ranges) / len(ranges) if ranges else 1e-9
        cur_rng = max(bars[-1]["high"] - bars[-1]["low"], 1e-9)
        volume_ratio = max(0.35, min(3.5, cur_rng / avg_rng))

    support = min(x["low"] for x in bars[-30:])
    resistance = max(x["high"] for x in bars[-30:])
    zone_pad = (current_atr * 0.30) if current_atr else (price * 0.005)
    demand_low = support
    demand_high = support + zone_pad
    supply_low = max(demand_high, resistance - zone_pad)
    supply_high = resistance

    w_count = weekly_candles_count(tf)
    weekly_slice = bars[-(w_count + 1):-1] if len(bars) > 5 else bars[:-1]
    weekly_resistance = max(x["high"] for x in weekly_slice) if weekly_slice else resistance

    dist_to_weekly = ((weekly_resistance - price) / weekly_resistance) * 100 if weekly_resistance > 0 else 999
    near_weekly_breakout = (0 < dist_to_weekly <= 4.0) and (price >= previous)

    prev_swing_high = max(x["high"] for x in bars[-15:-1])
    breakout_detected = False
    breakout_label_ar = "لا يوجد"
    if price > weekly_resistance:
        breakout_detected = True
        breakout_label_ar = "اختراق مقاومة أسبوعية"
    elif price > prev_swing_high and volume_ratio >= 1.2:
        breakout_detected = True
        breakout_label_ar = "اختراق قمة سابقة بسيولة"
    elif near_weekly_breakout:
        breakout_detected = True
        breakout_label_ar = "قرب اختراق مقاومة أسبوعية"
    elif current_vwap and previous < current_vwap <= price:
        breakout_detected = True
        breakout_label_ar = "اختراق متوسط السيولة"

    recent_range = max(x["high"] for x in bars[-8:]) - min(x["low"] for x in bars[-8:])
    accumulation = (current_atr is not None and recent_range <= current_atr * 2.5 and volume_ratio >= 1.0)

    candle_range = max(bars[-1]["high"] - bars[-1]["low"], 1e-9)
    buyer_proxy = ((bars[-1]["close"] - bars[-1]["low"]) / candle_range) * 100

    liquidity_value = price * raw_vol if raw_vol > 0 else 0.0
    strong_liquidity = (volume_ratio >= 1.25 and buyer_proxy >= 50)

    change_pct = ((price / previous) - 1) * 100 if previous else 0

    htf_confirmed = False
    htf_status_ar = "غير مؤكد"
    if higher_tf_bars and len(higher_tf_bars) >= 20:
        htf_closes = [x["close"] for x in higher_tf_bars]
        htf_ema14 = ema(htf_closes, 14)
        htf_up = htf_closes[-1] >= htf_closes[-2]
        if htf_ema14 and htf_closes[-1] >= htf_ema14 and htf_up:
            htf_confirmed = True
            htf_status_ar = "مؤكد صاعد بقوة"
        elif htf_up:
            htf_confirmed = True
            htf_status_ar = "مؤكد إيجابي"
        else:
            htf_status_ar = "هابط على الفريم الأكبر"

    pre_pump = (
        strong_liquidity
        and price >= previous
        and change_pct >= 0.05
        and (near_weekly_breakout or accumulation or volume_ratio >= 1.3)
    )

    positive_news = (
        (change_pct >= 4.0 and volume_ratio >= 1.8 and buyer_proxy >= 65)
        or (near_weekly_breakout and volume_ratio >= 2.2)
    )

    anchor_level = current_vwap if (current_vwap and abs(price - current_vwap) / price <= 0.03) else price
    spread_atr = (current_atr * 0.25) if current_atr else (price * 0.005)
    entry_low = max(support, min(price, anchor_level) - spread_atr)
    entry_high = max(entry_low, price + (spread_atr * 0.35))
    entry_mid = (entry_low + entry_high) / 2.0
    stop_loss = entry_mid * (1.0 - (STOP_LOSS_PCT / 100.0))

    entry_confirmed = (
        price >= previous
        and buyer_proxy >= 52
        and (htf_confirmed or breakout_detected or strong_liquidity)
    )

    score = calculate_score(
        price, change_pct, current_rsi, current_vwap, emas,
        volume_ratio, buyer_proxy, accumulation, near_weekly_breakout,
        pre_pump, positive_news, htf_confirmed,
        stealth_boost=int(stealth_data.get("stealth_boost", 0))
    )

    risk_points = 2
    if split_info:
        risk_points = 3
    else:
        if htf_confirmed and strong_liquidity and not (current_rsi and current_rsi > 82):
            risk_points = 1
        elif (current_rsi and current_rsi > 85) or abs(change_pct) >= 35.0:
            risk_points = 3
        risk_points += int(stealth_data.get("stealth_risk_delta", 0))
    risk_level = max(1, min(3, risk_points))

    return {
        "price": price,
        "previous": previous,
        "change": change_pct,
        "rsi": current_rsi,
        "atr": current_atr,
        "vwap": current_vwap,
        "ema": emas,
        "volume": raw_vol,
        "avg_volume": avg_volume,
        "liquidity_value": liquidity_value,
        "volume_ratio": volume_ratio,
        "support": support,
        "resistance": resistance,
        "demand_low": demand_low,
        "demand_high": demand_high,
        "supply_low": supply_low,
        "supply_high": supply_high,
        "weekly_resistance": weekly_resistance,
        "near_weekly_breakout": near_weekly_breakout,
        "breakout_detected": breakout_detected,
        "breakout_label_ar": breakout_label_ar,
        "accumulation": accumulation,
        "strong_liquidity": strong_liquidity,
        "htf_confirmed": htf_confirmed,
        "htf_status_ar": htf_status_ar,
        "pre_pump": pre_pump,
        "positive_news": positive_news,
        "reverse_split": split_info,
        "entry_low": entry_low,
        "entry_high": entry_high,
        "entry_confirmed": entry_confirmed,
        "stop_loss": stop_loss,
        "buyer_proxy": buyer_proxy,
        "risk_level": risk_level,
        "score": score
    }

# =========================================================
# TARGETS 1-20 & EVENTS
# =========================================================

def create_targets(market, symbol, tf, price, current_atr):
    step = current_atr * 0.5 if (current_atr and current_atr > 0) else (price * 0.01)
    if step <= 0:
        return
    con = db()
    existing = con.execute(
        "SELECT COUNT(*) FROM targets WHERE market=? AND symbol=? AND timeframe=?",
        (market, symbol, tf)
    ).fetchone()[0]
    if existing:
        con.close()
        return
    for number in range(1, 21):
        target_price = price + step * number
        con.execute(
            "INSERT OR IGNORE INTO targets VALUES(?,?,?,?,?,?,?)",
            (market, symbol, tf, number, target_price, 0, time.time())
        )
    con.commit()
    con.close()

def update_targets(market, symbol, tf, high):
    con = db()
    rows = con.execute(
        "SELECT target_no, target_price FROM targets WHERE market=? AND symbol=? AND timeframe=? AND hit=0 ORDER BY target_no",
        (market, symbol, tf)
    ).fetchall()
    hits = []
    for number, target_price in rows:
        if high >= target_price:
            con.execute(
                "UPDATE targets SET hit=1 WHERE market=? AND symbol=? AND timeframe=? AND target_no=?",
                (market, symbol, tf, number)
            )
            hits.append((number, target_price))
    con.commit()
    con.close()
    return hits

def signal_events(market, symbol, tf, result, item_name=""):
    old = get_state(market, symbol, tf)
    price = result["price"]
    current_rsi = result["rsi"]
    events = []

    if not old:
        old = {
            "price": price,
            "rsi": current_rsi,
            "ema": {},
            "volume_ratio": 0,
            "accumulation": False,
            "near_weekly_breakout": False,
            "strong_liquidity": False,
            "pre_pump": False,
            "name": item_name
        }

    if result.get("reverse_split"):
        sp = result["reverse_split"]
        events.append(f"تقسيم عكسي قبل القسم ({sp['ratio']}) | {sp['date']}")

    if result.get("pre_pump"):
        events.append("وميض: قبل بمب قوي")

    if result.get("positive_news"):
        events.append("خبر إيجابي")

    if result.get("strong_liquidity"):
        events.append(f"سيولة مرتفعة ({fmt_exact_integer(result['volume'])})")

    if result.get("breakout_detected"):
        events.append(result["breakout_label_ar"])

    if result["accumulation"] and not old.get("accumulation", False):
        events.append("رصد تجميع سعري")

    save_state(market, symbol, tf, {
        "price": price,
        "rsi": current_rsi,
        "ema": {str(k): (price >= v if v is not None else None) for k, v in result["ema"].items()},
        "volume_ratio": result["volume_ratio"],
        "accumulation": result["accumulation"],
        "near_weekly_breakout": result["near_weekly_breakout"],
        "strong_liquidity": result.get("strong_liquidity", False),
        "pre_pump": result.get("pre_pump", False),
        "name": item_name
    })
    return events

# =========================================================
# FAST PARALLEL SCAN & SEND
# =========================================================

async def send_dashboard_msg(session, market, item, tf, result, events, hits):
    token, chat = bot_details(market)
    if not token or not chat:
        return False
    try:
        photo = await asyncio.to_thread(create_arabic_dashboard, market, item, tf, result, events, hits)
        return await telegram_photo_with_copyable_symbol(session, token, chat, photo, item["symbol"])
    except Exception as exc:
        log.exception("Dashboard render error: %s", exc)
        return False

async def send_radar_msg(session, market, radar_rows):
    token, chat = bot_details(market)
    if not token or not chat or not radar_rows:
        return False
    try:
        photo = await asyncio.to_thread(create_arabic_radar, market, radar_rows)
        top_sym = radar_rows[0]["item"]["symbol"]
        return await telegram_photo_with_copyable_symbol(session, token, chat, photo, top_sym)
    except Exception as exc:
        log.exception("Radar render error: %s", exc)
        return False

def evaluate_bars_dict(market, item, tf_bars_dict, stealth_data=None):
    symbol = item["symbol"]
    split_info = get_reverse_split_alert(market, symbol, item)
    messages = []
    best_candidate = None
    tf_results = {}

    for tf in ALL_TIMEFRAMES:
        bars = tf_bars_dict.get(tf)
        if not bars or len(bars) < 30:
            continue
        htf_name = HIGHER_TF_MAP.get(tf, "1h")
        htf_bars = tf_bars_dict.get(htf_name) if htf_name != tf else None

        result = analyze(
            bars,
            tf,
            split_info=split_info,
            higher_tf_bars=htf_bars,
            stealth_data=stealth_data
        )
        if not result:
            continue

        tf_results[tf] = result
        create_targets(market, symbol, tf, result["price"], result["atr"])
        hits = update_targets(market, symbol, tf, bars[-1]["high"])
        events = signal_events(market, symbol, tf, result, item.get("name", symbol))

        candidate_tuple = (item, tf, result, events, hits)
        cand_rank = (result["change"], result["score"])
        if best_candidate is None or cand_rank > (best_candidate[2]["change"], best_candidate[2]["score"]):
            best_candidate = candidate_tuple

        if (
            split_info
            or events
            or hits
            or result.get("pre_pump")
            or result.get("positive_news")
            or result.get("strong_liquidity")
            or result.get("entry_confirmed")
        ):
            messages.append(candidate_tuple)

    messages.sort(key=lambda x: (x[2]["change"], x[2]["score"]), reverse=True)
    radar_entry = None
    if best_candidate:
        radar_entry = {
            "item": item,
            "tf_results": tf_results,
            "best": best_candidate[2]
        }
    return messages, best_candidate, radar_entry

async def process_market(session, market, symbols):
    if not symbols:
        return

    if market == "TASI" and sahmk_in_cooldown():
        log.info("TASI skipped due to SAHMK rate-limit cooldown")
        return

    if market in ("US", "CRYPTO") and td_in_daily_cooldown():
        log.info("%s skipped due to Twelve Data daily cooldown", market)
        return

    if market == "CRYPTO":
        batch_len = CRYPTO_BATCH_SIZE
    elif market == "TASI":
        batch_len = TASI_BATCH_SIZE
    else:
        batch_len = US_BATCH_SIZE

    start = get_cursor(market)
    end = min(start + batch_len, len(symbols))
    batch = symbols[start:end]
    if not batch:
        start = 0
        end = min(batch_len, len(symbols))
        batch = symbols[start:end]

    reports = []
    candidates = []
    radar_rows = []

    if market in ("US", "CRYPTO"):
        sym_list = [x["symbol"] for x in batch]
        batch_bars = await td_fetch_multi_tf_batch(
            session,
            sym_list,
            include_prepost=(market == "US")
        )
        for item in batch:
            tfs_for_sym = batch_bars.get(item["symbol"], {})
            sample_bars = next(iter(tfs_for_sym.values()), [])
            last_p = sample_bars[-1]["close"] if sample_bars else 0.0
            last_v = sample_bars[-1]["volume"] if sample_bars else 0.0
            stealth = await stealth_global_probe(session, market, item["symbol"], last_p, last_v)

            msgs, best, r_entry = evaluate_bars_dict(market, item, tfs_for_sym, stealth_data=stealth)
            reports.extend(msgs)
            if best:
                candidates.append(best)
            if r_entry:
                radar_rows.append(r_entry)
    else:
        semaphore = asyncio.Semaphore(TASI_WORKERS)

        async def scan_tasi_item(item):
            async with semaphore:
                tfs_dict = await sa_bars_all_tf(session, item["symbol"])
                sample_bars = next(iter(tfs_dict.values()), [])
                last_p = sample_bars[-1]["close"] if sample_bars else 0.0
                last_v = sample_bars[-1]["volume"] if sample_bars else 0.0
                stealth = await stealth_global_probe(session, market, item["symbol"], last_p, last_v)
                return evaluate_bars_dict(market, item, tfs_dict, stealth_data=stealth)

        tasi_res = await asyncio.gather(*(scan_tasi_item(it) for it in batch), return_exceptions=True)
        for res in tasi_res:
            if isinstance(res, tuple):
                msgs, best, r_entry = res
                reports.extend(msgs)
                if best:
                    candidates.append(best)
                if r_entry:
                    radar_rows.append(r_entry)

    reports.sort(key=lambda x: (x[2]["change"], x[2]["score"]), reverse=True)
    candidates.sort(key=lambda x: (x[2]["change"], x[2]["score"]), reverse=True)
    radar_rows.sort(key=lambda x: (x["best"]["change"], x["best"]["score"]), reverse=True)

    if not reports and SEND_TOP_ON_EMPTY and candidates:
        f_item, f_tf, f_res, f_ev, f_hits = candidates[0]
        f_events = list(f_ev) if f_ev else ["متابعة الدفعة الحالية"]
        reports.append((f_item, f_tf, f_res, f_events, f_hits))

    set_cursor(market, 0 if end >= len(symbols) else end)

    sent = 0
    if radar_rows:
        if await send_radar_msg(session, market, radar_rows):
            sent += 1

    top_reports = reports[:2]
    send_results = await asyncio.gather(
        *(send_dashboard_msg(session, market, it, tf, res, ev, h) for it, tf, res, ev, h in top_reports),
        return_exceptions=True
    )
    sent += sum(1 for x in send_results if x is True)

    log.info("%s scanned %s/%s | reports=%s | sent=%s", market, end, len(symbols), len(reports), sent)

# =========================================================
# MAIN LOOP (24/7 ZERO-DELAY)
# =========================================================

async def main():
    db()
    await asyncio.to_thread(ensure_fonts)
    connector = aiohttp.TCPConnector(limit=60, ttl_dns_cache=600)
    timeout = aiohttp.ClientTimeout(total=25)

    async with aiohttp.ClientSession(connector=connector, timeout=timeout) as session:
        runner = await start_webhook_server(session)
        await register_webhooks(session)

        universes = {
            "US": load_universe("US"),
            "TASI": load_universe("TASI"),
            "CRYPTO": load_universe("CRYPTO")
        }
        UNIVERSES_REF.update(universes)
        last_refresh = 0

        try:
            while True:
                t0 = time.monotonic()
                try:
                    await refresh_upcoming_splits(session)

                    if last_refresh == 0 or (time.time() - last_refresh >= 43200):
                        us, sa, crypto = await asyncio.gather(
                            get_us_symbols(session, force_refresh=(last_refresh == 0)),
                            get_sa_symbols(session, force_refresh=(last_refresh == 0)),
                            get_crypto_symbols(session, force_refresh=(last_refresh == 0))
                        )
                        if us:
                            universes["US"] = us
                        if sa:
                            universes["TASI"] = sa
                        if crypto:
                            universes["CRYPTO"] = crypto

                        UNIVERSES_REF.update(universes)
                        last_refresh = time.time()

                    await asyncio.gather(
                        process_market(session, "US", universes["US"]),
                        process_market(session, "TASI", universes["TASI"]),
                        process_market(session, "CRYPTO", universes["CRYPTO"]),
                        return_exceptions=True
                    )

                    elapsed = time.monotonic() - t0
                    sleep_for = max(2, SCAN_SECONDS - int(elapsed))
                    log.info("Cycle done in %.1fs | Next scan in %s seconds", elapsed, sleep_for)
                    await asyncio.sleep(sleep_for)

                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception("MAIN LOOP ERROR")
                    await asyncio.sleep(2)
        finally:
            await runner.cleanup()

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.info("Bot stopped manually")