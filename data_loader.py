#!/usr/bin/env python3
import json
import re
from datetime import date, datetime, timedelta
from pathlib import Path

from format_utils import SEP, clock_emoji, escape_md
from personality import CONTACT_TEXT

_AR_NORM = str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ة": "ه", "ى": "ي"})


def normalize_ar(text: str) -> str:
    t = str(text or "").translate(_AR_NORM)
    t = re.sub(r"[\u064B-\u0652\u0640]", "", t)
    return " ".join(t.split())


def _load(folder: Path, name: str):
    path = folder / name
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def _load_list(folder: Path, name: str, key: str, fallback: str | None = None):
    data = _load(folder, name)
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict):
        items = data.get(key, [])
    else:
        items = []
    if not items and fallback:
        data = _load(folder, fallback)
        if isinstance(data, list):
            items = data
        elif isinstance(data, dict):
            items = data.get(key, [])
    return items if isinstance(items, list) else []


def _fmt_lecture(lec: dict) -> str:
    instructor = lec.get("instructor") or lec.get("doctor", "")
    return (f"- {lec.get('subject', '')}: يوم {lec.get('day', '')} "
            f"من {lec.get('time', '')}، القاعة: {lec.get('room', '')}، "
            f"المدرس: {instructor}")


def _start_minutes(time_str: str) -> int:
    m = re.match(r"\s*(\d{1,2}):(\d{2})", time_str or "")
    if not m:
        return 10 ** 9
    h, minute = int(m.group(1)), int(m.group(2))
    rest = str(time_str or "")[m.end():]
    if "ظهر" in rest or "مساء" in rest:
        if h < 12:
            h += 12
    elif "صباح" in rest:
        if h == 12:
            h = 0
    return h * 60 + minute


def _exam_sort_key(exam: dict) -> tuple:
    return (str(exam.get("date", "")),
            _start_minutes(exam.get("time", "")))


def _fmt_lecture_compact(group: dict) -> str:
    parts = [f"{group['time']}: {group['subject']}"]
    room = strip_group_marker(group.get("room", ""))
    if room:
        parts.append(f"— {room}")
    if group.get("instructor"):
        parts.append(f"({group['instructor']})")
    return " ".join(parts)


def lecture_group(lec: dict) -> int | None:
    m = re.search(r"مجموعة\s*(\d+)", str(lec.get("room", "")))
    return int(m.group(1)) if m else None


def strip_group_marker(room: str) -> str:
    return re.sub(r"\s*\(\s*مجموعة\s*\d+\s*\)\s*", "", str(room or "")).strip()


def exam_countdown_text(days: int) -> str:
    if days < 0:
        return "انتهى"
    if days == 0:
        return "النهاردة! 🔥"
    if days == 1:
        return "بكره!"
    if days == 2:
        return "بعد يومين"
    return f"باقي {days} أيام"


def _exam_countdown(exam: dict, today: date) -> str:
    try:
        d = date.fromisoformat(str(exam.get("date", "")))
    except ValueError:
        return ""
    return exam_countdown_text((d - today).days)


def _fmt_exam_details(exam: dict) -> str:
    day = escape_md(exam.get("day", ""))
    d = escape_md(exam.get("date", ""))
    time = escape_md(exam.get("time", ""))
    room = escape_md(exam.get("room", ""))
    return (f"📅 {day} {d} • {clock_emoji(exam.get('time', ''))} {time}"
            f" • 📍 {room}")


def _fmt_exam(ex: dict) -> str:
    instructor = ex.get("instructor") or ex.get("doctor", "")
    duration = ex.get("duration", "")
    base = (f"- امتحان {ex.get('subject', '')}: يوم {ex.get('day', '')} "
            f"{ex.get('date', '')} الساعة {ex.get('time', '')}، "
            f"المكان: {ex.get('room', '')}، المدرس: {instructor}")
    if duration:
        base += f"، المدة: {duration}"
    return base


DAYS = ["السبت", "الأحد", "الاثنين", "الثلاثاء", "الأربعاء", "الخميس", "الجمعة"]
WEEKDAY_AR = ["الاثنين", "الثلاثاء", "الأربعاء", "الخميس",
              "الجمعة", "السبت", "الأحد"]

MAX_CONTEXT_CHARS = 4000


