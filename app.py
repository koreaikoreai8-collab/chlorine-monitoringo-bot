import os
import re
import time
import logging
import sqlite3
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import requests
import jdatetime
from dotenv import load_dotenv
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

load_dotenv()

TZ = ZoneInfo(os.getenv("TIMEZONE", "Asia/Tehran"))
TOKEN = os.getenv("BALE_BOT_TOKEN", "").strip()
DB_PATH = os.getenv("DB_PATH", "data.sqlite3")
REPORT_CHAT_IDS = [x.strip() for x in os.getenv("REPORT_CHAT_IDS", "").split(",") if x.strip()]
ADMIN_IDS = {x.strip() for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip()}
API = f"https://tapi.bale.ai/bot{TOKEN}" if TOKEN else ""

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")


def db():
    return sqlite3.connect(DB_PATH)


def normalize_village(name):
    name = (name or "").strip()
    name = name.replace("ي", "ی").replace("ك", "ک")
    return re.sub(r"\s+", " ", name)


def init_db():
    with db() as c:
        c.row_factory = sqlite3.Row
        c.execute("""
            CREATE TABLE IF NOT EXISTS operators(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                user_id TEXT UNIQUE,
                villages TEXT NOT NULL DEFAULT '',
                active INTEGER NOT NULL DEFAULT 1
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS reports(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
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
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS updates_seen(
                update_id INTEGER PRIMARY KEY
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS village_assignments(
                village_key TEXT PRIMARY KEY,
                village TEXT NOT NULL,
                user_id TEXT NOT NULL
            )
        """)
        c.execute("""
            CREATE INDEX IF NOT EXISTS idx_village_operator
            ON village_assignments(user_id)
        """)

        # Migrate old village lists into the dedicated assignment table.
        old_operators = c.execute(
            "SELECT user_id, villages FROM operators WHERE active=1"
        ).fetchall()
        for op in old_operators:
            if not op["user_id"]:
                continue
            for village in (op["villages"] or "").split(","):
                village = village.strip()
                if not village:
                    continue
                key = normalize_village(village)
                c.execute("""
                    INSERT OR IGNORE INTO village_assignments
                    (village_key, village, user_id)
                    VALUES (?, ?, ?)
                """, (key, village, str(op["user_id"])))


def api(method, payload=None, timeout=35):
    if not API:
        raise RuntimeError("BALE_BOT_TOKEN در فایل .env تنظیم نشده است.")
    response = requests.post(f"{API}/{method}", json=payload or {}, timeout=timeout)
    response.raise_for_status()
    data = response.json()
    if not data.get("ok"):
        raise RuntimeError(f"Bale API error: {data}")
    return data.get("result")


def send(chat_id, message):
    try:
        api("sendMessage", {"chat_id": int(chat_id), "text": message})
    except Exception as exc:
        logging.exception("ارسال پیام به %s ناموفق بود: %s", chat_id, exc)


def send_to_recipients(message):
    for chat_id in REPORT_CHAT_IDS:
        send(chat_id, message)
    if not REPORT_CHAT_IDS:
        logging.warning("REPORT_CHAT_IDS تنظیم نشده است؛ گزارش خودکار ارسال نشد.")


def assign_village(village, user_id):
    village = (village or "").strip()
    key = normalize_village(village)
    user_id = str(user_id).strip()
    if not key or not user_id:
        return False, "نام روستا و شناسه آبدار الزامی است."

    with db() as c:
        c.row_factory = sqlite3.Row
        operator = c.execute("""
            SELECT name FROM operators
            WHERE user_id=? AND active=1
        """, (user_id,)).fetchone()
        if not operator:
            return False, "آبدار با این شناسه ثبت نشده یا غیرفعال است."

        old = c.execute("""
            SELECT user_id FROM village_assignments WHERE village_key=?
        """, (key,)).fetchone()

        c.execute("""
            INSERT INTO village_assignments(village_key, village, user_id)
            VALUES (?, ?, ?)
            ON CONFLICT(village_key) DO UPDATE SET
                village=excluded.village,
                user_id=excluded.user_id
        """, (key, village, user_id))

    if old and str(old["user_id"]) != user_id:
        return True, f"مسئولیت روستای «{village}» به آبدار جدید منتقل شد."
    return True, f"روستای «{village}» با موفقیت به آبدار تخصیص یافت."


def get_operator_villages(user_id):
    with db() as c:
        c.row_factory = sqlite3.Row
        rows = c.execute("""
            SELECT village FROM village_assignments
            WHERE user_id=? ORDER BY village
        """, (str(user_id),)).fetchall()
    return [row["village"] for row in rows]


