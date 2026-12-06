import os
import io
import json
import time
import asyncio
import logging
import sqlite3
import urllib.request
from datetime import datetime, timedelta, timezone

import aiohttp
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
# AI PRO MAX V12 — ULTRA HD TRADING TERMINAL
# US (24/7) + TASI/NOMU (24/5) + ALL CRYPTO (NO BINANCE)
# IMAGE ALERTS | 20 TARGETS | SCORE 10-100 | WEEKLY BREAKOUT
# =========================================================

APP = "AI PRO MAX"
VERSION = "V12 ULTRA HD"

SCAN_SECONDS = int(os.getenv("SCAN_SECONDS", "300"))
BATCH_SIZE = int(os.getenv("BATCH_SIZE", "20"))
WORKERS = int(os.getenv("WORKERS", "4"))
DB_PATH = os.getenv("DB_PATH", "/data/ai_pro_max.db")

US_MIN_PRICE = 0.12
# الفواصل الزمنية المطلوبة: 3 دقائق، 5، 15، ساعة، ساعتين، 4 ساعات
TIMEFRAMES = ["3m", "5m", "15m", "1h", "2h", "4h"]

# المفاتيح الموجودة فقط (بدون إضافة أي مفتاح خارجي)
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

# تحديد أزواج التسعير للعملات الرقمية (افتراضياً USD و USDT لجميع العملات)
CRYPTO_QUOTES = {
    q.strip().upper()
    for q in os.getenv("CRYPTO_QUOTES", "USD,USDT").split(",")
    if q.strip()
}

TELEGRAM_API = "https://api.telegram.org"
SAHMK_API = "https://api.sahmk.sa/api/v1"
SIFTING_API = "https://api.sifting.io"
TWELVE_API = "https://api.twelvedata.com"

RIYADH_TZ = timezone(timedelta(hours=3))

WIDTH = 2400
HEIGHT = 3000

NOTO_BOLD_URL = (
    "https://github.com/google/fonts/raw/main/ofl/"
    "notonaskharabic/NotoNaskhArabic%5Bwght%5D.ttf"
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)
log = logging.getLogger("AIPROMAX")

# =========================================================
# DATABASE
# =========================================================

def db():
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.execute("PRAGMA journal_mode=WAL;")

    con.execute("""
        CREATE TABLE IF NOT EXISTS states (
            market TEXT,
            symbol TEXT,
            timeframe TEXT,
            data TEXT,
            updated REAL,
            PRIMARY KEY (market,symbol,timeframe)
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
            PRIMARY KEY (market,symbol,timeframe,target_no)
        )
    """)

    con.execute("""
        CREATE TABLE IF NOT EXISTS cursors (
            market TEXT PRIMARY KEY,
            position INTEGER DEFAULT 0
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
        ON CONFLICT(market,symbol,timeframe)
        DO UPDATE SET data=excluded.data,updated=excluded.updated
    """, (market, symbol, tf, json.dumps(data), time.time()))
    con.commit()
    con.close()

