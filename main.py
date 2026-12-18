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
# AI PRO MAX V18.7 - 6 KEYS ONLY + DIRECT NO-FILTER SEND
# =========================================================

APP = "AI PRO MAX"
VERSION = "V18.7"

CHAT_ID = os.getenv("CHAT_ID", "").strip()
CRYPTO_TOKEN = os.getenv("CRYPTO_TOKEN", "").strip()
SAHMK_API_KEY = os.getenv("SAHMK_API_KEY", "").strip()
TASI_TOKEN = os.getenv("TASI_TOKEN", "").strip()
US_TOKEN = os.getenv("US_TOKEN", "").strip()
TWELVE_KEY = os.getenv("TWELVEDATA_API_KEY", "").strip()

SCAN_SECONDS = int(os.getenv("SCAN_SECONDS", "180"))
US_BATCH_SIZE = 1
CRYPTO_BATCH_SIZE = 1
TASI_BATCH_SIZE = 2

TASI_WORKERS = 2
TD_RPM_LIMIT = 3
TD_OUTPUTSIZE = 30
TD_CACHE_TTL = 900

DB_PATH = os.getenv("DB_PATH", "/data/ai_pro_max.db")
SAHMK_UNIVERSE_TTL = 14 * 86400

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

UNIVERSES_REF = {"US": [], "TASI": [], "CRYPTO": []}
TD_BARS_CACHE = {}

def bot_details(market):
    if market == "US":
        return US_TOKEN, CHAT_ID
    if market == "TASI":
        return TASI_TOKEN, CHAT_ID
    return CRYPTO_TOKEN, CHAT_ID

def get_us_session_label():
    return "متابعة 7/24"

def get_tasi_session_label():
    return "متابعة 5/24"

def get_crypto_session_label():
    return "رصد 24/24"

# =========================================================
# TWELVE DATA RATE LIMITER
# =========================================================

