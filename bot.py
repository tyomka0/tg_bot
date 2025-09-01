# bot.py — Telegram Binance Futures Signals Bot (Python 3.12)
# -----------------------------------------------------------
# Плани:
#  LITE ($49/2039₴): сигнали о 11:00, 17:00, 22:00 (Europe/Kyiv)
#  PRO  ($149/6099₴): сигнали щогодини о :00 (Europe/Kyiv)
# Можливості:
#  - Підписки в SQLite (users, subs, admins)
#  - Власник + адміни; /grant, /revoke по @username; /setadmin @user +|-
#  - Аналіз 10m свічок (EMA200, RSI, MACD, ATR) і вибір найкращого символу
#  - Розсилки для LITE/PRO за розкладом
#
# DISCLAIMER: Освітній приклад. Не фінансова порада. Торгівля ф’ючерсами — високий ризик.

import asyncio
import logging
import os
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, time
from typing import List, Optional, Tuple
from zoneinfo import ZoneInfo

import requests
from telegram import Update, InlineKeyboardMarkup, InlineKeyboardButton
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    ContextTypes,
)

# ===================== CONFIG =====================
BOT_TOKEN = "8400600638:AAE4XmMsYVcTPJFQI2fy4GSvoaBCzTqYxgo"   # твій токен
OWNER_ID = 1831632503                                           # ти — власник

TZ = ZoneInfo("Europe/Kyiv")
DB_PATH = "subscriptions.db"

# Список монет (міняй як хочеш)
SYMBOLS = "BTCUSDT,ETHUSDT,BNBUSDT,SOLUSDT,XRPUSDT,ADAUSDT,DOGEUSDT,LINKUSDT,TONUSDT,AVAXUSDT".split(",")

PLAN_LITE = "LITE"
PLAN_PRO  = "PRO"
PLAN_RANK = {None: 0, PLAN_LITE: 1, PLAN_PRO: 2}
PRICE_LITE_USD, PRICE_LITE_UAH = 49, 2039
PRICE_PRO_USD,  PRICE_PRO_UAH  = 149, 6099

BINANCE_URL = "https://api.binance.com/api/v3/klines"
KLINE_LIMIT = 200

WELCOME = (
    "Привіт! Я бот з аналітикою 10-хвилинних свічок Binance Futures.\n\n"
    f"Плани:\n"
    f"• LITE — ${PRICE_LITE_USD}/{PRICE_LITE_UAH}₴ — сигнали о 11:00, 17:00, 22:00 (Київ)\n"
    f"• PRO  — ${PRICE_PRO_USD}/{PRICE_PRO_UAH}₴ — сигнали щогодини о :00 (Київ)\n\n"
    "⚠️ Відмова від відповідальності: це не фінансова порада. Торгівля ф’ючерсами — ризикова.\n"
)
BUY_TEXT = (
    "Оберіть пакет і перейдіть до оплати. Після оплати натисніть ‘Я оплатив’ — "
    "адміністратор підтвердить підписку.\n\n"
    f"LITE — ${PRICE_LITE_USD}/{PRICE_LITE_UAH}₴\n"
    f"PRO  — ${PRICE_PRO_USD}/{PRICE_PRO_UAH}₴"
)
PAY_URL_LITE = "https://your-payment-link.example/lite"  # заміни на реальні
PAY_URL_PRO  = "https://your-payment-link.example/pro"

# ===================== DB LAYER =====================
def _parse_dt(s: Optional[str]) -> Optional[datetime]:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s)
    except Exception:
        return None

