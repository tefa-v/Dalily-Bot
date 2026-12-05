#!/usr/bin/env python3
import logging
import os
import tempfile
import time

import config
from personality import FILE_SYSTEM_PROMPT, SYSTEM_PROMPT

log = logging.getLogger("dalili.gemini")


class GeminiError(Exception):
    pass


def build_prompt(question: str, context: str,
                 history: list[dict] | None = None,
                 college_mode: bool = True) -> str:
    parts = []
    if college_mode and context:
        parts.append(
            "بيانات الكلية المرتبطة بالسؤال:\n"
            f"{context}")
    if history:
        lines = ["سجل المحادثة الأخيرة مع هذا الطالب (الأقدم أولاً):"]
        for m in history:
            who = "الطالب" if m.get("role") == "user" else "دليلي"
            lines.append(f"- {who}: {m.get('text', '')}")
        parts.append("\n".join(lines))
    if college_mode:
        closing = "أجب من البيانات المرفقة فقط."
    else:
        closing = ("هذا سؤال عام (خارج شؤون الكلية) — أجب بحرية كاملة "
                   "كمساعد ذكي واسع المعرفة، بنفس شخصيتك المصرية المرحة.")
    if history:
        closing += " وخذ سجل المحادثة في اعتبارك لو السؤال متابعة لما سبق."
    parts.append(
        f"سؤال الطالب الحالي: {question}\n\n{closing}")
    return "\n\n".join(parts)


def _gemini_client():
    api_key = config.GEMINI_API_KEY
    if not api_key:
        raise GeminiError("GEMINI_API_KEY غير مضبوط في ملف .env")
    from google import genai

    return genai.Client(api_key=api_key)


def _empty_check(text: str) -> str:
    text = (text or "").strip()
    if not text:
        raise GeminiError("رد فارغ من النموذج")
    return text


_MAX_GEMINI_ATTEMPTS = 3
_GEMINI_RETRY_DELAYS = (2.0, 5.0)
_sleep = time.sleep


def _is_transient_gemini_error(exc: BaseException) -> bool:
    code = getattr(exc, "code", None)
    if isinstance(code, int):
        return code in (429, 503)
    text = str(exc)
    return ("503" in text or "UNAVAILABLE" in text
            or "429" in text or "RESOURCE_EXHAUSTED" in text)


def _generate_content_with_retry(client, *, model, contents, config):
    last_exc: Exception | None = None
    for attempt in range(_MAX_GEMINI_ATTEMPTS):
        try:
            return client.models.generate_content(
                model=model, contents=contents, config=config)
        except Exception as exc:
            last_exc = exc
            if (not _is_transient_gemini_error(exc)
                    or attempt == _MAX_GEMINI_ATTEMPTS - 1):
                raise GeminiError(str(exc)) from exc
            delay = _GEMINI_RETRY_DELAYS[attempt]
            log.warning(
                "Gemini مشغول مؤقتاً (%s) — إعادة المحاولة %d/%d بعد %s ثوانٍ",
                exc, attempt + 1, _MAX_GEMINI_ATTEMPTS - 1, delay)
            _sleep(delay)
    raise GeminiError(str(last_exc)) from last_exc


def ask_gemini(question: str, context: str,
               history: list[dict] | None = None,
               college_mode: bool = True) -> str:
    from google.genai import types

    client = _gemini_client()
    response = _generate_content_with_retry(
        client,
        model=config.GEMINI_MODEL,
        contents=build_prompt(question, context, history, college_mode),
        config=types.GenerateContentConfig(
            system_instruction=SYSTEM_PROMPT,
            temperature=0.2 if college_mode else 0.7,
        ),
    )
    return _empty_check(response.text)


def ask_gemini_with_file(prompt: str, data: bytes, kind: str,
                         filename: str, mime_type: str) -> str:
    from google.genai import types

    config_obj = types.GenerateContentConfig(
        system_instruction=FILE_SYSTEM_PROMPT,
        temperature=0.3,
    )
    client = _gemini_client()

    if kind == "docx":
        import io

        from docx import Document

        doc = Document(io.BytesIO(data))
        text = "\n".join(p.text for p in doc.paragraphs if p.text.strip())
        contents = f"{prompt}\n\nنص الملف ({filename}):\n{text}"
    elif kind == "text":
        text = data.decode("utf-8", errors="ignore")
        contents = f"{prompt}\n\nنص الملف ({filename}):\n{text}"
    elif kind == "image":
        part = types.Part.from_bytes(data=data, mime_type=mime_type or "image/jpeg")
        contents = [part, prompt]
    elif kind in ("pdf", "audio"):
        suffix = ".pdf" if kind == "pdf" else ".ogg"
        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
            tmp.write(data)
            path = tmp.name
        uploaded = None
        try:
            uploaded = client.files.upload(file=path)
            for _ in range(15):
                state = str(client.files.get(name=uploaded.name).state)
                if "ACTIVE" in state:
                    break
                if "FAILED" in state:
                    raise GeminiError("فشلت معالجة الملف في Gemini")
                time.sleep(1)
            response = _generate_content_with_retry(
                client,
                model=config.GEMINI_MODEL, contents=[uploaded, prompt],
                config=config_obj)
        finally:
            os.unlink(path)
            if uploaded is not None:
                try:
                    client.files.delete(name=uploaded.name)
                except Exception:
                    pass
        return _empty_check(response.text)
    else:
        raise GeminiError(f"نوع ملف غير مدعوم: {kind}")

    response = _generate_content_with_retry(
        client,
        model=config.GEMINI_MODEL, contents=contents, config=config_obj)
    return _empty_check(response.text)