class TwelveDataRateLimiter:
    def __init__(self, max_calls=3, period=60.0):
        self.max_calls = max(1, max_calls)
        self.period = period
        self.calls = deque()
        self._lock = asyncio.Lock()

    async def acquire(self, weight=1):
        async with self._lock:
            now = time.monotonic()
            while self.calls and (now - self.calls[0]) >= self.period:
                self.calls.popleft()
            if len(self.calls) + weight > self.max_calls and self.calls:
                wait_for = self.period - (now - self.calls[0]) + 0.5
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
            market TEXT, symbol TEXT, timeframe TEXT, data TEXT, updated REAL,
            PRIMARY KEY (market, symbol, timeframe)
        )
    """)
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
    con.commit()
    return con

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
        (market, symbol, now_ts, float(o), float(h), float(l), float(c), float(v))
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

# =========================================================
# DUAL FONT SYSTEM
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
            "/tmp/NotoSansArabic-Bold.ttf",
            "/usr/share/fonts/truetype/noto/NotoSansArabic-Bold.ttf",
        ]:
            if p and os.path.exists(p) and os.path.getsize(p) > 10000:
                _AR_FONT_PATH = p
                break
        if not _AR_FONT_PATH:
            _AR_FONT_PATH = _download_font(
                "/tmp/NotoSansArabic-Bold.ttf",
                ["https://raw.githubusercontent.com/notofonts/arabic/main/fonts/NotoSansArabic/hinted/ttf/NotoSansArabic-Bold.ttf"]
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
                ["https://github.com/googlefonts/roboto/raw/main/src/hinted/Roboto-Bold.ttf"]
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
    return (0x0600 <= code <= 0x06FF) or (0x0750 <= code <= 0x077F) or (0x08A0 <= code <= 0x08FF) or (0xFB50 <= code <= 0xFDFF) or (0xFE70 <= code <= 0xFEFF)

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

def currency_ar(market):
    return "ريال" if market == "TASI" else "دولار"

def money_ar(value, market):
    return f"{fmt_num(value)} {currency_ar(market)}"

def get_targets(market, symbol, tf):
    con = db()
    rows = con.execute("SELECT target_no, target_price, hit FROM targets WHERE market=? AND symbol=? AND timeframe=? ORDER BY target_no", (market, symbol, tf)).fetchall()
    con.close()
    return rows

# =========================================================
# DASHBOARD & RADAR (NUMERIC VOLUME & LIQUIDITY ONLY)
# =========================================================

def create_arabic_dashboard(market, item, tf, result, events, hits):
    image = Image.new("RGB", (WIDTH, HEIGHT), "#06101E")
    draw = ImageDraw.Draw(image)
    is_up = result["change"] >= 0
    score = result["score"]
    strong_liq = result.get("strong_liquidity", False)
    htf_confirmed = result.get("htf_confirmed", False)
    htf_label = result.get("htf_status_ar", "قيد التأكيد")
    risk_level = result.get("risk_level", 2)

    white, green, green_soft, green_border = "#F7FAFF", "#18E082", "#0E3126", "#22D480"
    red, red_soft, red_border = "#FF4D64", "#36111C", "#F54960"
    blue, blue_soft, blue_border = "#38BDF8", "#0E2942", "#38BDF8"
    navy_header, navy_panel, navy_card, navy_border = "#0E2340", "#0C1A2F", "#122642", "#26456C"
    muted, gold, gold_soft = "#B2C6DE", "#FFD15C", "#2E2510"

    accent_main = green if is_up else red
    accent_bg = green_soft if is_up else red_soft
    accent_border = green_border if is_up else red_border
    market_name = "السوق الأمريكي - 7/24" if market == "US" else ("السوق السعودي - 5/24" if market == "TASI" else "العملات الرقمية - 24/24")
    tf_ar = TF_AR_NAMES.get(tf, tf)
    price = result["price"]

    def panel_box(x1, y1, x2, y2, fill=navy_panel, outline=navy_border, width=3):
        draw.rounded_rectangle((x1, y1, x2, y2), radius=32, fill=fill, outline=outline, width=width)

    panel_box(50, 30, WIDTH - 50, 185, fill=navy_header, outline=accent_border, width=4)
    draw_smart(draw, (WIDTH - 95, 108), "رادار الذكاء الاصطناعي المتقدم", 64, white, anchor="rm", use_rtl=True)
    draw_smart(draw, (95, 108), f"{market_name}  |  فريم {tf_ar}", 42, accent_main, anchor="lm", use_rtl=True)

    panel_box(50, 205, WIDTH - 50, 815, fill=navy_panel, outline=accent_border, width=4)
    draw_smart(draw, (WIDTH - 95, 295), str(item["symbol"]), 74, white, anchor="rm", use_rtl=False)
    draw.rounded_rectangle((95, 255, 595, 355), radius=22, fill=accent_bg, outline=accent_border, width=3)
    draw_smart(draw, (345, 305), "اتجاه صاعد" if is_up else "اتجاه هابط", 46, accent_main, anchor="mm", use_rtl=True)
    draw.rounded_rectangle((620, 255, 1140, 355), radius=22, fill=gold_soft, outline=gold, width=3)
    draw_smart(draw, (880, 305), f"أولوية السهم: {score} من 100", 44, gold, anchor="mm", use_rtl=True)
    draw_smart(draw, (WIDTH // 2, 465), f"{fmt_num(price)} {currency_ar(market)}", 104, accent_main, anchor="mm", use_rtl=True)

    risk_txt = "مخاطرة منخفضة" if risk_level == 1 else ("مخاطرة متوسطة" if risk_level == 2 else "مخاطرة عالية")
    draw_smart(draw, (WIDTH - 95, 565), f"درجة المخاطرة: {risk_txt}", 42, gold, anchor="rm", use_rtl=True)
    draw_smart(draw, (WIDTH - 95, 760), f"تأكيد الفريم الأكبر: {htf_label}", 44, green if htf_confirmed else gold, anchor="rm", use_rtl=True)
    draw_smart(draw, (95, 760), f"مقاومة أسبوعية: {fmt_num(result['weekly_resistance'])}", 44, gold, anchor="lm", use_rtl=True)

    panel_box(50, 835, WIDTH - 50, 1390, fill=navy_panel, outline=navy_border, width=3)
    draw_smart(draw, (WIDTH - 95, 890), "رصد حجم التداول والسيولة بالأرقام والتجميع والاختراقات", 56, gold, anchor="rm", use_rtl=True)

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
    draw.rounded_rectangle((1235, 1520, WIDTH - 95, 1630), radius=20, fill=blue_soft, outline=blue_border, width=3)
    draw_smart(draw, (WIDTH - 175, 1575), f"منطقة الدخول: {fmt_num(result['entry_low'])} - {fmt_num(result['entry_high'])}", 42, blue, anchor="rm", use_rtl=True)
    draw.rounded_rectangle((95, 1520, 1205, 1630), radius=20, fill=red_soft, outline=red_border, width=3)
    draw_smart(draw, (1125, 1575), f"وقف خسارة 2%: {fmt_num(result['stop_loss'])} {currency_ar(market)}", 42, red, anchor="rm", use_rtl=True)

    panel_box(50, 2030, WIDTH - 50, 3200, fill=navy_panel, outline=navy_border, width=3)
    draw_smart(draw, (WIDTH - 95, 2087), "الأهداف من 1 إلى 20", 62, gold, anchor="rm", use_rtl=True)
    targets = get_targets(market, str(item["symbol"]), tf)
    for idx, (number, target_price, hit) in enumerate(targets[:20]):
        col, row = idx // 10, idx % 10
        x2 = (WIDTH - 95) - col * 1120
        x1 = x2 - 1090
        y1 = 2155 + row * 98
        draw.rounded_rectangle((x1, y1, x2, y1 + 84), radius=16, fill=green_soft if hit else navy_card, outline=green_border if hit else navy_border, width=2)
        draw_smart(draw, (x2 - 24, y1 + 42), f"هدف {number:02d}: {money_ar(target_price, market)}", 45, green if hit else white, anchor="rm", use_rtl=True)

    draw.line((65, 3225, WIDTH - 65, 3225), fill=navy_border, width=3)
    draw_smart(draw, (95, 3280), datetime.now().strftime("%Y-%m-%d  %H:%M:%S"), 44, muted, anchor="lm", use_rtl=False)

    out = io.BytesIO()
    image.save(out, format="PNG", optimize=False, compress_level=3)
    out.seek(0)
    out.name = f"{item['symbol']}_{tf}.png"
    return out

def create_arabic_radar(market, rows_data):
    rows_to_draw = rows_data[:6]
    W, H = 1600, 380 + max(1, len(rows_to_draw)) * 210
    img = Image.new("RGB", (W, H), "#12172A")
    draw = ImageDraw.Draw(img)
    title_sub = "السوق الأمريكي - 7/24" if market == "US" else ("السوق السعودي - 5/24" if market == "TASI" else "العملات الرقمية - 24/24")
    draw_smart(draw, (W // 2, 65), "رادار الفريمات الخمسة - الأكثر سيولة", 50, "#F7FAFF", anchor="mm", use_rtl=True)
    draw_smart(draw, (W // 2, 128), title_sub, 38, "#18E082", anchor="mm", use_rtl=True)

    for idx, entry in enumerate(rows_to_draw):
        row_y = 350 + idx * 210
        item, tf_map, best_res = entry["item"], entry["tf_results"], entry["best"]
        liq_num = fmt_exact_integer(best_res.get("liquidity_value", 0))
        draw_smart(draw, (1530, row_y - 24), str(item["symbol"]), 38, "#FFFFFF", anchor="rm", use_rtl=False)
        draw_smart(draw, (1530, row_y + 24), f"سيولة: {liq_num} {currency_ar(market)}", 29, "#18E082", anchor="rm", use_rtl=True)
        for f_idx, tf_name in enumerate(ALL_TIMEFRAMES):
            cx = 1130 - f_idx * 135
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
# HTTP & TELEGRAM
# =========================================================

async def get_json(session, url, headers=None, params=None, use_td_limiter=False, td_weight=1):
    try:
        if use_td_limiter:
            await td_limiter.acquire(weight=td_weight)
        async with session.get(url, headers=headers, params=params, timeout=aiohttp.ClientTimeout(total=12)) as resp:
            if resp.status != 200:
                return None
            return await resp.json(content_type=None)
    except Exception:
        return None

async def telegram_text(session, token, chat, message):
    if not token or not chat:
        return False
    try:
        async with session.post(f"{TELEGRAM_API}/bot{token}/sendMessage", json={"chat_id": chat, "text": message, "disable_web_page_preview": True}, timeout=aiohttp.ClientTimeout(total=15)) as resp:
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
            ok = resp.status == 200 and bool(data.get("ok"))
            if not ok:
                log.warning("TG_FAIL status=%s desc=%s", resp.status, data.get("description"))
            return ok
    except Exception as e:
        log.warning("TG_ERR %s", e)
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
                asyncio.create_task(telegram_text(req.app["http_session"], tok, cid, f"⚡ {APP} {VERSION}\nالسوق: {market} | الرموز: {cnt:,} | المؤشر: {pos:,}"))
            return web.json_response({"ok": True})
        app.router.add_post(f"/telegram/{m}", _cb)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    await web.TCPSite(runner, WEB_HOST, WEB_PORT).start()
    return runner

# =========================================================
# UNIVERSES (API ONLY - ZERO MANUAL SEEDS)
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

async def get_us_symbols(session):
    cached, updated_at = load_universe_with_age("US")
    if cached and (time.time() - updated_at < 30 * 86400):
        return cached
    if not TWELVE_KEY:
        return cached
    data = await get_json(session, f"{TWELVE_API}/stocks", params={"country": "United States", "apikey": TWELVE_KEY, "format": "JSON"}, use_td_limiter=True)
    rows = data if isinstance(data, list) else (data.get("data", []) if isinstance(data, dict) else [])
    symbols, seen = [], set()
    for it in rows:
        sym = str(it.get("symbol", "")).strip().upper()
        if sym and sym not in seen:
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
    if not SAHMK_KEY:
        return cached
    data = await get_json(session, f"{SAHMK_API}/companies/", headers={"X-API-Key": SAHMK_KEY}, params={"market": "TASI", "limit": 500})
    rows = data if isinstance(data, list) else ((data.get("results") or data.get("data") or []) if isinstance(data, dict) else [])
    symbols, seen = [], set()
    for it in rows:
        sym = str(it.get("symbol") or it.get("ticker") or it.get("code") or "").strip()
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
    if not TWELVE_KEY:
        return cached
    data = await get_json(session, f"{TWELVE_API}/cryptocurrencies", params={"apikey": TWELVE_KEY, "format": "JSON"}, use_td_limiter=True)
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
# BARS FETCHING (3m, 5m, 15m, 1h, 4h)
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
            "open": chunk[0]["open"], "high": max(x["high"] for x in chunk),
            "low": min(x["low"] for x in chunk), "close": chunk[-1]["close"],
            "volume": sum(x["volume"] for x in chunk), "time": chunk[-1]["time"]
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
    if not missing or not TWELVE_KEY:
        return out

    joined = ",".join(missing)
    data = await get_json(
        session, f"{TWELVE_API}/time_series",
        params={"symbol": joined, "interval": "5min", "outputsize": TD_OUTPUTSIZE, "apikey": TWELVE_KEY},
        use_td_limiter=True, td_weight=max(1, len(missing))
    )
    raw_map = {missing[0]: data} if (isinstance(data, dict) and "values" in data and len(missing) == 1) else (data if isinstance(data, dict) else {})
    for sym in missing:
        entry = raw_map.get(sym)
        vals = entry.get("values") if isinstance(entry, dict) else None
        bars = []
        for x in reversed(vals or []):
            try:
                bars.append({"open": float(x["open"]), "high": float(x["high"]), "low": float(x["low"]), "close": float(x["close"]), "volume": float(x.get("volume", 0) or 0), "time": x.get("datetime")})
            except Exception:
                continue
        if bars:
            tfs = _build_multi_tf_from_bars(bars)
            out[sym] = tfs
            TD_BARS_CACHE[f"{market}:{sym}"] = {"ts": now_ts, "tfs": tfs}
    return out

async def sa_bars_all_tf(session, symbol):
    clean_sym = symbol.replace(".SR", "").strip()
    if SAHMK_KEY:
        qdata = await get_json(session, f"{SAHMK_API}/companies/{clean_sym}/", headers={"X-API-Key": SAHMK_KEY})
        if isinstance(qdata, dict):
            q = qdata.get("data") if isinstance(qdata.get("data"), dict) else qdata
            last_p = q.get("price") or q.get("close") or q.get("last_price") or q.get("current_price") or q.get("last")
            if last_p:
                p = float(last_p)
                store_live_tick("TASI", clean_sym, float(q.get("open") or p), float(q.get("high") or p), float(q.get("low") or p), p, float(q.get("volume") or q.get("traded_volume") or 0))
    ticks = get_live_ticks_bars("TASI", clean_sym)
    return _build_multi_tf_from_bars(ensure_min_bars(ticks, 30)) if ticks else {}

# =========================================================
# ANALYSIS & TARGETS
# =========================================================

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
    trs = [max(bars[i]["high"] - bars[i]["low"], abs(bars[i]["high"] - bars[i - 1]["close"]), abs(bars[i]["low"] - bars[i - 1]["close"])) for i in range(1, len(bars))]
    return sum(trs[-period:]) / min(period, len(trs))

def vwap(bars):
    recent = bars[-32:]
    tv = sum(x["volume"] for x in recent)
    if tv <= 0:
        return None
    return sum(((x["high"] + x["low"] + x["close"]) / 3) * x["volume"] for x in recent) / tv

def analyze(bars, tf="15m", higher_tf_bars=None):
    bars = ensure_min_bars(bars, 30)
    closes = [x["close"] for x in bars]
    vols = [x["volume"] for x in bars]
    price, prev = closes[-1], closes[-2]
    cur_atr = atr(bars)
    cur_vwap = vwap(bars)
    emas = {p: ema(closes, p) for p in (10, 14, 25, 50)}
    raw_vol = vols[-1]
    avg_vol = sum(vols[-21:-1]) / 20
    vol_ratio = (raw_vol / avg_vol) if (avg_vol > 0 and raw_vol > 0) else 1.0
    liq_val = price * raw_vol if raw_vol > 0 else 0.0
    change_pct = ((price / prev) - 1) * 100 if prev else 0
    support, resistance = min(x["low"] for x in bars[-30:]), max(x["high"] for x in bars[-30:])
    weekly_res = max(x["high"] for x in bars[:-1]) if len(bars) > 5 else resistance
    htf_ok = bool(higher_tf_bars and len(higher_tf_bars) >= 20 and higher_tf_bars[-1]["close"] >= higher_tf_bars[-2]["close"])
    return {
        "price": price, "previous": prev, "change": change_pct, "atr": cur_atr, "vwap": cur_vwap, "ema": emas,
        "volume": raw_vol, "avg_volume": avg_vol, "liquidity_value": liq_val, "volume_ratio": vol_ratio,
        "support": support, "resistance": resistance, "weekly_resistance": weekly_res,
        "breakout_detected": price > weekly_res, "breakout_label_ar": "اختراق مقاومة أسبوعية",
        "accumulation": vol_ratio >= 1.0, "strong_liquidity": vol_ratio >= 1.25,
        "htf_confirmed": htf_ok, "htf_status_ar": "مؤكد صاعد" if htf_ok else "متابعة",
        "entry_low": support, "entry_high": price, "stop_loss": price * (1 - STOP_LOSS_PCT / 100),
        "risk_level": 2, "score": min(100, max(20, int(50 + change_pct * 2 + (15 if htf_ok else 0))))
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
            tf_res, best = {}, None
            for tf in ALL_TIMEFRAMES:
                if tfs.get(tf):
                    res = analyze(tfs[tf], tf, tfs.get(HIGHER_TF_MAP[tf]))
                    tf_res[tf] = res
                    create_targets(market, item["symbol"], tf, res["price"], res["atr"])
                    cand = (item, tf, res)
                    if best is None or res["liquidity_value"] > best[2]["liquidity_value"]:
                        best = cand
            if best:
                reports.append(best)
                radar_rows.append({"item": item, "tf_results": tf_res, "best": best[2]})
    else:
        sem = asyncio.Semaphore(TASI_WORKERS)
        async def _one(item):
            async with sem:
                tfs = await sa_bars_all_tf(session, item["symbol"])
                tf_res, best = {}, None
                for tf in ALL_TIMEFRAMES:
                    if tfs.get(tf):
                        res = analyze(tfs[tf], tf, tfs.get(HIGHER_TF_MAP[tf]))
                        tf_res[tf] = res
                        create_targets(market, item["symbol"], tf, res["price"], res["atr"])
                        cand = (item, tf, res)
                        if best is None or res["liquidity_value"] > best[2]["liquidity_value"]:
                            best = cand
                return best, ({"item": item, "tf_results": tf_res, "best": best[2]} if best else None)
        for best, r_entry in await asyncio.gather(*(_one(it) for it in batch)):
            if best:
                reports.append(best)
            if r_entry:
                radar_rows.append(r_entry)

    set_cursor(market, 0 if end >= len(symbols) else end)
    token, chat = bot_details(market)
    sent = 0
    if radar_rows:
        p_rad = await asyncio.to_thread(create_arabic_radar, market, radar_rows)
        if await telegram_photo(session, token, chat, p_rad, radar_rows[0]["item"]["symbol"]):
            sent += 1
    if reports:
        it, tf, res = reports[0]
        p_dash = await asyncio.to_thread(create_arabic_dashboard, market, it, tf, res, [], [])
        if await telegram_photo(session, token, chat, p_dash, it["symbol"]):
            sent += 1
    log.info("%s scanned %s/%s | sent=%s", market, end, len(symbols), sent)

async def main():
    db()
    await asyncio.to_thread(ensure_fonts)
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(limit=40), timeout=aiohttp.ClientTimeout(total=25)) as session:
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
                await asyncio.gather(
                    process_market(session, "US", universes["US"]),
                    process_market(session, "CRYPTO", universes["CRYPTO"]),
                    process_market(session, "TASI", universes["TASI"]),
                    return_exceptions=True
                )
                await asyncio.sleep(max(20, SCAN_SECONDS - int(time.monotonic() - t0)))
        finally:
            await runner.cleanup()

if __name__ == "__main__":
    asyncio.run(main())