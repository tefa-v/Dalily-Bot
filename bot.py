#!/usr/bin/env python3
import json
import logging
import os
import time
import warnings
from datetime import datetime, time as dtime, timezone
from zoneinfo import ZoneInfo

import httpx
from telegram.error import InvalidToken, NetworkError
from telegram.ext import Application
from telegram.request import HTTPXRequest

import config
from data_loader import CollegeData
from database import DaliliDB
from handlers import build_handlers, daily_lecture_planner, error_handler, reminder_job

warnings.filterwarnings(
    "ignore",
    message=".*per_message=False.*",
    category=UserWarning,
)

def setup_logging():
    logging.basicConfig(
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        level=logging.WARNING)
    for noisy in ("httpx", "httpcore", "apscheduler", "telegram",
                  "google_genai", "google_genai.models"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    logging.getLogger("dalili").setLevel(logging.INFO)


log = logging.getLogger("dalili")


async def post_init(app: Application):
    db: DaliliDB = app.bot_data["db"]
    pending = db.get_pending_reminders()
    now = datetime.now(timezone.utc)
    restored = 0
    for rem in pending:
        due = datetime.fromisoformat(rem["due_at"])
        if due.tzinfo is None:
            due = due.replace(tzinfo=timezone.utc)
        delay = (due - now).total_seconds()
        if delay <= 0:
            try:
                await app.bot.send_message(
                    chat_id=rem["user_id"],
                    text=f"⏰ **تذكير يا بطل!**\n\n{rem['text']}",
                    parse_mode="Markdown",
                )
            except Exception:
                log.exception("فشل إرسال تذكير متأخر %s", rem["id"])
            db.mark_reminder_done(rem["id"])
            continue
        app.job_queue.run_once(
            reminder_job,
            when=delay,
            data={"reminder_id": rem["id"], "user_id": rem["user_id"],
                  "text": rem["text"]},
            name=f"remind_{rem['id']}",
            chat_id=rem["user_id"],
        )
        restored += 1
    log.debug("تمت استعادة %d تذكير معلّق", restored)

    app.job_queue.run_daily(
        daily_lecture_planner,
        time=dtime(5, 30, tzinfo=ZoneInfo(config.TIMEZONE)),
        name="daily_lecture_planner",
    )
    log.debug("تمت جدولة مهمة تذكير المحاضرات اليومية (05:30 بتوقيت القاهرة)")

    try:
        me = await app.bot.get_me()
        _write_bot_identity(config.DATA_DIR, me.username, me.id)
    except Exception:
        log.warning("تعذّر جلب هوية البوت (getMe)")


def _write_bot_identity(data_dir, username: str | None,
                        user_id: int | None) -> None:
    try:
        (data_dir / "bot_identity.json").write_text(
            json.dumps({"username": username, "id": user_id},
                       ensure_ascii=False),
            encoding="utf-8")
    except OSError:
        log.warning("تعذّر حفظ هوية البوت")


def run_polling_with_retry(app, *, initial_delay=5, max_delay=60,
                           sleep=time.sleep):
    delay = initial_delay
    while True:
        try:
            app.run_polling()
            return
        except (KeyboardInterrupt, SystemExit):
            raise
        except InvalidToken:
            log.error("توكن البوت غير صالح — أوقف المحاولة "
                      "(راجع TELEGRAM_BOT_TOKEN في .env)")
            raise SystemExit(2)
        except Exception as exc:
            if isinstance(exc, (httpx.TransportError, NetworkError,
                                OSError)):
                log.warning(
                    "انقطع الاستطلاع بخطأ شبكة عابر (%s) — "
                    "إعادة المحاولة بعد %s ثوانٍ", exc, delay)
            else:
                log.error(
                    "خرج الاستطلاع بخطأ غير متوقع (%r) — "
                    "إعادة المحاولة بعد %s ثوانٍ",
                    exc, delay, exc_info=exc)
            sleep(delay)
            delay = min(delay * 2, max_delay)


def main():
    setup_logging()
    print("Hello in my bot")
    print("=" * 48)
    print("دليلي — بوت كلية التربية النوعية، جامعة بنها")
    print(f"الموديل: {config.GEMINI_MODEL}")
    print(f"المالك (OWNER_ID): {config.OWNER_ID}")
    print(f"الحد اليومي للأسئلة: {config.DAILY_LIMIT_PER_USER} سؤال/طالب")
    print(f"حد الملفات: {config.DAILY_FILE_LIMIT} ملفات/يوم، "
          f"أقصى حجم {config.MAX_FILE_MB} ميجا")

    if not config.TELEGRAM_BOT_TOKEN:
        print("❌ خطأ: TELEGRAM_BOT_TOKEN غير مضبوط في ملف .env")
        raise SystemExit(1)
    print("✅ توكن البوت: موجود")

    if not config.GEMINI_API_KEY:
        print("⚠️  تحذير: GEMINI_API_KEY غير مضبوط — الأسئلة الحرة وتلخيص "
              "الملفات لن تعمل، لكن أوامر /today و /exams و /sections "
              "ستعمل من الداتا.")
    else:
        print("✅ مفتاح Gemini: موجود")

    college = CollegeData(config.DATA_DIR)
    db = DaliliDB(config.DB_PATH)
    print(f"✅ الداتا: {len(college.schedules)} محاضرة، "
          f"{len(college.exams)} امتحان، {len(college.sections)} سكشن، "
          f"{len(college.students)} طالب في الكشف")
    print(f"✅ قاعدة البيانات: {config.DB_PATH}")
    print("=" * 48)

    request = HTTPXRequest(
        httpx_kwargs={
            "limits": httpx.Limits(
                max_connections=8, max_keepalive_connections=0
            )
        }
    )
    app = (Application.builder()
           .token(config.TELEGRAM_BOT_TOKEN)
           .request(request)
           .post_init(post_init)
           .build())
    app.bot_data["college"] = college
    app.bot_data["db"] = db
    build_handlers(app)
    app.add_error_handler(error_handler)

    log.info("بوت دليلي شغال… اضغط Ctrl+C للإيقاف")
    print("🚀 البوت شغال — اضغط Ctrl+C للإيقاف")
    run_polling_with_retry(app)


if __name__ == "__main__":
    main()
