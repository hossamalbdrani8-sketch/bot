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
# AI PRO MAX V15.0 LIGHTHOUSE PRO
# US (PRE-MARKET + REGULAR + AFTER-HOURS + OVERNIGHT) | TASI | CRYPTO (1-USDT, 2-USD)
# SIGNAL CARD + MULTI-TIMEFRAME RADAR + COPYABLE SYMBOL ONLY
# TIMEFRAMES: 3m - 5m - 15m - 1h - 4h
# =========================================================

APP = "AI PRO MAX"
VERSION = "V15.0 LIGHTHOUSE"

CHAT_ID = os.getenv("CHAT_ID", "")
CRYPTO_TOKEN = os.getenv("CRYPTO_TOKEN", "")
SAHMK_API_KEY = os.getenv("SAHMK_API_KEY", "")
SIFTING_API_KEY = os.getenv("SIFTING_API_KEY", "")
TASI_TOKEN = os.getenv("TASI_TOKEN", "")
TWELVEDATA_API_KEY = os.getenv("TWELVEDATA_API_KEY", "")
US_TOKEN = os.getenv("US_TOKEN", "")
WEBHOOK_BASE_URL = os.getenv("WEBHOOK_BASE_URL", "")

SAHMK_KEY = SAHMK_API_KEY
TWELVE_KEY = TWELVEDATA_API_KEY

US_BOT = US_TOKEN
TASI_BOT = TASI_TOKEN
CRYPTO_BOT = CRYPTO_TOKEN

GENERAL_CHAT = CHAT_ID
US_CHAT = os.getenv("US_CHAT_ID", "") or GENERAL_CHAT
TASI_CHAT = os.getenv("TASI_CHAT_ID", "") or GENERAL_CHAT
CRYPTO_CHAT = os.getenv("CRYPTO_CHAT_ID", "") or GENERAL_CHAT

SCAN_SECONDS = int(os.getenv("SCAN_SECONDS", "60"))
US_BATCH_SIZE = int(os.getenv("US_BATCH_SIZE", "4"))
CRYPTO_BATCH_SIZE = int(os.getenv("CRYPTO_BATCH_SIZE", "3"))
TASI_BATCH_SIZE = int(os.getenv("TASI_BATCH_SIZE", "4"))

TASI_WORKERS = int(os.getenv("TASI_WORKERS", "2"))
TD_RPM_LIMIT = int(os.getenv("TD_RPM_LIMIT", "8"))

DB_PATH = os.getenv("DB_PATH", "/data/ai_pro_max.db")
SEND_TOP_ON_EMPTY = os.getenv("SEND_TOP_ON_EMPTY", "1").strip() in ("1", "true", "yes", "on")

SAHMK_UNIVERSE_TTL = int(os.getenv("SAHMK_UNIVERSE_TTL", str(7 * 86400)))
SAHMK_USE_HISTORICAL = os.getenv("SAHMK_USE_HISTORICAL", "0").strip() in ("1", "true", "yes", "on")

WEB_HOST = "0.0.0.0"
WEB_PORT = int(os.getenv("PORT", "8080"))

US_MIN_PRICE = 0.12
ALL_TIMEFRAMES = ["3m", "5m", "15m", "1h", "4h"]
STOP_LOSS_PCT = 2.0

TELEGRAM_API = "https://api.telegram.org"
SAHMK_API = "https://api.sahmk.sa/api/v1"
TWELVE_API = "https://api.twelvedata.com"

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
# US MARKET SESSION HELPER (4 SESSIONS)
# =========================================================

def get_us_session_label():
    now_utc = datetime.now(timezone.utc)
    month = now_utc.month
    et_offset = -4 if 3 <= month <= 11 else -5
    now_et = now_utc + timedelta(hours=et_offset)
    if now_et.weekday() >= 5:
        return "التداول الليلي"
    mins = now_et.hour * 60 + now_et.minute
    if 240 <= mins < 570:       # 04:00 - 09:30 ET
        return "قبل الافتتاح"
    if 570 <= mins < 960:       # 09:30 - 16:00 ET
        return "أثناء السوق"
    if 960 <= mins < 1200:      # 16:00 - 20:00 ET
        return "بعد الإغلاق"
    return "التداول الليلي"

# =========================================================
# TWELVE DATA RATE LIMITER
# =========================================================

class TwelveDataRateLimiter:
    def __init__(self, max_calls=8, period=60.0):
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
                wait_for = self.period - (now - self.calls[0]) + 0.3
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
# DUAL FONT SYSTEM (ARABIC + LATIN/SYMBOLS)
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

def draw_smart(draw, xy, text, size, fill, anchor="la", use_rtl=True):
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
# 1. SIGNAL CARD IMAGE (LIGHTHOUSE STYLE — 1600x1950)
# =========================================================