class CollegeData:

    def __init__(self, folder: Path):
        folder = Path(folder)
        self.folder = folder
        self.schedules = _load_list(folder, "lectures.json", "lectures",
                                    fallback="schedules.json")
        self.exams = _load_list(folder, "exams.json", "exams")
        self.sections = _load_list(folder, "sections.json", "sections")
        self.info = _load(folder, "info.json")
        if not isinstance(self.info, dict):
            self.info = {}
        self.students = _load_list(folder, "students.json", "students")
        self.name_corrections = self._load_corrections(folder)
        self._apply_name_corrections()
        self.college_info = _load(folder, "college_info.json")
        if not isinstance(self.college_info, dict):
            self.college_info = {}
        for lec in self.schedules:
            if isinstance(lec, dict) and "instructor" not in lec and "doctor" in lec:
                lec["instructor"] = lec.get("doctor", "")
        for sec in self.sections:
            if isinstance(sec, dict) and "section" not in sec and "number" in sec:
                sec["section"] = sec.get("number")
            if isinstance(sec, dict):
                sec["number"] = sec.get("section", sec.get("number"))

    @staticmethod
    def _load_corrections(folder: Path) -> dict:
        data = _load(folder, "name_corrections.json")
        if not isinstance(data, dict):
            return {}
        return {str(k).strip(): str(v).strip()
                for k, v in data.items()
                if not str(k).startswith("_") and str(v).strip()}

    def _apply_name_corrections(self):
        for s in self.students:
            if not isinstance(s, dict):
                continue
            code = str(s.get("code", "")).strip()
            if code in self.name_corrections:
                s["name"] = self.name_corrections[code]

    def save_name_correction(self, code: str, name: str) -> None:
        code = str(code).strip()
        name = " ".join(str(name).split())
        corrections = dict(self.name_corrections or {})
        corrections[code] = name
        payload = {"_comment": (
            "تصحيحات أسماء الطلاب في كشف القسم — قاموس كود الطالب "
            "(8 أرقام) إلى الاسم الصحيح. تُحمَّل فوق data/students.json "
            "عند تشغيل البوت، فيبقى التصحيح حتى لو أُعيد بناء الكشف من "
            "ملف الكلية الأصلي. يضيف البوت تصحيحات جديدة هنا تلقائياً "
            "عبر أمر /fixname. مفتاح _comment للتوثيق فقط ويتجاهله البوت."),
            **corrections}
        path = self.folder / "name_corrections.json"
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                        encoding="utf-8")
        self.name_corrections = corrections
        self._apply_name_corrections()

    def reload(self):
        fresh = CollegeData(self.folder)
        self.schedules = fresh.schedules
        self.exams = fresh.exams
        self.sections = fresh.sections
        self.info = fresh.info
        self.students = fresh.students
        self.name_corrections = fresh.name_corrections
        self.college_info = fresh.college_info

    def find_student_by_code(self, code: str) -> dict | None:
        code = str(code).strip()
        for s in self.students:
            if str(s.get("code", "")).strip() == code:
                return s
        return None

    def find_students_by_name(self, name: str) -> list[dict]:
        needle = normalize_ar(name)
        if not needle:
            return []
        qtokens = needle.split()
        scored: list[tuple[int, dict]] = []
        for s in self.students:
            full = normalize_ar(s.get("name", ""))
            if not full:
                continue
            ftokens = full.split()
            if full == needle:
                score = 100
            elif all(t in ftokens for t in qtokens):
                score = 90
            elif len(qtokens) >= 3:
                continue
            elif needle in full:
                score = 60
            elif any(t in ftokens for t in qtokens):
                score = 40
            else:
                continue
            scored.append((score, s))
        scored.sort(key=lambda item: -item[0])
        return [s for _, s in scored]

    def college_info_text(self) -> str:
        info = self.college_info or {}
        if not info:
            return "لسه مفيش نبذة عن الكلية عندي."
        lines = [
            f"🏛️ *{escape_md(info.get('name', 'كلية التربية النوعية، جامعة بنها'))}*",
            f"📍 *الموقع:* {escape_md(info.get('location', ''))}",
            f"🎓 *مدة الدراسة:* {escape_md(info.get('study_duration', ''))}",
            SEP,
        ]
        history = info.get("history") or []
        if history:
            lines.append("📜 *تاريخ الكلية:*")
            lines += [f"• {escape_md(h)}" for h in history]
            lines.append(SEP)
        if info.get("vision"):
            lines.append(f"👁️ *الرؤية:*\n«{escape_md(info['vision'])}»")
            lines.append(SEP)
        if info.get("mission"):
            lines.append(f"🎯 *الرسالة:*\n«{escape_md(info['mission'])}»")
            lines.append(SEP)
        goals = info.get("goals") or []
        if goals:
            lines.append("📌 *أهداف الكلية:*")
            lines += [f"{i}) {escape_md(g)}" for i, g in enumerate(goals, 1)]
            lines.append(SEP)
        departments = info.get("departments") or []
        if departments:
            lines.append("🏫 *أقسام البكالوريوس:*")
            lines += [f"• {escape_md(d)}" for d in departments]
            lines.append(SEP)
        others = info.get("other_departments") or []
        if others:
            lines.append("📌 *أقسام أخرى بالكلية:*")
            lines += [f"• {escape_md(d)}" for d in others]
            lines.append(SEP)
        stats = info.get("stats") or {}
        if stats:
            lines.append("📊 *أرقام (حسب موقع الكلية):*")
            lines.append(f"• الطلاب: {escape_md(stats.get('students', '—'))}")
            lines.append(
                f"• أعضاء هيئة التدريس: {escape_md(stats.get('faculty', '—'))}")
            lines.append(f"• الإداريون: {escape_md(stats.get('admin_staff', '—'))}")
            lines.append(SEP)
        leadership = info.get("leadership") or {}
        if leadership:
            lines.append("👑 *قيادات الكلية:*")
            if leadership.get("dean"):
                lines.append(f"• *العميد:* {escape_md(leadership['dean'])}")
            for vd in leadership.get("vice_deans") or []:
                lines.append(
                    f"• *{escape_md(vd.get('role', ''))}:* "
                    f"{escape_md(vd.get('name', ''))}")
            if leadership.get("note"):
                lines.append(f"_{escape_md(leadership['note'])}_")
            lines.append(SEP)
        if info.get("source_url"):
            lines.append(f"🔗 الموقع الرسمي: {info['source_url']}")
        return "\n".join(lines)

    def leadership_text(self) -> str:
        info = self.college_info or {}
        leadership = info.get("leadership") or {}
        if not leadership:
            return ("معلومة قيادات الكلية مش موجودة في البيانات اللي عندي 🙂\n"
                    "جرّب تسألني عن تاريخ الكلية أو أقسامها بأمر /college.")
        lines = ["👑 *قيادات كلية التربية النوعية:*", SEP]
        if leadership.get("dean"):
            lines.append(f"• *العميد:* {escape_md(leadership['dean'])}")
        for vd in leadership.get("vice_deans") or []:
            lines.append(
                f"• *{escape_md(vd.get('role', ''))}:* "
                f"{escape_md(vd.get('name', ''))}")
        if leadership.get("note"):
            lines.append("")
            lines.append(f"_{escape_md(leadership['note'])}_")
        return "\n".join(lines)

    def lectures_grouped(self, day: str, group: int | None = None) -> list[dict]:
        groups: dict[tuple, dict] = {}
        order: list[tuple] = []
        for lec in self.schedules:
            if lec.get("day") != day:
                continue
            if group is not None:
                g = lecture_group(lec)
                if g is not None and g != group:
                    continue
            key = (lec.get("time", ""), lec.get("subject", ""))
            if key not in groups:
                groups[key] = {"time": lec.get("time", ""),
                               "subject": lec.get("subject", ""),
                               "rooms": [], "instructors": []}
                order.append(key)
            room = lec.get("room", "")
            if room and room not in groups[key]["rooms"]:
                groups[key]["rooms"].append(room)
            inst = lec.get("instructor", "") or lec.get("doctor", "")
            if inst and inst not in groups[key]["instructors"]:
                groups[key]["instructors"].append(inst)
        result = []
        for key in order:
            g = groups[key]
            result.append({
                "time": g["time"], "subject": g["subject"],
                "room": "، ".join(g["rooms"]),
                "instructor": "، ".join(g["instructors"]),
                "doctor": "، ".join(g["instructors"]),
            })
        result.sort(key=lambda g: _start_minutes(g["time"]))
        return result

    def today_schedule_text(self, day: str | None = None,
                            group: int | None = None) -> str:
        day = day or WEEKDAY_AR[date.today().weekday()]
        groups = self.lectures_grouped(day, group=group)
        if not groups:
            return f"مفيش محاضرات يوم {day} حسب الجدول اللي عندي 🙂"
        lines = [f"📅 محاضرات يوم {day}:"]
        lines += [_fmt_lecture_compact(g) for g in groups]
        return "\n".join(lines)

    def tomorrow_schedule_text(self, group: int | None = None) -> str:
        day = WEEKDAY_AR[(date.today() + timedelta(days=1)).weekday()]
        return self.today_schedule_text(day, group=group)

    def todays_lectures(self, day: str | None = None,
                        group: int | None = None) -> list[dict]:
        day = day or WEEKDAY_AR[date.today().weekday()]
        return self.lectures_grouped(day, group=group)

    def exams_on(self, day_date) -> list[dict]:
        iso = day_date.isoformat() if hasattr(day_date, "isoformat") else str(day_date)
        return sorted((e for e in self.exams if str(e.get("date", "")) == iso),
                      key=_exam_sort_key)

    def next_exam(self, today: date | None = None):
        today = today or date.today()
        upcoming = [e for e in self.exams
                    if str(e.get("date", "")) >= today.isoformat()]
        if not upcoming:
            return None, None
        upcoming.sort(key=_exam_sort_key)
        ex = upcoming[0]
        try:
            days = (date.fromisoformat(str(ex["date"])) - today).days
        except ValueError:
            days = 0
        return ex, days

    def upcoming_exams_text(self, today: date | None = None) -> str:
        today = today or date.today()
        if not self.exams:
            return "لسه مفيش جدول امتحانات عندي."
        upcoming = [e for e in self.exams
                    if str(e.get("date", "")) >= today.isoformat()]
        upcoming.sort(key=_exam_sort_key)
        if not upcoming:
            return "مفيش امتحانات جاية في الجدول اللي عندي 🙂"
        first = upcoming[0]
        lines = [
            "📝 *الامتحانات القادمة*",
            "",
            "🔥 *أقرب امتحان:*",
            f"*{escape_md(first.get('subject', ''))}*",
            _fmt_exam_details(first),
            f"⏳ *{_exam_countdown(first, today)}*",
        ]
        for e in upcoming[1:]:
            lines.append("")
            lines.append(f"• *{escape_md(e.get('subject', ''))}*")
            lines.append(
                f"  {_fmt_exam_details(e)}"
                f" • ⏳ {_exam_countdown(e, today)}")
        lines.append("")
        lines.append(SEP)
        lines.append("_💡 نصيحة: راجع كل مادة قبل امتحانها بيوم، ولو معاك ملفها ابعتهولي وأنا ألخّصهولك!_")
        return "\n".join(lines)

    def sections_for_day(self, section_number: int,
                         day: str) -> list[dict]:
        hits = [s for s in self.sections
                if s.get("number") == section_number and s.get("day") == day]
        hits.sort(key=lambda s: _start_minutes(s.get("time", "")))
        return hits

    def sections_text(self, section_number: int | None = None,
                      day: str | None = None) -> str:
        if not self.sections:
            return "لسه مفيش بيانات سكاشن عندي."
        if section_number is None:
            return ("عشان أجيبلك سكاشنك بالظبط، ابعت رقم سكشنك 🙂\n"
                    "السكاشن من 1 لـ 11 — اختار رقمك من الأزرار أو اكتبه.")
        hits = [s for s in self.sections
                if s.get("number") == section_number]
        if day:
            hits = [s for s in hits if s.get("day") == day]
        if not hits:
            if day and any(s.get("number") == section_number
                           for s in self.sections):
                return (f"مفيش سكشن ليك يوم {escape_md(day)} 🙂\n"
                        "استريح اليوم ده!")
            return (f"مفيش سكشن رقم {section_number} في البيانات اللي عندي، "
                    "تأكد من الرقم أو اسأل أمين دفعتك.")
        hits.sort(key=lambda s: _start_minutes(s.get("time", "")))
        lines = [f"🧪 *سكشنك رقم {section_number}:*"]
        for s in hits:
            line = (f"• *{escape_md(s.get('subject', ''))}:* يوم "
                    f"{escape_md(s.get('day', ''))} من "
                    f"`{escape_md(s.get('time', ''))}`"
                    f"، المعمل: {escape_md(s.get('room', ''))}")
            if s.get("instructor"):
                line += f" • 👨‍🏫 {escape_md(s['instructor'])}"
            lines.append(line)
        return "\n".join(lines)

    @staticmethod
    def _split_instructors(raw: str) -> list[str]:
        return [p.strip() for p in re.split(r"[،,]", str(raw or ""))
                if p.strip()]

    @staticmethod
    def _bare_name(inst: str) -> str:
        out = []
        for t in normalize_ar(inst).replace("/", " ").split():
            if t in ("ا.د", "ا.م.د", "د", "ا", "م.م", "م",
                     "استاذ", "استاذه"):
                continue
            out.append(t)
        return " ".join(out)

    @staticmethod
    def bare_name(inst: str) -> str:
        return CollegeData._bare_name(inst)

    def all_instructors(self) -> list[str]:
        seen: list[str] = []
        seen_bare: set[str] = set()
        for rows in (self.schedules, self.sections, self.exams):
            for r in rows:
                for inst in self._split_instructors(
                        r.get("instructor", "") or r.get("doctor", "")):
                    bare = self._bare_name(inst)
                    if bare and bare not in seen_bare:
                        seen_bare.add(bare)
                        seen.append(inst)
        return seen

    def subject_instructors(self) -> dict[str, list[str]]:
        mapping: dict[str, list[str]] = {}
        for rows in (self.schedules, self.sections, self.exams):
            for r in rows:
                subj = r.get("subject", "")
                if not subj:
                    continue
                for inst in self._split_instructors(
                        r.get("instructor", "") or r.get("doctor", "")):
                    if inst and inst not in mapping.setdefault(subj, []):
                        mapping[subj].append(inst)
        return mapping

    def doctors_text(self) -> str:
        mapping = self.subject_instructors()
        if not mapping:
            return "لسه مفيش بيانات دكاترة عندي."
        lines = ["👨‍🏫 *دكاترة المواد*",
                 "",
                 "_كل مادة ومين بيدرّسها من جداول الكلية:_",
                 ""]
        for subj in sorted(mapping):
            lines.append(
                f"• *{escape_md(subj)}* — {escape_md('، '.join(mapping[subj]))}")
        return "\n".join(lines)

    def doctors_index_text(self) -> str:
        lines = ["فهرس دكاترة المواد (من جداول الكلية):"]
        for subj in self.lecture_subjects():
            insts = self.instructors_for_subject(subj)
            days = sorted({l.get("day", "") for l in self.schedules
                           if l.get("subject") == subj})
            times = sorted({l.get("time", "").split(" - ")[0]
                            for l in self.schedules
                            if l.get("subject") == subj})
            lines.append(
                f"- {subj}: {', '.join(insts) if insts else '—'}"
                f" — أيام: {', '.join(days)}"
                f" — أوقات البدء: {', '.join(times)}")
        return "\n".join(lines)

    def match_instructor(self, query: str) -> str | None:
        q_clean = re.sub(r"[؟?!.،,;:\"'()\[\]/\-]", " ",
                         normalize_ar(query))
        stop = {"دكتور", "دكتوره", "دكتورة", "استاذ", "استاذه",
                "بيدرس", "بتدرس", "ايه", "مين", "اللي", "هو", "هي"}
        qtokens = [self._strip_al(w) for w in q_clean.split()
                   if w not in stop and len(w) >= 2]
        if not qtokens:
            return None
        best = None
        best_score = 0
        for inst in self.all_instructors():
            itokens = [self._strip_al(w)
                       for w in normalize_ar(inst).replace("/", " ").split()]
            itokens = [t for t in itokens
                       if len(t) >= 2 and t not in ("ا", "د", "م")]
            score = sum(1 for t in qtokens if t in itokens)
            if score > best_score:
                best_score = score
                best = inst
        return best if best_score >= 1 and best_score == len(qtokens) else None

    def doctor_subjects(self, instructor: str) -> list[dict]:
        bare = self._bare_name(instructor)
        rows: list[dict] = []
        for source in (self.schedules, self.sections, self.exams):
            for r in source:
                insts = self._split_instructors(
                    r.get("instructor", "") or r.get("doctor", ""))
                if not any(self._bare_name(i) == bare for i in insts):
                    continue
                if source is self.schedules:
                    label = "محاضرة"
                elif source is self.sections:
                    label = f"سكشن {r.get('number', '')}".strip()
                else:
                    label = "امتحان"
                day = r.get("day", "")
                if source is self.exams and r.get("date"):
                    day = f"{day} {r.get('date', '')}".strip()
                rows.append({"label": label,
                             "subject": r.get("subject", ""),
                             "day": day, "time": r.get("time", ""),
                             "room": r.get("room", "")})
        day_order = {d: i for i, d in enumerate(DAYS)}
        rows.sort(key=lambda r: (day_order.get(r["day"].split()[0], 9),
                                 _start_minutes(r["time"])))
        return rows

    @staticmethod
    def _match_tokens(text: str) -> list[str]:
        toks = [CollegeData._strip_al(w)
                for w in CollegeData._subject_tokens(text)]
        return [t for t in toks
                if len(t) >= 2 and t not in ("ا", "د", "م", "ا.د",
                                             "ا.م.د", "م.م")]

    @classmethod
    def suggest_closest(cls, query: str, candidates) -> str | None:
        q_words = [w for w in cls._match_tokens(query)
                   if w not in cls._GENERIC_SUBJECT_WORDS]
        if not q_words:
            return None
        best = None
        best_score = 0.0
        for cand in candidates:
            ctoks = cls._match_tokens(cand)
            if not ctoks:
                continue
            shared = 0
            for qw in q_words:
                for ct in ctoks:
                    if qw == ct or (len(qw) >= 3 and len(ct) >= 3
                                    and (qw.startswith(ct)
                                         or ct.startswith(qw))):
                        shared += 1
                        break
            if shared == 0:
                continue
            coverage = shared / len(ctoks)
            score = shared + coverage
            if (shared >= 2 or coverage >= 0.34) and score > best_score:
                best_score, best = score, cand
        return best

    _COLLEGE_KEYWORDS = ("النهارده", "بكره", "بعد بكره", "غدا",
                         "امتحان", "اختبار", "سكشن", "جدول", "محاضره",
                         "الكليه", "كليه", "جامعه", "بنها", "عميد",
                         "وكيل", "بيدرس", "مدرس", "تذكير", "بطاقتي",
                         "مصاريف", "رسوم", "بيان نجاح", "استخراج",
                         "تكنولوجيا التعليم", "الفرقه", "المستوي")

    def is_college_question(self, question: str) -> bool:
        q = normalize_ar(question or "")
        if not q:
            return False
        for day in DAYS:
            if normalize_ar(day) in q:
                return True
        for kw in self._COLLEGE_KEYWORDS:
            if normalize_ar(kw) in q:
                return True
        if "دكتور" in q:
            if "مين" in q or "بيدرس" in q:
                return True
            if self.match_subject(q, self.lecture_subjects()):
                return True
            if self.match_instructor(q):
                return True
        intent = ("امتي", "فين", "مين", "جدول", "امتحان", "محاضره",
                  "سكشن")
        if any(w in q for w in intent) and self.match_subject(
                q, self.lecture_subjects() + self.exam_subjects()):
            return True
        subject, score = self._match_subject_scored(
            q, self.all_subject_names())
        if subject:
            if score >= 2:
                return True
            digit = self._subject_digit(subject)
            if digit and digit in q:
                return True
            if not digit and self._first_token(subject) not in \
                    self._AMBIGUOUS_SINGLE:
                return True
        return False

    @staticmethod
    def _subject_tokens(subject: str) -> list[str]:
        t = normalize_ar(subject)
        t = re.sub(r"[()\[\]/\-،,]", " ", t)
        return [w for w in t.split() if w and not w.isdigit()]

    _GENERIC_SUBJECT_WORDS = {"تعليم", "تربيه", "تطبيقات", "انتاج",
                              "تصميم", "طرق", "اساليب", "مقدمه"}

    @staticmethod
    def _strip_al(word: str) -> str:
        if word.startswith("ال") and len(word) > 3:
            return word[2:]
        return word

    @classmethod
    def match_subject(cls, query: str, subjects) -> str | None:
        subject, score = cls._match_subject_scored(query, subjects)
        return subject if score > 0 else None

    @classmethod
    def _match_subject_scored(cls, query: str,
                              subjects) -> tuple[str | None, int]:
        q_clean = re.sub(r"[؟?!.،,;:\"'()\[\]/\-]", " ", normalize_ar(query))
        q_words = [cls._strip_al(w) for w in q_clean.split()]
        q = " " + " ".join(q_words) + " "
        best = None
        best_score = 0
        for subj in subjects:
            tokens = [cls._strip_al(w) for w in cls._subject_tokens(subj)]
            if not tokens:
                continue
            score = 0
            for i in range(len(tokens) - 1):
                if " " + " ".join(tokens[i:i + 2]) + " " in q:
                    score = max(score, 2)
            if score == 0 and len(tokens[0]) >= 4 \
                    and tokens[0] not in cls._GENERIC_SUBJECT_WORDS:
                if f" {tokens[0]} " in q:
                    score = 1
            if score > best_score:
                best_score = score
                best = subj
        return best, best_score

    @staticmethod
    def _subject_digit(subject: str) -> str | None:
        m = re.search(r"\d+", str(subject or ""))
        return m.group(0) if m else None

    @classmethod
    def _first_token(cls, subject: str) -> str:
        tokens = [cls._strip_al(w) for w in cls._subject_tokens(subject)]
        return tokens[0] if tokens else ""

    _AMBIGUOUS_SINGLE = ("تاريخ",)

    def lecture_subjects(self) -> list[str]:
        seen: list[str] = []
        for lec in self.schedules:
            s = lec.get("subject", "")
            if s and s not in seen:
                seen.append(s)
        return seen

    def section_subjects(self) -> list[str]:
        seen: list[str] = []
        for s in self.sections:
            subj = s.get("subject", "")
            if subj and subj not in seen:
                seen.append(subj)
        return seen

    def all_subject_names(self) -> list[str]:
        seen: list[str] = []
        for name in (self.lecture_subjects() + self.section_subjects()
                     + self.exam_subjects()):
            if name not in seen:
                seen.append(name)
        return seen

    _MENTION_FILLERS = {"عايز", "عايزه", "عاوز", "اعرف", "اعرفي",
                        "قولي", "قول", "قوليلي", "عن", "ايه", "هي",
                        "هو", "ماده", "مادة", "يعني", "ممكن", "لو",
                        "سمحت", "من", "فضلك", "دي", "ده", "في", "فيه"}

    @classmethod
    def bare_subject_mention(cls, query: str, subjects) -> str | None:
        q_clean = re.sub(r"[؟?!.،,;:\"'()\[\]/\-]", " ",
                         normalize_ar(query or ""))
        words = [w for w in q_clean.split()
                 if w not in cls._MENTION_FILLERS]
        if not words or len(words) > 5:
            return None
        subject = cls.match_subject(query, subjects)
        if not subject:
            return None
        allowed = {cls._strip_al(w) for w in cls._subject_tokens(subject)}
        allowed |= set(re.findall(r"\d+", subject))
        if all(cls._strip_al(w) in allowed or w.isdigit()
               for w in words):
            return subject
        return None

    def exam_subjects(self) -> list[str]:
        seen: list[str] = []
        for ex in self.exams:
            s = ex.get("subject", "")
            if s and s not in seen:
                seen.append(s)
        return seen

    def exam_for_subject(self, subject: str) -> dict | None:
        for ex in self.exams:
            if ex.get("subject") == subject:
                return ex
        return None

    def exam_for_lecture_subject(self, subject: str) -> dict | None:
        matched = self.match_subject(subject, self.exam_subjects())
        return self.exam_for_subject(matched) if matched else None

    def sections_of_subject(self, subject: str,
                            section: int | None = None) -> list[dict]:
        rows = [s for s in self.sections if s.get("subject") == subject]
        if section is not None:
            rows = [s for s in rows if s.get("number") == section]
        day_order = {d: i for i, d in enumerate(DAYS)}
        rows.sort(key=lambda s: (day_order.get(s.get("day", ""), 9),
                                 _start_minutes(s.get("time", ""))))
        return rows

    def subject_summary(self, subject: str, group: int | None = None,
                        section: int | None = None,
                        today: date | None = None) -> str:
        today = today or date.today()
        lines = [f"📚 *{escape_md(subject)}*"]
        insts = self.subject_instructors().get(subject, [])
        if insts:
            lines.append(f"👨‍🏫 *الدكاترة:* {escape_md('، '.join(insts))}")
        lec_rows = [l for l in self.schedules
                    if l.get("subject") == subject]
        if group is not None:
            lec_rows = [l for l in lec_rows
                        if lecture_group(l) is None
                        or lecture_group(l) == group]
        if lec_rows:
            lines.append("")
            lines.append("🎓 *المحاضرات:*")
            day_order = {d: i for i, d in enumerate(DAYS)}
            seen_slots: set[tuple] = set()
            for lec in sorted(
                    lec_rows,
                    key=lambda l: (day_order.get(l.get("day", ""), 9),
                                   _start_minutes(l.get("time", "")))):
                slot = (lec.get("day", ""), lec.get("time", ""))
                if slot in seen_slots:
                    continue
                seen_slots.add(slot)
                room = strip_group_marker(lec.get("room", ""))
                line = (f"• *{escape_md(lec.get('day', ''))}:* "
                        f"`{escape_md(lec.get('time', ''))}`")
                if room:
                    line += f" — 📍 {escape_md(room)}"
                if lec.get("instructor"):
                    line += f" (👨‍🏫 {escape_md(lec['instructor'])})"
                lines.append(line)
        sec_rows = self.sections_of_subject(subject, section=section)
        if sec_rows:
            lines.append("")
            lines.append("🧪 *السكاشن:*")
            if section is not None:
                for s in sec_rows:
                    lines.append(
                        f"• *{escape_md(s.get('day', ''))}:* "
                        f"`{escape_md(s.get('time', ''))}` — 📍 "
                        f"{escape_md(s.get('room', ''))} — سكشن "
                        f"{s.get('number', '')}"
                        f" (👨‍🏫 {escape_md(s.get('instructor', ''))})")
            else:
                by_day: dict[str, list[dict]] = {}
                for s in sec_rows:
                    by_day.setdefault(s.get("day", ""), []).append(s)
                for day in DAYS:
                    rows = by_day.get(day)
                    if not rows:
                        continue
                    times = [r.get("time", "") for r in rows]
                    nums = sorted({r.get("number") for r in rows
                                   if r.get("number") is not None})
                    rooms = sorted({r.get("room", "") for r in rows
                                    if r.get("room", "")})
                    first_start = times[0].split(" - ")[0]
                    last_end = times[-1].split(" - ")[-1]
                    lines.append(
                        f"• *{escape_md(day)}:* `{escape_md(first_start)}`"
                        f" – `{escape_md(last_end)}` — 📍 "
                        f"{escape_md('، '.join(rooms))} — سكاشن "
                        f"{'، '.join(str(n) for n in nums)}")
        ex = self.exam_for_lecture_subject(subject)
        lines.append("")
        if ex:
            d = ex.get("date", "")
            try:
                countdown = exam_countdown_text(
                    (date.fromisoformat(str(d)) - today).days)
            except ValueError:
                countdown = ""
            lines.append(
                f"📝 *الامتحان:* {escape_md(ex.get('day', ''))} {escape_md(d)}"
                f" • {clock_emoji(ex.get('time', ''))} "
                f"{escape_md(ex.get('time', ''))} • 📍 "
                f"{escape_md(ex.get('room', ''))}"
                + (f" • ⏳ *{countdown}*" if countdown else ""))
            if ex.get("instructor"):
                lines.append(f"👨‍🏫 {escape_md(ex['instructor'])}")
        else:
            lines.append("📝 *الامتحان:* المادة دي ملهاش امتحان عملي "
                         "في جدول الامتحانات 🙂")
        return "\n".join(lines)

    def instructors_for_subject(self, subject: str,
                                group: int | None = None) -> list[str]:
        out: list[str] = []
        for lec in self.schedules:
            if lec.get("subject") != subject:
                continue
            if group is not None:
                g = lecture_group(lec)
                if g is not None and g != group:
                    continue
            inst = lec.get("instructor", "") or lec.get("doctor", "")
            if inst and inst not in out:
                out.append(inst)
        return out

    def next_lecture(self, subject: str, group: int | None = None,
                     today: date | None = None,
                     now: datetime | None = None):
        today = today or date.today()
        now = now or datetime.now()
        day_to_weekday = {"السبت": 5, "الأحد": 6, "الاثنين": 0,
                          "الثلاثاء": 1, "الأربعاء": 2, "الخميس": 3,
                          "الجمعة": 4}
        rows = [l for l in self.schedules if l.get("subject") == subject]
        if group is not None:
            rows = [l for l in rows
                    if lecture_group(l) is None
                    or lecture_group(l) == group]
        best = None
        best_key = None
        for lec in rows:
            target = day_to_weekday.get(lec.get("day", ""))
            if target is None:
                continue
            ahead = (target - today.weekday()) % 7
            start = _start_minutes(lec.get("time", ""))
            if ahead == 0 and start <= now.hour * 60 + now.minute:
                ahead = 7
            key = (ahead, start)
            if best_key is None or key < best_key:
                best_key = key
                best = (lec, today + timedelta(days=ahead))
        return best if best else (None, None)

    def lectures_of_subject_on_day(self, subject: str, day_name: str,
                                   group: int | None = None) -> list[dict]:
        return [g for g in self.lectures_grouped(day_name, group=group)
                if g["subject"] == subject]

    def relevant_context(self, question: str) -> str:
        q = question.strip()
        parts: list[str] = []

        for day in DAYS:
            if day in q:
                parts.append(self.today_schedule_text(day))
        if "النهاردة" in q or "اليوم" in q:
            parts.append(self.today_schedule_text())
        if "بكرة" in q or "غداً" in q or "غدا" in q:
            parts.append(self.tomorrow_schedule_text())

        subjects = {l.get("subject", "") for l in self.schedules}
        subjects |= {e.get("subject", "") for e in self.exams}
        for subj in subjects:
            key = " ".join(subj.split()[:2]) if subj else ""
            if subj and (subj in q or (key and key in q)):
                for day in DAYS:
                    for g in self.lectures_grouped(day):
                        if g["subject"] == subj:
                            parts.append(f"{day} — {_fmt_lecture_compact(g)}")
                for ex in self.exams:
                    if ex.get("subject") == subj:
                        parts.append(_fmt_exam(ex))

        if "امتحان" in q or "اختبار" in q:
            parts.append(self.upcoming_exams_text())

        if "سكشن" in q:
            m = re.search(r"سكشن\s*(\d+)", q)
            if m:
                parts.append(self.sections_text(int(m.group(1))))
            else:
                parts.append(self.sections_text())

        info_keys = ["إجراء", "ورق", "بيان", "استخراج", "مصاريف",
                     "رسوم", "مواعيد الدكاترة", "الساعات المكتبية"]
        if any(k in q for k in info_keys):
            for proc in self.info.get("procedures", []):
                parts.append(f"- {proc.get('name', '')}: {proc.get('steps', '')}")
            for c in self.info.get("contacts", []):
                parts.append(f"- {c.get('name', '')}: {c.get('value', '')}")

        college_keys = ["عن الكلية", "تاريخ الكلية", "اقسام الكلية",
                        "أقسام الكلية", "رؤية الكلية", "رسالة الكلية",
                        "اهداف الكلية", "أهداف الكلية",
                        "كلية التربية النوعية", "نبذة عن الكلية",
                        "عميد الكلية", "وكيل الكلية", "قيادات الكلية"]
        if any(k in q for k in college_keys):
            parts.append(self.college_info_text())

        contact_keys = ["اتواصل", "تواصل", "رقم المبرمج", "رقم المطور",
                        "تيليجرام المبرمج", "تيليجرام المطور",
                        "واتساب المبرمج", "واتساب المطور",
                        "عايز أكلم", "عايز اكلم", "كلم المبرمج",
                        "كلم المطور", "تواصل مع المطور", "تواصل مع المبرمج"]
        if any(k in q for k in contact_keys):
            parts.append(CONTACT_TEXT)

        doctor_keys = ["دكتور", "بيدرس", "بيدرّس", "مدرّس", "مدرس",
                       "مين بيدر"]
        if any(k in q for k in doctor_keys):
            parts.append(self.doctors_index_text())

        if not parts:
            subj_list = ", ".join(sorted(s for s in subjects if s))
            parts.append(
                "ملخص بيانات الكلية المتاحة:\n"
                f"- عدد المحاضرات في الجدول: {len(self.schedules)}\n"
                f"- عدد الامتحانات: {len(self.exams)}\n"
                f"- المواد: {subj_list or 'لا يوجد'}")

        text = "\n".join(parts)
        return text[:MAX_CONTEXT_CHARS]
