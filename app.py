# -*- coding: utf-8 -*-
"""ربات پایش کلرزنی و کلرسنجی امور آبفا سرچهان - نسخه آزمایشی Webhook"""

import os
import re
import json
import hmac
import sqlite3
import logging
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import requests
import jdatetime
from flask import Flask, request, abort, jsonify
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("chlorine-bot")

TOKEN = os.getenv("BALE_BOT_TOKEN", "").strip()
ADMIN_IDS = {x.strip() for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip()}
REPORT_CHAT_IDS = [x.strip() for x in os.getenv("REPORT_CHAT_IDS", "").split(",") if x.strip()]
TIMEZONE = ZoneInfo(os.getenv("TIMEZONE", "Asia/Tehran"))
DB_PATH = os.getenv("DB_PATH", "/tmp/chlorine_bot.sqlite3")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()
RENDER_EXTERNAL_URL = os.getenv("RENDER_EXTERNAL_URL", "").rstrip("/")
API = f"https://tapi.bale.ai/bot{TOKEN}" if TOKEN else ""

# این هفت محدوده طبق اطلاعات اعلام‌شده، روزانه دو نوبت پایش می‌شوند.
TWICE_DAILY_VILLAGES = {
    "جمال آباد", "جمال‌آباد", "دهزیارت", "چنارویه", "مروشکان",
    "قاسم آباد", "قاسم‌آباد", "قنات ابراهیم", "قنات‌ابراهیم", "شهرک الزهرا", "شهرک‌الزهرا"
}

app = Flask(__name__)


def db():
    con = sqlite3.connect(DB_PATH, timeout=20)
    con.row_factory = sqlite3.Row
    return con


