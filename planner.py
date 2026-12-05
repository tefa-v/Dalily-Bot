#!/usr/bin/env python3
import re
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from data_loader import WEEKDAY_AR, exam_countdown_text, normalize_ar, strip_group_marker
from format_utils import SEP, escape_md

CAIRO = ZoneInfo("Africa/Cairo")

DAY_NAMES = ["السبت", "الأحد", "الاثنين", "الثلاثاء", "الأربعاء",
             "الخميس", "الجمعة"]
DAY_WEEKDAY = {"السبت": 5, "الأحد": 6, "الاثنين": 0, "الثلاثاء": 1,
               "الأربعاء": 2, "الخميس": 3, "الجمعة": 4}

MONTHS = {"يناير": 1, "فبراير": 2, "مارس": 3, "ابريل": 4, "مايو": 5,
          "يونيو": 6, "يوليو": 7, "اغسطس": 8, "سبتمبر": 9,
          "اكتوبر": 10, "نوفمبر": 11, "ديسمبر": 12}

_DAY_QUESTION_HINTS = ("عندي", "عندنا", "محاضرات", "محاضره", "جدول",
                       "سكشن", "امتحان", "ايه", "فيه", "هعمل", "هاخد",
                       "دروس", "حصص")


def _day_name(d: date) -> str:
    return WEEKDAY_AR[d.weekday()]


def _word(pattern: str) -> str:
    return rf"(?<!\w){pattern}(?!\w)"


def parse_day_reference(text: str, today: date | None = None):
    today = today or datetime.now(CAIRO).date()
    t = normalize_ar(text or "")
    if not t:
        return None

    if re.search(r"بعد\s+(بكره|غدا)", t):
        d = today + timedelta(days=2)
        return d, _day_name(d)
    if re.search(_word(r"(بكره|غدا)"), t):
        d = today + timedelta(days=1)
        return d, _day_name(d)
    if re.search(_word(r"(النهارده|اليوم)"), t):
        return today, _day_name(today)
    for name in DAY_NAMES:
        if re.search(_word(re.escape(normalize_ar(name))), t):
            delta = (DAY_WEEKDAY[name] - today.weekday()) % 7
            d = today + timedelta(days=delta)
            return d, name
    m = re.search(r"(\d{1,2})\s*[/\-.]\s*(\d{1,2})(?:\s*[/\-.]\s*(\d{4}))?", t)
    if m:
        dd, mm = int(m.group(1)), int(m.group(2))
        year = int(m.group(3)) if m.group(3) else today.year
        try:
            d = date(year, mm, dd)
        except ValueError:
            return None
        if d < today and not m.group(3):
            try:
                d = date(year + 1, mm, dd)
            except ValueError:
                return None
        return d, _day_name(d)
    months_pat = "|".join(MONTHS)
    m = re.search(rf"(\d{{1,2}})\s*({months_pat})", t)
    if not m:
        m = re.search(rf"({months_pat})\s*(\d{{1,2}})", t)
        if m:
            dd, mm = int(m.group(2)), MONTHS[m.group(1)]
        else:
            return None
    else:
        dd, mm = int(m.group(1)), MONTHS[m.group(2)]
    try:
        d = date(today.year, mm, dd)
    except ValueError:
        return None
    if d < today:
        try:
            d = date(today.year + 1, mm, dd)
        except ValueError:
            return None
    return d, _day_name(d)


def detect_day_question(text: str, today: date | None = None):
    ref = parse_day_reference(text, today)
    if ref is None:
        return None
    t = normalize_ar(text or "")
    if any(h in t for h in _DAY_QUESTION_HINTS):
        return ref
    return None


def _parse_start(time_str: str):
    m = re.match(r"\s*(\d{1,2}):(\d{2})", time_str or "")
    return (int(m.group(1)), int(m.group(2))) if m else None


def _parse_end(time_str: str):
    m = re.search(r"-\s*(\d{1,2}):(\d{2})", time_str or "")
    return (int(m.group(1)), int(m.group(2))) if m else None


def _fmt_countdown(minutes: int) -> str:
    if minutes < 60:
        return f"بعد {minutes} دقيقة"
    h, m = divmod(minutes, 60)
    if m == 0:
        if h == 1:
            return "بعد ساعة"
        if h == 2:
            return "بعد ساعتين"
        return f"بعد {h} ساعات"
    if h == 1:
        return f"بعد ساعة و{m} دقيقة"
    if h == 2:
        return f"بعد ساعتين و{m} دقيقة"
    return f"بعد {h} ساعات و{m} دقيقة"


def _fmt_hhmm(minutes: int) -> str:
    return f"{minutes // 60}:{minutes % 60:02d}"


def student_group(user_record: dict | None) -> int | None:
    if not user_record:
        return None
    g = user_record.get("group_no")
    if g:
        return int(g)
    s = user_record.get("section")
    return int(s) if s else None