class SubDB:
    def __init__(self, path: str):
        self.path = path
        self._init()

    def _get(self):
        return sqlite3.connect(self.path)

    def _init(self):
        with self._get() as con:
            con.execute("""
                CREATE TABLE IF NOT EXISTS users (
                  user_id INTEGER PRIMARY KEY,
                  username TEXT,
                  first_name TEXT,
                  last_name TEXT,
                  created_at TEXT DEFAULT CURRENT_TIMESTAMP
                )
            """)
            con.execute("""
                CREATE TABLE IF NOT EXISTS subs (
                  user_id INTEGER PRIMARY KEY,
                  plan TEXT,
                  expires_at TEXT
                )
            """)
            con.execute("""
                CREATE TABLE IF NOT EXISTS admins (
                  user_id INTEGER PRIMARY KEY
                )
            """)
            # на всяк випадок — власник завжди адмін
            con.execute("INSERT OR IGNORE INTO admins(user_id) VALUES (?)", (OWNER_ID,))
            con.commit()

    # users
    def ensure_user(self, user_id: int, username: str, first_name: str, last_name: str):
        with self._get() as con:
            con.execute(
                "INSERT OR IGNORE INTO users(user_id, username, first_name, last_name) VALUES (?,?,?,?)",
                (user_id, (username or ""), first_name or "", last_name or ""),
            )
            # оновимо username якщо змінювався
            con.execute("UPDATE users SET username=? WHERE user_id=?", ((username or ""), user_id))
            con.commit()

    def get_user_by_username(self, username: str):
        uname = (username or "").lstrip("@").lower()
        with self._get() as con:
            cur = con.execute("SELECT user_id, username FROM users WHERE LOWER(username)=?", (uname,))
            return cur.fetchone()  # (user_id, username) або None

    # subs
    def set_sub(self, user_id: int, plan: Optional[str], days: int):
        exp = None
        if plan:
            exp = (datetime.now(TZ) + timedelta(days=days)).isoformat()
        with self._get() as con:
            con.execute(
                "INSERT INTO subs(user_id, plan, expires_at) VALUES (?,?,?) "
                "ON CONFLICT(user_id) DO UPDATE SET plan=excluded.plan, expires_at=excluded.expires_at",
                (user_id, plan, exp),
            )
            con.commit()

    def revoke(self, user_id: int):
        with self._get() as con:
            con.execute("DELETE FROM subs WHERE user_id=?", (user_id,))
            con.commit()

    def get_sub(self, user_id: int):
        with self._get() as con:
            cur = con.execute("SELECT plan, expires_at FROM subs WHERE user_id=?", (user_id,))
            row = cur.fetchone()
            if not row:
                return None, None
            plan, expires = row
            return plan, _parse_dt(expires)

    def active_users(self, min_rank: int) -> List[int]:
        now = datetime.now(TZ)
        with self._get() as con:
            cur = con.execute("SELECT user_id, plan, expires_at FROM subs")
            res = []
            for uid, plan, exp_s in cur.fetchall():
                exp = _parse_dt(exp_s)
                if plan in PLAN_RANK and PLAN_RANK[plan] >= min_rank and exp and exp > now:
                    res.append(uid)
            return res

    # admins
    def add_admin(self, user_id: int):
        with self._get() as con:
            con.execute("INSERT OR IGNORE INTO admins(user_id) VALUES (?)", (user_id,))
            con.commit()

    def remove_admin(self, user_id: int):
        with self._get() as con:
            con.execute("DELETE FROM admins WHERE user_id=?", (user_id,))
            con.commit()

    def list_admins(self) -> List[int]:
        with self._get() as con:
            cur = con.execute("SELECT user_id FROM admins")
            return [r[0] for r in cur.fetchall()]

    def is_admin(self, user_id: int) -> bool:
        if user_id == OWNER_ID:
            return True
        with self._get() as con:
            cur = con.execute("SELECT 1 FROM admins WHERE user_id=?", (user_id,))
            return cur.fetchone() is not None

DB = SubDB(DB_PATH)

# ===================== TA / BINANCE =====================
@dataclass
class Candle:
    ts: int
    open: float
    high: float
    low: float
    close: float
    volume: float

@dataclass
class Signal:
    symbol: str
    direction: str
    entry: float
    stop: float
    tp1: float
    tp2: float
    score: float
    reason: str

def fetch_klines(symbol: str, interval: str = "10m", limit: int = KLINE_LIMIT) -> List[Candle]:
    r = requests.get(BINANCE_URL, params={"symbol": symbol, "interval": interval, "limit": limit}, timeout=10)
    r.raise_for_status()
    data = r.json()
    return [Candle(int(k[0]), float(k[1]), float(k[2]), float(k[3]), float(k[4]), float(k[5])) for k in data]

def ema(series: List[float], period: int) -> List[float]:
    k = 2 / (period + 1)
    out, eprev = [], None
    for v in series:
        eprev = v if eprev is None else v * k + eprev * (1 - k)
        out.append(eprev)
    return out