def init_db():
    folder = os.path.dirname(DB_PATH)
    if folder:
        os.makedirs(folder, exist_ok=True)
    with db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS operators(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            user_id TEXT UNIQUE,
            villages TEXT NOT NULL DEFAULT '',
            active INTEGER NOT NULL DEFAULT 1
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS reports(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            update_id TEXT UNIQUE,
            user_id TEXT,
            operator_name TEXT,
            village TEXT NOT NULL,
            report_type TEXT NOT NULL,
            shift TEXT NOT NULL,
            measured_at TEXT NOT NULL,
            chlorine REAL,
            chlorination_status TEXT,
            device_status TEXT,
            notes TEXT,
            created_at TEXT NOT NULL
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS processed_updates(
            update_id TEXT PRIMARY KEY,
            processed_at TEXT NOT NULL
        )""")


def bale_api(method, payload=None, timeout=25):
    if not API:
        raise RuntimeError("متغیر BALE_BOT_TOKEN تنظیم نشده است.")
    response = requests.post(f"{API}/{method}", json=payload or {}, timeout=timeout)
    response.raise_for_status()
    data = response.json()
    if not data.get("ok"):
        raise RuntimeError(f"Bale API: {data}")
    return data.get("result")


def send(chat_id, text):
    try:
        bale_api("sendMessage", {"chat_id": int(chat_id), "text": text})
    except Exception:
        log.exception("ارسال پیام به %s ناموفق بود", chat_id)


def send_to_recipients(text):
    for chat_id in REPORT_CHAT_IDS:
        send(chat_id, text)


def normalize(s):
    return (s or "").strip().replace("ي", "ی").replace("ك", "ک").replace("\u200c", " ")


def parse_fields(message_text):
    fields = {}
    for line in message_text.splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            fields[normalize(key)] = value.strip()
    return fields


def help_text():
    return (
        "🤖 ربات پایش کلرزنی و کلرسنجی امور آبفا سرچهان\n\n"
        "قالب ثبت گزارش:\n"
        "نوع=کلرسنجی\nروستا=جمال‌آباد\nنوبت=اول\nساعت=08:30\nکلر=0.4\n"
        "کلرزنی=فعال\nدستگاه=سالم\nتوضیحات=بدون مشکل\n\n"
        "دستورات:\n"
        "/start یا /help : راهنما\n"
        "/myid : نمایش شناسه کاربری\n"
        "/chatid : نمایش شناسه گروه/گفتگو\n"
        "/daily : گزارش روزانه\n"
        "/weekly : گزارش هفتگی\n"
        "/monthly : گزارش ماهانه\n"
        "/operators : فهرست آبداران (مدیر)\n"
        "/addop نام آبدار | شناسه کاربری | روستا۱،روستا۲ (مدیر)\n\n"
        "برای ثبت نام، ابتدا در گفتگوی خصوصی /start را بفرستید و شناسه خود را با /myid به مدیر بدهید."
    )


def parse_report(text, user_id, sender_name, update_id):
    fields = parse_fields(text)
    village = normalize(fields.get("روستا", ""))
    if not village:
        return None, "نام روستا مشخص نیست. برای دیدن نمونه، /help را بفرستید."

    shift = normalize(fields.get("نوبت", "اول")) or "اول"
    if shift not in ("اول", "دوم", "صبح", "عصر", "شب"):
        return None, "نوبت را «اول» یا «دوم» وارد کنید."
    chlorine_text = fields.get("کلر", "").strip().replace(",", ".").replace("٫", ".")
    chlorine = None
    if chlorine_text:
        try:
            chlorine = float(chlorine_text)
            if chlorine < 0 or chlorine > 10:
                return None, "مقدار کلر واردشده قابل قبول نیست؛ عدد را بررسی کنید."
        except ValueError:
            return None, "مقدار کلر باید عددی باشد؛ مانند 0.4."

    now = datetime.now(TIMEZONE)
    sender_name = sender_name or "کاربر ثبت‌نشده"
    with db() as c:
        op = c.execute(
            "SELECT name FROM operators WHERE user_id=? AND active=1",
            (str(user_id),)
        ).fetchone()
        operator_name = op["name"] if op else sender_name
        c.execute("""INSERT INTO reports(
            update_id,user_id,operator_name,village,report_type,shift,measured_at,
            chlorine,chlorination_status,device_status,notes,created_at
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
        (str(update_id), str(user_id), operator_name, village,
         normalize(fields.get("نوع", "کلرسنجی")) or "کلرسنجی",
         shift, fields.get("ساعت", now.strftime("%H:%M")), chlorine,
         fields.get("کلرزنی", "نامشخص"), fields.get("دستگاه", "نامشخص"),
         fields.get("توضیحات", ""), now.isoformat(timespec="seconds")))
    return {"village": village, "shift": shift, "chlorine": chlorine}, None


def period_start(period, now):
    if period == "daily":
        return now.replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "weekly":
        # هفت روز اخیر؛ گزارش هفتگی پنجشنبه ارسال می‌شود.
        return (now - timedelta(days=6)).replace(hour=0, minute=0, second=0, microsecond=0)
    first = jdatetime.date.today().replace(day=1).togregorian()
    return datetime(first.year, first.month, first.day, tzinfo=TIMEZONE)


def make_report(period="daily"):
    now = datetime.now(TIMEZONE)
    start = period_start(period, now)
    title = {"daily": "روزانه", "weekly": "هفتگی", "monthly": "ماهانه"}[period]
    with db() as c:
        rows = c.execute(
            "SELECT * FROM reports WHERE created_at>=? ORDER BY created_at",
            (start.isoformat(timespec="seconds"),)
        ).fetchall()
        operators = c.execute(
            "SELECT name,user_id,villages FROM operators WHERE active=1 ORDER BY name"
        ).fetchall()

    measured = [r["chlorine"] for r in rows if r["chlorine"] is not None]
    in_range = sum(0.2 <= value <= 0.8 for value in measured)
    out_range = len(measured) - in_range
    submitted_users = {r["user_id"] for r in rows if r["user_id"]}
    lines = [
        f"📊 گزارش {title} کلرزنی و کلرسنجی",
        "واحد کنترل کیفیت امور آبفا شهرستان سرچهان",
        f"بازه: {start.strftime('%Y/%m/%d %H:%M')} تا {now.strftime('%Y/%m/%d %H:%M')}",
        "",
        f"تعداد کل گزارش‌ها: {len(rows)}",
        f"آبداران فعال ثبت‌شده: {len(operators)}",
        f"آبداران دارای گزارش: {len(submitted_users)}",
        f"تعداد روستاهای دارای گزارش: {len(set(r['village'] for r in rows))}",
        f"اندازه‌گیری دارای عدد کلر: {len(measured)}",
        f"عددهای بین ۰٫۲ تا ۰٫۸: {in_range}",
        f"عددهای خارج از این بازه و نیازمند بررسی: {out_range}",
        "",
        "وضعیت آبداران:"
    ]
    for op in operators:
        if op["user_id"] and op["user_id"] not in submitted_users:
            lines.append(f"• بدون گزارش در این بازه: {op['name']}")

    if period == "daily":
        lines += ["", "کنترل نوبت دومرحله‌ای روستاهای تعیین‌شده:"]
        rows_today = rows
        for village in sorted(TWICE_DAILY_VILLAGES):
            normalized_rows = [r for r in rows_today if normalize(r["village"]) == normalize(village)]
            shifts = {normalize(r["shift"]) for r in normalized_rows}
            if not normalized_rows:
                lines.append(f"• {village}: گزارشی ثبت نشده")
            elif len(shifts) < 2:
                lines.append(f"• {village}: فقط یک نوبت ثبت شده؛ نوبت دیگر بررسی شود")
            else:
                lines.append(f"• {village}: دو نوبت ثبت شده")

    lines += ["", "جزئیات گزارش‌ها:"]
    for r in rows:
        cl = "ثبت نشده" if r["chlorine"] is None else str(r["chlorine"])
        lines.append(
            f"• {r['village']} | {r['operator_name']} | {r['report_type']} | "
            f"نوبت {r['shift']} | کلر: {cl}"
        )
    if not rows:
        lines.append("در این بازه گزارشی ثبت نشده است.")
    lines.append(
        "\nتوجه: بازه ۰٫۲ تا ۰٫۸ صرفاً شاخص کنترلی ثبت‌شده در این سامانه است؛ "
        "اقدام عملیاتی باید طبق دستورالعمل معتبر و نظر مسئول کنترل کیفیت انجام شود."
    )
    return "\n".join(lines)


def handle_message(msg, update_id):
    chat = msg.get("chat") or {}
    user = msg.get("from") or {}
    chat_id = str(chat.get("id", ""))
    user_id = str(user.get("id", ""))
    sender_name = " ".join(
        x for x in [user.get("first_name", ""), user.get("last_name", "")] if x
    ).strip()
    text = (msg.get("text") or "").strip()
    if not chat_id or not text:
        return

    if text.startswith(("/start", "/help")):
        send(chat_id, help_text())
        return
    if text.startswith("/myid"):
        send(chat_id, f"شناسه کاربری: {user_id}\nشناسه گفتگو: {chat_id}")
        return
    if text.startswith("/chatid"):
        send(chat_id, f"شناسه گروه/گفتگو: {chat_id}")
        return
    if text.startswith("/daily"):
        send(chat_id, make_report("daily")); return
    if text.startswith("/weekly"):
        send(chat_id, make_report("weekly")); return
    if text.startswith("/monthly"):
        send(chat_id, make_report("monthly")); return

    if text.startswith("/operators"):
        if user_id not in ADMIN_IDS:
            send(chat_id, "این دستور فقط برای مدیر مجاز است."); return
        with db() as c:
            ops = c.execute(
                "SELECT name,user_id,villages FROM operators WHERE active=1 ORDER BY name"
            ).fetchall()
        body = "\n".join(
            f"• {o['name']} | {o['user_id'] or 'بدون شناسه'} | {o['villages']}"
            for o in ops
        ) or "فهرست آبداران خالی است."
        send(chat_id, "فهرست آبداران:\n" + body)
        return

    if text.startswith("/addop"):
        if user_id not in ADMIN_IDS:
            send(chat_id, "این دستور فقط برای مدیر مجاز است."); return
        try:
            payload = text.split(" ", 1)[1]
            name, op_id, villages = [part.strip() for part in payload.split("|", 2)]
            if not name or not op_id:
                raise ValueError("نام و شناسه الزامی است")
            with db() as c:
                c.execute("""INSERT INTO operators(name,user_id,villages)
                    VALUES(?,?,?)
                    ON CONFLICT(user_id) DO UPDATE SET
                    name=excluded.name,villages=excluded.villages,active=1""",
                    (name, op_id, villages))
            send(chat_id, "آبدار و روستاهای تحت پوشش با موفقیت ثبت/به‌روزرسانی شد.")
        except Exception:
            send(chat_id, "قالب صحیح:\n/addop نام آبدار | شناسه کاربری | روستا۱،روستا۲")
        return

    if "روستا=" in text:
        result, error = parse_report(text, user_id, sender_name, update_id)
        if error:
            send(chat_id, "⚠️ " + error); return
        cl = result["chlorine"]
        status = "ثبت شد"
        if cl is not None and not (0.2 <= cl <= 0.8):
            status = "ثبت شد؛ مقدار خارج از بازه کنترلی است و باید بررسی شود"
        send(chat_id,
             f"✅ گزارش ثبت شد.\nروستا: {result['village']}\n"
             f"نوبت: {result['shift']}\nوضعیت: {status}")
        return

    send(chat_id, "پیام دریافت شد. برای راهنمای ثبت گزارش، /help را بفرستید.")


def process_update(update):
    update_id = str(update.get("update_id", ""))
    if not update_id:
        return
    with db() as c:
        exists = c.execute(
            "SELECT 1 FROM processed_updates WHERE update_id=?", (update_id,)
        ).fetchone()
        if exists:
            return
        c.execute(
            "INSERT INTO processed_updates(update_id,processed_at) VALUES(?,?)",
            (update_id, datetime.now(TIMEZONE).isoformat(timespec="seconds"))
        )
    msg = update.get("message") or update.get("edited_message")
    if msg:
        handle_message(msg, update_id)


@app.get("/")
def home():
    return "Chlorine monitoring bot is running.", 200


@app.get("/health")
def health():
    return jsonify({"status": "ok", "service": "chlorine-monitoring-bot"}), 200


@app.post("/bale/" + (WEBHOOK_SECRET or "secret-not-configured"))
def bale_webhook():
    if not WEBHOOK_SECRET:
        abort(503)
    update = request.get_json(silent=True) or {}
    try:
        process_update(update)
    except Exception:
        log.exception("پردازش update ناموفق بود")
        return jsonify({"ok": False}), 500
    return jsonify({"ok": True}), 200


def register_webhook():
    if not TOKEN or not WEBHOOK_SECRET or not RENDER_EXTERNAL_URL:
        log.warning("Webhook خودکار تنظیم نشد؛ متغیرهای توکن، secret یا URL کامل نیستند.")
        return
    url = f"{RENDER_EXTERNAL_URL}/bale/{WEBHOOK_SECRET}"
    try:
        result = bale_api("setWebhook", {"url": url})
        log.info("Webhook registered: %s", result)
    except Exception:
        log.exception("ثبت Webhook در بله ناموفق بود")


def daily_job():
    send_to_recipients(make_report("daily"))


def weekly_job():
    send_to_recipients(make_report("weekly"))


def monthly_job():
    today = jdatetime.date.today()
    tomorrow = today + timedelta(days=1)
    if tomorrow.month != today.month or tomorrow.year != today.year:
        send_to_recipients(make_report("monthly"))


init_db()
scheduler = BackgroundScheduler(timezone=TIMEZONE)
scheduler.add_job(daily_job, CronTrigger(hour=18, minute=0, timezone=TIMEZONE),
                  id="daily", replace_existing=True)
scheduler.add_job(weekly_job, CronTrigger(day_of_week="thu", hour=18, minute=5, timezone=TIMEZONE),
                  id="weekly", replace_existing=True)
scheduler.add_job(monthly_job, CronTrigger(hour=18, minute=10, timezone=TIMEZONE),
                  id="monthly", replace_existing=True)
scheduler.start()
register_webhook()


if __name__ == "__main__":
    # اجرای محلی برای آزمایش؛ Render از gunicorn استفاده می‌کند.
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "10000")))
