#!/usr/bin/env python3
import asyncio
import httpx
import json
import logging
import re
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import NetworkError
from telegram.ext import ApplicationHandlerStop, TypeHandler
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler,
                          ContextTypes, ConversationHandler, MessageHandler,
                          filters)

import config
import planner
from books import (BOOKS, detect_book_subject, format_study_answer,
                   get_book_chapters, get_next_chunk, list_books,
                   search_books)
from data_loader import (WEEKDAY_AR, CollegeData, exam_countdown_text,
                         normalize_ar, strip_group_marker)
from database import DaliliDB
from file_tools import (detect_file_kind, handle_document, handle_file_choice,
                        handle_photo, handle_voice)
from format_utils import clock_emoji, escape_md
from gemini_client import GeminiError, ask_gemini
from keyboards import (MAIN_KEYBOARD, MORE_KEYBOARD, book_quiz_keyboard,
                       books_keyboard, lecture_reminder_keyboard,
                       pick_student_keyboard, remind_confirm_keyboard,
                       remind_duration_keyboard, section_confirm_keyboard,
                       section_picker_keyboard, uploads_keyboard)
from limits import AnswerCache, RateLimiter
from personality import (ASK_ANYTHING, ASK_IDENTITY, ASK_SECTION,
                         CONTACT_TEXT, CREATOR_ANSWER, HELP,
                         IDENTITY_NOT_FOUND, REGISTERED_OK, WELCOME,
                         WELCOME_BACK)
from send_utils import (edit_text_safe, log_bot_reply, reply_text_safe,
                        send_long, send_long_to_chat, split_text)

log = logging.getLogger("dalili.handlers")

BUTTON_TEXTS = ["محاضرات النهاردة", "بكره عندي ايه؟", "الامتحانات",
                "سكاشني", "بطاقتي", "جدولي الخاص", "اسأل دليلي",
                "تذكير", "مساعدة", "عن الكلية", "دكاترة المواد",
                "📚 كتب المقررات",
                "المزيد ➕", "⬅️ رجوع"]

_BUTTONS_PATTERN = (
    r"^(محاضرات النهاردة|بكره عندي ايه؟|الامتحانات|سكاشني|بطاقتي|"
    r"جدولي الخاص|اسأل دليلي|تذكير|مساعدة|عن الكلية|دكاترة المواد|"
    r"📚 كتب المقررات|"
    r"المزيد ➕|⬅️ رجوع)$")
BUTTON_TEXTS_FILTER = (filters.TEXT & ~filters.COMMAND
                       & ~filters.Regex(_BUTTONS_PATTERN))

(REG_ASK_IDENTITY, REG_CONFIRM_SECTION, REG_ASK_SECTION,
 REG_PICK) = range(4)
(REM_TIME, REM_TEXT, REM_CONFIRM) = range(10, 13)
(UPLOAD_WAIT,) = range(20, 21)

LIMITER = RateLimiter(config.DAILY_LIMIT_PER_USER)
CACHE = AnswerCache()

CREATOR_QUESTIONS = ["مين عملك", "مين صممك", "مين برمجك", "مين المبرمج",
                     "مين اللي عملك", "مين صنعك"]


def get_college(context) -> CollegeData:
    return context.application.bot_data["college"]


def get_db(context) -> DaliliDB:
    return context.application.bot_data["db"]


def _user_link_info(db: DaliliDB, user_id: int) -> dict | None:
    return db.get_user(user_id)


def _in_conversation(context, update) -> bool:
    for name in ("reg_conv", "remind_conv", "upload_conv"):
        conv = context.application.bot_data.get(name)
        if conv is None:
            continue
        try:
            key = conv._get_key(update)
            if key in conv._conversations:
                return True
        except Exception:
            continue
    return False


def parse_duration(text: str) -> int | None:
    t = (text or "").strip().lower()
    if t in ("نص ساعة", "نصف ساعة", "نصف ساعه", "نصف ساعه"):
        return 1800
    if t in ("ساعتين", "ساعتان"):
        return 7200
    if t in ("ساعة", "ساعه"):
        return 3600
    m = re.search(
        r"(\d+)\s*(m|min|mins|h|hour|hours|دقيقة|دقائق|دقيقه|ساعة|ساعات|ساعه)?",
        t)
    if not m:
        return None
    num = int(m.group(1))
    unit = (m.group(2) or "m").lower()
    if unit in ("h", "hour", "hours", "ساعة", "ساعات", "ساعه"):
        seconds = num * 3600
    else:
        seconds = num * 60
    if seconds < 60 or seconds > 7 * 86400:
        return None
    return seconds


def format_duration(seconds: int) -> str:
    if seconds % 3600 == 0:
        h = seconds // 3600
        if h == 1:
            return "ساعة"
        if h == 2:
            return "ساعتين"
        return f"{h} ساعات"
    if seconds % 60 == 0:
        m = seconds // 60
        if m == 1:
            return "دقيقة"
        if m == 2:
            return "دقيقتين"
        return f"{m} دقيقة"
    return f"{seconds} ثانية"


def parse_lecture_start(time_str: str):
    m = re.match(r"\s*(\d{1,2}):(\d{2})", time_str or "")
    if not m:
        return None
    return int(m.group(1)), int(m.group(2))


async def _schedule_reminder_job(app, reminder_id: int, user_id: int,
                                 text: str, delay_seconds: float):
    app.job_queue.run_once(
        reminder_job,
        when=delay_seconds,
        data={"reminder_id": reminder_id, "user_id": user_id, "text": text},
        name=f"remind_{reminder_id}",
        chat_id=user_id,
    )


async def create_reminder(context, user_id: int, text: str,
                          seconds: int) -> tuple[int, datetime]:
    db = get_db(context)
    due = datetime.now() + timedelta(seconds=seconds)
    rid = db.add_reminder(user_id, text, due)
    await _schedule_reminder_job(context.application, rid, user_id, text, seconds)
    return rid, due


async def reminder_job(context: ContextTypes.DEFAULT_TYPE):
    job = context.job
    data = job.data or {}
    db = context.application.bot_data["db"]
    db.mark_reminder_done(data.get("reminder_id"))
    try:
        await send_long_to_chat(
            context.bot, data.get("user_id"),
            f"⏰ **تذكير يا بطل!**\n\n{data.get('text', '')}",
            parse_mode="Markdown",
            db=db,
        )
    except Exception:
        log.exception("فشل إرسال تذكير للمستخدم %s", data.get("user_id"))


async def lecture_reminder_job(context: ContextTypes.DEFAULT_TYPE):
    data = context.job.data or {}
    db = context.application.bot_data["db"]
    try:
        await send_long_to_chat(context.bot, data.get("user_id"),
                                f"⏰ فكّر نفسك يا بطل!\n\n{data.get('text', '')}",
                                db=db)
    except Exception:
        log.exception("فشل إرسال تذكير محاضرة للمستخدم %s",
                      data.get("user_id"))


async def daily_lecture_planner(context: ContextTypes.DEFAULT_TYPE):
    college = context.application.bot_data["college"]
    db = context.application.bot_data["db"]
    tz = ZoneInfo(config.TIMEZONE)
    now = datetime.now(tz)
    day_name = WEEKDAY_AR[now.weekday()]
    users = [u for u in db.list_users() if u.get("lecture_reminder")]
    for user in users:
        plan = planner.day_plan(college, user, now.date(), now=now)
        tomorrow_exams = college.exams_on(now.date() + timedelta(days=1))
        warning = ""
        if tomorrow_exams:
            warn_lines = ["", "⚠️ *تنبيه: بكره عندك امتحان!*"]
            for e in tomorrow_exams:
                warn_lines.append(
                    f"• *{escape_md(e.get('subject', ''))}* — "
                    f"{escape_md(e.get('day', ''))} {escape_md(e.get('date', ''))} "
                    f"• {clock_emoji(e.get('time', ''))} "
                    f"{escape_md(e.get('time', ''))} • 📍 "
                    f"{escape_md(e.get('room', ''))} "
                    f"(⏳ *{exam_countdown_text(1)}*)")
            warning = "\n".join(warn_lines)
        try:
            await send_long_to_chat(
                context.bot, user["telegram_id"],
                f"🌅 صباح الخير يا {user.get('student_name') or 'بطل'}!\n\n{plan}{warning}",
                parse_mode="Markdown", db=db)
        except Exception:
            log.exception("فشل إرسال الخطة الصباحية للمستخدم %s",
                          user["telegram_id"])
        for start_min, events in planner.day_slots(
                college, user.get("section"), day_name,
                group=planner.student_group(user)).items():
            lecture_dt = now.replace(hour=start_min // 60,
                                     minute=start_min % 60,
                                     second=0, microsecond=0)
            remind_at = lecture_dt - timedelta(minutes=30)
            delay = (remind_at - now).total_seconds()
            if delay <= 0:
                continue
            lines = [f"⏰ بعد نص ساعة عندك محاضرات الساعة "
                     f"{start_min // 60}:{start_min % 60:02d}:"]
            for ev in events:
                lines.append(f"• {ev['kind']} «{ev['subject']}» — {ev['room']}")
            text = "\n".join(lines)
            context.application.job_queue.run_once(
                lecture_reminder_job,
                when=delay,
                data={"user_id": user["telegram_id"], "text": text},
                name=f"lect_{user['telegram_id']}_{start_min}",
                chat_id=user["telegram_id"],
            )
    log.debug("تم إرسال الخطة الصباحية وجدولة تذكيرات اليوم لـ %d مستخدمين",
             len(users))


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await send_long(update.message, HELP, reply_markup=MAIN_KEYBOARD,
                    parse_mode="Markdown", db=get_db(context))


