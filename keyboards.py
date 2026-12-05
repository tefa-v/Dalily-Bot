#!/usr/bin/env python3
from telegram import (InlineKeyboardButton, InlineKeyboardMarkup,
                      ReplyKeyboardMarkup)

MAIN_KEYBOARD = ReplyKeyboardMarkup(
    [
        ["محاضرات النهاردة", "بكره عندي ايه؟"],
        ["بطاقتي", "الامتحانات"],
        ["اسأل دليلي", "المزيد ➕"],
    ],
    resize_keyboard=True,
)

MORE_KEYBOARD = ReplyKeyboardMarkup(
    [
        ["سكاشني", "جدولي الخاص"],
        ["دكاترة المواد", "عن الكلية"],
        ["📚 كتب المقررات"],
        ["تذكير", "مساعدة"],
        ["⬅️ رجوع"],
    ],
    resize_keyboard=True,
)


def books_keyboard(subjects: list[str]) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(f"📚 {s}", callback_data=f"book:{i}")]
            for i, s in enumerate(subjects)]
    return InlineKeyboardMarkup(rows)


def book_quiz_keyboard() -> InlineKeyboardMarkup:
    row = [InlineKeyboardButton(str(i + 1), callback_data=f"quiz:book:{i}")
           for i in range(4)]
    return InlineKeyboardMarkup([row])


def section_picker_keyboard() -> InlineKeyboardMarkup:
    rows: list[list] = []
    row: list = []
    for n in range(1, 12):
        row.append(InlineKeyboardButton(
            f"سكشن {n}", callback_data=f"sec:pick:{n}"))
        if len(row) == 4:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return InlineKeyboardMarkup(rows)

FILE_ACTIONS = {
    "summarize": "لخّص 📝",
    "explain": "اشرح 💡",
    "quiz": "اختبرني ❓",
}


def file_action_keyboard() -> InlineKeyboardMarkup:
    row = [
        InlineKeyboardButton(label, callback_data=f"file:{action}")
        for action, label in FILE_ACTIONS.items()
    ]
    return InlineKeyboardMarkup([row])


def section_confirm_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("أيوه صح ✅", callback_data="reg:section_ok"),
         InlineKeyboardButton("لأ، رقم تاني ✏️", callback_data="reg:section_no")],
    ])


def pick_student_keyboard(students: list[dict]) -> InlineKeyboardMarkup:
    rows = []
    for s in students[:5]:
        rows.append([InlineKeyboardButton(
            f"{s.get('name', '')} — كود {s.get('code', '')}",
            callback_data=f"reg:pick:{s.get('code', '')}")])
    return InlineKeyboardMarkup(rows)


REMIND_DURATIONS = [
    ("بعد 10 دقايق ⏱️", 600),
    ("بعد نص ساعة 🕧", 1800),
    ("بعد ساعة 🕐", 3600),
    ("بعد ساعتين 🕑", 7200),
]


def remind_duration_keyboard() -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(label, callback_data=f"rem:dur:{secs}")]
            for label, secs in REMIND_DURATIONS]
    rows.append([InlineKeyboardButton("وقت تاني ✏️", callback_data="rem:dur:custom")])
    return InlineKeyboardMarkup(rows)


def remind_confirm_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("أكّد التذكير ✅", callback_data="rem:ok"),
         InlineKeyboardButton("إلغاء ❌", callback_data="rem:no")],
    ])


def uploads_keyboard(uploads: list[dict]) -> InlineKeyboardMarkup:
    rows = []
    for up in uploads:
        rows.append([
            InlineKeyboardButton(f"📄 {up['filename']}",
                                 callback_data=f"sched:send:{up['id']}"),
            InlineKeyboardButton("🗑️ حذف",
                                 callback_data=f"sched:del:{up['id']}"),
        ])
    return InlineKeyboardMarkup(rows)


def lecture_reminder_keyboard(enabled: bool) -> InlineKeyboardMarkup:
    if enabled:
        btn = InlineKeyboardButton("🔕 ألغِ تذكير المحاضرات",
                                   callback_data="lect:off")
    else:
        btn = InlineKeyboardButton("🔔 فعّل تذكير المحاضرات (قبلها بنص ساعة)",
                                   callback_data="lect:on")
    return InlineKeyboardMarkup([[btn]])