def day_events(college, section: int | None, day_name: str,
               group: int | None = None) -> list[dict]:
    if group is None:
        group = section
    events: list[dict] = []
    for g in college.lectures_grouped(day_name, group=group):
        s = _parse_start(g["time"])
        if not s:
            continue
        e = _parse_end(g["time"])
        events.append({
            "start": s[0] * 60 + s[1],
            "end": (e[0] * 60 + e[1]) if e else s[0] * 60 + s[1] + 60,
            "kind": "محاضرة", "subject": g["subject"],
            "room": g.get("room", ""),
        })
    if section:
        for sec in college.sections_for_day(section, day_name):
            s = _parse_start(sec["time"])
            if not s:
                continue
            e = _parse_end(sec["time"])
            events.append({
                "start": s[0] * 60 + s[1],
                "end": (e[0] * 60 + e[1]) if e else s[0] * 60 + s[1] + 45,
                "kind": "سكشن", "subject": sec["subject"],
                "room": sec.get("room", ""),
            })
    events.sort(key=lambda ev: (ev["start"], ev["kind"]))
    return events


def day_slots(college, section: int | None, day_name: str,
              group: int | None = None) -> dict:
    slots: dict[int, list[dict]] = {}
    for ev in day_events(college, section, day_name, group=group):
        slots.setdefault(ev["start"], []).append(ev)
    return slots


def next_event_text(college, section: int | None, day_date: date,
                    now: datetime | None = None,
                    group: int | None = None) -> str:
    now = now or datetime.now(CAIRO)
    if day_date != now.date():
        return ""
    events = day_events(college, section, _day_name(day_date), group=group)
    if not events:
        return ""
    now_min = now.hour * 60 + now.minute
    ongoing = [e for e in events if e["start"] <= now_min < e["end"]]
    if ongoing:
        names = "، ".join(f"«{e['subject']}»" for e in ongoing[:3])
        return f"▶️ شغال دلوقتي: {names}"
    future = [e for e in events if e["start"] > now_min]
    if not future:
        return "🎉 خلصت محاضرات وسكاشن النهاردة — يومك خلص يا بطل!"
    start = future[0]["start"]
    at_same = [e for e in future if e["start"] == start]
    if len(at_same) == 1:
        e = at_same[0]
        return (f"⏰ {e['kind']} الجاية: «{e['subject']}» "
                f"{_fmt_countdown(start - now_min)} "
                f"(الساعة {_fmt_hhmm(start)})")
    names = "، ".join(f"«{e['subject']}»" for e in at_same[:3])
    more = f" +{len(at_same) - 3}" if len(at_same) > 3 else ""
    return (f"⏰ الجاي {_fmt_countdown(start - now_min)}: "
            f"{len(at_same)} محاضرات/سكاشن الساعة {_fmt_hhmm(start)} "
            f"({names}{more})")


def _registration_prompt() -> str:
    return ("عشان أجيبلك خطتك الشخصية (محاضراتك وسكاشنك وامتحاناتك)، "
            "سجّل الأول من /start — ابعت كودك الجامعي (8 أرقام) أو اسمك الكامل.")


def day_plan(college, user_record: dict | None, day_date: date,
             now: datetime | None = None) -> str:
    now = now or datetime.now(CAIRO)
    day_name = _day_name(day_date)
    is_today = day_date == now.date()
    is_tomorrow = day_date == (now.date() + timedelta(days=1))
    label = "النهاردة" if is_today else ("بكره" if is_tomorrow else "")
    header = f"📅 *خطة يوم {day_name} — {day_date.isoformat()}"
    if label:
        header += f" ({label})"
    header += "*"

    if not user_record or (not user_record.get("code")
                           and not user_record.get("section")):
        return header + "\n\n" + _registration_prompt()

    name = user_record.get("student_name") or "يا بطل"
    section = user_record.get("section")
    group = student_group(user_record)
    lines = [header,
             f"👤 *{escape_md(name)}*" + (f" — سكشن {section}" if section else "")]
    if group and section and group != section:
        lines.append(f"🎓 مجموعة المحاضرات: {group} (لو مختلفة غيّرها بـ /setgroup)")

    if group:
        lines.append(f"\n🎓 *محاضراتك (مجموعة {group}):*")
    else:
        lines.append("\n🎓 *محاضراتك:*")
    groups = college.lectures_grouped(day_name, group=group)
    if not groups:
        lines.append("مفيش محاضرات اليوم ده 🎉")
    else:
        for g in groups:
            line = f"• `{escape_md(g['time'])}` *{escape_md(g['subject'])}*"
            room = strip_group_marker(g.get("room", ""))
            if room:
                line += f" — {escape_md(room)}"
            if g.get("instructor"):
                line += f" ({escape_md(g['instructor'])})"
            lines.append(line)

    if section:
        secs = college.sections_for_day(section, day_name)
        lines.append(f"\n🧪 *سكاشن سكشن {section}:*")
        if not secs:
            lines.append("مفيش سكاشن ليك اليوم ده 🙂")
        else:
            for s in secs:
                line = (f"• `{escape_md(s['time'])}` *{escape_md(s['subject'])}*"
                        f" — {escape_md(s.get('room', ''))}")
                if s.get("instructor"):
                    line += f" ({escape_md(s['instructor'])})"
                lines.append(line)
    else:
        lines.append("\n🧪 سكاشنك مش مسجل — ابعت رقم سكشنك من /start عشان أجيب سكاشنك.")

    exams = college.exams_on(day_date)
    if exams:
        lines.append("\n📝 *امتحانات اليوم:*")
        for e in exams:
            lines.append(
                f"• *{escape_md(e['subject'])}* — الساعة "
                f"`{escape_md(e['time'])}`، {escape_md(e['room'])}")

    nxt = next_event_text(college, section, day_date, now, group=group)
    if nxt:
        lines.append(f"\n{nxt}")
    lines.append("")
    lines.append(SEP)
    if exams:
        lines.append("_💡 نصيحة: النهاردة عندك امتحان — راجع أهم النقاط قبل ما تروح، وبالتوفيق يا بطل!_")
    else:
        lines.append("_💡 نصيحة: لو معاك ملف المحاضرة ابعتهولي وأنا ألخّصهولك، أو اسألني «فكّرني قبل المحاضرة بنص ساعة»._")
    return "\n".join(lines)