def get_cursor(market):
    con = db()
    row = con.execute(
        "SELECT position FROM cursors WHERE market=?", (market,)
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

# =========================================================
# MARKET SCHEDULE (US 24/7 | TASI 24/5 | CRYPTO OPEN)
# =========================================================

def is_market_open(market):
    if market in ("US", "CRYPTO"):
        return True
    if market == "TASI":
        # السعودي 24/5 (الأحد إلى الخميس بتوقيت الرياض، متوقف الجمعة والسبت)
        now_sa = datetime.now(RIYADH_TZ)
        return now_sa.weekday() in (6, 0, 1, 2, 3)
    return False

# =========================================================
# FONT AND IMAGE DESIGN
# =========================================================

def ensure_noto_font():
    script_dir = os.path.dirname(os.path.abspath(__file__))
    local_bold = os.path.join(script_dir, "NotoNaskhArabic-Bold.ttf")
    cache_bold = "/tmp/NotoNaskhArabic-Bold.ttf"

    for candidate in (local_bold, cache_bold):
        if os.path.exists(candidate) and os.path.getsize(candidate) > 10000:
            return candidate

    try:
        urllib.request.urlretrieve(NOTO_BOLD_URL, cache_bold)
        if os.path.exists(cache_bold) and os.path.getsize(cache_bold) > 10000:
            return cache_bold
    except Exception as exc:
        log.warning("Could not download Noto Naskh Arabic font: %s", exc)

    return None

def load_font(size):
    script_dir = os.path.dirname(os.path.abspath(__file__))
    downloaded = ensure_noto_font()

    paths = [
        os.path.join(script_dir, "NotoNaskhArabic-Bold.ttf"),
        downloaded or "",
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
        SELECT target_no,target_price,hit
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

    accent_main = green if is_up else (red if is_down else gold)
    accent_bg = green_soft if is_up else (red_soft if is_down else "#2C2512")
    accent_border = green_border if is_up else (red_border if is_down else gold)

    score_color = green if score >= 75 else (gold if score >= 45 else muted)
    score_bg = green_soft if score >= 75 else (gold_soft if score >= 45 else navy_card)

    market_name = {
        "US": "السوق الأمريكي",
        "TASI": "السوق السعودي",
        "CRYPTO": "العملات الرقمية"
    }.get(market, market)

    currency = "SAR" if market == "TASI" else "USD"

    price = result["price"]
    direction = "صاعد" if is_up else ("هابط" if is_down else "مستقر")

    def panel_box(x1, y1, x2, y2, fill=navy_panel, outline=navy_border, width=3):
        draw.rounded_rectangle(
            (x1, y1, x2, y2),
            radius=32,
            fill=fill,
            outline=outline,
            width=width
        )

    # 1) العنوان العلوي
    panel_box(50, 35, WIDTH - 50, 205, fill=navy_header, outline=accent_border, width=4)
    draw.text((WIDTH - 95, 120), "AI PRO MAX", font=title_font, fill=white, anchor="rm")
    draw_rtl(draw, (95, 120), f"{market_name} | {tf}", badge_font, accent_main, anchor="lm")

    # 2) اسم السهم والسعر الرئيسي والتقييم
    panel_box(50, 225, WIDTH - 50, 825, fill=navy_panel, outline=accent_border, width=4)

    symbol = str(item["symbol"])
    name = str(item.get("name", symbol))

    draw_rtl(draw, (WIDTH - 95, 305), f"{name} ({symbol})", symbol_font, white, anchor="ra")

    draw.rounded_rectangle((95, 290, 520, 395), radius=22, fill=accent_bg, outline=accent_border, width=3)
    draw_rtl(draw, (307, 342), f"{direction} {result['change']:+.2f}%", data_font, accent_main, anchor="mm")

    draw.rounded_rectangle((545, 290, 1025, 395), radius=22, fill=score_bg, outline=score_color, width=3)
    draw_rtl(draw, (785, 342), f"الأفضلية: {score}/100", data_font, score_color, anchor="mm")

    price_text = f"{price:,.4f} {currency}" if price >= 1 else f"{price:,.6f} {currency}"
    draw.text((WIDTH // 2, 515), price_text, font=price_font, fill=accent_main, anchor="mm")

    active_alerts = []
    if hits:
        hit_nums = ", ".join(f"#{n}" for n, _ in hits)
        active_alerts.append(f"تحقق هدف {hit_nums}")
    active_alerts.extend(events)

    alert_banner = "  |  ".join(active_alerts[:2]) if active_alerts else f"مقاومة أسبوعية: {result['weekly_resistance']:.4f}"
    banner_color = green if (result["near_weekly_breakout"] or hits or events) else gold

    draw.rounded_rectangle(
        (95, 625, WIDTH - 95, 715),
        radius=18,
        fill=green_soft if result["near_weekly_breakout"] else navy_card,
        outline=green_border if result["near_weekly_breakout"] else navy_border,
        width=2
    )
    draw_rtl(draw, (WIDTH // 2, 670), alert_banner, data_font, banner_color, anchor="mm")

    draw_rtl(draw, (WIDTH - 95, 765), f"السوق: {market_name}   •   الفاصل: {tf}", data_font, muted, anchor="ra")
    draw_rtl(
        draw,
        (95, 765),
        f"مقاومة أسبوعية: {result['weekly_resistance']:.4f}",
        data_font,
        green if result["near_weekly_breakout"] else gold,
        anchor="la"
    )

    # 3) بيانات السيولة والمؤشرات
    panel_box(50, 845, WIDTH - 50, 1445, fill=navy_panel, outline=navy_border, width=3)
    draw_rtl(draw, (WIDTH - 95, 875), "بيانات السيولة والمؤشرات", section_font, gold, anchor="ra")

    acc_text = "موجود" if result["accumulation"] else "غير ظاهر"

    metrics = [
        ("الفوليوم", f"{result['volume']:,.0f}", white, False),
        ("نشاط الفوليوم", f"{result['volume_ratio']:.2f}x", green if result["volume_ratio"] >= 1.5 else white, False),
        ("RSI", f"{result['rsi']:.2f}" if result["rsi"] is not None else "--", green if (result["rsi"] and result["rsi"] >= 20) else white, False),
        ("VWAP", f"{result['vwap']:.4f}" if result["vwap"] is not None else "--", white, False),
        ("قوة المشترين", f"{result['buyer_proxy']:.1f}%", green if result["buyer_proxy"] >= 50 else red, False),
        ("التجميع", acc_text, green if result["accumulation"] else muted, True)
    ]

    col_widths = 730
    col_gap = 30
    start_x_right = WIDTH - 95

    for idx, (label, val_str, val_color, is_arabic_val) in enumerate(metrics):
        row = idx // 3
        col = idx % 3

        box_x2 = start_x_right - col * (col_widths + col_gap)
        box_x1 = box_x2 - col_widths
        box_y1 = 970 + row * 225
        box_y2 = box_y1 + 195

        draw.rounded_rectangle((box_x1, box_y1, box_x2, box_y2), radius=22, fill=navy_card, outline=navy_border, width=2)
        draw_rtl(draw, (box_x2 - 24, box_y1 + 18), label, data_font, muted, anchor="ra")

        if is_arabic_val:
            draw_rtl(draw, ((box_x1 + box_x2) // 2, box_y1 + 142), str(val_str), data_font, val_color, anchor="mm")
        else:
            draw.text(((box_x1 + box_x2) // 2, box_y1 + 142), str(val_str), font=data_font, fill=val_color, anchor="mm")

    # 4) الدعم والمقاومة والمتوسطات EMA
    panel_box(50, 1465, WIDTH - 50, 1825, fill=navy_panel, outline=navy_border, width=3)
    draw_rtl(draw, (WIDTH - 95, 1490), "الدعم والمقاومة و EMA", section_font, gold, anchor="ra")

    draw.rounded_rectangle((1235, 1580, WIDTH - 95, 1685), radius=20, fill=red_soft, outline=red_border, width=2)
    draw_rtl(draw, (WIDTH - 125, 1632), f"المقاومة: {result['resistance']:.4f}", data_font, red, anchor="rm")

    draw.rounded_rectangle((95, 1580, 1205, 1685), radius=20, fill=green_soft, outline=green_border, width=2)
    draw_rtl(draw, (1175, 1632), f"الدعم: {result['support']:.4f}", data_font, green, anchor="rm")

    ema_items = [f"EMA{p}: {v:.4f}" for p, v in result["ema"].items() if v is not None]
    ema_summary = "  |  ".join(ema_items) if ema_items else "EMA: --"
    draw.text((WIDTH // 2, 1755), ema_summary, font=data_font, fill=white, anchor="mm")

    # 5) الأهداف العشرون 1 - 20
    panel_box(50, 1845, WIDTH - 50, 2855, fill=navy_panel, outline=navy_border, width=3)
    draw_rtl(draw, (WIDTH - 95, 1872), "الأهداف العشرون (1 - 20)", section_font, gold, anchor="ra")

    targets = get_targets(market, symbol, tf)

    if targets:
        col_w = 1120
        col_gap_t = 60
        row_h = 86
        base_y = 1972

        for idx, (number, target_price, hit) in enumerate(targets[:20]):
            col = idx // 10
            row = idx % 10

            x2 = (WIDTH - 95) - col * (col_w + col_gap_t)
            x1 = x2 - col_w
            y1 = base_y + row * row_h
            y2 = y1 + 74

            row_fill = green_soft if hit else navy_card
            row_outline = green_border if hit else navy_border
            text_color = green if hit else white
            status_mark = "✓" if hit else "•"

            draw.rounded_rectangle((x1, y1, x2, y2), radius=16, fill=row_fill, outline=row_outline, width=2)
            draw_rtl(draw, (x2 - 22, y1 + 37), f"{status_mark} هدف {number:02d}: {money(target_price, market)}", target_font, text_color, anchor="rm")
    else:
        draw_rtl(draw, (WIDTH - 95, 2080), "تنتظر اكتمال بيانات ATR", data_font, muted, anchor="ra")

    # 6) التذييل السفلي
    draw.line((65, 2875, WIDTH - 65, 2875), fill=navy_border, width=3)
    draw.text((WIDTH - 95, 2925), "AI PRO MAX V12 ULTRA HD", font=footer_font, fill=accent_main, anchor="rm")
    draw.text((95, 2925), datetime.now().strftime("%Y-%m-%d  %H:%M:%S"), font=footer_font, fill=muted, anchor="lm")

    output = io.BytesIO()
    image.save(output, format="PNG", optimize=True)
    output.seek(0)
    output.name = f"{symbol}_{tf}.png"

    return output

# =========================================================
# HTTP
# =========================================================

async def get_json(session, url, headers=None, params=None, retries=3):
    for attempt in range(retries):
        try:
            async with session.get(
                url,
                headers=headers,
                params=params,
                timeout=aiohttp.ClientTimeout(total=25)
            ) as response:

                if response.status == 429:
                    await asyncio.sleep(3 * (attempt + 1))
                    continue

                if response.status >= 500:
                    await asyncio.sleep(2 * (attempt + 1))
                    continue

                if response.status >= 400:
                    log.warning("HTTP %s: %s",
                                response.status, (await response.text())[:200])
                    return None

                return await response.json(content_type=None)

        except Exception as exc:
            log.warning("HTTP error: %s", exc)
            await asyncio.sleep(2 * (attempt + 1))

    return None

async def telegram_text(session, token, chat, message):
    if not token or not chat:
        log.error("Telegram token/chat missing")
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
                timeout=aiohttp.ClientTimeout(total=25)
            ) as response:

                data = await response.json(content_type=None)

                if response.status != 200 or not data.get("ok"):
                    log.error("Telegram text error: %s", data)
                    return False

        except Exception as exc:
            log.exception("Telegram error: %s", exc)
            return False

    return True

async def telegram_photo(session, token, chat, photo, caption):
    if not token or not chat:
        log.error("Telegram photo credentials missing")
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
            timeout=aiohttp.ClientTimeout(total=45)
        ) as response:

            data = await response.json(content_type=None)

            if response.status != 200 or not data.get("ok"):
                log.error("Telegram photo error: %s", data)
                return False

            log.info("IMAGE SENT SUCCESS")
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
# SYMBOL UNIVERSES
# =========================================================

async def get_us_symbols(session):
    if not TWELVE_KEY:
        log.error("TWELVEDATA_API_KEY missing")
        return []

    data = await get_json(
        session,
        f"{TWELVE_API}/stocks",
        params={"apikey": TWELVE_KEY, "format": "JSON"}
    )

    if not data:
        return []

    rows = data if isinstance(data, list) else data.get("data", [])
    allowed = {"NASDAQ", "NYSE", "NYSE AMERICAN", "NYSE ARCA"}

    symbols = []
    seen = set()

    for item in rows:
        symbol = str(item.get("symbol", "")).strip().upper()
        exchange = str(item.get("exchange", "")).strip().upper()
        country = str(item.get("country", "")).strip().lower()
        currency = str(item.get("currency", "")).strip().upper()

        if not symbol or symbol in seen:
            continue
        if country not in ("united states", "usa", "us"):
            continue
        if currency != "USD" or exchange not in allowed:
            continue

        seen.add(symbol)
        symbols.append({
            "symbol": symbol,
            "name": item.get("name", symbol)
        })

    log.info("US symbols: %s", len(symbols))
    return symbols

async def get_sa_symbols(session):
    if not SAHMK_KEY:
        log.error("SAHMK_API_KEY missing")
        return []

    headers = {"X-API-Key": SAHMK_KEY}
    symbols = []
    seen = set()

    for market in ("TASI", "NOMU"):
        offset = 0

        while True:
            data = await get_json(
                session,
                f"{SAHMK_API}/companies/",
                headers=headers,
                params={
                    "market": market,
                    "limit": 500,
                    "offset": offset
                }
            )

            if not data:
                break

            rows = data.get("results", []) if isinstance(data, dict) else (data if isinstance(data, list) else [])
            if not rows:
                break

            for item in rows:
                symbol = str(item.get("symbol", "")).strip()
                status = str(item.get("status", "")).lower()
                security_type = str(
                    item.get("security_type", "")
                ).lower()

                if not symbol or symbol in seen:
                    continue
                if status and status != "active":
                    continue
                if security_type and security_type != "equity":
                    continue

                seen.add(symbol)
                symbols.append({
                    "symbol": symbol,
                    "name": item.get("name_ar") or item.get("name_en") or symbol
                })

            offset += len(rows)

            total = int(data.get("total", 0) or 0) if isinstance(data, dict) else 0
            if len(rows) < 500 or (total and offset >= total):
                break

    log.info("Saudi symbols: %s", len(symbols))
    return symbols

async def get_crypto_symbols(session):
    # جلب جميع العملات الرقمية المتاحة من Twelve Data بدون Binance
    if not TWELVE_KEY:
        return []

    data = await get_json(
        session,
        f"{TWELVE_API}/cryptocurrencies",
        params={"apikey": TWELVE_KEY, "format": "JSON"}
    )

    rows = data.get("data", []) if isinstance(data, dict) else (data if isinstance(data, list) else [])
    symbols = []
    seen = set()

    for item in rows:
        sym = str(item.get("symbol", "")).strip().upper()
        if not sym or sym in seen:
            continue

        quote = ""
        if "/" in sym:
            quote = sym.split("/", 1)[1].strip().upper()

        if CRYPTO_QUOTES and quote and quote not in CRYPTO_QUOTES:
            continue

        seen.add(sym)
        symbols.append({
            "symbol": sym,
            "name": item.get("name") or sym
        })

    log.info("All crypto symbols (no Binance): %s", len(symbols))
    return symbols

# =========================================================
# MARKET DATA (معالجة الفواصل 3m, 5m, 15m, 1h, 2h, 4h)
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

    api_interval = "1h" if interval in ("2h", "4h") else interval
    factor = 2 if interval == "2h" else (4 if interval == "4h" else 1)

    end = datetime.now(timezone.utc)
    days = 7 if api_interval in ("3m", "5m", "15m") else 45

    data = await get_json(
        session,
        f"{SIFTING_API}/v1/hist/stocks/{symbol}/bars",
        headers={
            "X-API-Key": SIFTING_KEY,
            "Accept-Encoding": "gzip"
        },
        params={
            "start": (end - timedelta(days=days)).strftime("%Y-%m-%d"),
            "end": end.strftime("%Y-%m-%d"),
            "interval": api_interval,
            "limit": 500
        }
    )

    if not data:
        return []

    bars = [{
        "open": float(x["o"]),
        "high": float(x["h"]),
        "low": float(x["l"]),
        "close": float(x["c"]),
        "volume": float(x["v"]),
        "time": x.get("t")
    } for x in data.get("data", [])
        if all(k in x for k in ("o", "h", "l", "c", "v"))]

    return aggregate_bars(bars, factor)

async def sa_bars(session, symbol, interval):
    if not SAHMK_KEY:
        return []

    interval_map = {
        "3m": ("1min", 3),
        "5m": ("5min", 1),
        "15m": ("15min", 1),
        "1h": ("60min", 1),
        "2h": ("60min", 2),
        "4h": ("60min", 4)
    }

    api_interval, factor = interval_map.get(interval, ("15min", 1))
    days = 10 if api_interval in ("1min", "5min") else 35

    data = await get_json(
        session,
        f"{SAHMK_API}/historical/{symbol}/",
        headers={"X-API-Key": SAHMK_KEY},
        params={
            "interval": api_interval,
            "from": (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d"),
            "to": datetime.now().strftime("%Y-%m-%d"),
            "limit": 500
        }
    )

    if not data:
        return []

    rows = data.get("data", []) if isinstance(data, dict) else (data if isinstance(data, list) else [])

    bars = [{
        "open": float(x["open"]),
        "high": float(x["high"]),
        "low": float(x["low"]),
        "close": float(x["close"]),
        "volume": float(x["volume"]),
        "time": x.get("date")
    } for x in rows
        if all(k in x for k in ("open", "high", "low", "close", "volume"))]

    return aggregate_bars(bars, factor)

async def crypto_bars(session, symbol, interval):
    # يستخدم TWELVEDATA_API_KEY فقط بدون Binance
    if not TWELVE_KEY:
        return []

    td_interval_map = {
        "3m": ("5min", 1),
        "5m": ("5min", 1),
        "15m": ("15min", 1),
        "1h": ("1h", 1),
        "2h": ("1h", 2),
        "4h": ("4h", 1)
    }
    api_interval, factor = td_interval_map.get(interval, ("15min", 1))

    data = await get_json(
        session,
        f"{TWELVE_API}/time_series",
        params={
            "symbol": symbol,
            "interval": api_interval,
            "outputsize": 250,
            "apikey": TWELVE_KEY
        }
    )

    values = data.get("values", []) if isinstance(data, dict) else []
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
# TECHNICAL ANALYSIS & SCORE (10 - 100)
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

    gains = []
    losses = []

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

    rs = avg_gain / avg_loss
    return 100 - (100 / (1 + rs))

def atr(bars, period=14):
    if len(bars) < period + 1:
        return None

    trs = []

    for i in range(1, len(bars)):
        current = bars[i]
        previous = bars[i - 1]

        trs.append(max(
            current["high"] - current["low"],
            abs(current["high"] - previous["close"]),
            abs(current["low"] - previous["close"])
        ))

    return sum(trs[-period:]) / min(period, len(trs))

def vwap(bars, tf="15m"):
    window = {