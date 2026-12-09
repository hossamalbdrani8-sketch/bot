
import os
import io
import sys
import re
import json
import time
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
# AI PRO MAX V13 — CLEAN 24/7 ULTRA HD TERMINAL + WEBHOOK
# US (NO OTC) + TASI (SAHMK CACHED & RATE-SAFE) + CRYPTO
# =========================================================

APP = "AI PRO MAX"
VERSION = "V13 ULTRA HD"

SCAN_SECONDS = int(os.getenv("SCAN_SECONDS", "180"))
US_BATCH_SIZE = int(os.getenv("US_BATCH_SIZE", "8"))

# حماية باقة SAHMK FREE: سهم واحد كل 15 دقيقة
TASI_BATCH_SIZE = 1
TASI_SCAN_SECONDS = max(900, int(os.getenv("TASI_SCAN_SECONDS", "900")))

CRYPTO_BATCH_SIZE = int(os.getenv("CRYPTO_BATCH_SIZE", "1"))

WORKERS = int(os.getenv("WORKERS", "4"))
CRYPTO_WORKERS = int(os.getenv("CRYPTO_WORKERS", "1"))
TD_RPM_LIMIT = int(os.getenv("TD_RPM_LIMIT", "8"))
DB_PATH = os.getenv("DB_PATH", "/data/ai_pro_max.db")

SEND_TOP_ON_EMPTY = os.getenv(
    "SEND_TOP_ON_EMPTY", "1"
).strip().lower() in ("1", "true", "yes", "on")

# =========================================================
# SAHMK PROTECTION
# =========================================================

SAHMK_UNIVERSE_TTL = int(
    os.getenv("SAHMK_UNIVERSE_TTL", str(7 * 86400))
)

SAHMK_USE_HISTORICAL = False

SAHMK_DAILY_SAFE_LIMIT = 96

SAHMK_COOLDOWN_UNTIL = 0.0

WEB_HOST = "0.0.0.0"
WEB_PORT = int(os.getenv("PORT", "8080"))

US_MIN_PRICE = 0.12

US_TIMEFRAMES = ["15m", "1h", "4h"]

TASI_TIMEFRAMES = ["1h"]

CRYPTO_TIMEFRAMES = ["1h"]

# المفاتيح كما هي

SIFTING_KEY = os.getenv("SIFTING_API_KEY", "")
SAHMK_KEY = os.getenv("SAHMK_API_KEY", "")
TWELVE_KEY = os.getenv("TWELVEDATA_API_KEY", "")

US_BOT = os.getenv("US_TOKEN", "")
TASI_BOT = os.getenv("TASI_TOKEN", "")
CRYPTO_BOT = os.getenv("CRYPTO_TOKEN", "")

GENERAL_CHAT = os.getenv("CHAT_ID", "")

US_CHAT = os.getenv("US_CHAT_ID", "") or GENERAL_CHAT
TASI_CHAT = os.getenv("TASI_CHAT_ID", "") or GENERAL_CHAT
CRYPTO_CHAT = os.getenv("CRYPTO_CHAT_ID", "") or GENERAL_CHAT

CRYPTO_QUOTES = {"USD", "USDT"}

TELEGRAM_API = "https://api.telegram.org"
SAHMK_API = "https://api.sahmk.sa/api/v1"
SIFTING_API = "https://api.sifting.io"
TWELVE_API = "https://api.twelvedata.com"

WIDTH = 2400
HEIGHT = 3000

logging.basicConfig(
    level=logging.INFO,
    stream=sys.stdout,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

log = logging.getLogger("AIPROMAX")

# =========================================================
# TWELVE DATA RATE LIMITER
# =========================================================

class TwelveDataRateLimiter:

    def __init__(self, max_calls=8, period=60.0):
        self.max_calls = max(1, max_calls)
        self.period = period
        self.calls = deque()
        self._lock = asyncio.Lock()

    async def acquire(self):

        async with self._lock:

            now = time.monotonic()

            while self.calls and (
                now - self.calls[0]
            ) >= self.period:
                self.calls.popleft()

            if len(self.calls) >= self.max_calls:

                wait_for = (
                    self.period -
                    (now - self.calls[0]) +
                    0.3
                )

                if wait_for > 0:
                    log.info(
                        "TwelveData rate guard: waiting %.1fs",
                        wait_for
                    )
                    await asyncio.sleep(wait_for)

            now_after = time.monotonic()

            while self.calls and (
                now_after - self.calls[0]
            ) >= self.period:
                self.calls.popleft()

            self.calls.append(now_after)


td_limiter = TwelveDataRateLimiter(
    max_calls=TD_RPM_LIMIT,
    period=60.0
)

# =========================================================
# DATABASE
# =========================================================

def db():

    os.makedirs(
        os.path.dirname(DB_PATH) or ".",
        exist_ok=True
    )

    con = sqlite3.connect(DB_PATH, timeout=30)

    con.execute("PRAGMA journal_mode=WAL;")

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
        DO UPDATE SET
            data=excluded.data,
            updated=excluded.updated
    """, (
        market,
        symbol,
        tf,
        json.dumps(data),
        time.time()
    ))

    con.commit()
    con.close()


def get_cursor(market):

    con = db()

    row = con.execute(
        "SELECT position FROM cursors WHERE market=?",
        (market,)
    ).fetchone()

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
        DO UPDATE SET
            symbols_json=excluded.symbols_json,
            updated=excluded.updated
    """, (
        market,
        json.dumps(symbols),
        time.time()
    ))

    con.commit()
    con.close()


def load_universe_with_age(market):

    con = db()

    row = con.execute(
        "SELECT symbols_json, updated FROM universes WHERE market=?",
        (market,)
    ).fetchone()

    con.close()

    if not row:
        return [], 0.0

    try:

        data = json.loads(row[0])
        updated = float(row[1] or 0.0)

        return (
            data if isinstance(data, list) else [],
            updated
        )

    except Exception:
        return [], 0.0


def load_universe(market):

    symbols, _ = load_universe_with_age(market)

    return symbols