def rsi(series: List[float], period: int = 14) -> List[float]:
    gains, losses = [0.0], [0.0]
    for i in range(1, len(series)):
        d = series[i] - series[i-1]
        gains.append(max(d, 0)); losses.append(max(-d, 0))
    avg_gain = sum(gains[1:period+1]) / period
    avg_loss = sum(losses[1:period+1]) / period
    vals = [50.0] * len(series)
    for i in range(period+1, len(series)):
        avg_gain = (avg_gain*(period-1) + gains[i]) / period
        avg_loss = (avg_loss*(period-1) + losses[i]) / period
        rs = (avg_gain / avg_loss) if avg_loss != 0 else 999999
        vals[i] = 100 - (100 / (1 + rs))
    return vals

def atr(highs: List[float], lows: List[float], closes: List[float], period: int = 14) -> List[float]:
    trs = [0.0]
    for i in range(1, len(closes)):
        tr = max(highs[i] - lows[i], abs(highs[i] - closes[i-1]), abs(lows[i] - closes[i-1]))
        trs.append(tr)
    out, eprev = [], None
    k = 2 / (period + 1)
    for t in trs:
        eprev = t if eprev is None else t * k + eprev * (1 - k)
        out.append(eprev)
    return out

def macd(series: List[float], fast: int = 12, slow: int = 26, signal: int = 9):
    ef = ema(series, fast); es = ema(series, slow)
    macd_line = [f - s for f, s in zip(ef, es)]
    signal_line = ema(macd_line, signal)
    hist = [m - s for m, s in zip(macd_line, signal_line)]
    return macd_line, signal_line, hist

def analyze_symbol(symbol: str) -> Optional[Signal]:
    try:
        candles = fetch_klines(symbol)
        if len(candles) < 60:
            return None
        closes = [c.close for c in candles]
        highs  = [c.high  for c in candles]
        lows   = [c.low   for c in candles]

        ema200 = ema(closes, 200)
        m_line, s_line, hist = macd(closes)
        r = rsi(closes)
        a = atr(highs, lows, closes)

        last = closes[-1]
        last_hist, prev_hist = hist[-1], hist[-2]
        last_rsi = r[-1]
        last_ema200 = ema200[-1]
        last_atr = a[-1]

        direction = "FLAT"; reason = []; score = 0.0
        bull_cross = prev_hist <= 0 < last_hist
        bear_cross = prev_hist >= 0 > last_hist

        if last > last_ema200 and last_rsi >= 50 and last_hist > 0:
            direction = "LONG"
            score = abs(last_hist) * 2 + (last_rsi - 50) / 10 + (last - last_ema200) / max(1e-9, last_ema200) * 50
            reason.append("price>EMA200, RSI>50, MACD up")
        elif last < last_ema200 and last_rsi <= 50 and last_hist < 0:
            direction = "SHORT"
            score = abs(last_hist) * 2 + (50 - last_rsi) / 10 + (last_ema200 - last) / max(1e-9, last_ema200) * 50
            reason.append("price<EMA200, RSI<50, MACD down")
        elif bull_cross:
            direction = "LONG"; score = abs(last_hist) * 1.5; reason.append("MACD bull cross")
        elif bear_cross:
            direction = "SHORT"; score = abs(last_hist) * 1.5; reason.append("MACD bear cross")
        else:
            return None

        if direction == "LONG":
            stop = last - 1.5 * last_atr
            entry = last
            R = max(entry - stop, 1e-9)
            tp1 = entry + 1.5 * R
            tp2 = entry + 2.0 * R
        else:
            stop = last + 1.5 * last_atr
            entry = last
            R = max(stop - entry, 1e-9)
            tp1 = entry - 1.5 * R
            tp2 = entry - 2.0 * R

        return Signal(symbol, direction,
                      round(entry, 6), round(stop, 6),
                      round(tp1, 6), round(tp2, 6),
                      round(score, 4), ", ".join(reason))
    except Exception as e:
        logging.exception("analyze_symbol error for %s: %s", symbol, e)
        return None

def pick_best_signal(symbols: List[str]) -> Optional[Signal]:
    best: Optional[Signal] = None
    for s in symbols:
        sig = analyze_symbol(s)
        if not sig:
            continue
        if not best or sig.score > best.score:
            best = sig
    return best

def format_signal(sig: Signal) -> str:
    now = datetime.now(TZ).strftime("%Y-%m-%d %H:%M")
    return (
        f"📊 {now} (Kyiv)\n"
        f"⏱ 10m • {sig.symbol}\n"
        f"➡️ {sig.direction}\n"
        f"💰 Entry: <b>{sig.entry}</b>\n"
        f"🛑 Stop: <b>{sig.stop}</b>\n"
        f"🎯 TP1: <b>{sig.tp1}</b> — TP2: <b>{sig.tp2}</b>\n"
        f"⚙️ Reason: {sig.reason}\n\n"
        f"⚠️ Не фінансова порада. Ризики ваші."
    )