def draw_shield(draw, cx, cy, size, fill, outline):
    w = size * 0.44
    h = size * 0.50
    pts = [
        (cx - w, cy - h),
        (cx + w, cy - h),
        (cx + w, cy + h * 0.1),
        (cx, cy + h),
        (cx - w, cy + h * 0.1),
    ]
    draw.polygon(pts, fill=fill, outline=outline)

def create_signal_card(market, item, tf, result, events, hits):
    W, H = 1600, 1950
    img = Image.new("RGB", (W, H), "#0E100E")
    draw = ImageDraw.Draw(img)

    # تدرج دافئ داكن مطابق للصورة المرجعية
    for y in range(H):
        ratio = y / H
        r = int(34 * (1 - ratio) + 12 * ratio)
        g = int(33 * (1 - ratio) + 13 * ratio)
        b = int(20 * (1 - ratio) + 12 * ratio)
        draw.line([(0, y), (W, y)], fill=(r, g, b))

    is_up = result["change"] >= 0
    split_info = result.get("reverse_split")
    border_col = "#FF4757" if (split_info or not is_up) else "#2ED573"
    side_label = "SHORT" if (split_info or not is_up) else "LONG"
    side_color = "#FF4757" if side_label == "SHORT" else "#2ED573"

    # الإطار الخارجي المضيء
    draw.rounded_rectangle((28, 28, W - 28, H - 28), radius=42, outline=border_col, width=6)

    symbol = str(item["symbol"])
    name = str(item.get("name", symbol))

    if market == "US":
        sub_market = f"USA | {get_us_session_label()}"
    elif market == "TASI":
        sub_market = "TASI | السوق السعودي"
    else:
        sub_market = "CRYPTO | العملات الرقمية"

    # الرأس العلوي: الرمز يسار، التاريخ وسط، LONG/SHORT يمين
    draw_smart(draw, (85, 85), symbol, 64, "#FFFFFF", anchor="lm", use_rtl=False)
    draw_smart(draw, (85, 152), f"{sub_market} ({tf})", 38, "#F5B041", anchor="lm", use_rtl=True)

    now_str = datetime.now().strftime("%I:%M %p %d/%m/%y")
    draw_smart(draw, (W // 2, 105), now_str, 42, "#E5E7EB", anchor="mm", use_rtl=False)
    draw_smart(draw, (W - 85, 105), side_label, 52, side_color, anchor="rm", use_rtl=False)

    # شريط التنبيهات الذكية (قبل البمب / خبر إيجابي / تقسيم عكسي مع التاريخ)
    alerts = []
    if split_info:
        alerts.append(f"تقسيم عكسي قبل القسم ({split_info['ratio']}) | {split_info['date']}")
    if result.get("pre_pump"):
        alerts.append("وميض: قبل بمب قوي")
    if result.get("positive_news"):
        alerts.append("خبر إيجابي")
    if result.get("strong_liquidity"):
        alerts.append(f"سيولة قوية ({result.get('liquidity_score', 0):.0f}%)")

    if alerts:
        banner_bg = "#3A151B" if split_info else "#143524"
        banner_bd = "#FF4757" if split_info else "#2ED573"
        banner_fg = "#FF6B81" if split_info else "#2ED573"
        draw.rounded_rectangle((85, 210, W - 85, 290), radius=20, fill=banner_bg, outline=banner_bd, width=3)
        draw_smart(draw, (W // 2, 250), "  |  ".join(alerts[:2]), 38, banner_fg, anchor="mm", use_rtl=True)

    # الجدول المركزي للمؤشرات (RISK, MOMENTUM, ZONE, CONFIRMATION, VOLUME)
    label_x = 690
    val_x = 735
    y_cursor = 365
    row_step = 102

    # 1. RISK (3 دروع حسب مستوى المخاطرة)
    draw_smart(draw, (label_x, y_cursor), "RISK", 42, "#F3F4F6", anchor="rm", use_rtl=False)
    risk_shields = 1 if result["score"] >= 80 else (2 if result["score"] >= 55 else 3)
    for idx in range(3):
        scx = val_x + 36 + idx * 84
        s_fill = "#FF4757" if idx < risk_shields else "#2F3542"
        s_out = "#FF6B81" if idx < risk_shields else "#57606F"
        draw_shield(draw, scx, y_cursor, 68, s_fill, s_out)

    # 2. MOMENTUM / CHANGE %
    y_cursor += row_step
    draw_smart(draw, (label_x, y_cursor), "CHANGE %", 42, "#F3F4F6", anchor="rm", use_rtl=False)
    draw_smart(
        draw,
        (val_x, y_cursor),
        f"{result['change']:+.2f}%  (SCORE {result['score']}/100)",
        42,
        "#2ED573" if result["change"] >= 0 else "#FF4757",
        anchor="lm",
        use_rtl=False
    )

    # 3. ZONE (منطقة الدخول)
    y_cursor += row_step
    draw_smart(draw, (label_x, y_cursor), "ZONE", 42, "#F3F4F6", anchor="rm", use_rtl=False)
    draw_smart(
        draw,
        (val_x, y_cursor),
        f"{fmt_num(result['entry_low'])} - {fmt_num(result['entry_high'])}",
        44,
        "#F5B041",
        anchor="lm",
        use_rtl=False
    )

    # 4. CONFIRMATION (سعر التأكيد / السعر الحالي)
    y_cursor += row_step
    draw_smart(draw, (label_x, y_cursor), "CONFIRMATION", 42, "#F3F4F6", anchor="rm", use_rtl=False)
    draw_smart(draw, (val_x, y_cursor), fmt_num(result["price"]), 44, "#4DA6FF", anchor="lm", use_rtl=False)

    # 5. VOLUME (حجم الفوليوم ونشاطه)
    y_cursor += row_step
    draw_smart(draw, (label_x, y_cursor), "VOLUME", 42, "#F3F4F6", anchor="rm", use_rtl=False)
    vol_txt = f"{result['volume']:,.0f} ({result['volume_ratio']:.2f}x)" if result["volume"] > 0 else f"نشط ({result['volume_ratio']:.2f}x)"
    draw_smart(draw, (val_x, y_cursor), vol_txt, 42, "#E5E7EB", anchor="lm", use_rtl=True)

    # 6. مسار الأهداف الأربعة (1 - 4) + دائرة وقف الخسارة 2%
    targets = get_targets(market, symbol, tf)
    t_prices = []
    if targets and len(targets) >= 4:
        t_prices = [(t[1], bool(t[2])) for t in targets[:4]]
    else:
        step = result["atr"] * 0.5 if (result["atr"] and result["atr"] > 0) else result["price"] * 0.01
        t_prices = [(result["price"] + step * i, False) for i in range(1, 5)]

    track_start_y = y_cursor + 125
    circle_x = 640
    bar_x = 562
    circle_r = 38
    node_gap = 108

    # الخط الأخضر العمودي بجانب الأهداف الأربعة
    draw.rounded_rectangle(
        (bar_x, track_start_y - 30, bar_x + 12, track_start_y + node_gap * 3 + 30),
        radius=6,
        fill="#2ED573"
    )

    for idx, (tp_val, is_hit) in enumerate(t_prices):
        cy = track_start_y + idx * node_gap
        c_fill = "#20BF6B" if is_hit else "#2ED573"
        draw.ellipse((circle_x - circle_r, cy - circle_r, circle_x + circle_r, cy + circle_r), fill=c_fill)
        draw_smart(draw, (circle_x, cy), str(idx + 1), 38, "#FFFFFF", anchor="mm", use_rtl=False)
        draw_smart(draw, (circle_x + 75, cy), fmt_num(tp_val), 46, "#2ED573", anchor="lm", use_rtl=False)

    # دائرة وقف الخسارة 2% أسفل الأهداف
    sl_y = track_start_y + 4 * node_gap
    draw.ellipse(
        (circle_x - circle_r, sl_y - circle_r, circle_x + circle_r, sl_y + circle_r),
        fill="#7F8C8D",
        outline="#FF4757",
        width=6
    )
    draw_smart(draw, (circle_x + 75, sl_y), f"{fmt_num(result['stop_loss'])}  (SL 2%)", 44, "#D1D5DB", anchor="lm", use_rtl=False)

    # التذييل السفلي
    draw_smart(draw, (85, H - 235), "تحليل فني بالذكاء الاصطناعي", 36, "#E5E7EB", anchor="lm", use_rtl=True)

    draw.rounded_rectangle((85, H - 185, 560, H - 105), radius=16, fill="#3B5BFD")
    draw_smart(draw, (322, H - 145), "AI PRO MAX", 34, "#FFFFFF", anchor="mm", use_rtl=False)

    draw.rounded_rectangle((W - 430, H - 185, W - 85, H - 105), radius=16, fill="#F39C12")
    draw_smart(draw, (W - 257, H - 145), VERSION, 30, "#FFFFFF", anchor="mm", use_rtl=False)

    draw_smart(draw, (85, H - 62), f"{name[:42]}  |  EMA50: {fmt_num(result['ema'].get(50))}  |  RSI: {result['rsi']:.1f}" if result["rsi"] else name[:45], 26, "#9CA3AF", anchor="lm", use_rtl=True)

    out = io.BytesIO()
    img.save(out, format="PNG", optimize=False, compress_level=3)
    out.seek(0)
    out.name = f"{symbol}_{tf}.png"
    return out

# =========================================================
# 2. MULTI-TIMEFRAME RADAR BOARD (LIGHTHOUSE TABLE — 1600x1650)
# =========================================================

def create_radar_board(market, rows_data):
    """
    لوحة الرادار المجمّعة (مشابهة للصورة الثانية):
    تعرض أقوى الفرص المرتبة حسب % التغير مع دوائر الفريمات (3m, 5m, 15m, 1h, 4h) وسهم الاتجاه العام.
    """
    rows_to_draw = rows_data[:6]
    W = 1600
    H = 380 + max(1, len(rows_to_draw)) * 210
    img = Image.new("RGB", (W, H), "#17182B")
    draw = ImageDraw.Draw(img)

    if market == "US":
        title_sub = f"USA | {get_us_session_label()}"
    elif market == "TASI":
        title_sub = "TASI | السوق السعودي"
    else:
        title_sub = "CRYPTO | 1-USDT / 2-USD"

    draw_smart(draw, (W // 2, 65), "AI PRO MAX LIGHTHOUSE", 54, "#9CA3AF", anchor="mm", use_rtl=False)
    draw_smart(draw, (W // 2, 125), title_sub, 38, "#2ED573", anchor="mm", use_rtl=True)

    # ترويسة الأعمدة
    header_y = 215
    draw.line([(40, header_y - 35), (W - 40, header_y - 35)], fill="#2D304E", width=3)
    draw_smart(draw, (280, header_y), "SYMBOL", 34, "#E5E7EB", anchor="mm", use_rtl=False)
    draw_smart(draw, (860, header_y), "EVENTS (3m - 5m - 15m - 1h - 4h)", 34, "#E5E7EB", anchor="mm", use_rtl=False)
    draw_smart(draw, (1430, header_y), "TA (AI)", 34, "#E5E7EB", anchor="mm", use_rtl=False)
    draw.line([(40, header_y + 35), (W - 40, header_y + 35)], fill="#2D304E", width=3)

    now_t = datetime.now().strftime("%I:%M %p")
    now_d = datetime.now().strftime("%d/%m/%y")

    for idx, entry in enumerate(rows_to_draw):
        row_y = 350 + idx * 210
        item = entry["item"]
        tf_map = entry["tf_results"]
        best_res = entry["best"]
        sym = str(item["symbol"])

        # الوقت والتاريخ يسار
        draw_smart(draw, (115, row_y - 22), now_t, 28, "#D97706", anchor="mm", use_rtl=False)
        draw_smart(draw, (115, row_y + 18), now_d, 26, "#D97706", anchor="mm", use_rtl=False)

        # دائرة الرمز + اسم الرمز + نسبة التغير %
        is_up = best_res["change"] >= 0
        ring_col = "#2ED573" if is_up else "#FF4757"
        draw.ellipse((205, row_y - 38, 281, row_y + 38), fill="#23253E", outline=ring_col, width=5)
        draw_smart(draw, (243, row_y), sym[:3], 26, "#FFFFFF", anchor="mm", use_rtl=False)

        draw_smart(draw, (305, row_y - 22), sym, 36, "#FFFFFF", anchor="lm", use_rtl=False)
        draw_smart(
            draw,
            (305, row_y + 22),
            f"{best_res['change']:+.2f}%",
            30,
            "#2ED573" if is_up else "#FF4757",
            anchor="lm",
            use_rtl=False
        )

        # دوائر الفريمات الخمسة في المنتصف
        start_cx = 560
        gap_cx = 135
        r_node = 42
        for f_idx, tf_name in enumerate(ALL_TIMEFRAMES):
            cx = start_cx + f_idx * gap_cx
            r_obj = tf_map.get(tf_name)
            if r_obj:
                up_tf = r_obj["change"] >= 0
                c_fill = "#20BF6B" if up_tf else "#EB3B5A"
                sig_count = "3" if r_obj.get("pre_pump") else ("2" if r_obj.get("strong_liquidity") else "1")
                draw.ellipse((cx - r_node, row_y - r_node, cx + r_node, row_y + r_node), fill=c_fill, outline="#9CA3AF", width=3)
                draw_smart(draw, (cx, row_y - 6), sig_count, 32, "#FFFFFF", anchor="mm", use_rtl=False)
                draw_smart(draw, (cx - r_node + 6, row_y + r_node - 8), tf_name.upper(), 20, "#F3F4F6", anchor="lm", use_rtl=False)
            else:
                draw.ellipse((cx - r_node, row_y - r_node, cx + r_node, row_y + r_node), fill="#262842", outline="#4B5563", width=2)
                draw_smart(draw, (cx, row_y), tf_name, 22, "#9CA3AF", anchor="mm", use_rtl=False)

        # مثلث الاتجاه العام TA (AI) في اليمين
        tx = 1430
        if is_up:
            tri = [(tx, row_y - 45), (tx - 48, row_y + 40), (tx + 48, row_y + 40)]
            draw.polygon(tri, fill="#20BF6B")
            draw_smart(draw, (tx, row_y + 12), "1", 28, "#FFFFFF", anchor="mm", use_rtl=False)
        else:
            tri = [(tx, row_y + 45), (tx - 48, row_y - 40), (tx + 48, row_y - 40)]
            draw.polygon(tri, fill="#EB3B5A")
            draw_smart(draw, (tx, row_y - 12), "2", 28, "#FFFFFF", anchor="mm", use_rtl=False)

        draw.line([(40, row_y + 105), (W - 40, row_y + 105)], fill="#252742", width=2)

    out = io.BytesIO()
    img.save(out, format="PNG", optimize=False, compress_level=3)
    out.seek(0)
    out.name = f"{market}_RADAR.png"
    return out

# =========================================================
# HTTP, FAST WEBHOOK SERVER & TELEGRAM
# =========================================================

DEFAULT_HEADERS = {
    "User-Agent": "AI-PRO-MAX/15.0",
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
                    await asyncio.sleep(8.0 if use_td_limiter else 1.0 * (attempt + 1))
                    continue
                if response.status >= 500:
                    await asyncio.sleep(0.5 * (attempt + 1))
                    continue
                if response.status >= 400:
                    return None
                data = await response.json(content_type=None)
                if isinstance(data, dict) and data.get("code") == 429:
                    msg = str(data.get("message", "")).lower()
                    if "day" in msg or "daily" in msg:
                        set_td_daily_cooldown()
                        return None
                    await asyncio.sleep(8.0)
                    continue
                return data
        except Exception:
            await asyncio.sleep(0.4 * (attempt + 1))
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
    """إرسال الصورة ومعها اسم الرمز فقط قابل للنسخ بلمسة واحدة أسفلها."""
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
# REVERSE SPLITS DETECTOR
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
# UNIVERSES (Z -> A + RANDOM SHUFFLE | CRYPTO: 1-USDT, 2-USD)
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

def is_otc_us_item(symbol, exchange, mic_code, name):
    s = symbol.upper()
    ex = exchange.upper()
    mic = mic_code.upper()
    nm = name.upper()
    if "OTC" in ex or "OTC" in mic or "PINK" in ex or "QB" in ex or "QX" in ex:
        return True
    if "OVER THE COUNTER" in nm or "OTC MARKETS" in nm:
        return True
    if len(s) == 5 and s.endswith(("F", "Y")):
        return True
    return False

async def get_us_symbols(session, force_refresh=False):
    cached, updated_at = load_universe_with_age("US")
    if cached and not force_refresh and (time.time() - updated_at < 86400):
        return cached

    symbols = []
    seen = set()
    allowed = {"NASDAQ", "NYSE", "NYSE AMERICAN", "NYSE ARCA"}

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
                exchange = str(item.get("exchange", "")).strip().upper()
                mic_code = str(item.get("mic_code", "")).strip().upper()
                currency = str(item.get("currency", "")).strip().upper()
                name = str(item.get("name", symbol)).strip()
                if not symbol or symbol in seen:
                    continue
                if currency != "USD" or exchange not in allowed:
                    continue
                if is_otc_us_item(symbol, exchange, mic_code, name):
                    continue
                seen.add(symbol)
                symbols.append({"symbol": symbol, "name": name or symbol})

    if symbols:
        ordered = order_z_to_a_random(symbols)
        log.info("US symbols (Z->A random, no OTC): %s", len(ordered))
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
        if not sym or sym in seen:
            continue

        if "/" in sym:
            quote = sym.split("/", 1)[1].strip().upper()
            if quote == "USDT":
                seen.add(sym)
                usdt_list.append({"symbol": sym, "name": item.get("name") or sym})
            elif quote == "USD":
                seen.add(sym)
                usd_list.append({"symbol": sym, "name": item.get("name") or sym})
        else:
            if sym.endswith("USDT"):
                seen.add(sym)
                usdt_list.append({"symbol": sym, "name": item.get("name") or sym})
            elif sym.endswith("USD"):
                seen.add(sym)
                usd_list.append({"symbol": sym, "name": item.get("name") or sym})

    ordered = order_z_to_a_random(usdt_list) + order_z_to_a_random(usd_list)

    if ordered:
        log.info("CRYPTO symbols ordered (1-USDT=%s, 2-USD=%s | Z->A random)", len(usdt_list), len(usd_list))
        save_universe("CRYPTO", ordered)
        return ordered
    return cached

# =========================================================
# BARS FETCHING & SMART AGGREGATION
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
    out = {sym: {} for sym in symbols_list}
    if not TWELVE_KEY or not symbols_list or td_in_daily_cooldown():
        return out

    joined = ",".join(symbols_list)
    weight = len(symbols_list)

    params_1m = {
        "symbol": joined,
        "interval": "1min",
        "outputsize": 450,
        "apikey": TWELVE_KEY
    }
    if include_prepost:
        params_1m["prepost"] = "true"

    data_1m = await get_json(
        session,
        f"{TWELVE_API}/time_series",
        params=params_1m,
        use_td_limiter=True,
        td_weight=weight
    )
    if isinstance(data_1m, dict):
        raw_map = {symbols_list[0]: data_1m} if ("values" in data_1m and len(symbols_list) == 1) else data_1m

        for sym in symbols_list:
            entry = raw_map.get(sym)
            if isinstance(entry, dict) and entry.get("values"):
                bars_1m = _parse_td_values(entry["values"])
                if len(bars_1m) >= 90:
                    out[sym]["3m"] = aggregate_bars(bars_1m, 3)
                if len(bars_1m) >= 150:
                    out[sym]["5m"] = aggregate_bars(bars_1m, 5)
                if len(bars_1m) >= 450:
                    out[sym]["15m"] = aggregate_bars(bars_1m, 15)
                elif len(bars_1m) >= 150:
                    agg15 = aggregate_bars(bars_1m, 15)
                    if len(agg15) >= 30:
                        out[sym]["15m"] = agg15

    params_1h = {
        "symbol": joined,
        "interval": "1h",
        "outputsize": 200,
        "apikey": TWELVE_KEY
    }
    if include_prepost:
        params_1h["prepost"] = "true"

    data_1h = await get_json(
        session,
        f"{TWELVE_API}/time_series",
        params=params_1h,
        use_td_limiter=True,
        td_weight=weight
    )
    if isinstance(data_1h, dict):
        raw_map_h = {symbols_list[0]: data_1h} if ("values" in data_1h and len(symbols_list) == 1) else data_1h

        for sym in symbols_list:
            entry = raw_map_h.get(sym)
            if isinstance(entry, dict) and entry.get("values"):
                bars_1h = _parse_td_values(entry["values"])
                if len(bars_1h) >= 30:
                    out[sym]["1h"] = bars_1h
                agg4h = aggregate_bars(bars_1h, 4)
                if len(agg4h) >= 30:
                    out[sym]["4h"] = agg4h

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
            if len(bars) >= 30:
                result_tfs["15m"] = bars
                agg1h = aggregate_bars(bars, 4)
                if len(agg1h) >= 30:
                    result_tfs["1h"] = agg1h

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
    if len(ticks) >= 30:
        for tf_name, fac in (("3m", 1), ("5m", 1), ("15m", 2), ("1h", 4), ("4h", 8)):
            if tf_name not in result_tfs:
                agg = aggregate_bars(ticks, fac)
                if len(agg) >= 30:
                    result_tfs[tf_name] = agg
                elif tf_name in ("3m", "5m"):
                    result_tfs[tf_name] = ticks

    return result_tfs

# =========================================================
# INDICATORS, ENTRY ZONE, 2% STOP LOSS, LIQUIDITY & PRE-PUMP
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

def calculate_liquidity(price, volume_ratio, buyer_proxy, current_vwap, accumulation):
    liq = 18.0
    if volume_ratio >= 3.0:
        liq += 35
    elif volume_ratio >= 2.0:
        liq += 28
    elif volume_ratio >= 1.5:
        liq += 20
    elif volume_ratio >= 1.0:
        liq += 12

    if buyer_proxy >= 80:
        liq += 25
    elif buyer_proxy >= 65:
        liq += 18
    elif buyer_proxy >= 50:
        liq += 10

    if current_vwap and price >= current_vwap:
        liq += 12
    if accumulation:
        liq += 10

    liq_score = min(100.0, liq)
    strong_liquidity = (volume_ratio >= 1.2 and buyer_proxy >= 50 and liq_score >= 45)
    return liq_score, strong_liquidity

def calculate_score(price, change_pct, current_rsi, current_vwap, emas, volume_ratio, buyer_proxy, accumulation, near_weekly, pre_pump, positive_news):
    score = 15

    if change_pct >= 20.0:
        score += 25
    elif change_pct >= 10.0:
        score += 20
    elif change_pct >= 5.0:
        score += 15
    elif change_pct >= 1.5:
        score += 10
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
        score += 14
    elif buyer_proxy >= 65:
        score += 10
    elif buyer_proxy >= 50:
        score += 6

    above_emas = sum(1 for v in emas.values() if v is not None and price >= v)
    score += above_emas * 4

    if current_vwap and price >= current_vwap:
        score += 8
    if accumulation:
        score += 6
    if near_weekly:
        score += 8
    if pre_pump:
        score += 10
    if positive_news:
        score += 8
    if current_rsi is not None and (20 <= current_rsi <= 35 or current_rsi >= 55):
        score += 4

    return max(10, min(100, int(round(score))))

def analyze(bars, tf="15m", split_info=None):
    if len(bars) < 30:
        return None

    closes = [x["close"] for x in bars]
    volumes = [x["volume"] for x in bars]
    price = closes[-1]
    previous = closes[-2]

    current_rsi = rsi(closes)
    current_atr = atr(bars)
    current_vwap = vwap(bars, tf)
    emas = {p: ema(closes, p) for p in (10, 14, 25, 50)}

    avg_volume = sum(volumes[-21:-1]) / 20
    if avg_volume > 0 and volumes[-1] > 0:
        volume_ratio = volumes[-1] / avg_volume
    else:
        ranges = [max(x["high"] - x["low"], 1e-9) for x in bars[-21:-1]]
        avg_rng = sum(ranges) / len(ranges) if ranges else 1e-9
        cur_rng = max(bars[-1]["high"] - bars[-1]["low"], 1e-9)
        volume_ratio = max(0.35, min(3.5, cur_rng / avg_rng))

    support = min(x["low"] for x in bars[-30:])
    resistance = max(x["high"] for x in bars[-30:])

    w_count = weekly_candles_count(tf)
    weekly_slice = bars[-(w_count + 1):-1] if len(bars) > 5 else bars[:-1]
    weekly_resistance = max(x["high"] for x in weekly_slice) if weekly_slice else resistance

    dist_to_weekly = ((weekly_resistance - price) / weekly_resistance) * 100 if weekly_resistance > 0 else 999
    near_weekly_breakout = (0 < dist_to_weekly <= 4.0) and (price >= previous)

    recent_range = max(x["high"] for x in bars[-8:]) - min(x["low"] for x in bars[-8:])
    accumulation = (current_atr is not None and recent_range <= current_atr * 2.5 and volume_ratio >= 1.0)

    candle_range = max(bars[-1]["high"] - bars[-1]["low"], 1e-9)
    buyer_proxy = ((bars[-1]["close"] - bars[-1]["low"]) / candle_range) * 100

    liquidity_score, strong_liquidity = calculate_liquidity(
        price, volume_ratio, buyer_proxy, current_vwap, accumulation
    )

    change_pct = ((price / previous) - 1) * 100 if previous else 0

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

    score = calculate_score(
        price, change_pct, current_rsi, current_vwap, emas,
        volume_ratio, buyer_proxy, accumulation, near_weekly_breakout, pre_pump, positive_news
    )

    return {
        "price": price,
        "previous": previous,
        "change": change_pct,
        "rsi": current_rsi,
        "atr": current_atr,
        "vwap": current_vwap,
        "ema": emas,
        "volume": volumes[-1],
        "volume_ratio": volume_ratio,
        "support": support,
        "resistance": resistance,
        "weekly_resistance": weekly_resistance,
        "near_weekly_breakout": near_weekly_breakout,
        "accumulation": accumulation,
        "liquidity_score": liquidity_score,
        "strong_liquidity": strong_liquidity,
        "pre_pump": pre_pump,
        "positive_news": positive_news,
        "reverse_split": split_info,
        "entry_low": entry_low,
        "entry_high": entry_high,
        "stop_loss": stop_loss,
        "buyer_proxy": buyer_proxy,
        "score": score
    }

# =========================================================
# TARGETS 1-20 & EVENTS
# =========================================================

def create_targets(market, symbol, tf, price, current_atr):
    if not current_atr or current_atr <= 0:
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
        target_price = price + current_atr * 0.5 * number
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
        events.append(f"سيولة قوية ({result.get('liquidity_score', 0):.0f}%)")

    if result["near_weekly_breakout"]:
        events.append("قبل اختراق مقاومة أسبوعية")

    old_ema = old.get("ema", {})
    for period, value in result["ema"].items():
        if value is None:
            continue
        was_above = old_ema.get(str(period))
        is_above = price >= value
        if was_above is not None and was_above != is_above:
            events.append(f"اختراق EMA{period} للأعلى" if is_above else f"كسر EMA{period} للأسفل")

    if result["volume_ratio"] >= 1.35:
        events.append(f"نشاط حجم مرتفع ({result['volume_ratio']:.2f}x)")

    if result["accumulation"] and not old.get("accumulation", False):
        events.append("احتمال تجميع سعري")

    if result["vwap"] and old.get("price", price) < result["vwap"] <= price:
        events.append("اختراق VWAP للأعلى")
    elif result["vwap"] and old.get("price", price) > result["vwap"] >= price:
        events.append("كسر VWAP للأسفل")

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
# FAST PARALLEL SCAN & SEND (RADAR + SIGNAL CARD + COPYABLE SYMBOL)
# =========================================================

async def send_signal_card_msg(session, market, item, tf, result, events, hits):
    token, chat = bot_details(market)
    if not token or not chat:
        return False
    try:
        photo = await asyncio.to_thread(create_signal_card, market, item, tf, result, events, hits)
        return await telegram_photo_with_copyable_symbol(session, token, chat, photo, item["symbol"])
    except Exception as exc:
        log.exception("Signal card render error: %s", exc)
        return False

async def send_radar_msg(session, market, radar_rows):
    token, chat = bot_details(market)
    if not token or not chat or not radar_rows:
        return False
    try:
        photo = await asyncio.to_thread(create_radar_board, market, radar_rows)
        top_sym = radar_rows[0]["item"]["symbol"]
        return await telegram_photo_with_copyable_symbol(session, token, chat, photo, top_sym)
    except Exception as exc:
        log.exception("Radar render error: %s", exc)
        return False

def evaluate_bars_dict(market, item, tf_bars_dict):
    symbol = item["symbol"]
    split_info = get_reverse_split_alert(market, symbol, item)
    messages = []
    best_candidate = None
    tf_results = {}

    for tf in ALL_TIMEFRAMES:
        bars = tf_bars_dict.get(tf)
        if not bars or len(bars) < 30:
            continue
        result = analyze(bars, tf, split_info=split_info)
        if not result:
            continue
        if market == "US" and result["price"] < US_MIN_PRICE:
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
            msgs, best, r_entry = evaluate_bars_dict(market, item, batch_bars.get(item["symbol"], {}))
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
                return evaluate_bars_dict(market, item, tfs_dict)

        tasi_res = await asyncio.gather(*(scan_tasi_item(it) for it in batch), return_exceptions=True)
        for res in tasi_res:
            if isinstance(res, tuple):
                msgs, best, r_entry = res
                reports.extend(msgs)
                if best:
                    candidates.append(best)
                if r_entry:
                    radar_rows.append(r_entry)

    # ترتيب الأكثر ارتفاعاً (الأعلى نسبة صعود إلى الأقل)
    reports.sort(key=lambda x: (x[2]["change"], x[2]["score"]), reverse=True)
    candidates.sort(key=lambda x: (x[2]["change"], x[2]["score"]), reverse=True)
    radar_rows.sort(key=lambda x: (x["best"]["change"], x["best"]["score"]), reverse=True)

    if not reports and SEND_TOP_ON_EMPTY and candidates:
        f_item, f_tf, f_res, f_ev, f_hits = candidates[0]
        f_events = list(f_ev) if f_ev else ["متابعة الدفعة الحالية"]
        reports.append((f_item, f_tf, f_res, f_events, f_hits))

    set_cursor(market, 0 if end >= len(symbols) else end)

    # 1. إرسال لوحة الرادار المجمعة لأقوى فرص الدفعة
    sent = 0
    if radar_rows:
        if await send_radar_msg(session, market, radar_rows):
            sent += 1

    # 2. إرسال بطاقة الصفقة التفصيلية لأعلى 2 فرص صعوداً + الرمز القابل للنسخ
    top_reports = reports[:2]
    send_results = await asyncio.gather(
        *(send_signal_card_msg(session, market, it, tf, res, ev, h) for it, tf, res, ev, h in top_reports),
        return_exceptions=True
    )
    sent += sum(1 for x in send_results if x is True)

    log.info("%s scanned %s/%s | reports=%s | sent=%s", market, end, len(symbols), len(reports), sent)

# =========================================================
# MAIN LOOP (24/7)
# =========================================================

async def main():
    db()
    await asyncio.to_thread(ensure_fonts)
    connector = aiohttp.TCPConnector(limit=40, ttl_dns_cache=600)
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
                    sleep_for = max(5, SCAN_SECONDS - int(elapsed))
                    log.info("Cycle done in %.1fs | Next scan in %s seconds", elapsed, sleep_for)
                    await asyncio.sleep(sleep_for)

                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception("MAIN LOOP ERROR")
                    await asyncio.sleep(3)
        finally:
            await runner.cleanup()

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.info("Bot stopped manually")