async def today_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    today = datetime.now(ZoneInfo(config.TIMEZONE)).date()
    plan = planner.day_plan(get_college(context),
                            get_db(context).get_user(update.effective_user.id),
                            today)
    await send_long(update.message, plan, parse_mode="Markdown",
                    db=get_db(context))


async def setgroup_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    db = get_db(context)
    user_id = update.effective_user.id
    args = (context.args or [])
    if not args or not str(args[0]).isdigit():
        user = db.get_user(user_id)
        current = planner.student_group(user)
        await update.message.reply_text(
            "🎓 مجموعتك الحالية في المحاضرات: "
            f"{current if current else 'مش مسجلة'}\n"
            "لتغييرها ابعت: `/setgroup رقم`\n"
            "مثال: `/setgroup 5` (المجموعات من 1 لـ 12)",
            parse_mode="Markdown")
        return
    group_no = int(args[0])
    if not 1 <= group_no <= 12:
        await update.message.reply_text(
            "رقم المجموعة من 1 لـ 12 — جرّب تاني 🙂")
        return
    db.set_group(user_id, group_no)
    await update.message.reply_text(
        f"تمام ✅ بقيت مجموعة المحاضرات بتاعتك رقم **{group_no}**\n"
        "جرّب دلوقتي «بكره عندي ايه؟» وهتشوف محاضرات مجموعتك بالظبط.",
        reply_markup=MAIN_KEYBOARD, parse_mode="Markdown")


async def college_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await send_long(update.message,
                    get_college(context).college_info_text(),
                    parse_mode="Markdown", db=get_db(context))


async def contact_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await send_long(update.message, CONTACT_TEXT,
                    parse_mode="Markdown", db=get_db(context))


def _fmt_history_time(created_at: str | None) -> str:
    if not created_at:
        return ""
    try:
        dt = datetime.fromisoformat(str(created_at))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(ZoneInfo(config.TIMEZONE)).strftime("%H:%M")
    except Exception:
        return ""


async def history_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    db = get_db(context)
    user_id = update.effective_user.id
    messages = db.get_recent_messages(user_id, limit=20)
    if not messages:
        await send_long(update.message,
                        "لسه مفيش محادثة بينا يا صاحبي 🙂\n"
                        "اسألني أي حاجة عن الكلية وأنا هحفظها وأفتكرها!",
                        db=db)
        return
    lines = ["🕰️ **آخر محادثاتك معايا:**"]
    for m in messages:
        when = _fmt_history_time(m.get("created_at"))
        icon = "👤" if m.get("role") == "user" else "🤖"
        text = (m.get("text") or "").replace("\n", " ")
        if len(text) > 200:
            text = text[:200] + "…"
        lines.append(f"{icon} {when}\n{text}")
    await send_long(update.message, "\n\n".join(lines),
                    parse_mode="Markdown", db=db)


async def fixname_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    db = get_db(context)
    college = get_college(context)
    user_id = update.effective_user.id
    user = db.get_user(user_id)
    if not user or not user.get("code"):
        await update.message.reply_text(
            "عشان تصحّح اسمك لازم تكون مسجّل بكودك الأول — "
            "ابعت /start وسجّل 🙂")
        return
    args = " ".join(context.args or []).strip()
    if not args:
        await update.message.reply_text(
            "الاستخدام: `/fixname الاسم الصحيح`\n"
            "مثال: `/fixname مصطفى عبدالرحمن صلاح عبدالرحمن`\n"
            "الاسم لازم يكون توكنين على الأقل (الاسم الكامل).",
            parse_mode="Markdown")
        return
    tokens = args.split()
    if len(tokens) < 2 or any(ch.isdigit() for ch in args):
        await update.message.reply_text(
            "الاسم مش واضح — اكتب اسمك الكامل (توكنين على الأقل "
            "ومن غير أرقام)، مثال: `/fixname مصطفى عبدالرحمن صلاح عبدالرحمن`.",
            parse_mode="Markdown")
        return
    name = " ".join(tokens)
    college.save_name_correction(str(user["code"]), name)
    db.set_student_name(user_id, name)
    await update.message.reply_text(
        f"تم تصحيح اسمك ✅\n"
        f"اسمك دلوقتي في الكشف: **{name}**\n"
        "وبطاقتك وخططك هتظهر بالاسم الصحيح من دلوقتي.",
        reply_markup=MAIN_KEYBOARD, parse_mode="Markdown")


async def tomorrow_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    today = datetime.now(ZoneInfo(config.TIMEZONE)).date()
    plan = planner.day_plan(get_college(context),
                            get_db(context).get_user(update.effective_user.id),
                            today + timedelta(days=1))
    await send_long(update.message, plan, parse_mode="Markdown",
                    db=get_db(context))


async def mycard_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    card = planner.student_card(
        get_college(context),
        get_db(context).get_user(update.effective_user.id))
    await send_long(update.message, card, parse_mode="Markdown",
                    db=get_db(context))


async def week_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = planner.week_plan(
        get_college(context),
        get_db(context).get_user(update.effective_user.id))
    await send_long(update.message, text, parse_mode="Markdown",
                    db=get_db(context))


async def exams_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await send_long(update.message,
                    get_college(context).upcoming_exams_text(),
                    parse_mode="Markdown", db=get_db(context))


async def sections_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    db = get_db(context)
    user_id = update.effective_user.id
    user = db.get_user(user_id)
    section = user.get("section") if user else None
    if section:
        await send_long(update.message,
                        get_college(context).sections_text(section),
                        parse_mode="Markdown", db=db)
        return
    db.upsert_user(user_id, update.effective_user.username,
                   update.effective_user.first_name)
    await update.message.reply_text(
        "سكشنك رقم كام؟ اختار من الأزرار 👇\n"
        "(أو سجّل من /start بكودك الجامعي عشان أجيب كل حاجتك بالظبط)",
        reply_markup=section_picker_keyboard())


async def doctors_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await send_long(update.message,
                    get_college(context).doctors_text(),
                    parse_mode="Markdown", db=get_db(context))