# ===================== ACCESS HELPERS =====================
def admin_only(func):
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        uid = update.effective_user.id
        if not DB.is_admin(uid):
            msg = update.message or (update.callback_query.message if update.callback_query else None)
            if msg:
                await msg.reply_text("Лише для адмінів")
            return
        return await func(update, context)
    return wrapper

# ===================== HANDLERS =====================
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user
    DB.ensure_user(u.id, u.username or "", u.first_name or "", u.last_name or "")
    plan, exp = DB.get_sub(u.id)
    status = (f"📦 Ваш план: {plan}\n⏳ Діє до: {exp.astimezone(TZ).strftime('%Y-%m-%d %H:%M')}"
              if plan and exp else "У вас поки немає активної підписки.")
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("🛒 Купити пакет", callback_data="buy")]])
    await update.message.reply_text(WELCOME + "\n" + status, reply_markup=kb)

async def buy_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user
    DB.ensure_user(u.id, u.username or "", u.first_name or "", u.last_name or "")
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("Купити LITE", url=PAY_URL_LITE)],
        [InlineKeyboardButton("Купити PRO",  url=PAY_URL_PRO)],
        [InlineKeyboardButton("Я оплатив — чекати підтвердження", callback_data="paid")],
    ])
    await update.message.reply_text(BUY_TEXT, reply_markup=kb)

async def buy_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not q:
        return
    await q.answer()
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("Купити LITE", url=PAY_URL_LITE)],
        [InlineKeyboardButton("Купити PRO",  url=PAY_URL_PRO)],
        [InlineKeyboardButton("Я оплатив — чекати підтвердження", callback_data="paid")],
    ])
    await q.edit_message_text(BUY_TEXT, reply_markup=kb)

async def paid_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not q:
        return
    await q.answer()
    # Сповістити власника + усіх адмінів
    notify_ids = {OWNER_ID} | set(DB.list_admins())
    for admin_id in notify_ids:
        try:
            await context.bot.send_message(
                admin_id,
                f"💳 Користувач {q.from_user.id} @{q.from_user.username or '-'} натиснув ‘Я оплатив’. "
                f"Перевірте оплату і видайте /grant @{q.from_user.username} LITE 30 або PRO 30"
            )
        except Exception:
            pass
    await q.edit_message_text("Дякую! Запит на підтвердження відправлено адміністратору.")

async def status_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user
    plan, exp = DB.get_sub(u.id)
    if plan and exp:
        await update.message.reply_text(f"📦 План: {plan}\n⏳ Діє до: {exp.astimezone(TZ).strftime('%Y-%m-%d %H:%M')}")
    else:
        await update.message.reply_text("У вас немає активної підписки. Використайте /buy")

@admin_only
async def grant_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    /grant @username LITE 30
    /grant @username PRO 60
    """
    try:
        target = context.args[0]
        plan = context.args[1].upper()
        days = int(context.args[2])
        if plan not in (PLAN_LITE, PLAN_PRO):
            raise ValueError("bad plan")
        row = DB.get_user_by_username(target)
        if not row:
            await update.message.reply_text("Користувача з таким @username не знайдено. Попросіть його натиснути /start.")
            return
        user_id, _ = row
        DB.set_sub(user_id, plan, days)
        await update.message.reply_text(f"OK: видано {plan} на {days} днів для {target}")
        try:
            await context.bot.send_message(user_id, f"✅ Ваш план {plan} активовано на {days} днів. Дякуємо!")
        except Exception:
            pass
    except Exception:
        await update.message.reply_text("Приклад: /grant @username LITE 30")

@admin_only
async def revoke_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    /revoke @username
    """
    try:
        target = context.args[0]
        row = DB.get_user_by_username(target)
        if not row:
            await update.message.reply_text("Користувача з таким @username не знайдено.")
            return
        user_id, _ = row
        DB.revoke(user_id)
        await update.message.reply_text(f"OK: підписку {target} скасовано")
        try:
            await context.bot.send_message(user_id, "ℹ️ Ваша підписка відключена адміном.")
        except Exception:
            pass
    except Exception:
        await update.message.reply_text("Приклад: /revoke @username")