def store_live_tick(market, symbol, o, h, l, c, v):

    con = db()

    now_ts = time.time()

    con.execute("""
        INSERT OR REPLACE INTO live_ticks
        VALUES(?,?,?,?,?,?,?,?)
    """, (
        market,
        symbol,
        now_ts,
        float(o),
        float(h),
        float(l),
        float(c),
        float(v)
    ))

    con.execute("""
        DELETE FROM live_ticks
        WHERE market=? AND symbol=? AND ts NOT IN (
            SELECT ts FROM live_ticks
            WHERE market=? AND symbol=?
            ORDER BY ts DESC LIMIT 200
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
# 24/7 SCHEDULE
# =========================================================

def is_market_open(market):

    return market in ("US", "TASI", "CRYPTO")


# =========================================================
# FONT & DASHBOARD IMAGE
# =========================================================

def load_font(size):

    script_dir = os.path.dirname(os.path.abspath(__file__))

    paths = [
        os.path.join(script_dir, "NotoNaskhArabic-Bold.ttf"),
        "/tmp/NotoNaskhArabic-Bold.ttf",
        "/usr/share/fonts/truetype/noto/NotoNaskhArabic-Bold.ttf",
        "/usr/share/fonts/opentype/noto/NotoNaskhArabic-Bold.ttf",
        "/usr/local/share/fonts/NotoNaskhArabic-Bold.ttf",
        "/usr/share/fonts/truetype/noto/NotoNaskhArabic-Regular.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
        "/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf"
    ]

    for path in paths:

        if path and os.path.exists(path):

            try:
                return ImageFont.truetype(path, size)
            except Exception:
                pass

    return ImageFont.load_default()


def draw_rtl(draw, xy, text, font, fill, anchor="ra"):

    draw.text(
        xy,
        rtl(text),
        font=font,
        fill=fill,
        anchor=anchor
    )


def money(value, market):

    currency = "SAR" if market == "TASI" else "USD"

    if value >= 100:
        decimals = 2
    elif value >= 1:
        decimals = 4
    else:
        decimals = 6

    return f"{value:,.{decimals}f} {currency}"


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


def create_dashboard(market, item, tf, result, events, hits):

    image = Image.new("RGB", (WIDTH, HEIGHT), "#06101E")

    draw = ImageDraw.Draw(image)

    price_font = load_font(120)
    symbol_font = load_font(82)
    section_font = load_font(68)
    data_font = load_font(54)
    target_font = load_font(50)
    title_font = load_font(82)
    badge_font = load_font(54)
    footer_font = load_font(50)

    is_up = result["change"] > 0
    is_down = result["change"] < 0

    score = result["score"]

    is_pre_pump = result.get("pre_pump", False)
    strong_liq = result.get("strong_liquidity", False)

    white = "#F7FAFF"
    green = "#18E082"
    green_soft = "#0E3126"
    green_border = "#22D480"

    red = "#FF4D64"
    red_soft = "#36111C"
    red_border = "#F54960"

    navy_header = "#0E2340"
    navy_panel = "#0C1A2F"
    navy_card = "#122642"
    navy_border = "#26456C"

    muted = "#B2C6DE"
    gold = "#FFD15C"
    gold_soft = "#2E2510"

    accent_main = (
        green if (is_up or is_pre_pump)
        else (red if is_down else gold)
    )

    accent_bg = (
        green_soft if (is_up or is_pre_pump)
        else (red_soft if is_down else "#2C2512")
    )

    accent_border = (
        green_border if (is_up or is_pre_pump)
        else (red_border if is_down else gold)
    )

    score_color = (
        green if score >= 75
        else (gold if score >= 45 else muted)
    )

    score_bg = (
        green_soft if score >= 75
        else (gold_soft if score >= 45 else navy_card)
    )

    market_name = {
        "US": "السوق الأمريكي",
        "TASI": "السوق السعودي",
        "CRYPTO": "العملات الرقمية"
    }.get(market, market)

    currency = "SAR" if market == "TASI" else "USD"

    price = result["price"]

    direction = (
        "صاعد" if is_up
        else ("هابط" if is_down else "مستقر")
    )

    def panel_box(
        x1, y1, x2, y2,
        fill=navy_panel,
        outline=navy_border,
        width=3
    ):

        draw.rounded_rectangle(
            (x1, y1, x2, y2),
            radius=32,
            fill=fill,
            outline=outline,
            width=width
        )

    panel_box(
        50, 35, WIDTH - 50, 205,
        fill=navy_header,
        outline=accent_border,
        width=4
    )

    draw.text(
        (WIDTH - 95, 120),
        "AI PRO MAX",
        font=title_font,
        fill=white,
        anchor="rm"
    )

    draw_rtl(
        draw,
        (95, 120),
        f"{market_name} | {tf}",
        badge_font,
        accent_main,
        anchor="lm"
    )

    panel_box(
        50, 225, WIDTH - 50, 825,
        fill=navy_panel,
        outline=accent_border,
        width=4
    )

    symbol = str(item["symbol"])
    name = str(item.get("name", symbol))

    draw_rtl(
        draw,
        (WIDTH - 95, 305),
        f"{name} ({symbol})",
        symbol_font,
        white,
        anchor="ra"
    )

    draw.rounded_rectangle(
        (95, 290, 520, 395),
        radius=22,
        fill=accent_bg,
        outline=accent_border,
        width=3
    )

    draw_rtl(
        draw,
        (307, 342),
        f"{direction} {result['change']:+.2f}%",
        data_font,
        accent_main,
        anchor="mm"
    )

    draw.rounded_rectangle(
        (545, 290, 1025, 395),
        radius=22,
        fill=score_bg,
        outline=score_color,
        width=3
    )

    draw_rtl(
        draw,
        (785, 342),
        f"الأفضلية: {score}/100",
        data_font,
        score_color,
        anchor="mm"
    )

    price_text = (
        f"{price:,.4f} {currency}"
        if price >= 1
        else f"{price:,.6f} {currency}"
    )

    draw.text(
        (WIDTH // 2, 515),
        price_text,
        font=price_font,
        fill=accent_main,
        anchor="mm"
    )

    active_alerts = []

    if is_pre_pump:
        active_alerts.append("وميض: قبل بمب قوي")

    if strong_liq:
        active_alerts.append("سيولة قوية")

    if hits:
        hit_nums = ", ".join(
            f"#{n}" for n, _ in hits
        )
        active_alerts.append(f"تحقق هدف {hit_nums}")

    active_alerts.extend(events)

    alert_banner = (
        "  |  ".join(active_alerts[:2])
        if active_alerts
        else f"مقاومة أسبوعية: {result['weekly_resistance']:.4f}"
    )

    banner_color = (
        green
        if (
            is_pre_pump
            or strong_liq
            or result["near_weekly_breakout"]
            or hits
            or events
        )
        else gold
    )

    draw.rounded_rectangle(
        (95, 625, WIDTH - 95, 715),
        radius=18,
        fill=(
            green_soft
            if (is_pre_pump or result["near_weekly_breakout"])
            else navy_card
        ),
        outline=(
            green_border
            if (is_pre_pump or result["near_weekly_breakout"])
            else navy_border
        ),
        width=2
    )

    draw_rtl(
        draw,
        (WIDTH // 2, 670),
        alert_banner,
        data_font,
        banner_color,
        anchor="mm"
    )

    draw_rtl(
        draw,
        (WIDTH - 95, 765),
        f"السوق: {market_name}   •   الفاصل: {tf}",
        data_font,
        muted,
        anchor="ra"
    )

    draw_rtl(
        draw,
        (95, 765),
        f"مقاومة أسبوعية: {result['weekly_resistance']:.4f}",
        data_font,
        green if result["near_weekly_breakout"] else gold,
        anchor="la"
    )

    panel_box(
        50, 845, WIDTH - 50, 1445,
        fill=navy_panel,
        outline=navy_border,
        width=3
    )

    draw_rtl(
        draw,
        (WIDTH - 95, 875),
        "بيانات السيولة والمؤشرات",
        section_font,
        gold,
        anchor="ra"
    )

    liq_text = (
        f"قوية ({result.get('liquidity_score', 0):.0f}%)"
        if strong_liq
        else f"متوسطة ({result.get('liquidity_score', 0):.0f}%)"
    )

    metrics = [
        ("الفوليوم", f"{result['volume']:,.0f}", white, False),
        (
            "نشاط الفوليوم",
            f"{result['volume_ratio']:.2f}x",
            green if result["volume_ratio"] >= 1.4 else white,
            False
        ),
        (
            "RSI",
            f"{result['rsi']:.2f}" if result["rsi"] is not None else "--",
            green if (result["rsi"] and result["rsi"] >= 20) else white,
            False
        ),
        (
            "VWAP",
            f"{result['vwap']:.4f}" if result["vwap"] is not None else "--",
            white,
            False
        ),
        (
            "قوة المشترين",
            f"{result['buyer_proxy']:.1f}%",
            green if result["buyer_proxy"] >= 50 else red,
            False
        ),
        (
            "السيولة",
            liq_text,
            green if strong_liq else muted,
            True
        )
    ]

    col_widths = 730
    col_gap = 30
    start_x_right = WIDTH - 95

    for idx, (
        label,
        val_str,
        val_color,
        is_arabic_val
    ) in enumerate(metrics):

        row = idx // 3
        col = idx % 3

        box_x2 = (
            start_x_right -
            col * (col_widths + col_gap)
        )

        box_x1 = box_x2 - col_widths

        box_y1 = 970 + row * 225
        box_y2 = box_y1 + 195

        draw.rounded_rectangle(
            (box_x1, box_y1, box_x2, box_y2),
            radius=22,
            fill=navy_card,
            outline=navy_border,
            width=2
        )

        draw_rtl(
            draw,
            (box_x2 - 24, box_y1 + 18),
            label,
            data_font,
            muted,
            anchor="ra"
        )

        if is_arabic_val:

            draw_rtl(
                draw,
                ((box_x1 + box_x2) // 2, box_y1 + 142),
                str(val_str),
                data_font,
                val_color,
                anchor="mm"
            )

        else:

            draw.text(
                ((box_x1 + box_x2) // 2, box_y1 + 142),
                str(val_str),
                font=data_font,
                fill=val_color,
                anchor="mm"
            )

    panel_box(
        50, 1465, WIDTH - 50, 1825,
        fill=navy_panel,
        outline=navy_border,
        width=3
    )

    draw_rtl(
        draw,
        (WIDTH - 95, 1490),
        "الدعم والمقاومة و EMA",
        section_font,
        gold,
        anchor="ra"
    )

    draw.rounded_rectangle(
        (1235, 1580, WIDTH - 95, 1685),
        radius=20,
        fill=red_soft,
        outline=red_border,
        width=2
    )

    draw_rtl(
        draw,
        (WIDTH - 125, 1632),
        f"المقاومة: {result['resistance']:.4f}",
        data_font,
        red,
        anchor="rm"
    )

    draw.rounded_rectangle(
        (95, 1580, 1205, 1685),
        radius=20,
        fill=green_soft,
        outline=green_border,
        width=2
    )

    draw_rtl(
        draw,
        (1175, 1632),
        f"الدعم: {result['support']:.4f}",
        data_font,
        green,
        anchor="rm"
    )

    ema_items = [
        f"EMA{p}: {v:.4f}"
        for p, v in result["ema"].items()
        if v is not None
    ]

    ema_summary = (
        "  |  ".join(ema_items)
        if ema_items
        else "EMA: --"
    )

    draw.text(
        (WIDTH // 2, 1755),
        ema_summary,
        font=data_font,
        fill=white,
        anchor="mm"
    )

    panel_box(
        50, 1845, WIDTH - 50, 2855,
        fill=navy_panel,
        outline=navy_border,
        width=3
    )

    draw_rtl(
        draw,
        (WIDTH - 95, 1872),
        "الأهداف العشرون (1 - 20)",
        section_font,
        gold,
        anchor="ra"
    )

    targets = get_targets(market, symbol, tf)

    if targets:

        col_w = 1120
        col_gap_t = 60
        row_h = 86
        base_y = 1972

        for idx, (
            number,
            target_price,
            hit
        ) in enumerate(targets[:20]):

            col = idx // 10
            row = idx % 10

            x2 = (
                WIDTH - 95 -
                col * (col_w + col_gap_t)
            )

            x1 = x2 - col_w

            y1 = base_y + row * row_h
            y2 = y1 + 74

            row_fill = green_soft if hit else navy_card
            row_outline = green_border if hit else navy_border
            text_color = green if hit else white

            status_mark = "✓" if hit else "•"

            draw.rounded_rectangle(
                (x1, y1, x2, y2),
                radius=16,
                fill=row_fill,
                outline=row_outline,
                width=2
            )

            draw_rtl(
                draw,
                (x2 - 22, y1 + 37),
                f"{status_mark} هدف {number:02d}: {money(target_price, market)}",
                target_font,
                text_color,
                anchor="rm"
            )

    else:

        draw_rtl(
            draw,
            (WIDTH - 95, 2080),
            "تنتظر اكتمال بيانات ATR",
            data_font,
            muted,
            anchor="ra"
        )

    draw.line(
        (65, 2875, WIDTH - 65, 2875),
        fill=navy_border,
        width=3
    )

    draw.text(
        (WIDTH - 95, 2925),
        "AI PRO MAX V13 ULTRA HD",
        font=footer_font,
        fill=accent_main,
        anchor="rm"
    )

    draw.text(
        (95, 2925),
        datetime.now().strftime("%Y-%m-%d  %H:%M:%S"),
        font=footer_font,
        fill=muted,
        anchor="lm"
    )

    output = io.BytesIO()

    image.save(
        output,
        format="PNG",
        optimize=True
    )

    output.seek(0)
    output.name = f"{symbol}_{tf}.png"

    return output


# =========================================================
# HTTP, WEBHOOK SERVER & TELEGRAM
# =========================================================

DEFAULT_HEADERS = {
    "User-Agent": "AI-PRO-MAX/13.0",
    "Accept": "application/json,text/plain,*/*"
}


def sahmk_in_cooldown():

    return time.time() < SAHMK_COOLDOWN_UNTIL


def sahmk_retry_seconds(body, retry_after=None):

    """
    قراءة مدة الحظر من رسالة SAHMK.
    يدعم seconds / minutes / hours / days.
    """

    if retry_after:

        try:
            value = int(retry_after)

            if value > 0:
                return value

        except Exception:
            pass

    text_body = str(body or "")

    patterns = [
        r"Expected available in\s*\(?\s*(\d+)\s*(seconds?|secs?)",
        r"Expected available in\s*\(?\s*(\d+)\s*(minutes?|mins?)",
        r"Expected available in\s*\(?\s*(\d+)\s*(hours?|hrs?)",
        r"Expected available in\s*\(?\s*(\d+)\s*(days?)",
        r"available in\s*\(?\s*(\d+)\s*(seconds?|minutes?|hours?|days?)",
        r"retry after\s*(\d+)"
    ]

    for pattern in patterns:

        match = re.search(
            pattern,
            text_body,
            re.IGNORECASE
        )

        if not match:
            continue

        amount = int(match.group(1))

        if len(match.groups()) >= 2:

            unit = match.group(2).lower()

            if unit.startswith(("second", "sec")):
                return max(60, amount)

            if unit.startswith(("minute", "min")):
                return max(60, amount * 60)

            if unit.startswith(("hour", "hr")):
                return max(60, amount * 3600)

            if unit.startswith("day"):
                return max(60, amount * 86400)

        return max(60, amount)

    # عند استنفاد الحد اليومي: انتظار 24 ساعة
    return 86400


def set_sahmk_cooldown(seconds=86400):

    global SAHMK_COOLDOWN_UNTIL

    seconds = max(60, int(seconds))

    SAHMK_COOLDOWN_UNTIL = max(
        SAHMK_COOLDOWN_UNTIL,
        time.time() + seconds
    )

    log.warning(
        "SAHMK COOLDOWN ENABLED | seconds=%s | until=%s",
        seconds,
        datetime.fromtimestamp(
            SAHMK_COOLDOWN_UNTIL
        ).strftime("%Y-%m-%d %H:%M:%S")
    )


async def get_json(
    session,
    url,
    headers=None,
    params=None,
    retries=2,
    use_td_limiter=False,
    is_sahmk=False
):

    if is_sahmk and sahmk_in_cooldown():
        return None

    merged_headers = dict(DEFAULT_HEADERS)

    if headers:
        merged_headers.update(headers)

    max_attempts = 1 if is_sahmk else retries

    for attempt in range(max_attempts):

        try:

            if use_td_limiter:
                await td_limiter.acquire()

            async with session.get(
                url,
                headers=merged_headers,
                params=params,
                timeout=aiohttp.ClientTimeout(total=12)
            ) as response:

                if response.status == 429:

                    if is_sahmk:

                        body = await response.text()

                        retry_seconds = sahmk_retry_seconds(
                            body,
                            response.headers.get("Retry-After")
                        )

                        set_sahmk_cooldown(retry_seconds)

                        log.warning(
                            "SAHMK 429 | retry=%s seconds | body=%s",
                            retry_seconds,
                            body[:500]
                        )

                        return None

                    await asyncio.sleep(
                        10.0 if use_td_limiter
                        else 1.5 * (attempt + 1)
                    )

                    continue

                if response.status >= 500:

                    await asyncio.sleep(
                        1.0 * (attempt + 1)
                    )

                    continue

                if response.status >= 400:
                    return None

                return await response.json(
                    content_type=None
                )

        except Exception as exc:

            log.warning(
                "HTTP request error: %s",
                exc
            )

            await asyncio.sleep(
                0.8 * (attempt + 1)
            )

    return None


def get_public_base_url():

    raw = (
        os.getenv("WEBHOOK_BASE_URL")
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

        log.info(
            "Webhook server listening on %s:%s (no public domain set)",
            WEB_HOST,
            WEB_PORT
        )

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
                json={"url": hook_url},
                timeout=aiohttp.ClientTimeout(total=10)
            ) as resp:

                data = await resp.json(
                    content_type=None
                )

                log.info(
                    "Webhook %s -> %s | ok=%s",
                    market,
                    hook_url,
                    data.get("ok")
                )

        except Exception as exc:

            log.warning(
                "Webhook setup failed for %s: %s",
                market,
                exc
            )


async def handle_health(request):

    return web.json_response({
        "status": "ok",
        "app": APP,
        "version": VERSION
    })


def make_webhook_handler(market):

    async def handler(request):

        try:
            payload = await request.json()
        except Exception:
            payload = {}

        msg = (
            payload.get("message")
            or payload.get("edited_message")
            or {}
        )

        text = (msg.get("text") or "").strip()

        chat_id = (msg.get("chat") or {}).get("id")

        if text == "/ping" and chat_id:

            token, _ = bot_details(market)

            if token:

                asyncio.create_task(
                    telegram_text(
                        request.app["http_session"],
                        token,
                        chat_id,
                        f"{APP} {VERSION} ({market}) active"
                    )
                )

        return web.json_response({"ok": True})

    return handler


async def start_webhook_server(http_session):

    app = web.Application()

    app["http_session"] = http_session

    app.router.add_get("/", handle_health)
    app.router.add_post("/", handle_health)

    app.router.add_post(
        "/telegram/us",
        make_webhook_handler("US")
    )

    app.router.add_post(
        "/telegram/tasi",
        make_webhook_handler("TASI")
    )

    app.router.add_post(
        "/telegram/crypto",
        make_webhook_handler("CRYPTO")
    )

    runner = web.AppRunner(
        app,
        access_log=None
    )

    await runner.setup()

    site = web.TCPSite(
        runner,
        WEB_HOST,
        WEB_PORT
    )

    await site.start()

    log.info(
        "Webhook server started on http://%s:%s",
        WEB_HOST,
        WEB_PORT
    )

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
                timeout=aiohttp.ClientTimeout(total=20)
            ) as response:

                data = await response.json(
                    content_type=None
                )

                if response.status != 200 or not data.get("ok"):

                    log.error(
                        "Telegram text error: %s",
                        data
                    )

                    return False

        except Exception as exc:

            log.exception(
                "Telegram error: %s",
                exc
            )

            return False

    return True


async def telegram_photo(session, token, chat, photo, caption):

    if not token or not chat:
        return False

    url = f"{TELEGRAM_API}/bot{token}/sendPhoto"

    form = aiohttp.FormData()

    form.add_field("chat_id", str(chat))
    form.add_field("caption", caption[:1000])

    form.add_field(
        "photo",
        photo,
        filename="AI_PRO_MAX.png",
        content_type="image/png"
    )

    try:

        async with session.post(
            url,
            data=form,
            timeout=aiohttp.ClientTimeout(total=30)
        ) as response:

            data = await response.json(
                content_type=None
            )

            if response.status != 200 or not data.get("ok"):

                log.error(
                    "Telegram photo error: %s",
                    data
                )

                return False

            return True

    except Exception as exc:

        log.exception(
            "Photo send error: %s",
            exc
        )

        return False


def bot_details(market):

    if market == "US":
        return US_BOT, US_CHAT

    if market == "TASI":
        return TASI_BOT, TASI_CHAT

    return CRYPTO_BOT, CRYPTO_CHAT


# =========================================================
# UNIVERSES
# =========================================================

def is_otc_us_item(symbol, exchange, mic_code, name):

    s = symbol.upper()
    ex = exchange.upper()
    mic = mic_code.upper()
    nm = name.upper()

    if (
        "OTC" in ex
        or "OTC" in mic
        or "PINK" in ex
        or "QB" in ex
        or "QX" in ex
    ):
        return True

    if (
        "OVER THE COUNTER" in nm
        or "OTC MARKETS" in nm
    ):
        return True

    if len(s) == 5 and s.endswith(("F", "Y")):
        return True

    return False


async def get_us_symbols(session):

    symbols = []
    seen = set()

    allowed = {
        "NASDAQ",
        "NYSE",
        "NYSE AMERICAN",
        "NYSE ARCA"
    }

    if SIFTING_KEY:

        for endpoint in (
            f"{SIFTING_API}/v1/stocks",
            f"{SIFTING_API}/v1/ref/stocks",
            f"{SIFTING_API}/v1/symbols"
        ):

            data = await get_json(
                session,
                endpoint,
                headers={"X-API-Key": SIFTING_KEY}
            )

            if not data:
                continue

            rows = (
                data if isinstance(data, list)
                else (
                    data.get("data")
                    or data.get("results")
                    or []
                )
            )

            for item in rows:

                if not isinstance(item, dict):
                    continue

                symbol = str(
                    item.get("symbol")
                    or item.get("ticker")
                    or ""
                ).strip().upper()

                exchange = str(
                    item.get("exchange")
                    or item.get("primary_exchange")
                    or ""
                ).strip().upper()

                mic_code = str(
                    item.get("mic_code")
                    or item.get("mic")
                    or ""
                ).strip().upper()

                name = str(
                    item.get("name") or symbol
                ).strip()

                if not symbol or symbol in seen:
                    continue

                if exchange and exchange not in allowed:
                    continue

                if is_otc_us_item(
                    symbol,
                    exchange,
                    mic_code,
                    name
                ):
                    continue

                seen.add(symbol)

                symbols.append({
                    "symbol": symbol,
                    "name": name or symbol
                })

            if symbols:

                log.info(
                    "US symbols (Sifting, no OTC): %s",
                    len(symbols)
                )

                return symbols

    if TWELVE_KEY:

        data = await get_json(
            session,
            f"{TWELVE_API}/stocks",
            params={
                "apikey": TWELVE_KEY,
                "format": "JSON"
            },
            use_td_limiter=True
        )

        if data:

            rows = (
                data if isinstance(data, list)
                else data.get("data", [])
            )

            for item in rows:

                symbol = str(
                    item.get("symbol", "")
                ).strip().upper()

                exchange = str(
                    item.get("exchange", "")
                ).strip().upper()

                mic_code = str(
                    item.get("mic_code", "")
                ).strip().upper()

                country = str(
                    item.get("country", "")
                ).strip().lower()

                currency = str(
                    item.get("currency", "")
                ).strip().upper()

                name = str(
                    item.get("name", symbol)
                ).strip()

                if not symbol or symbol in seen:
                    continue

                if country not in (
                    "united states",
                    "usa",
                    "us"
                ):
                    continue

                if currency != "USD" or exchange not in allowed:
                    continue

                if is_otc_us_item(
                    symbol,
                    exchange,
                    mic_code,
                    name
                ):
                    continue

                seen.add(symbol)

                symbols.append({
                    "symbol": symbol,
                    "name": name or symbol
                })

    log.info(
        "US symbols (no OTC): %s",
        len(symbols)
    )

    return symbols


# =========================================================
# TASI SYMBOLS — SINGLE REQUEST + SQLITE CACHE
# =========================================================

async def get_sa_symbols(session, force_refresh=False):

    cached, updated_at = load_universe_with_age("TASI")

    age = (
        time.time() - updated_at
        if updated_at > 0
        else float("inf")
    )

    # القائمة محفوظة: لا نطلب API
    if (
        cached
        and not force_refresh
        and age < SAHMK_UNIVERSE_TTL
    ):

        log.info(
            "TASI CACHE ACTIVE | symbols=%s | age=%.0fs",
            len(cached),
            age
        )

        return cached

    if not SAHMK_KEY:

        log.error(
            "TASI ERROR: SAHMK_API_KEY is missing"
        )

        return cached

    if sahmk_in_cooldown():

        log.warning(
            "TASI SAHMK COOLDOWN | cached=%s",
            len(cached)
        )

        return cached

    endpoint = f"{SAHMK_API}/companies/"

    headers = {
        "X-API-Key": SAHMK_KEY,
        "Accept": "application/json"
    }

    # طلب واحد فقط لقائمة الشركات
    params = {
        "market": "TASI",
        "limit": 500,
        "offset": 0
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

                retry_seconds = sahmk_retry_seconds(
                    body,
                    response.headers.get("Retry-After")
                )

                set_sahmk_cooldown(retry_seconds)

                log.error(
                    "TASI UNIVERSE 429 | retry=%s | body=%s",
                    retry_seconds,
                    body[:500]
                )

                return cached

            if response.status != 200:

                log.error(
                    "TASI API ERROR | status=%s | body=%s",
                    response.status,
                    body[:1000]
                )

                return cached

            try:
                data = json.loads(body)
            except Exception:

                log.error(
                    "TASI INVALID JSON: %s",
                    body[:500]
                )

                return cached

    except Exception as exc:

        log.exception(
            "TASI FETCH ERROR: %s",
            exc
        )

        return cached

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
                or rows.get("stocks")
                or rows.get("items")
                or rows.get("data")
                or []
            )

    else:

        rows = []

    if not isinstance(rows, list) or not rows:

        log.warning(
            "TASI EMPTY RESPONSE | keeping cached universe"
        )

        return cached

    symbols = []
    seen = set()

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

        symbols.append({
            "symbol": symbol,
            "name": str(name)
        })

    if symbols:

        save_universe("TASI", symbols)

        log.info(
            "TASI UNIVERSE UPDATED | symbols=%s | requests=1",
            len(symbols)
        )

        return symbols

    log.warning(
        "TASI UNIVERSE EMPTY AFTER PARSING | keeping cache"
    )

    return cached


# =========================================================
# CRYPTO SYMBOLS
# =========================================================

async def get_crypto_symbols(session):

    if not TWELVE_KEY:
        return []

    data = await get_json(
        session,
        f"{TWELVE_API}/cryptocurrencies",
        params={
            "apikey": TWELVE_KEY,
            "format": "JSON"
        },
        use_td_limiter=True
    )

    rows = (
        data.get("data", [])
        if isinstance(data, dict)
        else (data if isinstance(data, list) else [])
    )

    symbols = []
    seen = set()

    for item in rows:

        sym = str(
            item.get("symbol", "")
        ).strip().upper()

        if not sym or sym in seen:
            continue

        if "/" in sym:

            quote = sym.split("/", 1)[1].strip().upper()

            if quote not in CRYPTO_QUOTES:
                continue

        else:

            if not (
                sym.endswith("USDT")
                or sym.endswith("USD")
            ):
                continue

        seen.add(sym)

        symbols.append({
            "symbol": sym,
            "name": item.get("name") or sym
        })

    log.info(
        "CRYPTO symbols (USD & USDT): %s",
        len(symbols)
    )

    return symbols


# =========================================================
# BARS FETCHING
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


async def us_bars(session, symbol, interval):

    if not SIFTING_KEY:
        return []

    api_interval = (
        "1h" if interval in ("2h", "4h")
        else interval
    )

    factor = (
        2 if interval == "2h"
        else (4 if interval == "4h" else 1)
    )

    end = datetime.now(timezone.utc)

    days = (
        5 if api_interval in ("3m", "5m", "15m")
        else 25
    )

    data = await get_json(
        session,
        f"{SIFTING_API}/v1/hist/stocks/{symbol}/bars",
        headers={
            "X-API-Key": SIFTING_KEY,
            "Accept-Encoding": "gzip"
        },
        params={
            "start": (
                end - timedelta(days=days)
            ).strftime("%Y-%m-%d"),
            "end": end.strftime("%Y-%m-%d"),
            "interval": api_interval,
            "limit": 120
        }
    )

    if data:

        bars = [{
            "open": float(x["o"]),
            "high": float(x["h"]),
            "low": float(x["l"]),
            "close": float(x["c"]),
            "volume": float(x["v"]),
            "time": x.get("t")
        } for x in data.get("data", [])
          if all(
              k in x
              for k in ("o", "h", "l", "c", "v")
          )]

        agg = aggregate_bars(bars, factor)

        if len(agg) >= 30:
            return agg

    quote = await get_json(
        session,
        f"{SIFTING_API}/v1/stocks/{symbol}/quote",
        headers={"X-API-Key": SIFTING_KEY}
    )

    if isinstance(quote, dict):

        q = (
            quote.get("data")
            if isinstance(quote.get("data"), dict)
            else quote
        )

        last_p = (
            q.get("price")
            or q.get("close")
            or q.get("last")
        )

        if last_p:

            p = float(last_p)

            store_live_tick(
                "US",
                symbol,
                q.get("open") or p,
                q.get("high") or p,
                q.get("low") or p,
                p,
                q.get("volume") or 0
            )

            ticks = get_live_ticks_bars(
                "US",
                symbol
            )

            if len(ticks) >= 30:
                return ticks

    return []


# =========================================================
# TASI BARS — ONE REQUEST PER SYMBOL
# =========================================================

async def sa_bars(session, symbol, interval):

    if not SAHMK_KEY:
        return []

    if sahmk_in_cooldown():
        return []

    clean_sym = symbol.replace(
        ".SR", ""
    ).strip()

    # حماية: فاصل الساعة فقط
    if interval != "1h":
        return []

    headers = {
        "X-API-Key": SAHMK_KEY,
        "Accept": "application/json"
    }

    # لا يوجد Historical request
    # لا يوجد fallback متعدد
    # طلب واحد فقط لكل سهم

    try:

        qdata = await get_json(
            session,
            f"{SAHMK_API}/companies/{clean_sym}/",
            headers=headers,
            is_sahmk=True
        )

        if sahmk_in_cooldown():
            return []

        if isinstance(qdata, dict):

            q = (
                qdata.get("data")
                if isinstance(qdata.get("data"), dict)
                else qdata
            )

            last_p = (
                q.get("price")
                or q.get("close")
                or q.get("last_price")
                or q.get("current_price")
            )

            if last_p:

                p = float(last_p)

                store_live_tick(
                    "TASI",
                    clean_sym,
                    q.get("open") or q.get("open_price") or p,
                    q.get("high") or q.get("high_price") or p,
                    q.get("low") or q.get("low_price") or p,
                    p,
                    q.get("volume") or q.get("traded_volume") or 0
                )

    except Exception as exc:

        log.exception(
            "TASI BAR ERROR %s: %s",
            clean_sym,
            exc
        )

    ticks = get_live_ticks_bars(
        "TASI",
        clean_sym
    )

    return ticks if len(ticks) >= 30 else []


async def crypto_bars(session, symbol, interval):

    if not TWELVE_KEY:
        return []

    td_interval_map = {
        "15m": ("15min", 1),
        "1h": ("1h", 1),
        "4h": ("4h", 1)
    }

    api_interval, factor = td_interval_map.get(
        interval,
        ("1h", 1)
    )

    data = await get_json(
        session,
        f"{TWELVE_API}/time_series",
        params={
            "symbol": symbol,
            "interval": api_interval,
            "outputsize": 80,
            "apikey": TWELVE_KEY
        },
        use_td_limiter=True
    )

    values = (
        data.get("values", [])
        if isinstance(data, dict)
        else []
    )

    if not values:
        return []

    bars = []

    for x in reversed(values):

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

    return aggregate_bars(bars, factor)


# =========================================================
# INDICATORS, LIQUIDITY & PRE-PUMP
# =========================================================

def ema(values, period):

    if len(values) < period:
        return None

    alpha = 2 / (period + 1)

    result = sum(values[:period]) / period

    for value in values[period:]:

        result = (
            alpha * value
            + (1 - alpha) * result
        )

    return result


def rsi(values, period=14):

    if len(values) < period + 1:
        return None

    gains = []
    losses = []

    for i in range(1, len(values)):

        diff = values[i] - values[i - 1]

        gains.append(max(diff, 0))
        losses.append(max(-diff, 0))

    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period

    for i in range(period, len(gains)):

        avg_gain = (
            avg_gain * (period - 1)
            + gains[i]
        ) / period

        avg_loss = (
            avg_loss * (period - 1)
            + losses[i]
        ) / period

    if avg_loss == 0:
        return 100.0

    return 100 - (
        100 / (1 + (avg_gain / avg_loss))
    )


def atr(bars, period=14):

    if len(bars) < period + 1:
        return None

    trs = []

    for i in range(1, len(bars)):

        cur = bars[i]
        prev = bars[i - 1]

        trs.append(
            max(
                cur["high"] - cur["low"],
                abs(cur["high"] - prev["close"]),
                abs(cur["low"] - prev["close"])
            )
        )

    return sum(trs[-period:]) / min(
        period,
        len(trs)
    )


def vwap(bars, tf="15m"):

    window = {
        "3m": 50,
        "5m": 48,
        "15m": 32,
        "1h": 24,
        "2h": 20,
        "4h": 18
    }.get(tf, 30)

    recent = bars[-window:]

    total_volume = sum(
        x["volume"] for x in recent
    )

    if total_volume <= 0:
        return None

    total = sum(
        (
            (x["high"] + x["low"] + x["close"]) / 3
        ) * x["volume"]
        for x in recent
    )

    return total / total_volume


def weekly_candles_count(tf):

    return {
        "3m": 220,
        "5m": 200,
        "15m": 160,
        "1h": 100,
        "2h": 60,
        "4h": 42
    }.get(tf, 60)


def calculate_liquidity(
    price,
    volume_ratio,
    buyer_proxy,
    current_vwap,
    accumulation
):

    liq = 0.0

    if volume_ratio >= 3.0:
        liq += 40
    elif volume_ratio >= 2.0:
        liq += 32
    elif volume_ratio >= 1.5:
        liq += 24
    elif volume_ratio >= 1.15:
        liq += 15

    if buyer_proxy >= 80:
        liq += 30
    elif buyer_proxy >= 65:
        liq += 22
    elif buyer_proxy >= 50:
        liq += 12

    if current_vwap and price >= current_vwap:
        liq += 15

    if accumulation:
        liq += 15

    liq_score = min(100.0, liq)

    strong_liquidity = (
        volume_ratio >= 1.25
        and buyer_proxy >= 50
        and liq_score >= 45
    )

    return liq_score, strong_liquidity


def calculate_score(
    price,
    current_rsi,
    current_vwap,
    emas,
    volume_ratio,
    buyer_proxy,
    accumulation,
    near_weekly,
    pre_pump
):

    score = 10

    if volume_ratio >= 2.5:
        score += 25
    elif volume_ratio >= 1.8:
        score += 20
    elif volume_ratio >= 1.3:
        score += 12
    elif volume_ratio >= 1.0:
        score += 6

    if buyer_proxy >= 80:
        score += 20
    elif buyer_proxy >= 65:
        score += 14
    elif buyer_proxy >= 50:
        score += 8

    above_emas = sum(
        1
        for v in emas.values()
        if v is not None and price >= v
    )

    score += above_emas * 5

    if current_vwap and price >= current_vwap:
        score += 10

    if accumulation:
        score += 7

    if near_weekly:
        score += 8

    if pre_pump:
        score += 10

    if current_rsi is not None and (
        20 <= current_rsi <= 35
        or current_rsi >= 60
    ):
        score += 5

    return max(
        10,
        min(100, int(round(score)))
    )


def analyze(bars, tf="15m"):

    if len(bars) < 30:
        return None

    closes = [
        x["close"] for x in bars
    ]

    volumes = [
        x["volume"] for x in bars
    ]

    price = closes[-1]
    previous = closes[-2]

    current_rsi = rsi(closes)
    current_atr = atr(bars)
    current_vwap = vwap(bars, tf)

    emas = {
        p: ema(closes, p)
        for p in (10, 14, 25, 50)
    }

    avg_volume = sum(
        volumes[-21:-1]
    ) / 20

    volume_ratio = (
        volumes[-1] / avg_volume
        if avg_volume > 0
        else 1.0
    )

    support = min(
        x["low"] for x in bars[-30:]
    )

    resistance = max(
        x["high"] for x in bars[-30:]
    )

    w_count = weekly_candles_count(tf)

    weekly_slice = (
        bars[-(w_count + 1):-1]
        if len(bars) > 5
        else bars[:-1]
    )

    weekly_resistance = (
        max(x["high"] for x in weekly_slice)
        if weekly_slice
        else resistance
    )

    dist_to_weekly = (
        ((weekly_resistance - price) / weekly_resistance) * 100
        if weekly_resistance > 0
        else 999
    )

    near_weekly_breakout = (
        0 < dist_to_weekly <= 4.0
        and price >= previous
    )

    recent_range = (
        max(x["high"] for x in bars[-8:])
        - min(x["low"] for x in bars[-8:])
    )

    accumulation = (
        current_atr is not None
        and recent_range <= current_atr * 2.5
        and volume_ratio >= 1.1
    )

    candle_range = max(
        bars[-1]["high"] - bars[-1]["low"],
        1e-9
    )

    buyer_proxy = (
        (
            bars[-1]["close"]
            - bars[-1]["low"]
        ) / candle_range
    ) * 100

    liquidity_score, strong_liquidity = calculate_liquidity(
        price,
        volume_ratio,
        buyer_proxy,
        current_vwap,
        accumulation
    )

    change_pct = (
        ((price / previous) - 1) * 100
        if previous
        else 0
    )

    pre_pump = (
        strong_liquidity
        and price >= previous
        and change_pct >= 0.05
        and (
            near_weekly_breakout
            or accumulation
            or volume_ratio >= 1.35
        )
    )

    score = calculate_score(
        price,
        current_rsi,
        current_vwap,
        emas,
        volume_ratio,
        buyer_proxy,
        accumulation,
        near_weekly_breakout,
        pre_pump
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
        "buyer_proxy": buyer_proxy,
        "score": score
    }


# =========================================================
# TARGETS 1-20 & EVENTS
# =========================================================

def create_targets(
    market,
    symbol,
    tf,
    price,
    current_atr
):

    if not current_atr or current_atr <= 0:
        return

    con = db()

    existing = con.execute(
        """
        SELECT COUNT(*) FROM targets
        WHERE market=? AND symbol=? AND timeframe=?
        """,
        (market, symbol, tf)
    ).fetchone()[0]

    if existing:

        con.close()
        return

    for number in range(1, 21):

        target_price = (
            price + current_atr * 0.5 * number
        )

        con.execute(
            """
            INSERT OR IGNORE INTO targets
            VALUES(?,?,?,?,?,?,?)
            """,
            (
                market,
                symbol,
                tf,
                number,
                target_price,
                0,
                time.time()
            )
        )

    con.commit()
    con.close()


def update_targets(
    market,
    symbol,
    tf,
    high
):

    con = db()

    rows = con.execute(
        """
        SELECT target_no, target_price
        FROM targets
        WHERE market=? AND symbol=? AND timeframe=? AND hit=0
        ORDER BY target_no
        """,
        (market, symbol, tf)
    ).fetchall()

    hits = []

    for number, target_price in rows:

        if high >= target_price:

            con.execute(
                """
                UPDATE targets SET hit=1
                WHERE market=? AND symbol=?
                AND timeframe=? AND target_no=?
                """,
                (
                    market,
                    symbol,
                    tf,
                    number
                )
            )

            hits.append(
                (number, target_price)
            )

    con.commit()
    con.close()

    return hits


def signal_events(
    market,
    symbol,
    tf,
    result,
    item_name=""
):

    old = get_state(
        market,
        symbol,
        tf
    )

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

    if (
        item_name
        and old.get("name")
        and old.get("name") != item_name
    ):

        events.append(
            "تحديث بيانات السهم"
        )

    if result.get("pre_pump"):

        events.append(
            "🟢 وميض: قبل بمب قوي"
        )

    if result.get("strong_liquidity"):

        events.append(
            f"سيولة قوية ({result.get('liquidity_score', 0):.0f}%)"
        )

    if result["near_weekly_breakout"]:

        events.append(
            "🟢 قبل اختراق مقاومة أسبوعية"
        )

    old_ema = old.get("ema", {})

    for period, value in result["ema"].items():

        if value is None:
            continue

        was_above = old_ema.get(str(period))

        is_above = price >= value

        if (
            was_above is not None
            and was_above != is_above
        ):

            events.append(
                f"اختراق EMA{period} للأعلى"
                if is_above
                else f"كسر EMA{period} للأسفل"
            )

    if result["volume_ratio"] >= 1.35:

        events.append(
            f"نشاط حجم مرتفع ({result['volume_ratio']:.2f}x)"
        )

    if (
        result["accumulation"]
        and not old.get("accumulation", False)
    ):

        events.append(
            "احتمال تجميع سعري"
        )

    if (
        result["vwap"]
        and old.get("price", price) < result["vwap"] <= price
    ):

        events.append(
            "اختراق VWAP للأعلى"
        )

    elif (
        result["vwap"]
        and old.get("price", price) > result["vwap"] >= price
    ):

        events.append(
            "كسر VWAP للأسفل"
        )

    save_state(
        market,
        symbol,
        tf,
        {
            "price": price,
            "rsi": current_rsi,
            "ema": {
                str(k): (
                    price >= v
                    if v is not None
                    else None
                )
                for k, v in result["ema"].items()
            },
            "volume_ratio": result["volume_ratio"],
            "accumulation": result["accumulation"],
            "near_weekly_breakout": result["near_weekly_breakout"],
            "strong_liquidity": result.get("strong_liquidity", False),
            "pre_pump": result.get("pre_pump", False),
            "name": item_name
        }
    )

    return events


# =========================================================
# SCAN & SEND
# =========================================================

async def send_dashboard(
    session,
    market,
    item,
    tf,
    result,
    events,
    hits
):

    token, chat = bot_details(market)

    if not token or not chat:
        return False

    pre_pump_line = (
        "🟢 وميض: تنبيه قبل بمب قوي — سيولة قوية\n"
        if result.get("pre_pump")
        else ""
    )

    liq_line = (
        f"السيولة: "
        f"{'قوية' if result.get('strong_liquidity') else 'نشطة'} "
        f"({result.get('liquidity_score', 0):.0f}%) "
        f"| الحجم: {result['volume_ratio']:.2f}x "
        f"({result['volume']:,.0f})\n"
    )

    weekly_line = (
        "🟢 تنبيه: قبل اختراق مقاومة أسبوعية\n"
        if result["near_weekly_breakout"]
        else ""
    )

    events_line = (
        f"الإشارات: {' | '.join(events)}\n"
        if events
        else ""
    )

    hits_line = (
        f"الأهداف المحققة: "
        f"{', '.join(f'هدف {n}' for n, _ in hits)}\n"
        if hits
        else ""
    )

    caption = (
        f"AI PRO MAX V13 | {market}\n"
        f"{item['symbol']} | الفاصل: {tf}\n"
        f"⭐ تقييم الأفضلية: {result['score']} / 100\n"
        f"{pre_pump_line}"
        f"{liq_line}"
        f"{weekly_line}"
        f"السعر: {result['price']:.6f} ({result['change']:+.2f}%)\n"
        f"المقاومة الأسبوعية: {result['weekly_resistance']:.6f}\n"
        f"{events_line}"
        f"{hits_line}"
    ).strip()

    try:

        photo = create_dashboard(
            market,
            item,
            tf,
            result,
            events,
            hits
        )

        return await telegram_photo(
            session,
            token,
            chat,
            photo,
            caption
        )

    except Exception as exc:

        log.exception(
            "Dashboard error: %s",
            exc
        )

        return await telegram_text(
            session,
            token,
            chat,
            caption
        )


async def scan_one(session, market, item):

    symbol = item["symbol"]

    messages = []
    best_candidate = None

    tfs = (
        CRYPTO_TIMEFRAMES
        if market == "CRYPTO"
        else (
            TASI_TIMEFRAMES
            if market == "TASI"
            else US_TIMEFRAMES
        )
    )

    tf_tasks = []

    for tf in tfs:

        if market == "US":

            tf_tasks.append(
                (tf, us_bars(session, symbol, tf))
            )

        elif market == "TASI":

            tf_tasks.append(
                (tf, sa_bars(session, symbol, tf))
            )

        else:

            tf_tasks.append(
                (tf, crypto_bars(session, symbol, tf))
            )

    bars_results = await asyncio.gather(
        *(coro for _, coro in tf_tasks),
        return_exceptions=True
    )

    for (tf, _), bars in zip(
        tf_tasks,
        bars_results
    ):

        try:

            if (
                isinstance(bars, Exception)
                or not bars
                or len(bars) < 30
            ):
                continue

            result = analyze(
                bars,
                tf
            )

            if not result:
                continue

            if (
                market == "US"
                and result["price"] < US_MIN_PRICE
            ):
                continue

            create_targets(
                market,
                symbol,
                tf,
                result["price"],
                result["atr"]
            )

            hits = update_targets(
                market,
                symbol,
                tf,
                bars[-1]["high"]
            )

            events = signal_events(
                market,
                symbol,
                tf,
                result,
                item.get("name", symbol)
            )

            candidate_tuple = (
                item,
                tf,
                result,
                events,
                hits
            )

            if (
                best_candidate is None
                or result["score"] > best_candidate[2]["score"]
            ):

                best_candidate = candidate_tuple

            if (
                events
                or hits
                or result.get("pre_pump")
                or result.get("strong_liquidity")
            ):

                messages.append(
                    candidate_tuple
                )

        except Exception as exc:

            log.exception(
                "Scan error %s %s %s: %s",
                market,
                symbol,
                tf,
                exc
            )

    return messages, best_candidate


async def process_market(session, market, symbols):

    if not is_market_open(market) or not symbols:
        return

    if market == "TASI" and sahmk_in_cooldown():

        log.info(
            "TASI skipped due to SAHMK cooldown"
        )

        return

    if market == "CRYPTO":

        batch_len = CRYPTO_BATCH_SIZE
        workers_num = CRYPTO_WORKERS

    elif market == "TASI":

        batch_len = 1
        workers_num = 1

    else:

        batch_len = US_BATCH_SIZE
        workers_num = WORKERS

    start = get_cursor(market)

    end = min(
        start + batch_len,
        len(symbols)
    )

    batch = symbols[start:end]

    if not batch:

        start = 0

        end = min(
            batch_len,
            len(symbols)
        )

        batch = symbols[start:end]

    semaphore = asyncio.Semaphore(
        workers_num
    )

    async def limited(item):

        async with semaphore:

            return await scan_one(
                session,
                market,
                item
            )

    results = await asyncio.gather(
        *(limited(item) for item in batch),
        return_exceptions=True
    )

    reports = []
    first_candidate = None

    for res in results:

        if isinstance(res, tuple):

            msgs, best = res

            reports.extend(msgs)

            if best and first_candidate is None:
                first_candidate = best

        elif isinstance(res, Exception):

            log.error(
                "Batch error: %s",
                res
            )

    if (
        not reports
        and SEND_TOP_ON_EMPTY
        and first_candidate
    ):

        f_item, f_tf, f_res, f_ev, f_hits = first_candidate

        f_events = (
            list(f_ev)
            if f_ev
            else ["متابعة الدفعة الحالية"]
        )

        reports.append(
            (
                f_item,
                f_tf,
                f_res,
                f_events,
                f_hits
            )
        )

    # حفظ مؤشر الدوران
    set_cursor(
        market,
        0 if end >= len(symbols) else end
    )

    sent = 0

    for (
        item,
        tf,
        result,
        events,
        hits
    ) in reports:

        if await send_dashboard(
            session,
            market,
            item,
            tf,
            result,
            events,
            hits
        ):

            sent += 1

        await asyncio.sleep(0.2)

    log.info(
        "%s scanned %s/%s | reports=%s | sent=%s",
        market,
        end,
        len(symbols),
        len(reports),
        sent
    )


# =========================================================
# MAIN LOOP — 24/7
# =========================================================

async def main():

    db()

    connector = aiohttp.TCPConnector(
        limit=WORKERS * 4 + 10,
        ttl_dns_cache=300
    )

    timeout = aiohttp.ClientTimeout(
        total=30
    )

    async with aiohttp.ClientSession(
        connector=connector,
        timeout=timeout
    ) as session:

        runner = await start_webhook_server(
            session
        )

        await register_webhooks(
            session
        )

        schedules = {

            "US": (
                "24 ساعة (جميع الأسهم الأمريكية - بدون OTC)"
            ),

            "TASI": (
                "24 ساعة (قائمة محفوظة - SAHMK RATE SAFE)"
            ),

            "CRYPTO": (
                "24 ساعة (العملات الرقمية - USD & USDT)"
            )

        }

        for market in (
            "US",
            "TASI",
            "CRYPTO"
        ):

            token, chat = bot_details(
                market
            )

            tfs_display = (
                CRYPTO_TIMEFRAMES
                if market == "CRYPTO"
                else (
                    TASI_TIMEFRAMES
                    if market == "TASI"
                    else US_TIMEFRAMES
                )
            )

            await telegram_text(
                session,
                token,
                chat,
                f"AI PRO MAX V13 ULTRA HD\n"
                f"تم تشغيل بوت {market}\n"
                f"نظام الفحص: {schedules[market]}\n"
                f"الفواصل: {' | '.join(tfs_display)}\n"
                f"دورة الفحص: {SCAN_SECONDS} ثانية\n"
                f"لوحات التداول: صور عالية الدقة\n"
                f"تقييم الأفضلية: 10 إلى 100\n"
                f"الأهداف: 1 إلى 20\n"
                f"قاعدة البيانات: مفعلة"
            )

        universes = {

            "US": load_universe("US"),

            "TASI": load_universe("TASI"),

            "CRYPTO": load_universe("CRYPTO")

        }

        last_refresh = 0

        last_tasi_scan = 0

        try:

            while True:

                try:

                    if (
                        last_refresh == 0
                        or (
                            time.time() - last_refresh
                            >= 43200
                        )
                    ):

                        # تحديث القوائم دون إجبار تحديث تاسي
                        # إذا كانت الكاش ما زالت صالحة

                        us, sa, crypto = await asyncio.gather(

                            get_us_symbols(session),

                            get_sa_symbols(session),

                            get_crypto_symbols(session)

                        )

                        if us:

                            universes["US"] = us

                            save_universe(
                                "US",
                                us
                            )

                        if sa:

                            universes["TASI"] = sa

                        if crypto:

                            universes["CRYPTO"] = crypto

                            save_universe(
                                "CRYPTO",
                                crypto
                            )

                        last_refresh = time.time()

                        for market, symbols in universes.items():

                            token, chat = bot_details(
                                market
                            )

                            await telegram_text(
                                session,
                                token,
                                chat,
                                f"تحديث قائمة {market}\n"
                                f"عدد الرموز: {len(symbols):,}\n"
                                f"الفحص المستمر فعال"
                            )

                    # =====================================
                    # US + CRYPTO
                    # =====================================

                    await asyncio.gather(

                        process_market(
                            session,
                            "US",
                            universes["US"]
                        ),

                        process_market(
                            session,
                            "CRYPTO",
                            universes["CRYPTO"]
                        ),

                        return_exceptions=True

                    )

                    # =====================================
                    # TASI — 15 MINUTES
                    # =====================================

                    now = time.time()

                    if (
                        now - last_tasi_scan
                        >= TASI_SCAN_SECONDS
                    ):

                        if sahmk_in_cooldown():

                            remaining = max(
                                0,
                                int(
                                    SAHMK_COOLDOWN_UNTIL - time.time()
                                )
                            )

                            log.warning(
                                "TASI PAUSED | remaining=%s seconds",
                                remaining
                            )

                        else:

                            await process_market(
                                session,
                                "TASI",
                                universes["TASI"]
                            )

                        last_tasi_scan = time.time()

                    log.info(
                        "Next main scan in %s seconds | TASI interval=%s seconds",
                        SCAN_SECONDS,
                        TASI_SCAN_SECONDS
                    )

                    await asyncio.sleep(
                        SCAN_SECONDS
                    )

                except asyncio.CancelledError:

                    raise

                except Exception:

                    log.exception(
                        "MAIN LOOP ERROR"
                    )

                    await asyncio.sleep(5)

        finally:

            await runner.cleanup()


if __name__ == "__main__":

    try:

        asyncio.run(main())

    except KeyboardInterrupt:

        log.info(
            "Bot stopped manually"
        )