async def section_pick_callback(update: Update,
                                context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    try:
        section = int(query.data.split(":")[2])
    except (IndexError, ValueError):
        await query.answer("اختيار غير صحيح.", show_alert=True)
        return
    db = get_db(context)
    user = update.effective_user
    db.upsert_user(user.id, user.username, user.first_name)
    db.set_section(user.id, section)
    await query.answer(f"تم حفظ سكشنك رقم {section} ✅", show_alert=True)
    await query.edit_message_text(
        get_college(context).sections_text(section))


async def cancel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("تمام، ألغينا 🙂", reply_markup=MAIN_KEYBOARD)
    return ConversationHandler.END


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    db = get_db(context)
    db.upsert_user(user.id, user.username, user.first_name)
    record = db.get_user(user.id)
    if record and record.get("code"):
        college = get_college(context)
        student = college.find_student_by_code(str(record["code"]))
        if (student and student.get("name")
                and student["name"] != record.get("student_name")):
            db.set_student_name(user.id, student["name"])
            record = db.get_user(user.id)
        name = record.get("student_name") or user.first_name or "يا صاحبي"
        await update.message.reply_text(
            WELCOME_BACK.format(name=name), reply_markup=MAIN_KEYBOARD)
        return ConversationHandler.END
    welcome = _bot_settings().get("welcome") or WELCOME
    await send_long(update.message, welcome, reply_markup=MAIN_KEYBOARD,
                    parse_mode="Markdown", db=db)
    await update.message.reply_text(ASK_IDENTITY)
    return REG_ASK_IDENTITY


async def _found_student(update, context, student: dict):
    db = get_db(context)
    user_id = update.effective_user.id
    section = student.get("section")
    db.link_student(user_id, str(student.get("code", "")),
                    str(student.get("name", "")), section)
    context.user_data["pending_student"] = student
    name = student.get("name", "")
    if section:
        await update.message.reply_text(
            f"لقيتك يا {name}! 🎉\n"
            f"الكود: {student.get('code')} — سكشن رقم **{section}**\n"
            "السكشن ده صح؟",
            reply_markup=section_confirm_keyboard(),
            parse_mode="Markdown",
        )
        return REG_CONFIRM_SECTION
    await update.message.reply_text(
        f"لقيتك يا {name}! 🎉\n{ASK_SECTION}")
    return REG_ASK_SECTION


async def handle_identity(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (update.message.text or "").strip()
    college = get_college(context)
    if text in BUTTON_TEXTS:
        return ConversationHandler.END
    if text.isdigit():
        if len(text) in (1, 2):
            db = get_db(context)
            db.set_section(update.effective_user.id, int(text))
            name = update.effective_user.first_name or "يا بطل"
            await update.message.reply_text(
                REGISTERED_OK.format(name=name, section=text),
                reply_markup=MAIN_KEYBOARD, parse_mode="Markdown")
            log_bot_reply(db, update.effective_user.id,
                          REGISTERED_OK.format(name=name, section=text))
            context.user_data["_just_completed"] = True
            return ConversationHandler.END
        if len(text) != 8:
            await update.message.reply_text(
                "الكود لازم يكون 8 أرقام بالظبط — جرّب تاني.")
            return REG_ASK_IDENTITY
        student = college.find_student_by_code(text)
        if not student:
            await update.message.reply_text(IDENTITY_NOT_FOUND)
            return REG_ASK_IDENTITY
        return await _found_student(update, context, student)
    hits = college.find_students_by_name(text)
    if len(hits) == 1:
        return await _found_student(update, context, hits[0])
    if len(hits) > 1:
        await update.message.reply_text(
            "لقيت أكتر من طالب بنفس الاسم — اختار نفسك من القائمة:",
            reply_markup=pick_student_keyboard(hits))
        return REG_PICK
    await update.message.reply_text(IDENTITY_NOT_FOUND)
    return REG_ASK_IDENTITY


async def handle_pick_student(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    code = query.data.split(":", 2)[2]
    student = get_college(context).find_student_by_code(code)
    if not student:
        await query.edit_message_text("حصلت مشكلة، جرّب /start تاني.")
        return ConversationHandler.END
    await query.edit_message_text(f"تمام، اخترت {student.get('name')} ✅")
    db = get_db(context)
    db.link_student(update.effective_user.id, str(student.get("code", "")),
                    str(student.get("name", "")), student.get("section"))
    context.user_data["pending_student"] = student
    section = student.get("section")
    if section:
        await update.effective_message.reply_text(
            f"سكشنك رقم **{section}** — صح؟",
            reply_markup=section_confirm_keyboard(),
            parse_mode="Markdown",
        )
        return REG_CONFIRM_SECTION
    await update.effective_message.reply_text(ASK_SECTION)
    return REG_ASK_SECTION


async def handle_section_confirm(update: Update,
                                 context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    choice = query.data.split(":", 1)[1]
    if choice == "section_ok":
        await query.answer("تم الحفظ ✅", show_alert=True)
        student = context.user_data.get("pending_student", {})
        await query.edit_message_text(
            REGISTERED_OK.format(
                name=student.get("name", "يا بطل"),
                section=student.get("section", "?")),
            parse_mode="Markdown",
        )
        log_bot_reply(get_db(context), update.effective_user.id,
                      REGISTERED_OK.format(
                          name=student.get("name", "يا بطل"),
                          section=student.get("section", "?")))
        return ConversationHandler.END
    await query.answer()
    await query.edit_message_text(ASK_SECTION)
    return REG_ASK_SECTION


async def handle_section_number(update: Update,
                                context: ContextTypes.DEFAULT_TYPE):
    text = (update.message.text or "").strip()
    if text in BUTTON_TEXTS:
        return ConversationHandler.END
    if not text.isdigit():
        await update.message.reply_text(
            "ابعت رقم السكشن بس (أرقام)، مثال: `3`.", parse_mode="Markdown")
        return REG_ASK_SECTION
    db = get_db(context)
    db.set_section(update.effective_user.id, int(text))
    student = context.user_data.get("pending_student", {})
    name = student.get("name") or db.get_user(update.effective_user.id).get(
        "student_name") or "يا بطل"
    await update.message.reply_text(
        REGISTERED_OK.format(name=name, section=text),
        reply_markup=MAIN_KEYBOARD, parse_mode="Markdown")
    log_bot_reply(db, update.effective_user.id,
                  REGISTERED_OK.format(name=name, section=text))
    context.user_data["_just_completed"] = True
    return ConversationHandler.END


async def remind_entry(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message and update.message.text.startswith("/remind"):
        args = update.message.text[len("/remind"):].strip()
        if args:
            seconds = parse_duration(args)
            if seconds is None:
                await update.message.reply_text(
                    "صيغة التذكير مش واضحة. مثال: `/remind 30m راجع المحاضرة`\n"
                    "المدد المدعومة: 10m و 30m و 1h و 2h (أو اكتب «30 دقيقة» / «ساعة»).",
                    parse_mode="Markdown")
                return ConversationHandler.END
            text = re.sub(r"^\d+\s*[a-zA-Z\u0600-\u06FF]*\s*", "", args).strip()
            if not text:
                text = "تذكير!"
            rid, due = await create_reminder(
                context, update.effective_user.id, text, seconds)
            await update.message.reply_text(
                f"تمام! ⏰ هفكّرك بعد {format_duration(seconds)}:\n«{text}»")
            return ConversationHandler.END
    await update.message.reply_text(
        "⏰ عاوز أفكّرك بعد قد إيه؟ اختار المدة:",
        reply_markup=remind_duration_keyboard())
    return REM_TIME


async def remind_duration_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    choice = query.data.split(":", 2)[2]
    if choice == "custom":
        await query.answer()
        await query.edit_message_text(
            "اكتب المدة بنفسك، مثال: `30m` أو `1h` أو «45 دقيقة».",
            parse_mode="Markdown")
        return REM_TIME
    await query.answer()
    context.user_data["remind_seconds"] = int(choice)
    await query.edit_message_text(
        f"تمام، بعد {format_duration(int(choice))} هفكّرك 👍\n"
        "اكتب دلوقتي نص التذكير (مثال: راجع المحاضرة):")
    return REM_TEXT


async def remind_custom_duration(update: Update,
                                 context: ContextTypes.DEFAULT_TYPE):
    seconds = parse_duration(update.message.text or "")
    if seconds is None:
        await update.message.reply_text(
            "المدة دي مش واضحة — جرّب: `30m` أو `1h` أو «45 دقيقة».",
            parse_mode="Markdown")
        return REM_TIME
    context.user_data["remind_seconds"] = seconds
    await update.message.reply_text(
        f"تمام، بعد {format_duration(seconds)} هفكّرك 👍\n"
        "اكتب دلوقتي نص التذكير (مثال: راجع المحاضرة):")
    return REM_TEXT


async def remind_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (update.message.text or "").strip()
    if not text:
        await update.message.reply_text("اكتب نص التذكير الأول 🙂")
        return REM_TEXT
    context.user_data["remind_text"] = text
    seconds = context.user_data.get("remind_seconds", 1800)
    await update.message.reply_text(
        f"هراجع معاك قبل ما أظبطه:\n"
        f"⏰ بعد: {format_duration(seconds)}\n"
        f"📝 النص: «{text}»\n"
        "أكّد؟",
        reply_markup=remind_confirm_keyboard())
    return REM_CONFIRM


async def remind_confirm_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if query.data == "rem:ok":
        seconds = context.user_data.get("remind_seconds", 1800)
        text = context.user_data.get("remind_text", "تذكير!")
        rid, due = await create_reminder(
            context, update.effective_user.id, text, seconds)
        await query.answer("تم ضبط التذكير ✅", show_alert=True)
        await query.edit_message_text(
            f"تمام! ⏰ هفكّرك بعد {format_duration(seconds)}:\n«{text}»")
    else:
        await query.answer("تم الإلغاء", show_alert=True)
        await query.edit_message_text("تمام، ألغينا التذكير 🙂")
    context.user_data.pop("remind_seconds", None)
    context.user_data.pop("remind_text", None)
    return ConversationHandler.END


def _myschedule_text(db: DaliliDB, user_id: int) -> str:
    user = db.get_user(user_id) or {}
    lines = ["📂 **جدولك الخاص**\n"]
    if user.get("student_name"):
        lines.append(f"👤 {user['student_name']} — سكشن {user.get('section', '?')}")
    uploads = db.list_uploads(user_id)
    if not uploads:
        lines.append("\nلسه مرفعتش أي جدول خاص.\n"
                     "ارفع جدولك بأمر /upload_schedule (ملف PDF أو صورة).")
    else:
        lines.append(f"\nعندك {len(uploads)} ملف محفوظ:")
        for up in uploads:
            lines.append(f"• {up['filename']}")
    lines.append("\n🔔 تذكير المحاضرات التلقائي (قبلها بنص ساعة): "
                 + ("مفعّل ✅" if user.get("lecture_reminder") else "متوقف ❌"))
    return "\n".join(lines)


async def myschedule_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    db = get_db(context)
    user_id = update.effective_user.id
    uploads = db.list_uploads(user_id)
    user = db.get_user(user_id) or {}
    await send_long(update.message, _myschedule_text(db, user_id),
                    reply_markup=uploads_keyboard(uploads) if uploads else None,
                    parse_mode="Markdown")
    await update.message.reply_text(
        "تذكير المحاضرات التلقائي:",
        reply_markup=lecture_reminder_keyboard(bool(user.get("lecture_reminder"))))


async def upload_entry(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "📂 ابعتلي جدولك الخاص دلوقتي — ملف PDF أو صورة للجدول — "
        "وهحفظهولك عندي، وتقدر تشوفه وتديره في أي وقت من /myschedule.")
    return UPLOAD_WAIT


async def upload_receive(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    db = get_db(context)
    if update.message.document:
        doc = update.message.document
        kind = detect_file_kind(doc.file_name or "", doc.mime_type or "")
        if kind not in ("pdf", "image", "docx"):
            await update.message.reply_text(
                "الملف ده مش مناسب لجدول — ابعت PDF أو صورة أو Word.")
            return UPLOAD_WAIT
        filename = doc.file_name or "schedule.pdf"
        tg_file = await doc.get_file()
        data = bytes(await tg_file.download_as_bytearray())
    elif update.message.photo:
        kind = "image"
        filename = "schedule.jpg"
        photo = update.message.photo[-1]
        tg_file = await photo.get_file()
        data = bytes(await tg_file.download_as_bytearray())
    else:
        await update.message.reply_text("ابعت ملف PDF أو صورة للجدول.")
        return UPLOAD_WAIT

    folder = config.UPLOADS_DIR / str(user_id)
    folder.mkdir(parents=True, exist_ok=True)
    safe_name = re.sub(r"[^\w.\- ]+", "_", filename)
    path = folder / safe_name
    n = 1
    while path.exists():
        path = folder / f"{path.stem}_{n}{path.suffix}"
        n += 1
    path.write_bytes(data)
    db.add_upload(user_id, path.name, str(path), kind)
    await update.message.reply_text(
        f"تم حفظ جدولك «{path.name}» ✅\n"
        "تقدر تشوفه وتديره في أي وقت من /myschedule.",
        reply_markup=MAIN_KEYBOARD)
    return ConversationHandler.END


async def schedule_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    _, action, sid = query.data.split(":", 2)
    db = get_db(context)
    user_id = update.effective_user.id
    if action == "send":
        up = db.get_upload(int(sid), user_id)
        if not up or not Path(up["path"]).exists():
            await query.answer("الملف ده مش موجود عندي.", show_alert=True)
            return
        await query.answer()
        await query.message.chat.send_action("upload_document")
        with open(up["path"], "rb") as fh:
            await query.message.reply_document(
                document=fh, filename=up["filename"],
                caption=f"جدولك: {up['filename']}")
        return
    if action == "del":
        up = db.delete_upload(int(sid), user_id)
        if not up:
            await query.answer("الملف ده مش موجود.", show_alert=True)
            return
        try:
            Path(up["path"]).unlink(missing_ok=True)
        except OSError:
            pass
        await query.answer("تم حذف الجدول ✅", show_alert=True)
        uploads = db.list_uploads(user_id)
        await query.edit_message_text(
            _myschedule_text(db, user_id),
            reply_markup=uploads_keyboard(uploads) if uploads else None,
            parse_mode="Markdown")


async def lecture_reminder_callback(update: Update,
                                    context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    enabled = query.data == "lect:on"
    get_db(context).set_lecture_reminder(update.effective_user.id, enabled)
    await query.answer(
        "تم تفعيل تذكير المحاضرات ✅" if enabled
        else "تم إلغاء تذكير المحاضرات", show_alert=True)
    await query.edit_message_text(
        "تذكير المحاضرات التلقائي:\n" +
        ("مفعّل ✅ — هفكّرك قبل كل محاضرة بنص ساعة." if enabled
         else "متوقف ❌ — مش هبعتلك تذكيرات محاضرات."),
        reply_markup=lecture_reminder_keyboard(enabled))


def _require_admin(update: Update, context, owner_only: bool = False) -> bool:
    db = get_db(context)
    uid = update.effective_user.id
    if owner_only:
        return uid == config.OWNER_ID
    return db.is_admin(uid, config.OWNER_ID)


async def addadmin_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _require_admin(update, context, owner_only=True):
        await update.message.reply_text("الأمر ده للمالك بس 🙂")
        return
    if not context.args or not context.args[0].isdigit():
        await update.message.reply_text(
            "الاستخدام: `/addadmin <telegram_id>`", parse_mode="Markdown")
        return
    new_id = int(context.args[0])
    if new_id == config.OWNER_ID:
        await update.message.reply_text("ده المالك أصلاً 🙂")
        return
    ok = get_db(context).add_admin(new_id, update.effective_user.id)
    await update.message.reply_text(
        f"تم إضافة الأدمن `{new_id}` ✅" if ok
        else f"المستخدم `{new_id}` أدمن بالفعل.",
        parse_mode="Markdown")


async def deladmin_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _require_admin(update, context, owner_only=True):
        await update.message.reply_text("الأمر ده للمالك بس 🙂")
        return
    if not context.args or not context.args[0].isdigit():
        await update.message.reply_text(
            "الاستخدام: `/deladmin <telegram_id>`", parse_mode="Markdown")
        return
    ok = get_db(context).remove_admin(int(context.args[0]))
    await update.message.reply_text(
        "تم حذف الأدمن ✅" if ok else "المستخدم ده مش أدمن أصلاً.")


async def admins_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _require_admin(update, context):
        await update.message.reply_text("الأمر ده للأدمنز بس 🙂")
        return
    db = get_db(context)
    lines = [f"👑 المالك: `{config.OWNER_ID}`"]
    admins = db.list_admins()
    if admins:
        lines.append("🛡️ الأدمنز:")
        lines += [f"• `{a}`" for a in admins]
    else:
        lines.append("مفيش أدمنز تانيين — ضيف بأمر /addadmin")
    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


async def broadcast_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _require_admin(update, context):
        await update.message.reply_text("الأمر ده للأدمنز بس 🙂")
        return
    text = " ".join(context.args) if context.args else ""
    if not text:
        await update.message.reply_text(
            "الاستخدام: `/broadcast <الرسالة>`", parse_mode="Markdown")
        return
    db = get_db(context)
    users = db.list_users()
    ok = fail = 0
    for u in users:
        try:
            await send_long_to_chat(
                context.bot, u["telegram_id"],
                f"📢 **رسالة من إدارة «دليلي»:**\n\n{text}",
                parse_mode="Markdown",
                db=db)
            ok += 1
        except Exception:
            fail += 1
    await update.message.reply_text(
        f"تم إرسال الرسالة لـ {ok} مستخدم ✅"
        + (f" (فشل {fail})" if fail else ""))


async def stats_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _require_admin(update, context):
        await update.message.reply_text("الأمر ده للأدمنز بس 🙂")
        return
    s = get_db(context).get_stats_summary()
    await send_long(update.message,
        "📊 **إحصائيات «دليلي»**\n\n"
        f"👥 المستخدمون: {s['users']}\n"
        f"🎓 المسجّلون بكود: {s['linked']}\n"
        f"❓ الأسئلة الحرة: {s['questions']}\n"
        f"📄 الملفات المعالجة: {s['files']}\n"
        f"⏰ تذكيرات معلّقة: {s['pending_reminders']}\n"
        f"📂 جداول مرفوعة: {s['uploads']}",
        parse_mode="Markdown", db=get_db(context))


async def reload_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _require_admin(update, context):
        await update.message.reply_text("الأمر ده للأدمنز بس 🙂")
        return
    college = get_college(context)
    college.reload()
    await update.message.reply_text(
        "تم إعادة تحميل ملفات الداتا ✅\n"
        f"• محاضرات: {len(college.schedules)}\n"
        f"• امتحانات: {len(college.exams)}\n"
        f"• سكاشن: {len(college.sections)}\n"
        f"• طلاب في الكشف: {len(college.students)}")


QUIZ_STATE: dict[int, dict] = {}

_STUDY_PATTERNS = [
    re.compile(r"^اشرح\s*(لي|لنا)?\s+(.+)$"),
    re.compile(r"^ذاكر\s*(لي|لنا)?\s+(.+)$"),
    re.compile(r"^لخص\s*(لي|لنا)?\s+(.+)$"),
    re.compile(r"^ملخص\s+(.+)$"),
    re.compile(r"^ايه\s+تعريف\s+(.+)$"),
    re.compile(r"^ما\s+هو\s+(.+)$"),
    re.compile(r"^ما\s+هي\s+(.+)$"),
    re.compile(r"^ايه\s+هو\s+(.+)$"),
    re.compile(r"^عرف\s+(.+)$"),
]
_STUDY_SUBJECT_REQUIRED = {5, 6, 7, 8}

_QUIZ_RE = re.compile(
    r"^(اختبرني|اعملي اختبار|اعمل اختبار|اعملي كويز|اعمل كويز)"
    r"\s*(?:في\s+)?(.+)$")

_ORDINAL_WORDS = {1: "الأول", 2: "الثاني", 3: "الثالث", 4: "الرابع",
                  5: "الخامس", 6: "السادس", 7: "السابع", 8: "الثامن",
                  9: "التاسع", 10: "العاشر", 11: "الحادي عشر",
                  12: "الثاني عشر"}

_GENERIC_TOPICS = {"الفصل", "الموضوع", "الدرس", "المحاضره", "المحاضرة"}


def _detect_study_intent(q: str) -> tuple[str, str] | None:
    t = normalize_ar(q).strip()
    for i, pat in enumerate(_STUDY_PATTERNS):
        m = pat.match(t)
        if not m:
            continue
        topic = m.groups()[-1].strip().strip("؟?").strip()
        if not topic:
            return None
        if i in _STUDY_SUBJECT_REQUIRED and not detect_book_subject(topic):
            return None
        return topic, "study"
    return None


def _detect_quiz_intent(q: str) -> str | None:
    t = normalize_ar(q).strip()
    m = _QUIZ_RE.match(t)
    if not m:
        return None
    topic = m.group(2).strip().strip("؟?").strip()
    if topic.startswith("ماده "):
        topic = topic[len("ماده "):].strip()
    if topic.startswith("مادة "):
        topic = topic[len("مادة "):].strip()
    return topic or None


def _detect_continue(q: str) -> str | None:
    t = normalize_ar(q).strip().strip("؟?").strip()
    if t == "كمل" or t.startswith("كمل المذاكر"):
        return "next"
    if t in ("واللي بعده", "ايه اللي بعده", "واللي بعدها"):
        return "next"
    if t in ("لخص اللي فات", "لخص اللي فاتت"):
        return "resume"
    return None


def _chunks_context(chunks: list[dict]) -> str:
    parts = []
    for c in chunks:
        parts.append(
            f"من كتاب {c.get('book', '')} — ص {c.get('page', '?')}:\n"
            f"{c.get('text', '')}")
    return "\n\n".join(parts)


async def _answer_study(update, context, topic: str,
                        subject: str | None = None) -> bool:
    db = get_db(context)
    user_id = update.effective_user.id
    topic = (topic or "").strip().strip("؟?").strip()
    state = db.get_study_state(user_id)
    if topic in _GENERIC_TOPICS:
        if state and state.get("topic"):
            topic = state["topic"]
            subject = subject or state.get("subject")
        else:
            await send_long(
                update.message,
                "قولي اسم الموضوع اللي عايز تلخّصه 🙂\n"
                "مثال: «لخصلي التدريس المصغر» — أو اختار مادة من /books.",
                db=db)
            return False
    subject = subject or detect_book_subject(topic)
    if subject is None and state and state.get("subject"):
        subject = state["subject"]
    chunks = search_books(topic, subject=subject, limit=3)
    if not chunks:
        await send_long(
            update.message,
            "الموضوع ده مش موجود في كتب المقررات اللي عندي 📚\n"
            "جرّب موضوع من مادة تانية، أو شوف المواد المتاحة بأمر /books.",
            db=db)
        return False
    question = (
        f"اشرح موضوع «{topic}» من المقاطع المرفقة من كتاب المقررات، "
        "بالأقسام الخمسة بالترتيب: التعريف/الفكرة، الشرح المبسط، "
        "مثال من الكتاب، نقاط مهمة، سؤال سريع للمراجعة.")
    await update.message.chat.send_action("typing")
    try:
        gemini_text = await asyncio.to_thread(
            ask_gemini, question, _chunks_context(chunks), None, True)
    except GeminiError as exc:
        log.exception("Gemini error (study): %s", exc)
        if "429" in str(exc) or "quota" in str(exc).lower():
            await update.message.reply_text(
                "وصلنا لحد الاستخدام المجاني النهاردة، جرّب بعد شوية.")
        else:
            await update.message.reply_text(
                "حصلت مشكلة مؤقتة في الاتصال، جرّب تاني بعد شوية.")
        return False
    answer = format_study_answer(topic, chunks, gemini_text)
    await send_long(update.message, answer, parse_mode="Markdown", db=db)
    db.set_study_state(user_id, chunks[0]["book"], topic,
                       last_page=chunks[0].get("page"))
    return True


async def _handle_study_continue(update, context, kind: str):
    db = get_db(context)
    user_id = update.effective_user.id
    state = db.get_study_state(user_id)
    if not state or not state.get("topic"):
        await send_long(
            update.message,
            "لسه مابدأناش مذاكرة مع بعض — اختار مادة من /books 📚",
            db=db)
        return
    subject = state.get("subject") or ""
    topic = state.get("topic") or ""
    if kind == "resume":
        await update.message.reply_text(
            f"أنا فاكر إنك كنت بتذاكر *{escape_md(topic)}* في مادة "
            f"*{escape_md(subject)}* 📚\n"
            "ده ملخص اللي فات 👇",
            parse_mode="Markdown")
        await _answer_study(update, context, topic, subject=subject)
        return
    nxt = get_next_chunk(subject, state.get("last_page"))
    if not nxt:
        await send_long(
            update.message,
            f"وصلنا لآخر المقاطع اللي عندي في مادة *{escape_md(subject)}* 🎉\n"
            "جرّب موضوع جديد من /books، أو قولي «لخص اللي فات» أراجعلك.",
            parse_mode="Markdown", db=db)
        return
    await update.message.reply_text(
        f"أنا فاكر إنك كنت بتذاكر *{escape_md(topic)}* في مادة "
        f"*{escape_md(subject)}* 📚\n"
        "نكمل من حيث وقفنا 👇",
        parse_mode="Markdown")
    question = (
        f"أكمل شرح موضوع «{topic}» من المقطع التالي من كتاب "
        f"{subject} (ص {nxt.get('page', '?')})، بالأقسام الخمسة "
        "بالترتيب: التعريف/الفكرة، الشرح المبسط، مثال من الكتاب، "
        "نقاط مهمة، سؤال سريع للمراجعة.")
    await update.message.chat.send_action("typing")
    try:
        gemini_text = await asyncio.to_thread(
            ask_gemini, question, _chunks_context([nxt]), None, True)
    except GeminiError as exc:
        log.exception("Gemini error (study continue): %s", exc)
        await update.message.reply_text(
            "حصلت مشكلة مؤقتة في الاتصال، جرّب تاني بعد شوية.")
        return
    answer = format_study_answer(f"{topic} — تكملة", [nxt], gemini_text)
    await send_long(update.message, answer, parse_mode="Markdown", db=db)
    db.set_study_state(user_id, subject, topic,
                       last_page=nxt.get("page"))


_AR_DIGITS = str.maketrans("١٢٣٤", "1234")


def _parse_quiz_text(text: str) -> dict | None:
    t = (text or "").translate(_AR_DIGITS)
    q_m = re.search(r"السؤال\s*:\s*(.+)", t)
    if not q_m:
        return None
    question = q_m.group(1).strip().split("\n")[0].strip()
    options = re.findall(r"^\s*[1-4][).\-]\s*(.+)$", t, re.M)
    if len(options) != 4:
        return None
    c_m = re.search(r"ال[إا]جاب[ةه]\s*:?\s*([1-4])", t)
    if not c_m:
        return None
    correct = int(c_m.group(1)) - 1
    e_m = re.search(r"الشرح\s*:?\s*(.+)", t, re.S)
    explanation = ""
    if e_m:
        explanation = e_m.group(1).strip().split("\n\n")[0].strip()
    return {"question": question, "options": [o.strip() for o in options],
            "correct": correct, "explanation": explanation}


async def _start_book_quiz(update, context, topic: str):
    db = get_db(context)
    user_id = update.effective_user.id
    subject = detect_book_subject(topic)
    if subject is None:
        state = db.get_study_state(user_id)
        if state and state.get("subject"):
            subject = state["subject"]
    if subject is None:
        await send_long(
            update.message,
            "حدد المادة اللي عايز تختبر نفسك فيها 🙂\n"
            "مثال: «اختبرني في البرمجة» — أو اختار مادة من /books.",
            db=db)
        return
    chunks = search_books(topic, subject=subject, limit=3)
    if not chunks:
        await send_long(
            update.message,
            "الموضوع ده مش موجود في كتب المقررات اللي عندي 📚\n"
            "جرّب موضوع من مادة تانية، أو شوف المواد المتاحة بأمر /books.",
            db=db)
        return
    prompt = (
        f"ولّد سؤال اختيار من متعدد واحد فقط عن «{topic}» من المقاطع "
        "المرفقة من كتاب المقررات، بالصيغة التالية حرفياً:\n"
        "السؤال: <نص السؤال>\n"
        "1) <اختيار أول>\n"
        "2) <اختيار ثانٍ>\n"
        "3) <اختيار ثالث>\n"
        "4) <اختيار رابع>\n"
        "الإجابة: <رقم الاختيار الصحيح>\n"
        "الشرح: <شرح مختصر للإجابة الصحيحة>")
    await update.message.chat.send_action("typing")
    try:
        raw = await asyncio.to_thread(
            ask_gemini, prompt, _chunks_context(chunks), None, True)
    except GeminiError as exc:
        log.exception("Gemini error (quiz): %s", exc)
        await update.message.reply_text(
            "حصلت مشكلة مؤقتة في الاتصال، جرّب تاني بعد شوية.")
        return
    parsed = _parse_quiz_text(raw)
    if parsed is None:
        await send_long(update.message, raw, parse_mode="Markdown", db=db)
        return
    QUIZ_STATE[user_id] = {**parsed, "answered": False,
                           "subject": subject, "topic": topic}
    lines = [f"❓ *اختبر نفسك — {escape_md(topic)}*",
             "",
             f"*{escape_md(parsed['question'])}*",
             ""]
    for i, opt in enumerate(parsed["options"]):
        lines.append(f"{i + 1}) {escape_md(opt)}")
    lines.append("")
    lines.append("اختار رقم الإجابة من الأزرار 👇")
    await send_long(update.message, "\n".join(lines),
                    reply_markup=book_quiz_keyboard(),
                    parse_mode="Markdown", db=db)


async def book_quiz_callback(update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    try:
        idx = int(query.data.split(":")[2])
    except (IndexError, ValueError):
        await query.answer("اختيار غير صحيح.", show_alert=True)
        return
    user_id = update.effective_user.id
    state = QUIZ_STATE.get(user_id)
    if not state:
        await query.answer(
            "السؤال ده انتهى — ابعت «اختبرني في ...» لسؤال جديد.",
            show_alert=True)
        return
    if state.get("answered"):
        await query.answer("أجبت على السؤال ده بالفعل 🙂", show_alert=True)
        return
    state["answered"] = True
    correct = idx == state["correct"]
    lines = [f"❓ *{escape_md(state['question'])}*", ""]
    for i, opt in enumerate(state["options"]):
        if i == state["correct"]:
            mark = "✅"
        elif i == idx:
            mark = "❌"
        else:
            mark = "•"
        lines.append(f"{mark} {i + 1}) {escape_md(opt)}")
    lines.append("")
    if correct:
        lines.append("صح عليك يا بطل! 🎉")
    else:
        lines.append(
            f"الإجابة الصح هي رقم {state['correct'] + 1} 🙂")
    if state.get("explanation"):
        lines.append(f"💡 {escape_md(state['explanation'])}")
    await query.answer("صح! 🎉" if correct else "غلط، بس هتتعلمها 🙂",
                       show_alert=True)
    await query.edit_message_text("\n".join(lines), parse_mode="Markdown")
    log_bot_reply(get_db(context), user_id, "\n".join(lines))


async def books_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    db = get_db(context)
    books = list_books()
    if not books:
        await send_long(
            update.message,
            "كتب المقررات لسه بتتجهز — جرّب تاني بعد شوية 📚",
            db=db)
        return
    lines = ["📚 *كتب المقررات* — اختار مادة وذاكر منها 👇", ""]
    for b in books:
        lines.append(
            f"• *{escape_md(b['subject'])}* — {b['pages']} صفحة • "
            f"{b['chunks']} مقطعاً")
    await send_long(update.message, "\n".join(lines),
                    reply_markup=books_keyboard(BOOKS),
                    parse_mode="Markdown", db=db)


async def book_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    try:
        idx = int(query.data.split(":")[1])
        subject = BOOKS[idx]
    except (IndexError, ValueError):
        await query.answer("اختيار غير صحيح.", show_alert=True)
        return
    info = {b["subject"]: b for b in list_books()}.get(subject, {})
    chapters = info.get("chapters", []) or get_book_chapters(subject)
    topics = info.get("topics", [])
    word = "المحاضرة" if subject == "تصميم المواقع الإلكترونية" else "الفصل"
    lines = [f"📚 *{escape_md(subject)}*"]
    if info:
        lines.append(f"{info.get('pages', '?')} صفحة • "
                     f"{info.get('chunks', '?')} مقطعاً مفهرساً")
    lines.append("")
    if chapters:
        lines.append(f"*{word}ات المادة:*")
        for ch in chapters:
            num = _ORDINAL_WORDS.get(ch.get("n"), str(ch.get("n")))
            title = (ch.get("title") or "").strip()
            page = ch.get("page")
            line = f"• {word} {num}"
            if title:
                line += f": {escape_md(title)}"
            if page:
                line += f" (ص {page})"
            lines.append(line)
    elif topics:
        lines.append("*مواضيع رئيسية:*")
        for t in topics:
            lines.append(f"• {escape_md(t)}")
    else:
        lines.append("الفصول مش متوفرة للمادة دي — ابعتلي اسم الموضوع "
                     "على طول وهجيبهولك من الكتاب 🙂")
    lines.append("")
    lines.append("ابعتلي اسم الموضوع اللي عايز تذاكره في المادة دي 👇")
    context.user_data["study_subject"] = subject
    await query.answer()
    await query.edit_message_text("\n".join(lines), parse_mode="Markdown")


_GREETINGS = [
    ("السلام عليكم", "salam"),
    ("صباح الخير", "morning"),
    ("صباح النور", "morning"),
    ("مساء الخير", "evening"),
    ("مساء النور", "evening"),
    ("ازيك", "hi"),
    ("اهلا وسهلا", "hi"),
    ("اهلا", "hi"),
    ("مرحبا", "hi"),
    ("هاي", "hi"),
    ("هلا", "hi"),
    ("سلام", "salam"),
]
_SMALL_TALK = {"", "عامل ايه", "اخبارك", "ايه الاخبار", "ورحمه الله",
               "ورحمه الله وبركاته", "ازيك", "عامل ايه يا دليلي", "عليكم",
               "يا دليلي"}


def _detect_greeting(q: str):
    t = normalize_ar(q)
    for phrase, kind in _GREETINGS:
        if t == phrase:
            return kind, ""
        if t.startswith(phrase):
            after = t[len(phrase):len(phrase) + 1]
            if after in (" ", "،", ",", "؟", "?", "!", "."):
                rest = t[len(phrase):].strip(" ،,؟?!.").strip()
                return kind, rest
    return None


def _greeting_reply(kind: str, user_record: dict | None,
                    first_name: str | None, college,
                    today: date, now: datetime) -> str:
    name = None
    if user_record and user_record.get("student_name"):
        name = str(user_record["student_name"]).split()[0]
    elif first_name:
        name = first_name
    who = f" يا {escape_md(name)}" if name else ""
    opener = {
        "salam": f"وعليكم السلام ورحمة الله وبركاته{who}! 👋",
        "morning": f"صباح الخير{who}! ☀️",
        "evening": f"مساء الخير{who}! 🌙",
        "hi": f"أهلاً بيك{who}! 😄",
    }[kind]
    if not user_record or (not user_record.get("code")
                           and not user_record.get("section")):
        return (f"{opener}\n\n"
                "عشان أجيبلك خطتك بالظبط سجّل من /start بكودك أو اسمك 🙂")
    day_name = planner._day_name(today)
    group = planner.student_group(user_record)
    section = user_record.get("section")
    groups = college.lectures_grouped(day_name, group=group)
    secs = college.sections_for_day(section, day_name) if section else []
    lines = [opener, "",
             f"📅 *النهاردة ({day_name}):* عندك {len(groups)} محاضرة"
             + (f" و{len(secs)} سكشن" if secs else "")]
    nxt = planner.next_event_text(college, section, today, now, group=group)
    if nxt:
        lines.append(nxt)
    elif not groups and not secs:
        lines.append("مفيش محاضرات ولا سكاشن ليك النهاردة — يوم راحة 🎉")
    lines.append("\nاسألني عن أي حاجة في الكلية 🙂")
    return "\n".join(lines)


def _exam_day_answer(college, day_date: date, today: date) -> str:
    exams = college.exams_on(day_date)
    day_name = planner._day_name(day_date)
    label = "النهاردة" if day_date == today else (
        "بكره" if day_date == today + timedelta(days=1) else
        f"يوم {day_name} {day_date.isoformat()}")
    if exams:
        lines = [f"✅ أيوه! عندك امتحان {label}:"]
        for e in exams:
            lines.append(f"• *{escape_md(e.get('subject', ''))}*")
            lines.append(
                f"  📅 {escape_md(e.get('day', ''))} "
                f"{escape_md(e.get('date', ''))} • "
                f"{clock_emoji(e.get('time', ''))} "
                f"{escape_md(e.get('time', ''))} • 📍 "
                f"{escape_md(e.get('room', ''))} • ⏳ "
                f"*{exam_countdown_text((day_date - today).days)}*")
            if e.get("instructor"):
                lines.append(f"  👨‍🏫 {escape_md(e['instructor'])}")
        return "\n".join(lines)
    nxt, days = college.next_exam(today)
    lines = [f"لا، مفيش امتحان عليك {label} 🙂"]
    if nxt:
        lines.append(
            f"📝 أقرب امتحان ليك: *{escape_md(nxt.get('subject', ''))}* — "
            f"{escape_md(nxt.get('day', ''))} {escape_md(nxt.get('date', ''))} "
            f"({exam_countdown_text(days)})")
    return "\n".join(lines)


def _subject_exam_answer(college, subject: str, today: date) -> str:
    ex = college.exam_for_lecture_subject(subject)
    if ex is None:
        nxt, days = college.next_exam(today)
        lines = ["المادة دي ملهاش امتحان عملي في جدول الامتحانات 🙂"]
        if nxt:
            lines.append(
                f"📝 أقرب امتحان ليك: *{escape_md(nxt.get('subject', ''))}* — "
                f"{escape_md(nxt.get('day', ''))} "
                f"{escape_md(nxt.get('date', ''))} "
                f"({exam_countdown_text(days)})")
        return "\n".join(lines)
    try:
        d = date.fromisoformat(str(ex.get("date", "")))
        countdown = exam_countdown_text((d - today).days)
    except ValueError:
        countdown = ""
    lines = [
        f"📝 *امتحان {escape_md(subject)}:*",
        f"📅 {escape_md(ex.get('day', ''))} {escape_md(ex.get('date', ''))} • "
        f"{clock_emoji(ex.get('time', ''))} {escape_md(ex.get('time', ''))} "
        f"• 📍 {escape_md(ex.get('room', ''))}",
    ]
    if ex.get("instructor"):
        lines.append(f"👨‍🏫 {escape_md(ex['instructor'])}")
    if countdown:
        lines.append(f"⏳ *{countdown}*")
    return "\n".join(lines)


def _lecture_answer(college, subject: str, group: int | None,
                    day_date, today: date, now: datetime) -> str:
    if day_date is not None:
        day_name = planner._day_name(day_date)
        rows = college.lectures_of_subject_on_day(subject, day_name,
                                                  group=group)
        if not rows:
            return (f"مفيش محاضرة لمادة *{escape_md(subject)}* "
                    f"يوم {day_name} 🙂")
        lines = [f"🎓 *{escape_md(subject)}* — يوم {day_name} "
                 f"{day_date.isoformat()}:"]
        for g in rows:
            room = g.get("room", "")
            if group is not None:
                room = strip_group_marker(room)
            line = (f"• `{escape_md(g['time'])}` • 📍 "
                    f"{escape_md(room)}")
            if g.get("instructor"):
                line += f" • 👨‍🏫 {escape_md(g['instructor'])}"
            lines.append(line)
        return "\n".join(lines)
    lec, when = college.next_lecture(subject, group=group,
                                     today=today, now=now)
    if lec is None:
        return (f"المادة دي مش في جدولك الأسبوع ده 🙂\n"
                "تأكد من اسم المادة أو اسألني عن جدول الأسبوع بأمر /week.")
    day_name = planner._day_name(when)
    room = lec.get("room", "")
    if group is not None:
        room = strip_group_marker(room)
    lines = [
        f"🎓 *{escape_md(subject)}*",
        f"📅 *{day_name} {when.isoformat()}* • "
        f"`{escape_md(lec.get('time', ''))}` • 📍 {escape_md(room)}",
    ]
    if lec.get("instructor"):
        lines.append(f"👨‍🏫 {escape_md(lec['instructor'])}")
    return "\n".join(lines)


def _teacher_answer(college, subject: str, group: int | None) -> str:
    instructors = college.instructors_for_subject(subject, group=group)
    if not instructors:
        return (f"مش لاقي مدرّس لمادة *{escape_md(subject)}* في الجدول 🙂")
    lines = [f"👨‍🏫 *مدرّس مادة {escape_md(subject)}:*"]
    lines += [f"• {escape_md(i)}" for i in instructors]
    return "\n".join(lines)


def _doctor_subjects_answer(college, instructor: str) -> str:
    rows = college.doctor_subjects(instructor)
    if not rows:
        return (f"مش لاقي مواد للدكتور *{escape_md(CollegeData.bare_name(instructor))}* "
                "في الجداول 🙂")
    lines = [f"👨‍🏫 *{escape_md(instructor)}* بيدرّس:",
             ""]
    for r in rows:
        lines.append(
            f"• *{escape_md(r['subject'])}* — {escape_md(r['label'])} • "
            f"{escape_md(r['day'])} `{escape_md(r['time'])}` • 📍 "
            f"{escape_md(r['room'])}")
    return "\n".join(lines)


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = (update.message.text or "").strip()
    if not q:
        return
    user_id = update.effective_user.id
    college = get_college(context)
    db = get_db(context)

    if context.user_data.pop("_just_completed", False):
        return

    if q == "محاضرات النهاردة":
        today = datetime.now(ZoneInfo(config.TIMEZONE)).date()
        await send_long(update.message, planner.day_plan(
            college, db.get_user(user_id), today),
            parse_mode="Markdown", db=db)
        return
    if q == "بكره عندي ايه؟":
        today = datetime.now(ZoneInfo(config.TIMEZONE)).date()
        await send_long(update.message, planner.day_plan(
            college, db.get_user(user_id), today + timedelta(days=1)),
            parse_mode="Markdown", db=db)
        return
    if q == "الامتحانات":
        await send_long(update.message, college.upcoming_exams_text(),
                        parse_mode="Markdown", db=db)
        return
    if q == "سكاشني":
        await sections_cmd(update, context)
        return
    if q == "بطاقتي":
        await mycard_cmd(update, context)
        return
    if q == "جدولي الخاص":
        await myschedule_cmd(update, context)
        return
    if q == "اسأل دليلي":
        await update.message.reply_text(ASK_ANYTHING)
        return
    if q == "تذكير":
        await remind_entry(update, context)
        return
    if q == "مساعدة":
        await help_cmd(update, context)
        return
    if q == "عن الكلية":
        await college_cmd(update, context)
        return
    if q == "دكاترة المواد":
        await doctors_cmd(update, context)
        return
    if q == "📚 كتب المقررات":
        await books_cmd(update, context)
        return
    if q == "المزيد ➕":
        await send_long(update.message, "أوامر تانية 👇",
                        reply_markup=MORE_KEYBOARD, db=db)
        return
    if q == "⬅️ رجوع":
        await send_long(update.message, "رجعنا للوحة الرئيسية 👇",
                        reply_markup=MAIN_KEYBOARD, db=db)
        return

    if _in_conversation(context, update):
        return

    if any(k in q for k in CREATOR_QUESTIONS):
        await send_long(update.message, CREATOR_ANSWER, parse_mode="Markdown",
                        db=db)
        return

    today = datetime.now(ZoneInfo(config.TIMEZONE)).date()
    now = datetime.now(ZoneInfo(config.TIMEZONE))

    greet = _detect_greeting(q)
    if greet is not None:
        kind, rest = greet
        if not rest or rest in _SMALL_TALK:
            await send_long(update.message, _greeting_reply(
                kind, db.get_user(user_id),
                update.effective_user.first_name, college, today, now),
                parse_mode="Markdown", db=db)
            return
        q = rest

    study = _detect_study_intent(q)
    if study is not None:
        topic, _kind = study
        await _answer_study(update, context, topic)
        return
    quiz_topic = _detect_quiz_intent(q)
    if quiz_topic is not None:
        await _start_book_quiz(update, context, quiz_topic)
        return
    cont = _detect_continue(q)
    if cont is not None:
        await _handle_study_continue(update, context, cont)
        return

    if "امتحان" in q:
        ref = planner.parse_day_reference(q, today)
        if ref is not None:
            day_date, _day_name = ref
            await send_long(update.message,
                            _exam_day_answer(college, day_date, today),
                            parse_mode="Markdown", db=db)
            return
        subject = CollegeData.match_subject(q, college.exam_subjects())
        if subject:
            await send_long(update.message,
                            _subject_exam_answer(college, subject, today),
                            parse_mode="Markdown", db=db)
            return
        subject = CollegeData.match_subject(
            q, college.lecture_subjects() + college.section_subjects())
        if subject:
            await send_long(update.message,
                            _subject_exam_answer(college, subject, today),
                            parse_mode="Markdown", db=db)
            return
        suggestion = CollegeData.suggest_closest(q, college.exam_subjects())
        if suggestion:
            await send_long(update.message,
                            f"مش لاقي امتحان بالاسم ده، قصدك امتحان "
                            f"*{escape_md(suggestion)}*؟",
                            parse_mode="Markdown", db=db)
            return

    if "سكشن" in q:
        ref = planner.parse_day_reference(q, today)
        if ref is not None:
            day_date, day_name = ref
            user = db.get_user(user_id)
            if not user or not user.get("section"):
                await update.message.reply_text(
                    "عشان أجيبلك سكشنك في اليوم ده سجّل الأول من /start "
                    "بكودك أو اسمك 🙂")
                return
            await send_long(update.message,
                            college.sections_text(user["section"],
                                                  day=day_name),
                            parse_mode="Markdown", db=db)
            return

    if "محاضرة" in q or "فين" in q:
        subject = CollegeData.match_subject(q, college.lecture_subjects())
        if subject:
            ref = planner.parse_day_reference(q, today)
            day_date = ref[0] if ref is not None else None
            user = db.get_user(user_id)
            group = planner.student_group(user) if user else None
            await send_long(update.message,
                            _lecture_answer(college, subject, group, day_date,
                                            today, now),
                            parse_mode="Markdown", db=db)
            return
        suggestion = CollegeData.suggest_closest(
            q, college.lecture_subjects())
        if suggestion:
            await send_long(update.message,
                            f"مش لاقي مادة بالاسم ده، قصدك "
                            f"*{escape_md(suggestion)}*؟",
                            parse_mode="Markdown", db=db)
            return

    if "عميد" in q or "وكيل" in q:
        await send_long(update.message, college.leadership_text(),
                        parse_mode="Markdown", db=db)
        return

    if any(k in normalize_ar(q) for k in ("بيدرس ايه", "بتدرس ايه")):
        inst = college.match_instructor(q)
        if inst:
            await send_long(update.message,
                            _doctor_subjects_answer(college, inst),
                            parse_mode="Markdown", db=db)
            return
        suggestion = CollegeData.suggest_closest(
            q, college.all_instructors())
        if suggestion:
            await send_long(update.message,
                            f"مش لاقي دكتور بالاسم ده، قصدك "
                            f"*{escape_md(CollegeData.bare_name(suggestion))}*؟",
                            parse_mode="Markdown", db=db)
            return

    if ("مين" in q and ("بيدر" in q or "بيدرس" in q)) or "دكتور" in q:
        subject = CollegeData.match_subject(q, college.lecture_subjects())
        if subject:
            user = db.get_user(user_id)
            group = planner.student_group(user) if user else None
            await send_long(update.message,
                            _teacher_answer(college, subject, group),
                            parse_mode="Markdown", db=db)
            return
        inst = college.match_instructor(q)
        if inst:
            await send_long(update.message,
                            _doctor_subjects_answer(college, inst),
                            parse_mode="Markdown", db=db)
            return
        suggestion = CollegeData.suggest_closest(
            q, college.lecture_subjects())
        if suggestion:
            await send_long(update.message,
                            f"مش لاقي مادة بالاسم ده، قصدك "
                            f"*{escape_md(suggestion)}*؟",
                            parse_mode="Markdown", db=db)
            return
        inst_sugg = CollegeData.suggest_closest(
            q, college.all_instructors())
        if inst_sugg:
            await send_long(update.message,
                            f"مش لاقي دكتور بالاسم ده، قصدك "
                            f"*{escape_md(CollegeData.bare_name(inst_sugg))}*؟",
                            parse_mode="Markdown", db=db)
            return

    ref = planner.detect_day_question(q)
    if ref is not None:
        day_date, _day_name = ref
        await update.message.chat.send_action("typing")
        await send_long(update.message, planner.day_plan(
            college, db.get_user(user_id), day_date),
            parse_mode="Markdown", db=db)
        return

    if any(k in q for k in ("امتحاني", "امتحان امتى", "اقرب امتحان",
                            "أقرب امتحان", "امتحاناتي")):
        await send_long(update.message, college.upcoming_exams_text(),
                        parse_mode="Markdown", db=db)
        return

    if "سكشني" in q or "سكشن بتاعي" in q:
        await sections_cmd(update, context)
        return

    subject = CollegeData.bare_subject_mention(
        q, college.all_subject_names())
    if subject:
        user = db.get_user(user_id)
        group = planner.student_group(user) if user else None
        section = user.get("section") if user else None
        await send_long(update.message,
                        college.subject_summary(subject, group=group,
                                                section=section, today=today),
                        parse_mode="Markdown", db=db)
        return

    study_subject = context.user_data.get("study_subject")
    if study_subject and 4 <= len(q) <= 80 and q not in _SMALL_TALK:
        if search_books(q, subject=study_subject, limit=1):
            await _answer_study(update, context, q, subject=study_subject)
            return

    eff_limit = _effective_limit(user_id, db)
    if eff_limit is not None and not LIMITER.allowed(user_id,
                                                      limit=eff_limit):
        await _send_limit_reached(update, eff_limit)
        return

    key = re.sub(r"\s+", " ", q)
    cached = CACHE.get(key)
    if cached is not None:
        await send_long(update.message, cached, parse_mode="Markdown", db=db)
        return

    await update.message.chat.send_action("typing")
    status = await update.message.reply_text("ثواني بفكّر… 🤔")
    college_mode = college.is_college_question(q)
    context_text = college.relevant_context(q) if college_mode else ""
    history = db.get_recent_messages(user_id, limit=12)
    try:
        answer = await asyncio.to_thread(
            ask_gemini, q, context_text, history, college_mode)
    except GeminiError as exc:
        log.exception("Gemini error: %s", exc)
        if "429" in str(exc) or "quota" in str(exc).lower():
            await status.edit_text("وصلنا لحد الاستخدام المجاني النهاردة، جرّب بعد شوية.")
        else:
            await status.edit_text("حصلت مشكلة مؤقتة في الاتصال، جرّب تاني بعد شوية.")
        return

    CACHE.set(key, answer)
    db.inc_stat("questions")
    try:
        db.add_message(user_id, "bot", answer)
    except Exception:
        pass
    chunks = split_text(answer)
    await edit_text_safe(status, chunks[0])
    for chunk in chunks[1:]:
        await reply_text_safe(update.message, chunk)


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    err = context.error
    message = getattr(update, "effective_message", None)
    if message is None and isinstance(
            err, (NetworkError, httpx.TransportError)):
        log.warning("خطأ شبكة عابر أثناء الاستطلاع: %s", err)
        return
    if "503" in str(err):
        log.warning("Gemini مشغول مؤقتاً (503): %s", err)
    else:
        log.exception("خطأ غير معالج أثناء معالجة تحديث: %s", err)
    try:
        if message is not None:
            await message.reply_text(
                "حصلت مشكلة صغيرة، جرّب تاني 🙏\n"
                "ولو اتكررت، ابعت /start.",
                reply_markup=MAIN_KEYBOARD)
    except Exception:
        log.exception("فشل إرسال رسالة الخطأ الودودة")


def _describe_message(message) -> str:
    text = ((getattr(message, "text", None)
             or getattr(message, "caption", None)) or "").strip()
    if text:
        return text
    doc = getattr(message, "document", None)
    if doc is not None:
        name = getattr(doc, "file_name", "") or "ملف"
        return f"[ملف: {name}]"
    if getattr(message, "photo", None):
        return "[صورة]"
    if getattr(message, "voice", None):
        return "[رسالة صوتية]"
    if getattr(message, "audio", None):
        return "[ملف صوتي]"
    if getattr(message, "video", None):
        return "[فيديو]"
    if getattr(message, "sticker", None):
        return "[ملصق]"
    if getattr(message, "location", None):
        return "[موقع]"
    return "[رسالة]"


async def log_incoming(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        user = update.effective_user
        message = update.message
        if user is None or message is None:
            return
        db = context.application.bot_data.get("db")
        if db is None:
            return
        created_at = None
        date = getattr(message, "date", None)
        if date is not None:
            try:
                created_at = date.isoformat(timespec="seconds")
            except Exception:
                created_at = None
        db.add_message(user.id, "user", _describe_message(message),
                       created_at=created_at)
    except Exception:
        log.exception("فشل تسجيل رسالة واردة في الذاكرة")


MAINTENANCE_FILE = config.DATA_DIR / "maintenance.json"
DEFAULT_MAINTENANCE_MESSAGE = (
    "البوت متوقف مؤقتاً للصيانة، هنرجع قريب إن شاء الله 🙏")


def _read_maintenance() -> dict:
    try:
        data = json.loads(MAINTENANCE_FILE.read_text(encoding="utf-8"))
        return {"enabled": bool(data.get("enabled", False)),
                "message": str(data.get("message")
                               or DEFAULT_MAINTENANCE_MESSAGE)}
    except (OSError, ValueError, AttributeError):
        return {"enabled": False, "message": DEFAULT_MAINTENANCE_MESSAGE}


SETTINGS_FILE = config.DATA_DIR / "settings.json"


def _bot_settings() -> dict:
    try:
        data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, AttributeError):
        return {}


def _refresh_limit() -> None:
    limit = _bot_settings().get("daily_limit")
    if isinstance(limit, int) and limit > 0:
        LIMITER.limit = limit


def _effective_limit(user_id: int, db) -> int | None:
    custom = db.get_custom_limit(user_id) if db is not None else None
    if custom is not None:
        return None if custom == 0 else custom
    _refresh_limit()
    return LIMITER.limit


async def _send_limit_reached(update: Update, limit: int) -> None:
    text = (
        "⛔ *وصلت لحدك اليومي من الأسئلة!*\n\n"
        f"خلّصت أسئلتك المجانية النهاردة (*{limit}* سؤال) — "
        "والحد بيتجدد كل يوم.\n\n"
        "💎 *عايز أسئلة أكتر؟*\n"
        "اشترك في *الخطة المدفوعة* باشتراك رمزي، وتواصل مع المطوّر "
        "@pxxss عشان يفعّل لك الاشتراك ويزوّد حدّك اليومي 👇")
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("💬 تواصل مع المالك @pxxss",
                             url="https://t.me/pxxss")]])
    await update.message.reply_text(text, parse_mode="Markdown",
                                    reply_markup=keyboard)


async def _deny_update(update: Update, text: str) -> None:
    cq = update.callback_query
    if cq is not None:
        try:
            await cq.answer(text=text[:180], show_alert=True)
        except Exception:
            pass
        return
    msg = update.effective_message
    if msg is not None:
        try:
            await msg.reply_text(text)
        except Exception:
            pass


async def access_guard(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if user is None:
        return
    db = get_db(context)
    if db.is_banned(user.id):
        await _deny_update(
            update,
            "تم حظرك من استخدام البوت. لو شايف إن ده غلط، "
            "تواصل مع المطوّر @pxxss.")
        raise ApplicationHandlerStop
    maint = _read_maintenance()
    if maint["enabled"] and not _require_admin(update, context):
        await _deny_update(update, maint["message"])
        raise ApplicationHandlerStop


def build_handlers(app: Application):

    app.add_handler(TypeHandler(Update, access_guard), group=-1)

    reg_conv = ConversationHandler(
        entry_points=[CommandHandler("start", start)],
        states={
            REG_ASK_IDENTITY: [
                MessageHandler(BUTTON_TEXTS_FILTER, handle_identity),
            ],
            REG_PICK: [
                CallbackQueryHandler(handle_pick_student, pattern=r"^reg:pick:"),
            ],
            REG_CONFIRM_SECTION: [
                CallbackQueryHandler(handle_section_confirm, pattern=r"^reg:section_"),
            ],
            REG_ASK_SECTION: [
                MessageHandler(BUTTON_TEXTS_FILTER, handle_section_number),
            ],
        },
        fallbacks=[CommandHandler("cancel", cancel_cmd)],
        allow_reentry=True,
    )
    app.add_handler(reg_conv)
    app.bot_data["reg_conv"] = reg_conv

    remind_conv = ConversationHandler(
        entry_points=[
            CommandHandler("remind", remind_entry),
            MessageHandler(filters.Regex("^تذكير$"), remind_entry),
        ],
        states={
            REM_TIME: [
                CallbackQueryHandler(remind_duration_cb, pattern=r"^rem:dur:"),
                MessageHandler(BUTTON_TEXTS_FILTER, remind_custom_duration),
            ],
            REM_TEXT: [
                MessageHandler(BUTTON_TEXTS_FILTER, remind_text),
            ],
            REM_CONFIRM: [
                CallbackQueryHandler(remind_confirm_cb, pattern=r"^rem:(ok|no)$"),
            ],
        },
        fallbacks=[CommandHandler("cancel", cancel_cmd)],
        allow_reentry=True,
    )
    app.add_handler(remind_conv)
    app.bot_data["remind_conv"] = remind_conv

    upload_conv = ConversationHandler(
        entry_points=[CommandHandler("upload_schedule", upload_entry)],
        states={
            UPLOAD_WAIT: [
                MessageHandler(filters.Document.ALL | filters.PHOTO, upload_receive),
                MessageHandler(BUTTON_TEXTS_FILTER, upload_entry),
            ],
        },
        fallbacks=[CommandHandler("cancel", cancel_cmd)],
        allow_reentry=True,
    )
    app.add_handler(upload_conv)
    app.bot_data["upload_conv"] = upload_conv

    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("today", today_cmd))
    app.add_handler(CommandHandler("tomorrow", tomorrow_cmd))
    app.add_handler(CommandHandler("setgroup", setgroup_cmd))
    app.add_handler(CommandHandler("college", college_cmd))
    app.add_handler(CommandHandler("contact", contact_cmd))
    app.add_handler(CommandHandler("history", history_cmd))
    app.add_handler(CommandHandler("fixname", fixname_cmd))
    app.add_handler(CommandHandler("mycard", mycard_cmd))
    app.add_handler(CommandHandler("week", week_cmd))
    app.add_handler(CommandHandler("exams", exams_cmd))
    app.add_handler(CommandHandler("sections", sections_cmd))
    app.add_handler(CommandHandler("doctors", doctors_cmd))
    app.add_handler(CommandHandler("myschedule", myschedule_cmd))
    app.add_handler(CommandHandler("books", books_cmd))

    app.add_handler(CommandHandler("addadmin", addadmin_cmd))
    app.add_handler(CommandHandler("deladmin", deladmin_cmd))
    app.add_handler(CommandHandler("admins", admins_cmd))
    app.add_handler(CommandHandler("broadcast", broadcast_cmd))
    app.add_handler(CommandHandler("stats", stats_cmd))
    app.add_handler(CommandHandler("reload", reload_cmd))

    app.add_handler(CallbackQueryHandler(handle_file_choice, pattern=r"^file:"))
    app.add_handler(CallbackQueryHandler(book_callback, pattern=r"^book:\d+$"))
    app.add_handler(CallbackQueryHandler(book_quiz_callback, pattern=r"^quiz:book:\d+$"))
    app.add_handler(CallbackQueryHandler(schedule_callback, pattern=r"^sched:"))
    app.add_handler(CallbackQueryHandler(lecture_reminder_callback, pattern=r"^lect:"))
    app.add_handler(CallbackQueryHandler(section_pick_callback, pattern=r"^sec:pick:"))

    app.add_handler(MessageHandler(filters.Document.ALL, handle_document))
    app.add_handler(MessageHandler(filters.PHOTO, handle_photo))
    app.add_handler(MessageHandler(filters.VOICE, handle_voice))

    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))

    app.add_handler(MessageHandler(filters.ALL, log_incoming), group=1)