async def setadmin_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Лише власник.
    /setadmin @username +
    /setadmin @username -
    """
    uid = update.effective_user.id
    if uid != OWNER_ID:
        await update.message.reply_text("Команда доступна лише власнику.")
        return
    try:
        target = context.args[0]
        op = context.args[1]
        row = DB.get_user_by_username(target)
        if not row:
            await update.message.reply_text("Користувача з таким @username не знайдено. Нехай він натисне /start.")
            return
        user_id, _ = row
        if op == "+":
            DB.add_admin(user_id)
            await update.message.reply_text(f"✅ {target} тепер адміністратор.")
            try:
                await context.bot.send_message(user_id, "✅ Вам надані права адміністратора.")
            except Exception:
                pass
        elif op == "-":
            if user_id == OWNER_ID:
                await update.message.reply_text("Неможливо зняти права власника.")
                return
            DB.remove_admin(user_id)
            await update.message.reply_text(f"🟡 {target} більше не адміністратор.")
            try:
                await context.bot.send_message(user_id, "🟡 Ваші права адміністратора знято.")
            except Exception:
                pass
        else:
            await update.message.reply_text("Друга частина має бути '+' або '-'. Приклад: /setadmin @user +")
    except Exception:
        await update.message.reply_text("Приклад: /setadmin @user +")

@admin_only
async def ping_signal(update: Update, context: ContextTypes.DEFAULT_TYPE):
    sig = pick_best_signal(SYMBOLS)
    if not sig:
        await update.message.reply_text("Немає якісного сигналу (FLAT)")
        return
    await update.message.reply_text(format_signal(sig), parse_mode=ParseMode.HTML)

# ===================== BROADCAST JOBS =====================
async def broadcast(plan_rank: int, context: ContextTypes.DEFAULT_TYPE):
    users = DB.active_users(plan_rank)
    if not users:
        return
    sig = pick_best_signal(SYMBOLS)
    if not sig:
        text = (
            f"📊 {datetime.now(TZ).strftime('%Y-%m-%d %H:%M')} (Kyiv)\n"
            f"⏱ 10m • Немає чіткого сигналу (FLAT)\n\n"
            f"⚠️ Не фінансова порада."
        )
    else:
        text = format_signal(sig)
    for uid in users:
        try:
            await context.bot.send_message(uid, text, parse_mode=ParseMode.HTML)
        except Exception:
            pass

async def job_lite(context: ContextTypes.DEFAULT_TYPE):
    await broadcast(PLAN_RANK[PLAN_LITE], context)

async def job_pro_hourly(context: ContextTypes.DEFAULT_TYPE):
    await broadcast(PLAN_RANK[PLAN_PRO], context)

# ===================== MAIN =====================
def register_handlers(app: Application):
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("buy", buy_cmd))
    app.add_handler(CallbackQueryHandler(buy_cb, pattern="^buy$"))
    app.add_handler(CallbackQueryHandler(paid_cb, pattern="^paid$"))
    app.add_handler(CommandHandler("status", status_cmd))

    # admin tools
    app.add_handler(CommandHandler("grant", grant_cmd))
    app.add_handler(CommandHandler("revoke", revoke_cmd))
    app.add_handler(CommandHandler("setadmin", setadmin_cmd))
    app.add_handler(CommandHandler("signal", ping_signal))

def schedule_jobs(app: Application):
    jq = app.job_queue
    # LITE: 11:00, 17:00, 22:00 Kyiv
    jq.run_daily(job_lite,   time=time(11, 0, tzinfo=TZ), name="lite-11")
    jq.run_daily(job_lite,   time=time(17, 0, tzinfo=TZ), name="lite-17")
    jq.run_daily(job_lite,   time=time(22, 0, tzinfo=TZ), name="lite-22")
    # PRO: hourly at :00 Kyiv
    for h in range(24):
        jq.run_daily(job_pro_hourly, time=time(h, 0, tzinfo=TZ), name=f"pro-{h:02d}")

def main():
    if not BOT_TOKEN or len(BOT_TOKEN) < 20:
        raise SystemExit("BOT_TOKEN виглядає некоректним.")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    app = Application.builder().token(BOT_TOKEN).build()
    register_handlers(app)
    schedule_jobs(app)

    # Запуск long polling + JobQueue
    app.run_polling(close_loop=False)

if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass