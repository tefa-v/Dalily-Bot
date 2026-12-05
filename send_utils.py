#!/usr/bin/env python3
from telegram.error import BadRequest

MAX_MESSAGE_LENGTH = 4000


def split_text(text: str, limit: int = MAX_MESSAGE_LENGTH) -> list[str]:
    text = text or ""
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    current = ""
    for line in text.split("\n"):
        while len(line) > limit:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:limit])
            line = line[limit:]
        if current and len(current) + 1 + len(line) > limit:
            chunks.append(current)
            current = line
        else:
            current = f"{current}\n{line}" if current else line
    if current or not chunks:
        chunks.append(current)
    return chunks


async def _safe_send(send, chunk: str, reply_markup, parse_mode):
    try:
        return await send(chunk, reply_markup=reply_markup,
                          parse_mode=parse_mode)
    except BadRequest as exc:
        msg = str(exc).lower()
        if parse_mode is not None and ("parse" in msg or "entit" in msg):
            return await send(chunk, reply_markup=reply_markup,
                              parse_mode=None)
        raise


def _log_bot_reply(db, user_id, chunk: str):
    if db is None or user_id is None or not chunk:
        return
    try:
        db.add_message(int(user_id), "bot", chunk)
    except Exception:
        pass


log_bot_reply = _log_bot_reply


async def edit_text_safe(target, text: str, parse_mode="Markdown"):
    edit = getattr(target, "edit_text", None) or getattr(
        target, "edit_message_text")
    try:
        await edit(text, parse_mode=parse_mode)
    except BadRequest as exc:
        msg = str(exc).lower()
        if parse_mode is not None and ("parse" in msg or "entit" in msg):
            await edit(text)
        else:
            raise


async def reply_text_safe(message, text: str, parse_mode="Markdown"):
    try:
        await message.reply_text(text, parse_mode=parse_mode)
    except BadRequest as exc:
        msg = str(exc).lower()
        if parse_mode is not None and ("parse" in msg or "entit" in msg):
            await message.reply_text(text)
        else:
            raise


async def send_long(message, text: str, reply_markup=None,
                    parse_mode=None, db=None):
    user_id = getattr(getattr(message, "chat", None), "id", None)
    for i, chunk in enumerate(split_text(text)):
        await _safe_send(
            message.reply_text, chunk,
            reply_markup if i == 0 else None, parse_mode)
        _log_bot_reply(db, user_id, chunk)


async def send_long_to_chat(bot, chat_id: int, text: str,
                            parse_mode=None, db=None):
    for chunk in split_text(text):
        try:
            await bot.send_message(chat_id=chat_id, text=chunk,
                                   parse_mode=parse_mode)
        except BadRequest as exc:
            msg = str(exc).lower()
            if parse_mode is not None and ("parse" in msg or "entit" in msg):
                await bot.send_message(chat_id=chat_id, text=chunk)
            else:
                raise
        _log_bot_reply(db, chat_id, chunk)