def get_all_villages():
    with db() as c:
        c.row_factory = sqlite3.Row
        return c.execute("""
            SELECT v.village, o.name, v.user_id
            FROM village_assignments v
            LEFT JOIN operators o ON o.user_id=v.user_id
            ORDER BY v.village
        """).fetchall()


def parse_report(message_text, user_id, sender_name):
    fields = {}
    for line in message_text.splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            key = key.strip().replace("ي", "ی").replace("ك", "ک")
            fields[key] = value.strip()

    village_input = fields.get("روستا", "")
    if not village_input:
        return None, "نام روستا مشخص نیست. نمونه قالب را با دستور /help دریافت کنید."

    village_key = normalize_village(village_input)
    report_type = fields.get("نوع", "کلرسنجی")
    shift = fields.get("نوبت", "اول")
    measured_at = fields.get("ساعت", datetime.now(TZ).strftime("%H:%M"))

    chlorine_text = fields.get("کلر", "").replace(",", ".")
    chlorine = None
    if chlorine_text:
        try:
            chlorine = float(chlorine_text)
            if not 0 <= chlorine <= 10:
                return None, "مقدار کلر واردشده نامعتبر است؛ عدد را بررسی کنید."
        except ValueError:
            return None, "مقدار کلر باید عددی باشد؛ مانند ۰٫۴ یا 0.4."

    now = datetime.now(TZ).isoformat(timespec="seconds")
    with db() as c:
        c.row_factory = sqlite3.Row
        operator = c.execute("""
            SELECT name FROM operators
            WHERE user_id=? AND active=1
        """, (str(user_id),)).fetchone()

        if not operator:
            return None, "شما به‌عنوان آبدار فعال در سامانه ثبت نشده‌اید."

        assignment = c.execute("""
            SELECT village FROM village_assignments
            WHERE village_key=? AND user_id=?
        """, (village_key, str(user_id))).fetchone()

        if not assignment:
            return None, (
                "این روستا به شما تخصیص داده نشده است. "
                "لطفاً با مسئول کنترل کیفیت تماس بگیرید."
            )

        village = assignment["village"]
        operator_name = operator["name"]
        c.execute("""
            INSERT INTO reports(
                user_id, operator_name, village, report_type, shift,
                measured_at, chlorine, chlorination_status, device_status,
                notes, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            str(user_id), operator_name, village, report_type, shift,
            measured_at, chlorine, fields.get("کلرزنی", "نامشخص"),
            fields.get("دستگاه", "نامشخص"), fields.get("توضیحات", ""), now
        ))

    return {
        "village": village,
        "type": report_type,
        "shift": shift,
        "chlorine": chlorine,
        "operator": operator_name
    }, None


def make_report(period="daily"):
    now = datetime.now(TZ)
    if period == "daily":
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        title = "گزارش روزانه"
    elif period == "weekly":
        # Week ending Thursday: report the previous seven calendar days.
        days_since_thursday = (now.weekday() - 3) % 7
        end_day = (now - timedelta(days=days_since_thursday)).date()
        start_day = end_day - timedelta(days=6)
        start = datetime.combine(start_day, datetime.min.time(), tzinfo=TZ)
        title = "گزارش هفتگی"
    else:
        first_day = jdatetime.date.today().replace(day=1).togregorian()
        start = datetime(first_day.year, first_day.month, first_day.day, tzinfo=TZ)
        title = "گزارش ماهانه"

    with db() as c:
        c.row_factory = sqlite3.Row
        rows = c.execute("""
            SELECT * FROM reports
            WHERE created_at>=? ORDER BY created_at
        """, (start.isoformat(timespec="seconds"),)).fetchall()
        operator_count = c.execute(
            "SELECT COUNT(*) AS n FROM operators WHERE active=1"
        ).fetchone()["n"]
        assigned_villages = c.execute(
            "SELECT COUNT(*) AS n FROM village_assignments"
        ).fetchone()["n"]

    measured = [row["chlorine"] for row in rows if row["chlorine"] is not None]
    in_range = sum(0.2 <= value <= 0.8 for value in measured)
    out_range = len(measured) - in_range
    villages = sorted(set(row["village"] for row in rows))

    lines = [
        f"📊 {title} کلرزنی و کلرسنجی",
        "واحد کنترل کیفیت امور آبفا شهرستان سرچهان",
        f"بازه: {start.strftime('%Y/%m/%d')} تا {now.strftime('%Y/%m/%d')}",
        "",
        f"تعداد کل گزارش‌ها: {len(rows)}",
        f"تعداد آبداران فعال: {operator_count}",
        f"تعداد روستاهای تخصیص‌یافته: {assigned_villages}",
        f"تعداد روستاهای دارای گزارش: {len(villages)}",
        f"اندازه‌گیری‌های دارای عدد کلر: {len(measured)}",
        f"در محدوده کنترلی نمونه ۰٫۲ تا ۰٫۸: {in_range}",
        f"خارج از این محدوده و نیازمند بررسی: {out_range}",
        "",
        "جزئیات گزارش‌ها:"
    ]
    for row in rows:
        chlorine_value = "ثبت نشده" if row["chlorine"] is None else str(row["chlorine"])
        lines.append(
            f"• {row['village']} | {row['operator_name']} | "
            f"{row['report_type']} | نوبت {row['shift']} | کلر: {chlorine_value}"
        )

    if not rows:
        lines.append("در این بازه گزارشی ثبت نشده است.")

    lines.append(
        "\nتوجه: محدوده ۰٫۲ تا ۰٫۸ در این نسخه صرفاً محدوده کنترلی نمونه است. "
        "حدود هشدار نهایی باید مطابق دستورالعمل معتبر و برنامه ایمنی آب هر سامانه "
        "توسط مسئول کنترل کیفیت تنظیم شود."
    )
    return "\n".join(lines)


def help_text():
    return (
        "🤖 ربات پایش کلرزنی امور آبفا سرچهان\n\n"
        "قالب ثبت گزارش:\n"
        "نوع=کلرسنجی\n"
        "روستا=جمال‌آباد\n"
        "نوبت=اول\n"
        "ساعت=08:30\n"
        "کلر=0.4\n"
        "کلرزنی=فعال\n"
        "دستگاه=سالم\n"
        "توضیحات=بدون مشکل\n\n"
        "دستورات عمومی:\n"
        "/start شروع\n/help راهنما\n/myid شناسه کاربری\n"
        "/myvillages روستاهای تحت مسئولیت من\n"
        "/daily گزارش روزانه\n/weekly گزارش هفتگی\n/monthly گزارش ماهانه\n\n"
        "دستورات مدیریتی:\n"
        "/addop نام آبدار | شناسه کاربری | روستاهای قدیمی (اختیاری)\n"
        "/assign نام روستا | شناسه کاربری آبدار\n"
        "/villages فهرست روستاها و مسئولان\n"
        "/operators فهرست آبداران\n"
        "/chatid شناسه گفت‌وگو یا گروه\n\n"
        "برای ثبت گزارش، ابتدا باید آبدار توسط مدیر ثبت و روستا به او تخصیص داده شده باشد."
    )


def handle_message(msg):
    chat = msg.get("chat", {})
    user = msg.get("from", {})
    chat_id = str(chat.get("id", ""))
    user_id = str(user.get("id", ""))
    sender_name = " ".join(
        part for part in [user.get("first_name", ""), user.get("last_name", "")]
        if part
    ).strip()
    message_text = (msg.get("text") or "").strip()
    if not message_text:
        return

    if message_text.startswith(("/start", "/help")):
        send(chat_id, help_text())
        return

    if message_text.startswith("/myid"):
        send(chat_id, f"شناسه کاربری شما: {user_id}\nشناسه این گفتگو: {chat_id}")
        return

    if message_text.startswith("/chatid"):
        send(chat_id, f"شناسه این گفتگو یا گروه: {chat_id}")
        return

    if message_text.startswith("/myvillages"):
        villages = get_operator_villages(user_id)
        send(
            chat_id,
            "🏘 روستاهای تحت مسئولیت شما:\n" +
            ("\n".join("• " + village for village in villages)
             if villages else "هنوز روستایی به شما تخصیص داده نشده است.")
        )
        return

    if message_text.startswith("/daily"):
        send(chat_id, make_report("daily"))
        return
    if message_text.startswith("/weekly"):
        send(chat_id, make_report("weekly"))
        return
    if message_text.startswith("/monthly"):
        send(chat_id, make_report("monthly"))
        return

    if message_text.startswith("/operators"):
        if user_id not in ADMIN_IDS:
            send(chat_id, "این دستور فقط برای مدیر مجاز است.")
            return
        with db() as c:
            c.row_factory = sqlite3.Row
            operators = c.execute("""
                SELECT name, user_id FROM operators
                WHERE active=1 ORDER BY name
            """).fetchall()

        lines = ["👥 فهرست آبداران و روستاهای تحت پوشش:"]
        for operator in operators:
            villages = get_operator_villages(operator["user_id"])
            village_text = "، ".join(villages) if villages else "بدون روستای تخصیص‌یافته"
            lines.append(
                f"\n👤 {operator['name']}\n"
                f"🏘 روستاها: {village_text}\n"
                f"شناسه: {operator['user_id']}"
            )
        send(chat_id, "\n".join(lines))
        return

    if message_text.startswith("/villages"):
        if user_id not in ADMIN_IDS:
            send(chat_id, "این دستور فقط برای مدیر مجاز است.")
            return
        rows = get_all_villages()
        lines = ["📋 فهرست روستاها و آبداران مسئول:"]
        for row in rows:
            lines.append(f"• {row['village']} ← {row['name'] or 'آبدار غیرفعال'}")
        send(chat_id, "\n".join(lines) if rows else "هنوز روستایی تخصیص داده نشده است.")
        return

    if message_text.startswith("/addop"):
        if user_id not in ADMIN_IDS:
            send(chat_id, "این دستور فقط برای مدیر مجاز است.")
            return
        try:
            data = message_text.split(" ", 1)[1]
            parts = [part.strip() for part in data.split("|", 2)]
            if len(parts) < 2 or not parts[0] or not parts[1]:
                raise ValueError("اطلاعات ناقص است")
            operator_name, operator_id = parts[0], parts[1]
            legacy_villages = parts[2] if len(parts) > 2 else ""

            with db() as c:
                c.execute("""
                    INSERT INTO operators(name, user_id, villages, active)
                    VALUES (?, ?, ?, 1)
                    ON CONFLICT(user_id) DO UPDATE SET
                        name=excluded.name,
                        villages=excluded.villages,
                        active=1
                """, (operator_name, operator_id, legacy_villages))

            # Assign any villages supplied in the old /addop format.
            for village in legacy_villages.split(","):
                if village.strip():
                    assign_village(village, operator_id)

            send(chat_id, f"✅ آبدار «{operator_name}» ثبت یا به‌روزرسانی شد.")
        except Exception:
            send(
                chat_id,
                "قالب صحیح:\n/addop نام آبدار | شناسه کاربری | روستا۱،روستا۲"
            )
        return

    if message_text.startswith("/assign") or message_text.startswith("/addvillage"):
        if user_id not in ADMIN_IDS:
            send(chat_id, "این دستور فقط برای مدیر مجاز است.")
            return
        try:
            data = message_text.split(" ", 1)[1]
            village, operator_id = [part.strip() for part in data.split("|", 1)]
            ok, result_message = assign_village(village, operator_id)
            send(chat_id, ("✅ " if ok else "⚠️ ") + result_message)
        except Exception:
            send(chat_id, "قالب صحیح:\n/assign نام روستا | شناسه کاربری آبدار")
        return

    if "روستا=" in message_text:
        result, error = parse_report(message_text, user_id, sender_name)
        if error:
            send(chat_id, "⚠️ " + error)
            return
        chlorine = result["chlorine"]
        status = (
            "نیازمند بررسی مقدار کلر"
            if chlorine is not None and not (0.2 <= chlorine <= 0.8)
            else "ثبت شد"
        )
        send(
            chat_id,
            f"✅ گزارش ثبت شد.\nآبدار: {result['operator']}\n"
            f"روستا: {result['village']}\nنوع: {result['type']}\n"
            f"نوبت: {result['shift']}\nوضعیت: {status}"
        )
        return

    send(chat_id, "پیام دریافت شد؛ برای راهنمای ثبت گزارش /help را ارسال کنید.")


def poll():
    offset = None
    while True:
        try:
            params = {"timeout": 25, "limit": 100}
            if offset is not None:
                params["offset"] = offset
            response = requests.get(
                f"{API}/getUpdates", params=params, timeout=35
            )
            response.raise_for_status()
            payload = response.json()
            if payload.get("ok"):
                for update in payload.get("result", []):
                    offset = update["update_id"] + 1
                    message = update.get("message")
                    if message:
                        handle_message(message)
        except Exception:
            logging.exception("خطا در دریافت پیام‌ها")
            time.sleep(5)


def scheduled_daily():
    send_to_recipients(make_report("daily"))


def scheduled_weekly():
    send_to_recipients(make_report("weekly"))


def scheduled_monthly():
    today = jdatetime.date.today()
    tomorrow = today + timedelta(days=1)
    if tomorrow.month != today.month or tomorrow.year != today.year:
        send_to_recipients(make_report("monthly"))


if __name__ == "__main__":
    if not TOKEN:
        raise SystemExit("ابتدا BALE_BOT_TOKEN را در فایل .env تنظیم کنید.")
    init_db()
    scheduler = BackgroundScheduler(timezone=TZ)
    scheduler.add_job(
        scheduled_daily,
        CronTrigger(hour=18, minute=0, timezone=TZ),
        id="daily", replace_existing=True
    )
    scheduler.add_job(
        scheduled_weekly,
        CronTrigger(day_of_week="thu", hour=18, minute=5, timezone=TZ),
        id="weekly", replace_existing=True
    )
    scheduler.add_job(
        scheduled_monthly,
        CronTrigger(hour=18, minute=10, timezone=TZ),
        id="monthly", replace_existing=True
    )
    scheduler.start()
    logging.info("ربات پایش کلرزنی شروع شد.")
    poll()