def week_plan(college, user_record: dict | None) -> str:
    section = user_record.get("section") if user_record else None
    group = student_group(user_record)
    name = user_record.get("student_name") if user_record else None
    lines = ["📅 *جدول أسبوعك* (الفرقة الثانية — تكنولوجيا التعليم)"]
    if name:
        lines.append(f"👤 *{escape_md(name)}*" + (f" — سكشن {section}" if section else ""))
    if group:
        lines.append(f"🎓 محاضرات مجموعة {group}")
    for day_name in DAY_NAMES:
        groups = college.lectures_grouped(day_name, group=group)
        secs = college.sections_for_day(section, day_name) if section else []
        if not groups and not secs:
            lines.append(f"\n📌 *{day_name}:* أجازة 😌")
            continue
        lines.append(f"\n📌 *{day_name}:*")
        by_subject: dict[str, list[str]] = {}
        for g in groups:
            by_subject.setdefault(g["subject"], []).append(
                g["time"].split(" - ")[0])
        for subj, starts in by_subject.items():
            lines.append(f"• *{escape_md(subj)}:* {'، '.join(starts)}")
        for s in secs:
            line = (f"🧪 سكشن: `{escape_md(s['time'])}` "
                    f"*{escape_md(s['subject'])}*")
            if s.get("instructor"):
                line += f" ({escape_md(s['instructor'])})"
            lines.append(line)
    lines.append("")
    lines.append(SEP)
    lines.append("_💡 نصيحة: للتفاصيل اسألني «محاضرات النهاردة إيه؟» أو «بكره عندي ايه؟»._")
    return "\n".join(lines)


def student_card(college, user_record: dict | None,
                 today: date | None = None,
                 now: datetime | None = None) -> str:
    today = today or datetime.now(CAIRO).date()
    now = now or datetime.now(CAIRO)
    if not user_record or not user_record.get("code"):
        return ("بطاقتك لسه مش جاهزة 🙂\n\n" + _registration_prompt())
    code = str(user_record.get("code"))
    roster = college.find_student_by_code(code) if college else None
    name = (roster or {}).get("name") or user_record.get("student_name") or "يا بطل"
    section = user_record.get("section")
    group = student_group(user_record)
    lines = [
        "🎓 *بطاقتك يا بطل*",
        "━━━━━━━━━━━━━━",
        f"👤 *الاسم:* {escape_md(name)}",
        f"🆔 *الكود:* `{escape_md(code)}`",
        f"🧪 *السكشن: {section if section else 'مش مسجل'}*",
        f"🎓 *مجموعة المحاضرات: {group if group else 'مش مسجلة'}*",
    ]
    day_name = _day_name(today)
    groups = college.lectures_grouped(day_name, group=group)
    secs = college.sections_for_day(section, day_name) if section else []
    summary = f"\n📅 *النهاردة ({day_name}):* {len(groups)} محاضرة"
    if secs:
        summary += f" + {len(secs)} سكشن"
    lines.append(summary)
    nxt = next_event_text(college, section, today, now, group=group)
    if nxt:
        lines.append(nxt)
    ex, days = college.next_exam(today)
    if ex:
        lines.append(
            f"\n📝 *أقرب امتحان:* *{escape_md(ex['subject'])}* — "
            f"{escape_md(ex['day'])} {escape_md(ex['date'])} "
            f"({exam_countdown_text(days)})")
    else:
        lines.append("\n📝 مفيش امتحانات جاية في الجدول 🙂")
    lines.append(
        "\n━━━━━━━━━━━━━━\n"
        "💡 لو فيه بيانات غلط في بطاقتك استخدم /fixname لتصحيح اسمك "
        "أو /start لإعادة التسجيل.")
    return "\n".join(lines)
