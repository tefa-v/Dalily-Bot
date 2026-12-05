#!/usr/bin/env python3
import asyncio
import hashlib
import io
import logging
import os

from telegram import Update
from telegram.ext import ContextTypes

import config
from gemini_client import GeminiError, ask_gemini_with_file
from keyboards import FILE_ACTIONS, file_action_keyboard
from limits import AnswerCache, RateLimiter
from send_utils import edit_text_safe, log_bot_reply

log = logging.getLogger("dalili.files")

MAX_FILE_BYTES = config.MAX_FILE_MB * 1024 * 1024
MAX_VOICE_SECONDS = config.MAX_VOICE_SECONDS
DAILY_FILE_LIMIT = config.DAILY_FILE_LIMIT

FILE_LIMITER = RateLimiter(DAILY_FILE_LIMIT)
FILE_CACHE = AnswerCache()

FILE_PROMPTS = {
    "summarize": (
        "لخّص هذا الملف للطالب الجامعي في أهم 8 نقاط كحد أقصى، "
        "بالعربية المصرية المبسطة، واذكر أي تواريخ أو أرقام مهمة كما وردت. "
        "لا تضف أي معلومة غير موجودة في الملف."
    ),
    "explain": (
        "اشرح محتوى هذا الملف شرحاً مبسطاً للطالب الجامعي، بالعربية المصرية، "
        "مع أمثلة توضيحية من الملف نفسه. ركّز على الفهم وليس الحفظ، "
        "ولا تضف أي معلومة من خارج الملف."
    ),
    "quiz": (
        "من محتوى هذا الملف فقط، ضع 10 أسئلة اختيار من متعدد (أ، ب، ج، د) "
        "مع الإجابة الصحيحة وشرح قصير لكل إجابة. لا تضع أي سؤال إجابته "
        "غير موجودة في الملف."
    ),
}

VOICE_PROMPT = (
    "هذا تسجيل صوتي لمحاضرة جامعية. حوّله إلى ملخص مكتوب: "
    "أهم النقاط أولاً في سطور قصيرة، ثم ملخص قصير في فقرة واحدة. "
    "بالعربية المصرية المبسطة، ولا تضف أي معلومة غير موجودة في التسجيل."
)

EXT_KIND = {
    ".pdf": "pdf",
    ".docx": "docx",
    ".txt": "text",
    ".md": "text",
    ".jpg": "image",
    ".jpeg": "image",
    ".png": "image",
    ".webp": "image",
    ".ogg": "audio",
    ".mp3": "audio",
    ".wav": "audio",
    ".m4a": "audio",
}


def detect_file_kind(filename: str, mime_type: str = "") -> str:
    name = (filename or "").lower()
    for ext, kind in EXT_KIND.items():
        if name.endswith(ext):
            return kind
    mime = (mime_type or "").lower()
    if mime.startswith("image/"):
        return "image"
    if mime.startswith("audio/"):
        return "audio"
    if mime == "application/pdf":
        return "pdf"
    if "wordprocessingml" in mime:
        return "docx"
    if mime.startswith("text/"):
        return "text"
    return "unsupported"


def check_file_size(size_bytes: int):
    if size_bytes is None:
        return False, "مش قادر أعرف حجم الملف، جرّب تبعته تاني."
    if size_bytes > MAX_FILE_BYTES:
        return False, (
            f"الملف كبير ({size_bytes / 1024 / 1024:.1f} ميجا)، "
            f"والحد الأقصى {config.MAX_FILE_MB} ميجا. جرّب تقسيمه أو تصوير الصفحات المهمة."
        )
    return True, None


def file_cache_key(data: bytes, action: str) -> str:
    return hashlib.sha256(action.encode() + b":" + data).hexdigest()


def extract_text_from_docx(data: bytes) -> str:
    from docx import Document

    doc = Document(io.BytesIO(data))
    return "\n".join(p.text for p in doc.paragraphs if p.text.strip())


def build_file_prompt(action: str, filename: str) -> str:
    return f"{FILE_PROMPTS[action]}\n\nاسم الملف: {filename}"


async def _ask_for_action(update: Update, context: ContextTypes.DEFAULT_TYPE,
                          data: bytes, filename: str, kind: str, mime: str):
    context.user_data["pending_file"] = {
        "data": data,
        "filename": filename,
        "kind": kind,
        "mime": mime,
    }
    await update.message.reply_text(
        f"وصلني الملف «{filename}» ✅\nتحب أعمل فيه إيه؟",
        reply_markup=file_action_keyboard(),
    )


async def handle_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    doc = update.message.document
    kind = detect_file_kind(doc.file_name or "", doc.mime_type or "")
    if kind == "unsupported":
        await update.message.reply_text(
            "الملف ده مش مدعوم حالياً. الملفات المدعومة: PDF و Word و TXT والصور والتسجيلات الصوتية."
        )
        return
    ok, err = check_file_size(doc.file_size)
    if not ok:
        await update.message.reply_text(err)
        return
    if not FILE_LIMITER.allowed(update.effective_user.id):
        await update.message.reply_text(
            f"وصلت لحد ملفات النهاردة ({DAILY_FILE_LIMIT} ملفات)، جرّب تاني بكرة 🙂"
        )
        return
    await update.message.chat.send_action("typing")
    tg_file = await doc.get_file()
    data = bytes(await tg_file.download_as_bytearray())
    await _ask_for_action(update, context, data, doc.file_name or "ملف",
                          kind, doc.mime_type or "")


async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not FILE_LIMITER.allowed(update.effective_user.id):
        await update.message.reply_text(
            f"وصلت لحد ملفات النهاردة ({DAILY_FILE_LIMIT} ملفات)، جرّب تاني بكرة 🙂"
        )
        return
    await update.message.chat.send_action("typing")
    photo = update.message.photo[-1]
    tg_file = await photo.get_file()
    data = bytes(await tg_file.download_as_bytearray())
    await _ask_for_action(update, context, data, "صورة", "image", "image/jpeg")


async def handle_voice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    voice = update.message.voice
    if voice.duration and voice.duration > MAX_VOICE_SECONDS:
        await update.message.reply_text(
            f"التسجيل طويل ({voice.duration // 60} دقيقة)، والحد الأقصى "
            f"{MAX_VOICE_SECONDS // 60} دقائق. جرّب تقسيمه على أجزاء."
        )
        return
    if not FILE_LIMITER.allowed(update.effective_user.id):
        await update.message.reply_text(
            f"وصلت لحد ملفات النهاردة ({DAILY_FILE_LIMIT} ملفات)، جرّب تاني بكرة 🙂"
        )
        return
    await update.message.chat.send_action("record_voice")
    tg_file = await voice.get_file()
    data = bytes(await tg_file.download_as_bytearray())
    status = await update.message.reply_text("بسمع التسجيل وبلخّصه… ثواني ⏳")
    try:
        result = await asyncio.to_thread(
            ask_gemini_with_file, VOICE_PROMPT, data, "audio",
            "تسجيل صوتي", "audio/ogg")
    except GeminiError as exc:
        log.exception("Gemini file error: %s", exc)
        await status.edit_text("حصلت مشكلة مؤقتة في معالجة التسجيل، جرّب تاني بعد شوية.")
        return
    context.application.bot_data["db"].inc_stat("files")
    await edit_text_safe(status, result)
    log_bot_reply(context.application.bot_data.get("db"),
                  update.effective_user.id, result)


async def handle_file_choice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    action = query.data.split(":", 1)[1]
    pending = context.user_data.get("pending_file")
    if not pending or action not in FILE_ACTIONS:
        await query.edit_message_text("الملف ده انتهت صلاحيته، ابعته تاني لو سمحت.")
        return
    await query.edit_message_text("بشتغل على الملف… ثواني ⏳")
    await query.message.chat.send_action("typing")

    cache_key = file_cache_key(pending["data"], action)
    cached = FILE_CACHE.get(cache_key)
    if cached is not None:
        await edit_text_safe(query, cached)
        log_bot_reply(context.application.bot_data.get("db"),
                      update.effective_user.id, cached)
        context.user_data.pop("pending_file", None)
        return

    prompt = build_file_prompt(action, pending["filename"])
    try:
        result = await asyncio.to_thread(
            ask_gemini_with_file, prompt, pending["data"], pending["kind"],
            pending["filename"], pending["mime"])
    except GeminiError as exc:
        log.exception("Gemini file error: %s", exc)
        if "429" in str(exc) or "quota" in str(exc).lower():
            await query.edit_message_text(
                "وصلنا لحد الاستخدام المجاني النهاردة، جرّب بعد شوية.")
        else:
            await query.edit_message_text(
                "حصلت مشكلة مؤقتة في معالجة الملف، جرّب تاني بعد شوية.")
        return
    finally:
        context.user_data.pop("pending_file", None)

    FILE_CACHE.set(cache_key, result)
    context.application.bot_data["db"].inc_stat("files")
    await edit_text_safe(query, result)
    log_bot_reply(context.application.bot_data.get("db"),
                  update.effective_user.id, result)
