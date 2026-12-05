#!/usr/bin/env python3
import asyncio
import httpx
import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import bot
import books
import config
import database
import file_tools
import gemini_client
import handlers
import keyboards
import personality
import planner
from data_loader import (WEEKDAY_AR, CollegeData, _fmt_lecture,
                         _start_minutes, lecture_group)
from database import DaliliDB
from format_utils import check_md_balanced, clock_emoji, escape_md
from limits import AnswerCache, RateLimiter
from send_utils import edit_text_safe, reply_text_safe, send_long, split_text
from telegram.error import BadRequest, InvalidToken, NetworkError

BASE = Path(__file__).resolve().parent.parent
COLLEGE = CollegeData(BASE / "data")

PASSED = 0
FAILED = 0


def check(name, cond, extra=""):
    global PASSED, FAILED
    if cond:
        PASSED += 1
        print(f"  ✓ {name}")
    else:
        FAILED += 1
        print(f"  ✗ {name} {extra}")


def test_config():
    print("== الإعدادات ==")
    check("OWNER_ID هو 7061188513", config.OWNER_ID == 7061188513)
    check("الموديل الافتراضي gemini-2.5-flash",
          config.GEMINI_MODEL == os.environ.get("GEMINI_MODEL", "gemini-2.5-flash"))
    check("الحد اليومي 20 سؤال", config.DAILY_LIMIT_PER_USER == 20)
    check("حد الملفات 5/يوم و10 ميجا",
          config.DAILY_FILE_LIMIT == 5 and config.MAX_FILE_MB == 10)
    example = (BASE / ".env.example").read_text(encoding="utf-8")
    check(".env.example فيه placeholders فقط (لا أسرار حقيقية)",
          "PASTE_YOUR_BOT_TOKEN_HERE" in example
          and "PASTE_YOUR_GEMINI_API_KEY_HERE" in example
          and "AAHJ" not in example and "AQ.Ab" not in example)


def test_data_loader():
    print("== تحميل الداتا والبحث ==")
    check("المحاضرات محملة", len(COLLEGE.schedules) >= 1)
    check("الامتحانات محملة", len(COLLEGE.exams) >= 1)
    check("السكاشن محملة", len(COLLEGE.sections) >= 1)
    check("كشف الطلاب محمل", len(COLLEGE.students) >= 3)
    check("جدول النهاردة نص غير فارغ",
          isinstance(COLLEGE.today_schedule_text(), str)
          and len(COLLEGE.today_schedule_text()) > 5)
    thu = COLLEGE.today_schedule_text("الخميس")
    check("محاضرات الخميس المضغوطة أقل من 4096 حرف",
          len(thu) < 4096, f"got {len(thu)}")
    old_style = "\n".join(_fmt_lecture(l) for l in COLLEGE.schedules
                          if l["day"] == "الخميس")
    check("الصيغة المضغوطة أقصر من الصيغة القديمة",
          len(thu) < len(old_style), f"{len(thu)} vs {len(old_style)}")
    check("الصيغة المضغوطة فيها المادة والوقت",
          "علم نفس النمو" in thu and "9:00 - 10:00:" in thu)
    no_sec = COLLEGE.sections_text(None)
    check("سكاشن بلا رقم رسالة قصيرة تطلب الرقم",
          len(no_sec) < 500 and "سكشن" in no_sec
          and "88" not in no_sec, f"len={len(no_sec)}")
    ctx = COLLEGE.relevant_context("امتحان تاريخ التربية امتى؟")
    check("البحث يلاقي مادة الامتحان", "تاريخ التربية" in ctx)
    check("الامتحانات القادمة فيها علم نفس النمو",
          "علم نفس النمو" in COLLEGE.upcoming_exams_text())
    check("الامتحانات فيها عدّاد تنازلي وأقرب امتحان مبرز",
          "باقي 3 أيام" in COLLEGE.upcoming_exams_text(date(2026, 12, 2))
          and "أقرب امتحان" in COLLEGE.upcoming_exams_text(date(2026, 12, 2)))
    check("سكشن برقم يرجع سكشن الطالب",
          "سكشنك رقم 3" in COLLEGE.sections_text(3))
    check("سكشن مش موجود يرد برسالة واضحة",
          "مفيش سكشن رقم 99" in COLLEGE.sections_text(99))


def test_students():
    print("== التعرف على الطالب ==")
    s = COLLEGE.find_student_by_code("25180381")
    check("البحث بالكود يلاقي الطالب",
          s is not None and "احمد" in s["name"])
    check("كود مش موجود يرجع None",
          COLLEGE.find_student_by_code("99999999") is None)
    hits = COLLEGE.find_students_by_name("أحمد محمد")
    check("الاسم المتشابه يرجع أكتر من طالب (لاختبار قائمة الاختيار)",
          len(hits) >= 2, f"got {len(hits)}")
    hits = COLLEGE.find_students_by_name("ابتسام السيد رزق محمد")
    check("البحث بالاسم الكامل يلاقي طالب واحد",
          len(hits) == 1 and hits[0]["code"] == "25180361")
    s = COLLEGE.find_student_by_code("25180235")
    check("الكود 25180235 اسمه «مصطفى عبدالرحمن صلاح عبدالرحمن»",
          s is not None
          and s["name"] == "مصطفى عبدالرحمن صلاح عبدالرحمن")
    hits = COLLEGE.find_students_by_name("مصطفى عبدالرحمن صلاح عبدالرحمن")
    check("البحث بالاسم الصحيح الكامل يلاقي الكود 25180235",
          len(hits) == 1 and hits[0]["code"] == "25180235",
          f"got {len(hits)}")
    check("«صالح» لا يطابق «صلاح» أبداً",
          not any(h["code"] == "25180235"
                  for h in COLLEGE.find_students_by_name(
                      "مصطفى عبدالرحمن صالح عبدالرحمن")))
    check("توكن «صلاح» يلاقي الطالب وحده",
          [h["code"] for h in COLLEGE.find_students_by_name("صلاح")]
          == ["25180235"])
    check("توكن «صالح» لا يلاقي الطالب المصحح",
          not any(h["code"] == "25180235"
                  for h in COLLEGE.find_students_by_name("صالح")))


def test_name_corrections():
    print("== تصحيحات الأسماء (name_corrections.json) ==")
    check("ملف التصحيحات موجود ومحمل",
          (BASE / "data" / "name_corrections.json").exists()
          and COLLEGE.name_corrections.get("25180235")
          == "مصطفى عبدالرحمن صلاح عبدالرحمن")
    with tempfile.TemporaryDirectory() as td:
        folder = Path(td)
        (folder / "students.json").write_text(json.dumps(
            [{"code": "25180235",
              "name": "مصطفى عبدالرحمن صالح عبدالرحمن", "level": 2}],
            ensure_ascii=False), encoding="utf-8")
        (folder / "name_corrections.json").write_text(json.dumps(
            {"25180235": "مصطفى عبدالرحمن صلاح عبدالرحمن"},
            ensure_ascii=False), encoding="utf-8")
        c2 = CollegeData(folder)
        check("التحميل يطبّق التصحيح فوق الكشف القديم",
              c2.find_student_by_code("25180235")["name"]
              == "مصطفى عبدالرحمن صلاح عبدالرحمن")
        c2.save_name_correction("25180001", "أحمد محمد علي")
        saved = json.loads(
            (folder / "name_corrections.json").read_text(encoding="utf-8"))
        check("save_name_correction يكتب الملف",
              saved.get("25180001") == "أحمد محمد علي"
              and saved.get("25180235")
              == "مصطفى عبدالرحمن صلاح عبدالرحمن")
        c3 = CollegeData(folder)
        check("إعادة التحميل تقرأ التصحيحات المحفوظة",
              c3.name_corrections.get("25180001") == "أحمد محمد علي")


def test_limits():
    print("== الحدود والكاش ==")
    lim = RateLimiter(2)
    check("المحدد يسمح أول مرتين", lim.allowed(1) and lim.allowed(1))
    check("المحدد يمنع الثالثة في نفس اليوم", not lim.allowed(1))
    check("مستخدم تاني مستقل", lim.allowed(2))
    check("used_today يحسب صح", lim.used_today(1) == 2)
    cache = AnswerCache()
    cache.set("س؟", "ج")
    check("الكاش يرجع نفس الإجابة", cache.get("س؟") == "ج")
    check("الكاش يرجع None لسؤال جديد", cache.get("سؤال جديد") is None)


def test_database():
    print("== قاعدة البيانات ==")
    with tempfile.TemporaryDirectory() as td:
        db = DaliliDB(Path(td) / "test.db")
        db.upsert_user(111, "tester", "اختبار")
        check("المستخدم يتسجل", db.get_user(111) is not None)
        db.link_student(111, "25180001", "أحمد محمد تجريبي", 3)
        u = db.get_user(111)
        check("ربط الطالب بالكود والسكشن",
              u["code"] == "25180001" and u["section"] == 3)
        db.set_section(111, 5)
        check("تغيير رقم السكشن", db.get_user(111)["section"] == 5)
        check("مجموعة المحاضرات افتراضياً = السكشن",
              db.get_user(111).get("group_no") is None)
        db.set_group(111, 7)
        check("حفظ رقم مجموعة المحاضرات",
              db.get_user(111)["group_no"] == 7)

        check("المالك أدمن تلقائياً", db.is_admin(config.OWNER_ID, config.OWNER_ID))
        check("مستخدم عادي مش أدمن", not db.is_admin(111, config.OWNER_ID))
        check("إضافة أدمن", db.add_admin(222, config.OWNER_ID))
        check("الأدمن الجديد أدمن", db.is_admin(222, config.OWNER_ID))
        check("إضافة أدمن مكرر ترجع False", not db.add_admin(222, config.OWNER_ID))
        check("قائمة الأدمنز", db.list_admins() == [222])
        check("حذف أدمن", db.remove_admin(222))
        check("بعد الحذف مش أدمن", not db.is_admin(222, config.OWNER_ID))

        due = datetime.now(timezone.utc) + timedelta(minutes=30)
        rid = db.add_reminder(111, "راجع المحاضرة", due)
        check("إضافة تذكير", rid > 0)
        check("التذكيرات المعلقة", len(db.get_pending_reminders()) == 1)
        check("تذكيرات المستخدم", len(db.list_user_reminders(111)) == 1)
        db.mark_reminder_done(rid)
        check("بعد الإرسال مفيش معلق", len(db.get_pending_reminders()) == 0)

        uid = db.add_upload(111, "جدولي.pdf", "/tmp/جدولي.pdf", "pdf")
        check("إضافة جدول مرفوع", uid > 0)
        check("قائمة الجداول", len(db.list_uploads(111)) == 1)
        check("حذف جدول مرفوع",
              db.delete_upload(uid, 111) is not None
              and len(db.list_uploads(111)) == 0)

        db.inc_stat("questions", 3)
        check("عدّاد الأسئلة", db.get_stat("questions") == 3)
        summary = db.get_stats_summary()
        check("ملخص الإحصائيات",
              summary["users"] == 1 and summary["linked"] == 1)
        db.close()


def test_personality():
    print("== الشخصية والرسائل ==")
    sp = personality.SYSTEM_PROMPT
    check("الـ system prompt فيه اسم المبرمج",
          "تيفاا السوري" in sp)
    check("الـ system prompt فيه يوزر المبرمج", "@pxxss" in sp)
    check("الـ system prompt فيه مشروع د/ إيهاب",
          "د/ إيهاب" in sp)
    check("الـ system prompt فيه قاعدة «مش موجودة»",
          "مش موجودة في بيانات الكلية" in sp)
    check("الـ system prompt يمنع التأليف", "لا تخمّن" in sp)
    check("الـ system prompt فيه القليوبية", "القليوبية" in sp)
    check("رسالة الترحيب تعرّف بالبوت وإمكانياته",
          "محاضرات النهاردة" in personality.WELCOME
          and "كودك الجامعي" in personality.WELCOME)
    check("رسالة المساعدة فيها الأوامر",
          "/today" in personality.HELP and "/remind" in personality.HELP)
    check("رسالة المساعدة فيها /college و/fixname",
          "/college" in personality.HELP and "/fixname" in personality.HELP)
    check("رسالة عدم العثور أوضح وألطف مع اقتراح عملي",
          "كودك الجامعي" in personality.IDENTITY_NOT_FOUND
          and "صلاح" in personality.IDENTITY_NOT_FOUND
          and "الإملاء" in personality.IDENTITY_NOT_FOUND)
    check("الـ system prompt يذكر نبذة الكلية الرسمية",
          "نبذة رسمية" in personality.SYSTEM_PROMPT
          or "عن الكلية" in personality.SYSTEM_PROMPT)
    check("رسالة الترحيب تذكر «عن الكلية»",
          "عن الكلية" in personality.WELCOME)
    check("إجابة «مين عملك؟» جاهزة",
          "تيفاا السوري" in personality.CREATOR_ANSWER
          and "@pxxss" in personality.CREATOR_ANSWER)


def test_keyboards():
    print("== الأزرار ==")
    labels = [b.text for row in keyboards.MAIN_KEYBOARD.keyboard for b in row]
    check("اللوحة الرئيسية مختصرة: 6 أزرار",
          len(labels) == 6, f"got {len(labels)}")
    check("اللوحة الرئيسية فيها أهم الأزرار",
          "محاضرات النهاردة" in labels and "بكره عندي ايه؟" in labels
          and "بطاقتي" in labels and "الامتحانات" in labels
          and "اسأل دليلي" in labels and "المزيد ➕" in labels)
    more = [b.text for row in keyboards.MORE_KEYBOARD.keyboard for b in row]
    check("لوحة «المزيد» فيها 8 أزرار",
          len(more) == 8, f"got {len(more)}")
    check("لوحة «المزيد» فيها باقي الأوامر",
          "سكاشني" in more and "جدولي الخاص" in more
          and "دكاترة المواد" in more and "عن الكلية" in more
          and "📚 كتب المقررات" in more
          and "تذكير" in more and "مساعدة" in more and "⬅️ رجوع" in more)
    check("كل الأزرار موجودة في اللوحتين معاً",
          sorted(labels + more) == sorted([
              "محاضرات النهاردة", "بكره عندي ايه؟", "بطاقتي",
              "الامتحانات", "اسأل دليلي", "المزيد ➕",
              "سكاشني", "جدولي الخاص", "دكاترة المواد", "عن الكلية",
              "📚 كتب المقررات",
              "تذكير", "مساعدة", "⬅️ رجوع"]))
    fk = keyboards.file_action_keyboard()
    cbs = [b.callback_data for row in fk.inline_keyboard for b in row]
    check("أزرار الملفات 3: لخّص/اشرح/اختبرني",
          cbs == ["file:summarize", "file:explain", "file:quiz"], str(cbs))
    dk = keyboards.remind_duration_keyboard()
    check("أزرار مدة التذكير موجودة",
          any("rem:dur:1800" in b.callback_data
              for row in dk.inline_keyboard for b in row))
    pk = keyboards.section_picker_keyboard()
    pick_cbs = [b.callback_data for row in pk.inline_keyboard for b in row]
    check("أزرار اختيار السكشن 1-11",
          pick_cbs == [f"sec:pick:{n}" for n in range(1, 12)], str(pick_cbs))


def test_parse_duration():
    print("== تحليل المدد ==")
    p = handlers.parse_duration
    check("30m = 1800 ثانية", p("30m") == 1800)
    check("1h = 3600 ثانية", p("1h") == 3600)
    check("2h = 7200 ثانية", p("2h") == 7200)
    check("10m = 600 ثانية", p("10m") == 600)
    check("«45 دقيقة» = 2700 ثانية", p("45 دقيقة") == 2700)
    check("«نص ساعة» = 1800 ثانية", p("نص ساعة") == 1800)
    check("«ساعة» = 3600 ثانية", p("ساعة") == 3600)
    check("«ساعتين» = 7200 ثانية", p("ساعتين") == 7200)
    check("رقم لوحده = دقائق", p("5") == 300)
    check("نص مش مفهوم يرجع None", p("بكرة") is None)
    f = handlers.format_duration
    check("تنسيق 1800 = «30 دقيقة»", f(1800) == "30 دقيقة")
    check("تنسيق 3600 = «ساعة»", f(3600) == "ساعة")
    check("تنسيق 7200 = «ساعتين»", f(7200) == "ساعتين")
    check("تحليل بداية محاضرة «09:00 - 10:30»",
          handlers.parse_lecture_start("09:00 - 10:30") == (9, 0))
    check("تحليل وقت مش مفهوم يرجع None",
          handlers.parse_lecture_start("غير معروف") is None)


def test_file_tools():
    print("== أدوات الملفات ==")
    d = file_tools.detect_file_kind
    check("PDF", d("محاضرة.pdf", "application/pdf") == "pdf")
    check("Word", d("ملخص.docx") == "docx")
    check("صورة", d("سبورة.png", "image/png") == "image")
    check("صوت", d("محاضرة.ogg", "audio/ogg") == "audio")
    check("ملف غير مدعوم", d("برنامج.exe") == "unsupported")
    ok, _ = file_tools.check_file_size(1024)
    check("ملف صغير مقبول", ok)
    ok, err = file_tools.check_file_size(11 * 1024 * 1024)
    check("ملف 11 ميجا مرفوض", not ok and "كبير" in err)
    check("مفتاح الكاش ثابت لنفس الملف والإجراء",
          file_tools.file_cache_key(b"abc", "summarize")
          == file_tools.file_cache_key(b"abc", "summarize"))
    check("مفتاح الكاش يختلف بإجراء مختلف",
          file_tools.file_cache_key(b"abc", "summarize")
          != file_tools.file_cache_key(b"abc", "quiz"))


def test_group_filtering():
    print("== فلترة المحاضرات حسب المجموعة ==")
    from data_loader import lecture_group, strip_group_marker
    import planner as planner_mod
    check("استخراج رقم المجموعة من القاعة",
          lecture_group({"room": "قاعة 101 (مجموعة 3)"}) == 3)
    check("محاضرة بلا مجموعة ترجع None",
          lecture_group({"room": "المدرج المتوسط بكلية حقوق"}) is None)
    check("إزالة علامة المجموعة من القاعة",
          strip_group_marker("قاعة 101 (مجموعة 3)") == "قاعة 101")
    thu_all = COLLEGE.lectures_grouped("الخميس")
    check("الخميس بلا فلتر: 47 محاضرة",
          len(thu_all) == 47, f"got {len(thu_all)}")
    thu3 = COLLEGE.lectures_grouped("الخميس", group=3)
    check("الخميس لمجموعة 3: 7 محاضرات فقط (واحدة لكل وقت)",
          len(thu3) == 7, f"got {len(thu3)}")
    times = [g["time"] for g in thu3]
    check("لا يوجد وقتان متطابقان لمجموعة 3",
          len(times) == len(set(times)))
    check("مجموعة 3 تبدأ بتصميم المواقف التعليمية 9:00",
          thu3[0]["subject"] == "تصميم المواقف التعليمية"
          and thu3[0]["time"] == "9:00 - 10:00")
    sat3 = COLLEGE.lectures_grouped("السبت", group=3)
    check("السبت (محاضرات عامة) تظهر لمجموعة 3 كاملة",
          len(sat3) == 7)
    txt = COLLEGE.today_schedule_text("الخميس", group=3)
    check("نص الخميس لمجموعة 3 قصير وواضح",
          len(txt) < 1500 and "تصميم المواقف التعليمية" in txt
          and "(مجموعة" not in txt, f"len={len(txt)}")

    print("== الخطة الشخصية حسب المجموعة ==")
    user3 = {"student_name": "احمد السيد احمد عبدالوهاب محمد",
             "code": "25180381", "section": 3}
    plan = planner_mod.day_plan(COLLEGE, user3, date(2026, 12, 3))
    check("الخطة تقول مجموعة 3",
          "مجموعة 3" in plan)
    check("الخطة فيها 7 محاضرات فقط",
          plan.count("محاضراتك (مجموعة 3)") == 1
          and "تصميم المواقف التعليمية" in plan
          and "إنتاج برامج الفيديو" in plan)
    check("الخطة لا تحتوي علامات مجموعات أخرى",
          "(مجموعة 5)" not in plan and "(مجموعة 7)" not in plan)
    check("الخطة فيها سكشن 3 ليوم الخميس",
          "سكاشن سكشن 3" in plan
          and "التعليم/التدريس المصغر" in plan)
    sat_plan = planner_mod.day_plan(COLLEGE, user3, date(2026, 12, 5))
    check("خطة السبت فيها المحاضرات العامة (تاريخ التربية)",
          "تاريخ التربية ونظام التعليم في مصر" in sat_plan)
    check("مجموعة الطالب = السكشن افتراضياً",
          planner_mod.student_group(user3) == 3)
    check("group_no المخصص يتقدم على السكشن",
          planner_mod.student_group({"section": 3, "group_no": 5}) == 5)


def test_college_info():
    print("== نبذة الكلية الرسمية ==")
    info = COLLEGE.college_info
    check("ملف نبذة الكلية محمل مع رابط المصدر",
          info.get("source_url") == "https://fsed.bu.edu.eg/")
    text = COLLEGE.college_info_text()
    check("النبذة فيها التاريخ (1990) والدفعة الأولى",
          "1990" in text and "1993/1994" in text)
    check("النبذة فيها الرؤية والرسالة",
          "التميز والريادة" in text and "معلم/ أخصائى" in text)
    check("النبذة فيها الأهداف الثمانية",
          "تكنولوجيا المعلومات" in text and "8)" in text)
    check("النبذة فيها أقسام البكالوريوس الستة",
          all(d in text for d in
              ["تكنولوجيا التعليم", "التربية الفنية", "التربية الموسيقية",
               "الاقتصاد المنزلي", "رياض الأطفال", "الإعلام التربوي"]))
    check("النبذة فيها الأرقام (4141 طالب)",
          "4141" in text and "229" in text and "72" in text)
    check("النبذة أقل من 4096 حرف (رسالة واحدة)",
          len(text) < 4096, f"got {len(text)}")
    ctx = COLLEGE.relevant_context("تاريخ كلية التربية النوعية إيه؟")
    check("سياق Gemini يضم النبذة عند السؤال عن الكلية",
          "1990" in ctx and "كلية التربية النوعية" in ctx)


def test_gemini_client():
    print("== عميل Gemini (بدون استدعاء الشبكة) ==")
    prompt = gemini_client.build_prompt("محاضرات النهاردة؟", "سياق تجريبي")
    check("بناء الرسالة فيه السؤال والسياق",
          "محاضرات النهاردة؟" in prompt and "سياق تجريبي" in prompt)
    check("الموديل الافتراضي من config",
          config.GEMINI_MODEL in ("gemini-2.5-flash", "gemini-2.5-flash-lite"))
    history = [{"role": "user", "text": "امتحان الحاسب امتى؟"},
               {"role": "bot", "text": "يوم 8 ديسمبر الساعة 11"}]
    prompt_h = gemini_client.build_prompt(
        "والامتحان اللي قلت عليه؟", "سياق تجريبي", history)
    check("بناء الرسالة مع السجل يضم سجل المحادثة",
          "سجل المحادثة" in prompt_h
          and "امتحان الحاسب امتى؟" in prompt_h
          and "يوم 8 ديسمبر" in prompt_h)
    check("بناء الرسالة بدون سجل لا يضم قسم السجل",
          "سجل المحادثة" not in prompt)


def test_contact():
    print("== التواصل مع المطوّر ==")
    check("ثوابت التواصل في config",
          config.DEVELOPER_TELEGRAM == "@pxxss"
          and config.DEVELOPER_WHATSAPP == "01007753783")
    ct = personality.CONTACT_TEXT
    check("بطاقة التواصل فيها التيليجرام والواتساب",
          "@pxxss" in ct and "01007753783" in ct)
    check("بطاقة التواصل فيها الروابط الصحيحة",
          "https://t.me/pxxss" in ct
          and "https://wa.me/201007753783" in ct)
    check("إجابة «مين عملك؟» فيها طرق التواصل",
          "@pxxss" in personality.CREATOR_ANSWER
          and "01007753783" in personality.CREATOR_ANSWER)
    ctx = COLLEGE.relevant_context("عايز أتواصل مع المبرمج")
    check("سياق Gemini يضم التواصل عند السؤال عنه",
          "@pxxss" in ctx and "wa.me/201007753783" in ctx)
    ctx2 = COLLEGE.relevant_context("رقم المبرمج كام؟")
    check("سياق Gemini يضم التواصل عند سؤال الرقم",
          "01007753783" in ctx2)
    check("HELP فيه /contact و /history",
          "/contact" in personality.HELP and "/history" in personality.HELP)


def test_messages_memory():
    print("== ذاكرة المحادثة (جدول messages) ==")
    with tempfile.TemporaryDirectory() as td:
        db = DaliliDB(Path(td) / "mem.db")
        check("جدول messages موجود بعد الإنشاء",
              db.get_message_count(111) == 0)
        db.add_message(111, "user", "محاضرات بكره؟")
        db.add_message(111, "bot", "بكره الخميس عندك 7 محاضرات")
        db.add_message(111, "user", "والامتحان اللي قلت عليه؟")
        check("عدّاد الرسائل",
              db.get_message_count(111) == 3)
        msgs = db.get_recent_messages(111, limit=20)
        check("استرجاع الرسائل بالترتيب الزمني التصاعدي",
              len(msgs) == 3
              and msgs[0]["role"] == "user"
              and msgs[0]["text"] == "محاضرات بكره؟"
              and msgs[1]["role"] == "bot"
              and msgs[2]["text"] == "والامتحان اللي قلت عليه؟")
        check("سجل مستخدم آخر منفصل",
              db.get_recent_messages(222) == []
              and db.get_message_count(222) == 0)
        db.add_message(333, "bot", "رد البوت",
                       created_at="2026-12-02T20:00:05+00:00")
        db.add_message(333, "user", "سؤال الطالب",
                       created_at="2026-12-02T20:00:00+00:00")
        ordered = db.get_recent_messages(333, limit=10)
        check("الترتيب بوقت الإرسال: سؤال الطالب قبل رد البوت",
              ordered[0]["role"] == "user"
              and ordered[1]["role"] == "bot")
        for i in range(505):
            db.add_message(444, "user", f"رسالة {i}")
        check("الاحتفاظ بأحدث 500 رسالة فقط",
              db.get_message_count(444) == 500)
        recent = db.get_recent_messages(444, limit=500)
        check("الأقدم محذوف والأحدث محفوظ",
              recent[0]["text"] == "رسالة 5"
              and recent[-1]["text"] == "رسالة 504")
        db.close()


class FakeChat:
    def __init__(self, chat_id=1):
        self.id = chat_id

    async def send_action(self, action):
        self.last_action = action


class FakeCallbackQuery:
    def __init__(self, data):
        self.data = data
        self.answered = None
        self.edited = None
        self.message = FakeMessage()

    async def answer(self, text=None, show_alert=False):
        self.answered = (text, show_alert)

    async def edit_message_text(self, text, reply_markup=None, parse_mode=None):
        self.edited = (text, reply_markup)
        return None


class FakeMessage:
    def __init__(self, text=None):
        self.text = text
        self.chat = FakeChat()
        self.replies = []

    async def reply_text(self, text, reply_markup=None, parse_mode=None):
        self.replies.append((text, reply_markup))
        return None


class StrictMarkdownMessage(FakeMessage):

    async def reply_text(self, text, reply_markup=None, parse_mode=None):
        if parse_mode:
            raise BadRequest(
                "Can't parse entities: can't find end of the entity "
                "starting at byte offset 3")
        return await super().reply_text(text, reply_markup=reply_markup,
                                        parse_mode=parse_mode)


class RecordingEditMessage:

    def __init__(self):
        self.edited = None
        self.parse_mode = None

    async def edit_text(self, text, parse_mode=None):
        self.edited = text
        self.parse_mode = parse_mode


class StrictEditMessage:

    def __init__(self):
        self.edited = None
        self.parse_mode = None

    async def edit_text(self, text, parse_mode=None):
        if parse_mode:
            raise BadRequest(
                "Can't parse entities: can't find end of the entity "
                "starting at byte offset 3")
        self.edited = text
        self.parse_mode = parse_mode


class StrictCallbackQuery(FakeCallbackQuery):

    async def edit_message_text(self, text, reply_markup=None, parse_mode=None):
        if parse_mode:
            raise BadRequest(
                "Can't parse entities: can't find end of the entity "
                "starting at byte offset 3")
        return await super().edit_message_text(text, reply_markup=reply_markup,
                                               parse_mode=parse_mode)


class FakeJobQueue:

    def __init__(self):
        self.jobs = []

    def run_once(self, callback, when=None, data=None, name=None, chat_id=None):
        self.jobs.append({"callback": callback, "when": when, "data": data,
                          "name": name, "chat_id": chat_id})


class FakeUser:
    def __init__(self, uid, first_name="اختبار", username="tester"):
        self.id = uid
        self.first_name = first_name
        self.username = username


class FakeApp:
    def __init__(self, bot_data):
        self.bot_data = bot_data


class FakeContext:
    def __init__(self, bot_data):
        self.application = FakeApp(bot_data)
        self.user_data = {}
        self.args = []


class FakeUpdate:
    def __init__(self, message, user, callback_query=None):
        self.message = message
        self.effective_user = user
        self.effective_message = message
        self.effective_chat = message.chat if message else FakeChat()
        self.callback_query = callback_query


def test_planner_parse():
    print("== محرك «يومي»: تحليل إشارات اليوم ==")
    ref = planner.parse_day_reference
    wed = date(2026, 12, 2)
    check("«بكره» من الأربعاء 2026-12-02 = الخميس 2026-12-03",
          ref("بكره عندي ايه", wed) == (date(2026, 12, 3), "الخميس"),
          str(ref("بكره عندي ايه", wed)))
    check("«بعد بكره» = الجمعة 2026-12-04",
          ref("بعد بكره عندي ايه", wed) == (date(2026, 12, 4), "الجمعة"))
    check("«يوم السبت» = السبت 2026-12-05",
          ref("يوم السبت عندي ايه", wed) == (date(2026, 12, 5), "السبت"))
    check("تاريخ «5/12» = السبت 2026-12-05",
          ref("عندي ايه يوم 5/12؟", wed) == (date(2026, 12, 5), "السبت"))
    check("تاريخ «5 ديسمبر» = السبت 2026-12-05",
          ref("امتحاني يوم 5 ديسمبر", wed) == (date(2026, 12, 5), "السبت"))
    check("«النهاردة» = الأربعاء 2026-12-02",
          ref("النهاردة عندي ايه", wed) == (date(2026, 12, 2), "الأربعاء"))
    check("«الحد اليومي» ليس إشارة يوم",
          ref("الحد اليومي كام سؤال؟", wed) is None)
    check("نص بلا يوم يرجع None",
          ref("إزاي أطلع بيان نجاح؟", wed) is None)
    det = planner.detect_day_question
    check("«بكره عندي ايه» سؤال يوم",
          det("بكره عندي ايه", wed) == (date(2026, 12, 3), "الخميس"))
    check("«الحد اليومي كام؟» ليس سؤال يوم",
          det("الحد اليومي كام سؤال؟", wed) is None)
    check("«محاضرات يوم الأحد إيه؟» = الأحد 2026-12-06",
          det("محاضرات يوم الأحد إيه؟", wed) == (date(2026, 12, 6), "الأحد"))


def test_planner_day_plan():
    print("== محرك «يومي»: الخطة الشخصية ==")
    user = {"code": "25180381",
            "student_name": "احمد السيد احمد عبدالوهاب محمد",
            "section": 3}
    plan = planner.day_plan(COLLEGE, user, date(2026, 12, 3))
    check("خطة الخميس فيها اليوم والتاريخ",
          "الخميس" in plan and "2026-12-03" in plan)
    check("الخطة فيها اسم الطالب وسكشنه",
          "احمد السيد" in plan and "سكشن 3" in plan)
    check("الخطة فيها سكشن 3 يوم الخميس فقط",
          "التعليم/التدريس المصغر" in plan and "10:40 - 11:25" in plan)
    check("الخطة لا تذكر سكاشن أخرى",
          "سكشن رقم 1" not in plan and "سكشن رقم 2" not in plan)
    check("الخطة أقل من 4096 حرف",
          len(plan) < 4096, f"got {len(plan)}")
    check("الطالب غير المسجل يُطلب منه التسجيل",
          "سجّل" in planner.day_plan(COLLEGE, None, date(2026, 12, 3)))
    cairo = ZoneInfo("Africa/Cairo")
    plan_morning = planner.day_plan(
        COLLEGE, user, date(2026, 12, 3),
        now=datetime(2026, 12, 3, 8, 30, tzinfo=cairo))
    check("عدّاد المحاضرة الجاية صباحاً (بعد 30 دقيقة)",
          "بعد 30 دقيقة" in plan_morning, plan_morning[-200:])
    plan_noon = planner.day_plan(
        COLLEGE, user, date(2026, 12, 3),
        now=datetime(2026, 12, 3, 9, 30, tzinfo=cairo))
    check("أثناء المحاضرة يظهر «شغال دلوقتي»",
          "شغال دلوقتي" in plan_noon)
    week = planner.week_plan(COLLEGE, user)
    check("جدول الأسبوع فيه السبت والخميس وأقل من 4096 حرف",
          "السبت" in week and "الخميس" in week and len(week) < 4096,
          f"got {len(week)}")
    card = planner.student_card(
        COLLEGE, user, today=date(2026, 12, 2),
        now=datetime(2026, 12, 2, 8, 0, tzinfo=cairo))
    check("بطاقة الطالب فيها الكود والسكشن وأقرب امتحان",
          "25180381" in card and "السكشن: 3" in card
          and "أقرب امتحان" in card, card[:200])
    check("البطاقة فيها مجموعة المحاضرات وسطر تصحيح البيانات",
          "مجموعة المحاضرات: 3" in card and "/fixname" in card, card)
    card2 = planner.student_card(
        COLLEGE, {"code": "25180235",
                  "student_name": "مصطفى عبدالرحمن صالح عبدالرحمن",
                  "section": 3},
        today=date(2026, 12, 2),
        now=datetime(2026, 12, 2, 8, 0, tzinfo=cairo))
    check("البطاقة تعرض الاسم المصحح من الكشف حتى لو سجل قاعدة البيانات قديم",
          "مصطفى عبدالرحمن صلاح عبدالرحمن" in card2
          and "صالح عبدالرحمن" not in card2)
    check("بطاقة غير المسجل تطلب التسجيل",
          "سجّل" in planner.student_card(COLLEGE, None))


def test_send_long():
    print("== الإرسال الآمن: التقسيم والرجوع للنص العادي ==")
    text = "\n".join(f"سطر {i} " + "x" * 50 for i in range(200))
    chunks = split_text(text)
    check("تقسيم رسالة 11 ألف حرف إلى أجزاء ≤ 4000",
          len(chunks) >= 3 and all(len(c) <= 4000 for c in chunks),
          f"got {len(chunks)} chunks")
    check("إعادة تجميع الأجزاء تعيد النص الأصلي",
          "\n".join(chunks) == text)
    check("نص قصير لا يُقسّم", split_text("أهلاً") == ["أهلاً"])
    check("سطر واحد طويل يُقسّم قسراً",
          all(len(c) <= 4000 for c in split_text("y" * 9000)))

    async def _run():
        msg = FakeMessage()
        await send_long(msg, text)
        check("send_long يرسل أجزاءً كل منها ≤ 4000",
              len(msg.replies) >= 3
              and all(len(r[0]) <= 4000 for r in msg.replies),
              f"got {len(msg.replies)} replies")
        strict = StrictMarkdownMessage()
        await send_long(strict, "**نص عريض** test", parse_mode="Markdown")
        check("خطأ Markdown يعيد الإرسال كنص عادي بدل الانهيار",
              len(strict.replies) == 1
              and strict.replies[0][0] == "**نص عريض** test")
    asyncio.run(_run())


async def test_bot_reply_logging_gaps():
    print("== تسجيل ردود البوت خارج send_long ==")
    from send_utils import log_bot_reply
    with tempfile.TemporaryDirectory() as td:
        db = DaliliDB(Path(td) / "gaps.db")
        log_bot_reply(None, 111, "نص")
        check("log_bot_reply مع db=None لا ينهار", True)
        log_bot_reply(db, 111, "رد البوت التجريبي")
        msgs = db.get_recent_messages(111)
        check("log_bot_reply يحفظ رد البوت في الذاكرة",
              len(msgs) == 1 and msgs[0]["role"] == "bot"
              and msgs[0]["text"] == "رد البوت التجريبي")
        key = file_tools.file_cache_key(b"abc", "summarize")
        file_tools.FILE_CACHE.set(key, "ملخص تجريبي للملف")
        ctx = FakeContext({"db": db, "college": COLLEGE})
        ctx.user_data["pending_file"] = {
            "data": b"abc", "filename": "محاضرة.pdf",
            "kind": "pdf", "mime": "application/pdf"}
        u = FakeUser(111)
        q = FakeCallbackQuery("file:summarize")
        upd = FakeUpdate(None, u, callback_query=q)
        await file_tools.handle_file_choice(upd, ctx)
        check("نتيجة الملف من الكاش تُرسل للمستخدم",
              q.edited and q.edited[0] == "ملخص تجريبي للملف")
        msgs = db.get_recent_messages(111)
        check("نتيجة الملف تُسجَّل في ذاكرة المحادثة",
              any(m["role"] == "bot"
                  and m["text"] == "ملخص تجريبي للملف" for m in msgs))


async def test_planner_handlers():
    print("== smoke test: الأوامر الجديدة والإصلاحات ==")
    with tempfile.TemporaryDirectory() as td:
        db = DaliliDB(Path(td) / "plan.db")
        ctx = FakeContext({"college": COLLEGE, "db": db})
        user = FakeUser(777, "أحمد", "ahmed")
        db.upsert_user(777, "ahmed", "أحمد")
        db.link_student(777, "25180381",
                        "احمد السيد احمد عبدالوهاب محمد", 3)

        msg = FakeMessage("/help")
        await handlers.help_cmd(FakeUpdate(msg, user), ctx)
        check("/help يعمل ويرجع دليل الاستخدام",
              len(msg.replies) >= 1 and "دليل استخدام" in msg.replies[0][0])

        u2 = FakeUser(779, "ضيف", "guest")
        db.upsert_user(779, "guest", "ضيف")
        msg2 = FakeMessage("/sections")
        await handlers.sections_cmd(FakeUpdate(msg2, u2), ctx)
        check("/sections بلا سكشن يسأل عن الرقم بأزرار",
              len(msg2.replies) == 1 and "سكشنك رقم كام" in msg2.replies[0][0]
              and msg2.replies[0][1] is not None
              and len(msg2.replies[0][0]) < 1000)

        upd3 = FakeUpdate(None, u2, callback_query=FakeCallbackQuery("sec:pick:5"))
        await handlers.section_pick_callback(upd3, ctx)
        check("زر اختيار السكشن يحفظ الرقم",
              db.get_user(779)["section"] == 5
              and upd3.callback_query.answered is not None
              and "سكشنك رقم 5" in (upd3.callback_query.edited or ("",))[0])

        msg4 = FakeMessage("بكره عندي ايه؟")
        await handlers.handle_message(FakeUpdate(msg4, user), ctx)
        check("«بكره عندي ايه؟» يرجع خطة يوم",
              len(msg4.replies) >= 1 and "خطة يوم" in msg4.replies[0][0])

        msg5 = FakeMessage("يوم الخميس عندي ايه؟")
        await handlers.handle_message(FakeUpdate(msg5, user), ctx)
        check("«يوم الخميس عندي ايه؟» يرجع خطة الخميس",
              len(msg5.replies) >= 1 and "الخميس" in msg5.replies[0][0])

        msg6 = FakeMessage("/mycard")
        await handlers.mycard_cmd(FakeUpdate(msg6, user), ctx)
        check("/mycard يرجع بطاقة الطالب",
              len(msg6.replies) >= 1 and "25180381" in msg6.replies[0][0]
              and "أقرب امتحان" in msg6.replies[0][0])
        msg7 = FakeMessage("/week")
        await handlers.week_cmd(FakeUpdate(msg7, user), ctx)
        check("/week يرجع جدول الأسبوع",
              len(msg7.replies) >= 1 and "السبت" in msg7.replies[0][0]
              and "الخميس" in msg7.replies[0][0])

        state = await handlers.handle_identity(
            FakeUpdate(FakeMessage("محاضرات النهاردة"), user), ctx)
        check("زر لوحة أثناء التسجيل ينهي المحادثة (END)",
              state == -1)

        class FakeErrorContext:
            error = Exception("boom")

        err_msg = FakeMessage()
        err_upd = FakeUpdate(err_msg, user)
        await handlers.error_handler(err_upd, FakeErrorContext())
        check("معالج الأخطاء يرد «حصلت مشكلة صغيرة»",
              len(err_msg.replies) >= 1
              and "حصلت مشكلة صغيرة" in err_msg.replies[0][0])

        class FakeConv:
            def __init__(self):
                self._conversations = {}

            def _get_key(self, update):
                return (update.effective_chat.id,
                        update.effective_user.id)

        fake_conv = FakeConv()
        ctx.application.bot_data["reg_conv"] = fake_conv
        check("خارج المحادثة _in_conversation = False",
              not handlers._in_conversation(ctx, FakeUpdate(msg, user)))
        fake_conv._conversations[(1, 777)] = 0
        check("داخل المحادثة _in_conversation = True",
              handlers._in_conversation(ctx, FakeUpdate(msg, user)))
        fake_conv._conversations.pop((1, 777))
        db.close()


async def test_handler_smoke():
    print("== smoke test للمعالجات ==")
    with tempfile.TemporaryDirectory() as td:
        db = DaliliDB(Path(td) / "smoke.db")
        ctx = FakeContext({"college": COLLEGE, "db": db})
        user = FakeUser(777, "أحمد", "ahmed")

        msg = FakeMessage("/start")
        state = await handlers.start(FakeUpdate(msg, user), ctx)
        check("/start الجديد يطلب الهوية",
              state == handlers.REG_ASK_IDENTITY
              and any("كودك الجامعي" in r[0] for r in msg.replies))

        msg2 = FakeMessage("25180381")
        state = await handlers.handle_identity(FakeUpdate(msg2, user), ctx)
        check("الكود يلاقي الطالب ويطلب رقم السكشن",
              state == handlers.REG_ASK_SECTION
              and any("لقيتك" in r[0] for r in msg2.replies))
        check("الحساب اتربط بالكود في قاعدة البيانات",
              db.get_user(777)["code"] == "25180381")

        msg2b = FakeMessage("3")
        state = await handlers.handle_section_number(
            FakeUpdate(msg2b, user), ctx)
        check("رقم السكشن بعد الكود يكمل التسجيل",
              state == -1 and db.get_user(777)["section"] == 3)

        msg2c = FakeMessage("3")
        await handlers.handle_message(FakeUpdate(msg2c, user), ctx)
        check("رسالة إكمال التسجيل لا تصل إلى Gemini",
              len(msg2c.replies) == 0)

        ctx2 = FakeContext({"college": COLLEGE, "db": db})
        msg3 = FakeMessage("أحمد محمد")
        state = await handlers.handle_identity(
            FakeUpdate(msg3, FakeUser(778)), ctx2)
        check("الاسم المتشابه يعرض قائمة اختيار",
              state == handlers.REG_PICK
              and msg3.replies[0][1] is not None)

        msg4 = FakeMessage("99999999")
        state = await handlers.handle_identity(
            FakeUpdate(msg4, FakeUser(779)), ctx2)
        check("كود مش موجود يرد برسالة واضحة",
              state == handlers.REG_ASK_IDENTITY
              and any("مش لاقيك" in r[0] for r in msg4.replies))

        u780 = FakeUser(780)
        await handlers.start(FakeUpdate(FakeMessage("/start"), u780), ctx2)
        msg5 = FakeMessage("3")
        state = await handlers.handle_identity(
            FakeUpdate(msg5, u780), ctx2)
        check("رقم سكشن مباشر يسجّل",
              state == -1 and db.get_user(780)["section"] == 3)

        msg6 = FakeMessage("/sections")
        await handlers.sections_cmd(FakeUpdate(msg6, user), ctx)
        check("أمر السكاشن يرجع سكشن الطالب المسجل",
              "سكشنك رقم 3" in msg6.replies[0][0])

        msg7 = FakeMessage("مين عملك؟")
        await handlers.handle_message(FakeUpdate(msg7, user), ctx)
        check("«مين عملك؟» يرد باسم المبرمج",
              any("تيفاا السوري" in r[0] for r in msg7.replies))

        u781 = FakeUser(781, "مصطفى", "mostafa")
        db.upsert_user(781, "mostafa", "مصطفى")
        db.link_student(781, "25180235",
                        "مصطفى عبدالرحمن صالح عبدالرحمن", 3)
        msg8 = FakeMessage("/start")
        state = await handlers.start(FakeUpdate(msg8, u781), ctx2)
        check("/start يحدّث الاسم القديم من الكشف المصحح",
              db.get_user(781)["student_name"]
              == "مصطفى عبدالرحمن صلاح عبدالرحمن"
              and any("مصطفى عبدالرحمن صلاح عبدالرحمن" in r[0]
                      for r in msg8.replies))
        db.close()


async def test_more_keyboard():
    print("== زر «المزيد» والرجوع ==")
    with tempfile.TemporaryDirectory() as td:
        db = DaliliDB(Path(td) / "more.db")
        db.upsert_user(888, "tester", "اختبار")
        db.link_student(888, "25180381", "احمد السيد احمد عبدالوهاب محمد", 3)
        ctx = FakeContext({"college": COLLEGE, "db": db})
        user = FakeUser(888)
        check("«المزيد ➕» و«⬅️ رجوع» في نصوص الأزرار",
              "المزيد ➕" in handlers.BUTTON_TEXTS
              and "⬅️ رجوع" in handlers.BUTTON_TEXTS)
        msg = FakeMessage("المزيد ➕")
        await handlers.handle_message(FakeUpdate(msg, user), ctx)
        check("«المزيد ➕» يفتح لوحة الأوامر الثانية",
              len(msg.replies) == 1
              and msg.replies[0][1] is keyboards.MORE_KEYBOARD)
        msg2 = FakeMessage("⬅️ رجوع")
        await handlers.handle_message(FakeUpdate(msg2, user), ctx)
        check("«⬅️ رجوع» يرجع للوحة الرئيسية",
              len(msg2.replies) == 1
              and msg2.replies[0][1] is keyboards.MAIN_KEYBOARD)
        msg3 = FakeMessage("سكاشني")
        await handlers.handle_message(FakeUpdate(msg3, user), ctx)
        check("زر «سكاشني» من اللوحة الثانية يعمل",
              len(msg3.replies) >= 1
              and "سكشنك رقم 3" in msg3.replies[0][0])


async def test_mycard_during_registration():
    print("== انحدار: زر «بطاقتي» أثناء التسجيل ==")
    with tempfile.TemporaryDirectory() as td:
        db = DaliliDB(Path(td) / "reg.db")
        ctx = FakeContext({"college": COLLEGE, "db": db})
        user = FakeUser(777, "أحمد", "ahmed")
        db.upsert_user(777, "ahmed", "أحمد")
        db.link_student(777, "25180381",
                        "احمد السيد احمد عبدالوهاب محمد", 3)

        class FakeConv:
            def __init__(self):
                self._conversations = {}

            def _get_key(self, update):
                return (update.effective_chat.id,
                        update.effective_user.id)

        fake_conv = FakeConv()
        ctx.application.bot_data["reg_conv"] = fake_conv
        fake_conv._conversations[(1, 777)] = handlers.REG_ASK_SECTION
        check("المستخدم داخل المحادثة حسب _in_conversation",
              handlers._in_conversation(
                  ctx, FakeUpdate(FakeMessage("بطاقتي"), user)))
        msg = FakeMessage("بطاقتي")
        await handlers.handle_message(FakeUpdate(msg, user), ctx)
        check("«بطاقتي» أثناء التسجيل ترجع البطاقة",
              len(msg.replies) >= 1 and "25180381" in msg.replies[0][0]
              and "بطاقتك" in msg.replies[0][0])
        msg2 = FakeMessage("عن الكلية")
        await handlers.handle_message(FakeUpdate(msg2, user), ctx)
        check("«عن الكلية» أثناء التسجيل ترجع النبذة",
              len(msg2.replies) >= 1
              and "كلية التربية النوعية" in msg2.replies[0][0]
              and "1990" in msg2.replies[0][0])
        u2 = FakeUser(778, "ضيف", "guest")
        db.upsert_user(778, "guest", "ضيف")
        fake_conv._conversations[(1, 778)] = handlers.REG_ASK_IDENTITY
        msg3 = FakeMessage("بطاقتي")
        await handlers.handle_message(FakeUpdate(msg3, u2), ctx)
        check("«بطاقتي» لغير المسجل أثناء التسجيل تطلب التسجيل",
              len(msg3.replies) >= 1 and "سجّل" in msg3.replies[0][0])
        state = await handlers.handle_section_number(
            FakeUpdate(FakeMessage("بطاقتي"), user), ctx)
        check("handle_section_number يرفض نص زر (END)",
              state == -1)
        import re as _re
        pat = handlers._BUTTONS_PATTERN
        check("نمط استثناء الأزرار يطابق كل أزرار اللوحة",
              all(_re.match(pat, b) for b in handlers.BUTTON_TEXTS))
        check("نمط الاستثناء لا يطابق «3» أو اسم طالب",
              not _re.match(pat, "3")
              and not _re.match(pat, "أحمد محمد"))
        db.close()


async def test_fixname():
    print("== أمر /fixname ==")
    with tempfile.TemporaryDirectory() as td:
        folder = Path(td) / "data"
        folder.mkdir()
        (folder / "students.json").write_text(json.dumps(
            [{"code": "25180235",
              "name": "مصطفى عبدالرحمن صالح عبدالرحمن", "level": 2}],
            ensure_ascii=False), encoding="utf-8")
        college = CollegeData(folder)
        db = DaliliDB(Path(td) / "fix.db")
        ctx = FakeContext({"college": college, "db": db})
        user = FakeUser(777, "مصطفى", "mostafa")
        db.upsert_user(777, "mostafa", "مصطفى")

        ctx.args = ["مصطفى", "عبدالرحمن", "صلاح", "عبدالرحمن"]
        msg0 = FakeMessage("/fixname مصطفى عبدالرحمن صلاح عبدالرحمن")
        await handlers.fixname_cmd(FakeUpdate(msg0, user), ctx)
        check("/fixname لغير المسجل يطلب التسجيل",
              len(msg0.replies) >= 1 and "مسجّل" in msg0.replies[0][0])

        db.link_student(777, "25180235",
                        "مصطفى عبدالرحمن صالح عبدالرحمن", 3)
        msg1 = FakeMessage("/fixname مصطفى عبدالرحمن صلاح عبدالرحمن")
        await handlers.fixname_cmd(FakeUpdate(msg1, user), ctx)
        check("/fixname يصحّح الاسم ويؤكد",
              len(msg1.replies) >= 1 and "تم تصحيح اسمك" in msg1.replies[0][0]
              and "صلاح" in msg1.replies[0][0])
        check("قاعدة البيانات تحدثت بالاسم الصحيح",
              db.get_user(777)["student_name"]
              == "مصطفى عبدالرحمن صلاح عبدالرحمن")
        saved = json.loads(
            (folder / "name_corrections.json").read_text(encoding="utf-8"))
        check("التصحيح حُفظ في name_corrections.json",
              saved.get("25180235")
              == "مصطفى عبدالرحمن صلاح عبدالرحمن")
        check("الكشف في الذاكرة تحدث بالاسم الصحيح",
              college.find_student_by_code("25180235")["name"]
              == "مصطفى عبدالرحمن صلاح عبدالرحمن")
        ctx.args = []
        msg2 = FakeMessage("/fixname")
        await handlers.fixname_cmd(FakeUpdate(msg2, user), ctx)
        check("/fixname بلا وسائط يشرح الاستخدام",
              len(msg2.replies) >= 1 and "الاستخدام" in msg2.replies[0][0])
        ctx.args = ["مصطفى"]
        msg3 = FakeMessage("/fixname مصطفى")
        await handlers.fixname_cmd(FakeUpdate(msg3, user), ctx)
        check("/fixname باسم من توكن واحد يرفض",
              len(msg3.replies) >= 1 and "مش واضح" in msg3.replies[0][0])
        db.close()


class FakeBot:

    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id=None, text=None, parse_mode=None):
        self.sent.append((chat_id, text))


class FakeDocument:
    def __init__(self, file_name):
        self.file_name = file_name


async def test_access_guard():
    print("== حارس الوصول: حظر + وضع صيانة ==")
    with tempfile.TemporaryDirectory() as td:
        db = DaliliDB(Path(td) / "guard.db")
        db.upsert_user(111, username="u1", first_name="مستخدم")
        ctx = FakeContext({"db": db, "college": COLLEGE})
        await handlers.access_guard(
            FakeUpdate(FakeMessage("مرحبا"), FakeUser(111)), ctx)
        check("مستخدم عادي يمر من الحارس", True, "")
        check("حظر مستخدم", db.set_banned(111, True))
        check("المحظور محظور فعلاً", db.is_banned(111))
        msg2 = FakeMessage("مرحبا")
        try:
            await handlers.access_guard(
                FakeUpdate(msg2, FakeUser(111)), ctx)
            stopped = False
        except handlers.ApplicationHandlerStop:
            stopped = True
        check("المحظور يُوقف قبل المعالجات", stopped, "")
        check("المحظور وصله رد الحظر",
              any("تم حظرك" in t for t, _ in msg2.replies),
              str(msg2.replies))
        q = FakeCallbackQuery("sec:pick:3")
        try:
            await handlers.access_guard(
                FakeUpdate(FakeMessage(), FakeUser(111),
                           callback_query=q), ctx)
            stopped = False
        except handlers.ApplicationHandlerStop:
            stopped = True
        check("المحظور مع زر إنلاين يُوقف", stopped, "")
        check("الزر رد بتنبيه الحظر",
              q.answered is not None and "تم حظرك" in (q.answered[0] or ""),
              str(q.answered))
        db.set_banned(111, False)
        check("رفع الحظر", not db.is_banned(111))
        old_file = handlers.MAINTENANCE_FILE
        maint_path = Path(td) / "maintenance.json"
        handlers.MAINTENANCE_FILE = maint_path
        try:
            maint_path.write_text(json.dumps(
                {"enabled": True, "message": "صيانة يا صاحبي"},
                ensure_ascii=False), encoding="utf-8")
            m = handlers._read_maintenance()
            check("قراءة حالة الصيانة",
                  m["enabled"] and m["message"] == "صيانة يا صاحبي", str(m))
            msg3 = FakeMessage("مرحبا")
            try:
                await handlers.access_guard(
                    FakeUpdate(msg3, FakeUser(111)), ctx)
                stopped = False
            except handlers.ApplicationHandlerStop:
                stopped = True
            check("الصيانة توقف المستخدم العادي", stopped, "")
            check("وصلته رسالة الصيانة",
                  any("صيانة يا صاحبي" in t for t, _ in msg3.replies),
                  str(msg3.replies))
            await handlers.access_guard(
                FakeUpdate(FakeMessage("/start"),
                           FakeUser(config.OWNER_ID)), ctx)
            check("المالك يتخطى وضع الصيانة", True, "")
        finally:
            handlers.MAINTENANCE_FILE = old_file


async def test_bot_settings():
    print("== إعدادات البوت من اللوحة: ترحيب + حد يومي ==")
    with tempfile.TemporaryDirectory() as td:
        settings_path = Path(td) / "settings.json"
        old_file = handlers.SETTINGS_FILE
        handlers.SETTINGS_FILE = settings_path
        old_limit = handlers.LIMITER.limit
        try:
            check("بلا ملف: إعدادات فارغة",
                  handlers._bot_settings() == {}, "")
            settings_path.write_text(json.dumps(
                {"welcome": "أهلاً بيك يا بطل!", "daily_limit": 5},
                ensure_ascii=False), encoding="utf-8")
            s = handlers._bot_settings()
            check("قراءة الترحيب والحد",
                  s.get("welcome") == "أهلاً بيك يا بطل!"
                  and s.get("daily_limit") == 5, str(s))
            handlers._refresh_limit()
            check("الحد اتحدث من الإعدادات",
                  handlers.LIMITER.limit == 5, str(handlers.LIMITER.limit))
            settings_path.write_text(
                json.dumps({"daily_limit": 0}, ensure_ascii=False),
                encoding="utf-8")
            handlers._refresh_limit()
            check("حد صفر يُتجاهل",
                  handlers.LIMITER.limit == 5, str(handlers.LIMITER.limit))
        finally:
            handlers.SETTINGS_FILE = old_file
            handlers.LIMITER.limit = old_limit


def test_bot_identity_file():
    print("== هوية البوت في ملف ==")
    with tempfile.TemporaryDirectory() as td:
        bot._write_bot_identity(Path(td), "dalely_bot", 9217368586)
        data = json.loads((Path(td) / "bot_identity.json").read_text(
            encoding="utf-8"))
        check("حفظ هوية البوت",
              data == {"username": "dalely_bot", "id": 9217368586}, str(data))


def test_rotate_credentials():
    print("== تدوير الاعتماد: تحديث .env مع نسخة احتياطية ==")
    script = Path(__file__).resolve().parents[2] / "panel_rotate.py"
    if not script.exists():
        print("تخطي: panel_rotate.py غير موجود في هذه النسخة")
        return
    with tempfile.TemporaryDirectory() as td:
        env = Path(td) / ".env"
        env.write_text("TELEGRAM_BOT_TOKEN=111:oldtokenvalue1234567890\n"
                       "GEMINI_API_KEY=AIzaOldKey1234567890\n"
                       "OTHER=keep\n", encoding="utf-8")
        key_file = Path(td) / "newkey.txt"
        key_file.write_text("AIzaNewKey12345678901234567890",
                            encoding="utf-8")
        run_env = dict(os.environ, DALILI_ENV_FILE=str(env),
                       DALILI_NO_RESTART="1")
        r = subprocess.run([sys.executable, str(script),
                            "--gemini-key-file", str(key_file)],
                           capture_output=True, text=True, env=run_env)
        check("تغيير مفتاح Gemini ينجح", r.returncode == 0, r.stderr)
        content = env.read_text()
        check("المفتاح الجديد في .env",
              "GEMINI_API_KEY=AIzaNewKey12345678901234567890" in content, "")
        check("باقي الأسطر محفوظة",
              "TELEGRAM_BOT_TOKEN=111:oldtokenvalue1234567890" in content
              and "OTHER=keep" in content, "")
        bak = env.with_suffix(".bak")
        check("نسخة احتياطية موجودة", bak.exists(), "")
        check("النسخة الاحتياطية فيها القديم",
              "AIzaOldKey1234567890" in bak.read_text(), "")
        bad = Path(td) / "bad.txt"
        bad.write_text("not-a-token", encoding="utf-8")
        before = env.read_text()
        r = subprocess.run([sys.executable, str(script),
                            "--bot-token-file", str(bad)],
                           capture_output=True, text=True, env=run_env)
        check("توكن غير صالح يُرفض", r.returncode != 0, r.stderr)
        check("الملف لم يتغير بعد الرفض", env.read_text() == before, "")


def test_custom_limits():
    print("== حد خاص لكل طالب (مشترك) ==")
    with tempfile.TemporaryDirectory() as td:
        db = DaliliDB(Path(td) / "cl.db")
        db.upsert_user(111, "tester", "اختبار")
        check("بلا حد خاص افتراضياً", db.get_custom_limit(111) is None)
        check("ضبط حد خاص", db.set_custom_limit(111, 5))
        check("قراءة الحد الخاص", db.get_custom_limit(111) == 5)
        check("بلا حدود = 0",
              db.set_custom_limit(111, 0)
              and db.get_custom_limit(111) == 0)
        check("إرجاع للحد العام",
              db.set_custom_limit(111, None)
              and db.get_custom_limit(111) is None)
        check("مستخدم غير مسجل: get=None",
              db.get_custom_limit(999) is None)
        check("مستخدم غير مسجل: set=False",
              not db.set_custom_limit(999, 5))
        lim = handlers.RateLimiter(20)
        check("حد 2 يسمح مرتين",
              lim.allowed(7, limit=2) and lim.allowed(7, limit=2)
              and not lim.allowed(7, limit=2))
        check("حد 0 يسمح دائماً",
              all(lim.allowed(8, limit=0) for _ in range(5)))
        check("بلا حد مخصص يستخدم العام",
              lim.allowed(9) and lim.used_today(9) == 1)


class _StatusMessage(FakeMessage):

    async def reply_text(self, text, reply_markup=None, parse_mode=None):
        self.replies.append((text, reply_markup))
        self.status = RecordingEditMessage()
        return self.status


async def test_subscriber_limit():
    print("== حد المشترك + رسالة الخطة المدفوعة ==")
    with tempfile.TemporaryDirectory() as td:
        db = DaliliDB(Path(td) / "sub.db")
        ctx = FakeContext({"college": COLLEGE, "db": db})
        user = FakeUser(888, "مشترك", "sub")
        db.upsert_user(888, "sub", "مشترك")
        db.link_student(888, "25180381",
                        "احمد السيد احمد عبدالوهاب محمد", 3)
        db.set_custom_limit(888, 1)
        old_limiter = handlers.LIMITER
        handlers.LIMITER = handlers.RateLimiter(20)
        old_ask = handlers.ask_gemini

        def fake_ask(q, ctx_text, history, college_mode):
            return "باريس هي عاصمة فرنسا."

        handlers.ask_gemini = fake_ask
        try:
            check("الحد الفعلي للمشترك = 1",
                  handlers._effective_limit(888, db) == 1)
            m = _StatusMessage("إيه عاصمة فرنسا؟")
            await handlers.handle_message(FakeUpdate(m, user), ctx)
            check("أول سؤال يمر ويجاوب",
                  m.status.edited == "باريس هي عاصمة فرنسا.",
                  str(m.status.edited))
            m2 = _StatusMessage("إيه عاصمة فرنسا؟")
            await handlers.handle_message(FakeUpdate(m2, user), ctx)
            text, markup = m2.replies[-1]
            check("السؤال الثاني يرجع رسالة الحد",
                  "الخطة المدفوعة" in text and "@pxxss" in text, text)
            check("رسالة الحد فيها زر تواصل مع المالك",
                  markup is not None
                  and markup.inline_keyboard[0][0].url
                  == "https://t.me/pxxss", str(markup))
            db.set_custom_limit(888, 0)
            check("بلا حدود: الحد الفعلي None",
                  handlers._effective_limit(888, db) is None)
            m3 = _StatusMessage("إيه عاصمة إيطاليا؟")
            await handlers.handle_message(FakeUpdate(m3, user), ctx)
            check("بلا حدود: السؤال يمر",
                  m3.status.edited == "باريس هي عاصمة فرنسا.")
        finally:
            handlers.LIMITER = old_limiter
            handlers.ask_gemini = old_ask


async def test_contact_and_memory():
    print("== أوامر التواصل والتاريخ + ذاكرة المحادثة ==")
    with tempfile.TemporaryDirectory() as td:
        db = DaliliDB(Path(td) / "mem2.db")
        ctx = FakeContext({"college": COLLEGE, "db": db})
        user = FakeUser(777, "أحمد", "ahmed")
        db.upsert_user(777, "ahmed", "أحمد")
        db.link_student(777, "25180381",
                        "احمد السيد احمد عبدالوهاب محمد", 3)

        msg = FakeMessage("/contact")
        await handlers.contact_cmd(FakeUpdate(msg, user), ctx)
        check("/contact يعرض تيليجرام وواتساب المطوّر",
              len(msg.replies) >= 1
              and "@pxxss" in msg.replies[0][0]
              and "01007753783" in msg.replies[0][0]
              and "https://t.me/pxxss" in msg.replies[0][0]
              and "https://wa.me/201007753783" in msg.replies[0][0])

        msg2 = FakeMessage("/history")
        await handlers.history_cmd(FakeUpdate(msg2, user), ctx)
        check("/history بلا سجل يرد رسالة ودودة",
              len(msg2.replies) >= 1
              and "لسه مفيش محادثة" in msg2.replies[0][0])

        m_in = FakeMessage("محاضرات بكره؟")
        m_in.date = datetime(2026, 12, 2, 20, 0, 0, tzinfo=timezone.utc)
        await handlers.log_incoming(FakeUpdate(m_in, user), ctx)
        m_doc = FakeMessage()
        m_doc.caption = None
        m_doc.document = FakeDocument("جدولي.pdf")
        await handlers.log_incoming(FakeUpdate(m_doc, user), ctx)
        m_voice = FakeMessage()
        m_voice.voice = object()
        await handlers.log_incoming(FakeUpdate(m_voice, user), ctx)
        stored = db.get_recent_messages(777, limit=20)
        check("log_incoming يسجّل النص والملف والفويس",
              len(stored) == 3
              and stored[0]["text"] == "محاضرات بكره؟"
              and stored[1]["text"] == "[ملف: جدولي.pdf]"
              and stored[2]["text"] == "[رسالة صوتية]")
        check("رسالة الطالب تُسجَّل بتاريخ إرسالها الفعلي",
              stored[0]["created_at"].startswith("2026-12-02T20:00:00"))

        db.add_message(777, "bot", "بكره الخميس عندك 7 محاضرات")
        msg3 = FakeMessage("/history")
        await handlers.history_cmd(FakeUpdate(msg3, user), ctx)
        hist = msg3.replies[0][0] if msg3.replies else ""
        check("/history يعرض آخر التبادلات بعلامات 👤/🤖",
              "👤" in hist and "🤖" in hist
              and "محاضرات بكره؟" in hist
              and "بكره الخميس" in hist
              and "22:00" in hist)
        check("/history يعرض السؤال قبل جواب البوت",
              hist.index("محاضرات بكره؟") < hist.index("بكره الخميس"))

        msg4 = FakeMessage()
        msg4.chat = FakeChat(777)
        from send_utils import send_long_to_chat
        await send_long(msg4, "أهلاً يا بطل!", db=db)
        check("send_long مع db يسجّل رد البوت",
              any(m["role"] == "bot" and m["text"] == "أهلاً يا بطل!"
                  for m in db.get_recent_messages(777, limit=20)))
        bot = FakeBot()
        await send_long_to_chat(bot, 777, "تذكير: محاضرتك بعد نص ساعة",
                                db=db)
        check("send_long_to_chat مع db يسجّل رد البوت",
              bot.sent == [(777, "تذكير: محاضرتك بعد نص ساعة")]
              and any(m["role"] == "bot"
                      and "تذكير: محاضرتك" in m["text"]
                      for m in db.get_recent_messages(777, limit=20)))
        db.close()


def test_format_utils():
    print("== محرك تنسيق Markdown الآمن (جولة 6) ==")
    check("escape_md يهرب * و_ و` و[",
          escape_md("مادة *مهمة* _جداً_ `كود` [رابط]")
          == "مادة \\*مهمة\\* \\_جداً\\_ \\`كود\\` \\[رابط]")
    check("escape_md يترك النص العربي العادي كما هو",
          escape_md("علم نفس النمو") == "علم نفس النمو")
    check("check_md_balanced يقبل نصاً متوازناً",
          check_md_balanced("📝 *الامتحانات القادمة*\n• *علم نفس النمو* — `10:00`"))
    check("check_md_balanced يرفض * وحيدة",
          not check_md_balanced("*نص غير مغلق"))
    check("check_md_balanced يرفض _ وحيدة خارج backticks",
          not check_md_balanced("نص _مائل غير مغلق"))
    check("check_md_balanced يتجاهل _ داخل backticks",
          check_md_balanced("`09:00 - 10:00` *مادة*"))
    check("check_md_balanced يرفض backtick وحيدة",
          not check_md_balanced("الوقت `09:00 مادة"))
    check("clock_emoji للساعة 11 صباحاً 🕚",
          clock_emoji("11:00 صباحاً") == "🕚")
    check("clock_emoji للساعة 9 صباحاً 🕘",
          clock_emoji("9:00 صباحاً") == "🕘")
    check("clock_emoji لوقت غير صالح يرجع 🕐",
          clock_emoji("؟؟؟") == "🕐")


def test_markdown_formatting():
    print("== تنسيق Markdown للردود (جولة 6) ==")
    exams = COLLEGE.upcoming_exams_text(date(2026, 12, 2))
    check("قائمة الامتحانات تبدأ بعنوان عريض",
          exams.startswith("📝 *الامتحانات القادمة*"))
    check("أقرب امتحان في كتلة مبرزة مع التفاصيل",
          "🔥 *أقرب امتحان:*" in exams
          and "*تطبيقات العروض التقديمية (خارجيين)*" in exams
          and "📅 السبت 2026-12-05 • 🕚 11:00 صباحاً • 📍 قاعة المكتب" in exams
          and "⏳ *باقي 3 أيام*" in exams)
    check("باقي الامتحانات نقاط مع العدّاد",
          "• *إنتاج ومعالجة الصور والرسومات الرقمية*" in exams
          and "📅 الأحد 2026-12-06 • 🕘 9:00 صباحاً • 📍 قاعة 101 • ⏳ باقي 4 أيام" in exams)
    check("تنسيق الامتحانات متوازن Markdown",
          check_md_balanced(exams), exams[:400])
    user = {"code": "25180381",
            "student_name": "احمد السيد احمد عبدالوهاب محمد",
            "section": 3}
    cairo = ZoneInfo("Africa/Cairo")
    plan = planner.day_plan(COLLEGE, user, date(2026, 12, 3),
                            now=datetime(2026, 12, 2, 8, 0, tzinfo=cairo))
    check("خطة اليوم بعنوان عريض واسم عريض",
          "📅 *خطة يوم الخميس — 2026-12-03 (بكره)*" in plan
          and "👤 *احمد السيد احمد عبدالوهاب محمد*" in plan)
    check("خطة اليوم بعناوين أقسام عريضة وسطور نقاط",
          "🎓 *محاضراتك (مجموعة 3):*" in plan
          and "• `9:00 - 10:00` *تصميم المواقف التعليمية* — قاعة 101 (م/م إسراء هشام)" in plan
          and "🧪 *سكاشن سكشن 3:*" in plan
          and "• `10:40 - 11:25` *التعليم/التدريس المصغر (تخصص)* — قاعة 205" in plan)
    check("تنسيق خطة اليوم متوازن Markdown",
          check_md_balanced(plan), plan[:500])
    card = planner.student_card(
        COLLEGE, user, today=date(2026, 12, 2),
        now=datetime(2026, 12, 2, 8, 0, tzinfo=cairo))
    check("بطاقة الطالب بحقول عريضة",
          "👤 *الاسم:* احمد السيد احمد عبدالوهاب محمد" in card
          and "🆔 *الكود:* `25180381`" in card
          and "🧪 *السكشن: 3*" in card
          and "🎓 *مجموعة المحاضرات: 3*" in card)
    check("تنسيق البطاقة متوازن Markdown",
          check_md_balanced(card), card[:400])
    week = planner.week_plan(COLLEGE, user)
    check("جدول الأسبوع بأيام عريضة ومواد عريضة",
          "📌 *السبت:*" in week and "• *علم نفس النمو:* 9:00" in week)
    check("تنسيق الأسبوع متوازن Markdown", check_md_balanced(week))
    secs = COLLEGE.sections_text(3)
    check("السكاشن بعنوان عريض وسطور منسقة",
          secs.startswith("🧪 *سكشنك رقم 3:*")
          and "• *التعليم/التدريس المصغر (تخصص):* يوم الخميس من `10:40 - 11:25`، المعمل: قاعة 205" in secs)
    check("تنسيق السكاشن متوازن Markdown", check_md_balanced(secs))
    check("سكشن يوم بلا سكاشن يرد رسالة ودودة",
          "مفيش سكشن ليك يوم السبت" in COLLEGE.sections_text(3, day="السبت"))
    info = COLLEGE.college_info_text()
    check("نبذة الكلية بعناوين عريضة",
          "*تاريخ الكلية:*" in info and "*الرؤية:*" in info
          and "*أقسام البكالوريوس:*" in info)
    check("تنسيق نبذة الكلية متوازن Markdown", check_md_balanced(info))
    check("بطاقة التواصل عريضة وبروابط Markdown",
          "*تواصل مع المطوّر*" in personality.CONTACT_TEXT
          and "[@pxxss](https://t.me/pxxss)" in personality.CONTACT_TEXT
          and "[01007753783](https://wa.me/201007753783)" in personality.CONTACT_TEXT)
    check("تنسيق بطاقة التواصل متوازن Markdown",
          check_md_balanced(personality.CONTACT_TEXT))


def test_smart_intents():
    print("== النوايا الذكية المباشرة (جولة 6) ==")
    lectures = COLLEGE.lecture_subjects()
    exams_subj = COLLEGE.exam_subjects()
    check("«محاضرة البرمجة امتى؟» تطابق البرمجة (2)",
          CollegeData.match_subject("محاضرة البرمجة امتى؟", lectures) == "البرمجة (2)")
    check("«التدريس المصغر» يطابق التعليم/التدريس المصغر (تخصص)",
          CollegeData.match_subject("محاضرة التدريس المصغر امتى؟", lectures)
          == "التعليم/التدريس المصغر (تخصص)")
    check("«علم النفس» (بأل التعريف) يطابق علم نفس النمو",
          CollegeData.match_subject("مين بيدرس علم النفس؟", lectures) == "علم نفس النمو")
    check("كلمة عامة وحدها («التعليم») لا تطابق مادة",
          CollegeData.match_subject("محاضرة التعليم امتى؟", lectures) is None)
    check("مادة غير موجودة («الكيمياء») لا تطابق",
          CollegeData.match_subject("محاضرة الكيمياء امتى؟", lectures) is None)
    check("«امتحان علم النفس» يطابق امتحان علم نفس النمو",
          CollegeData.match_subject("امتحان علم النفس امتى؟", exams_subj)
          == "علم نفس النمو")
    cairo = ZoneInfo("Africa/Cairo")
    lec, when = COLLEGE.next_lecture(
        "البرمجة (2)", group=3, today=date(2026, 12, 2),
        now=datetime(2026, 12, 2, 8, 0, tzinfo=cairo))
    check("أقرب محاضرة برمجة من الأربعاء = الخميس 2026-12-03، 12:00",
          lec is not None and when == date(2026, 12, 3)
          and lec["time"] == "12:00 - 13:00" and "معمل 1" in lec["room"],
          str((lec, when)))
    check("مدرّسو علم النفس من الجدول",
          "أ.م.د/ أمل السعيد" in COLLEGE.instructors_for_subject("علم نفس النمو"))
    check("مدرّسو البرمجة (2) لمجموعة 3",
          "أ/ محمد أحمد" in COLLEGE.instructors_for_subject("البرمجة (2)", group=3))
    ex = COLLEGE.exam_for_subject("علم نفس النمو")
    check("امتحان علم النفس: الاثنين 2026-12-07، قاعة 205",
          ex is not None and ex["date"] == "2026-12-07"
          and ex["room"] == "قاعة 205" and ex["time"] == "10:00 صباحاً")
    subj_exam = handlers._subject_exam_answer(
        COLLEGE, "علم نفس النمو", date(2026, 12, 2))
    check("إجابة «امتحان علم النفس امتى؟» فيها اليوم والوقت والقاعة والعدّاد",
          "📝 *امتحان علم نفس النمو:*" in subj_exam
          and "الاثنين 2026-12-07" in subj_exam
          and "🕙 10:00 صباحاً" in subj_exam
          and "📍 قاعة 205" in subj_exam
          and "⏳ *باقي 5 أيام*" in subj_exam)
    check("تنسيق إجابة امتحان المادة متوازن",
          check_md_balanced(subj_exam), subj_exam)
    lec_ans = handlers._lecture_answer(
        COLLEGE, "البرمجة (2)", 3, None, date(2026, 12, 2),
        datetime(2026, 12, 2, 8, 0, tzinfo=cairo))
    check("إجابة «محاضرة البرمجة امتى؟» فيها اليوم والوقت والقاعة والمدرّس",
          "🎓 *البرمجة (2)*" in lec_ans
          and "*الخميس 2026-12-03*" in lec_ans
          and "`12:00 - 13:00`" in lec_ans
          and "معمل 1" in lec_ans
          and "أ/ محمد أحمد" in lec_ans)
    check("تنسيق إجابة المحاضرة متوازن", check_md_balanced(lec_ans), lec_ans)
    day_lec = handlers._lecture_answer(
        COLLEGE, "البرمجة (2)", 3, date(2026, 12, 3), date(2026, 12, 2),
        datetime(2026, 12, 2, 8, 0, tzinfo=cairo))
    check("إجابة محاضرة مادة في يوم محدد",
          "الخميس 2026-12-03" in day_lec and "معمل 1" in day_lec)
    check("مادة بلا محاضرة في اليوم المطلوب تعتذر",
          "مفيش محاضرة" in handlers._lecture_answer(
              COLLEGE, "البرمجة (2)", 3, date(2026, 12, 7),
              date(2026, 12, 2),
              datetime(2026, 12, 2, 8, 0, tzinfo=cairo)))
    teacher = handlers._teacher_answer(COLLEGE, "علم نفس النمو", 3)
    check("إجابة «مين بيدرّس علم النفس؟» تذكر المدرّس",
          "👨‍🏫 *مدرّس مادة علم نفس النمو:*" in teacher
          and "أ.م.د/ أمل السعيد" in teacher)
    check("تنسيق إجابة المدرّس متوازن", check_md_balanced(teacher))
    yes = handlers._exam_day_answer(COLLEGE, date(2026, 12, 5), date(2026, 12, 4))
    check("«عندي امتحان بكره؟» (الجمعة→السبت) يجيب نعم مع التفاصيل",
          "✅ أيوه! عندك امتحان بكره:" in yes
          and "*تطبيقات العروض التقديمية (خارجيين)*" in yes
          and "🕚 11:00 صباحاً" in yes and "⏳ *بكره!*" in yes)
    check("تنسيق إجابة امتحان اليوم متوازن", check_md_balanced(yes), yes)
    no = handlers._exam_day_answer(COLLEGE, date(2026, 12, 4), date(2026, 12, 3))
    check("يوم بلا امتحان يجيب «لا» مع أقرب امتحان",
          "لا، مفيش امتحان عليك بكره" in no
          and "أقرب امتحان ليك:" in no)
    user = {"code": "25180381",
            "student_name": "احمد السيد احمد عبدالوهاب محمد",
            "section": 3}
    greet = handlers._greeting_reply(
        "morning", user, "أحمد", COLLEGE, date(2026, 12, 3),
        datetime(2026, 12, 3, 8, 0, tzinfo=cairo))
    check("التحية ترد باسم الطالب الأول",
          "صباح الخير يا احمد!" in greet)
    check("التحية فيها ملخص خطة الخميس (7 محاضرات + 1 سكشن)",
          "📅 *النهاردة (الخميس):* عندك 7 محاضرة و1 سكشن" in greet)
    check("تنسيق التحية متوازن", check_md_balanced(greet), greet)
    check("كشف التحية: «صباح الخير» تحية صباحية",
          handlers._detect_greeting("صباح الخير") == ("morning", ""))
    check("كشف التحية يفصل السؤال بعدها",
          handlers._detect_greeting("صباح الخير، بكره عندي ايه؟")
          == ("morning", "بكره عندي ايه"))
    check("كشف التحية لا يطابق سؤالاً عادياً",
          handlers._detect_greeting("بكره عندي ايه؟") is None)
    check("تحية غير المسجل تطلب التسجيل",
          "سجّل" in handlers._greeting_reply(
              "hi", None, "ضيف", COLLEGE, date(2026, 12, 3),
              datetime(2026, 12, 3, 8, 0, tzinfo=cairo)))


def test_general_chat_and_doctors():
    print("== الدردشة العامة + الدكاترة (جولة 7) ==")
    college_p = gemini_client.build_prompt("محاضرات النهاردة؟", "سياق تجريبي")
    check("برومبت الكلية يطلب الإجابة من البيانات فقط",
          "أجب من البيانات المرفقة فقط" in college_p
          and "سياق تجريبي" in college_p)
    general_p = gemini_client.build_prompt(
        "قولي نكتة", "", college_mode=False)
    check("برومبت الدردشة العامة بلا سياق كلية ولا قيد «من البيانات فقط»",
          "بيانات الكلية" not in general_p
          and "أجب من البيانات المرفقة فقط" not in general_p
          and "حرية كاملة" in general_p
          and "قولي نكتة" in general_p)
    general_h = gemini_client.build_prompt(
        "وإيه كمان؟", "", [{"role": "user", "text": "قولي نكتة"}],
        college_mode=False)
    check("برومبت الدردشة العامة يضم سجل المحادثة",
          "سجل المحادثة" in general_h and "قولي نكتة" in general_h)
    check("«قولي نكتة» سؤال عام",
          not COLLEGE.is_college_question("قولي نكتة"))
    check("«اشرحلي البرمجة بلغة بايثون» سؤال عام",
          not COLLEGE.is_college_question("اشرحلي البرمجة بلغة بايثون"))
    check("«ايه رأيك في الذكاء الاصطناعي؟» سؤال عام",
          not COLLEGE.is_college_question("ايه رأيك في الذكاء الاصطناعي؟"))
    check("«الحد اليومي كام؟» سؤال عام",
          not COLLEGE.is_college_question("الحد اليومي كام؟"))
    check("«فين أقرب مطعم؟» سؤال عام",
          not COLLEGE.is_college_question("فين أقرب مطعم؟"))
    check("«امتحان علم النفس امتى؟» سؤال كلية",
          COLLEGE.is_college_question("امتحان علم النفس امتى؟"))
    check("«مين عميد الكلية؟» سؤال كلية",
          COLLEGE.is_college_question("مين عميد الكلية؟"))
    check("«جدول يوم الأحد كامل» سؤال كلية",
          COLLEGE.is_college_question("جدول يوم الأحد كامل"))
    check("«دكتور أحمد الجندي بيدرس ايه؟» سؤال كلية",
          COLLEGE.is_college_question("دكتور أحمد الجندي بيدرس ايه؟"))
    secs = COLLEGE.sections_text(3)
    check("سطور السكاشن فيها الدكتور",
          "👨‍🏫" in secs and "م/م ياسمين عبد الرحمن" in secs)
    check("تنسيق السكاشن بالدكتور متوازن",
          check_md_balanced(secs), secs[:300])
    docs = COLLEGE.doctors_text()
    check("قائمة الدكاترة فيها كل المواد بدكاترتها",
          "علم نفس النمو" in docs and "أمل السعيد" in docs
          and "البرمجة (2)" in docs and "أحمد الجندي" in docs
          and "تطبيقات العروض التقديمية (خارجيين)" in docs)
    check("كل مادة تظهر مرة واحدة في قائمة الدكاترة",
          docs.count("• *علم نفس النمو*") == 1
          and docs.count("• *البرمجة (2)*") == 1)
    check("تنسيق قائمة الدكاترة متوازن", check_md_balanced(docs))
    check("قائمة الدكاترة أقل من 4096 حرف (رسالة واحدة)",
          len(docs) < 4096, f"got {len(docs)}")
    rows = COLLEGE.doctor_subjects("أ.م.د/ أحمد الجندي")
    check("مواد أحمد الجندي فيها امتحان الباوربوينت",
          any(r["subject"] == "تطبيقات العروض التقديمية (خارجيين)"
              and r["label"] == "امتحان" for r in rows))
    ans = handlers._doctor_subjects_answer(COLLEGE, "أ.م.د/ أحمد الجندي")
    check("إجابة «دكتور أحمد الجندي بيدرّس ايه؟» فيها المادة والتاريخ والقاعة",
          "تطبيقات العروض التقديمية (خارجيين)" in ans
          and "السبت 2026-12-05" in ans and "قاعة المكتب" in ans)
    check("تنسيق إجابة مواد الدكتور متوازن", check_md_balanced(ans))
    check("مطابقة اسم الدكتور من السؤال",
          COLLEGE.match_instructor("دكتور أحمد الجندي بيدرّس ايه؟")
          == "أ.م.د/ أحمد الجندي")
    check("مطابقة اسم دكتورة من السؤال",
          CollegeData.bare_name(
              COLLEGE.match_instructor("أمل السعيد بتدرّس ايه؟"))
          == "امل السعيد")
    check("خطأ إملائي في مادة يقترح المادة الصحيحة",
          CollegeData.suggest_closest("محاضرة البرمجهه امتى؟",
                                      COLLEGE.lecture_subjects())
          == "البرمجة (2)")
    check("خطأ إملائي في امتحان يقترح الامتحان الصحيح",
          CollegeData.suggest_closest("امتحان علم النفسو امتى؟",
                                      COLLEGE.exam_subjects())
          == "علم نفس النمو")
    check("مادة غير موجودة لا تقترح شيئاً",
          CollegeData.suggest_closest("محاضرة الكيمياء امتى؟",
                                      COLLEGE.lecture_subjects()) is None)
    check("كلمة عامة وحدها لا تقترح شيئاً",
          CollegeData.suggest_closest("محاضرة التعليم امتى؟",
                                      COLLEGE.lecture_subjects()) is None)
    check("اسم دكتور ناقص يقترح الدكتور",
          CollegeData.suggest_closest("دكتور امل بيدرس ايه",
                                      COLLEGE.all_instructors())
          == "أ.م.د/ أمل السعيد")
    check("العميد في بيانات الكلية",
          COLLEGE.college_info.get("leadership", {}).get("dean")
          == "أ.د/ هاني شحته إبراهيم")
    lead = COLLEGE.leadership_text()
    check("نص القيادات فيه العميد والوكلاء الثلاثة",
          "هاني شحته" in lead and "غادة شاكر" in lead
          and "هاني شفيق رمزي" in lead and "ياسر عبد الرحمن" in lead)
    check("تنسيق نص القيادات متوازن", check_md_balanced(lead))
    check("نبذة الكلية فيها قسم القيادات",
          "قيادات الكلية" in COLLEGE.college_info_text()
          and "هاني شحته" in COLLEGE.college_info_text())
    ctx = COLLEGE.relevant_context("مين بيدرّس علم النفس؟")
    check("سياق Gemini يضم فهرس الدكاترة عند السؤال عن دكتور",
          "فهرس دكاترة المواد" in ctx and "أمل السعيد" in ctx)
    check("الترحيب يذكر الدردشة العامة بوضوح",
          ("مش بس الكلية" in personality.WELCOME
           or "أي موضوع تاني" in personality.WELCOME)
          and "دكاترة المواد" in personality.WELCOME)
    check("الترحيب بعنوان عريض",
          "👋 *أهلاً بيك يا بطل! أنا «دليلي»*" in personality.WELCOME)
    check("تنسيق الترحيب متوازن", check_md_balanced(personality.WELCOME))
    check("المساعدة فيها /doctors والدردشة العامة",
          "/doctors" in personality.HELP
          and "دردشة عامة" in personality.HELP)
    check("الـ system prompt فيه النمطان (كلية + دردشة حرة)",
          "أسئلة الكلية الحقائقية" in personality.SYSTEM_PROMPT
          and "دردشة أخرى" in personality.SYSTEM_PROMPT
          and "حرية كاملة" in personality.SYSTEM_PROMPT)


def test_exams_corrected_12():
    print("== تصحيح الامتحانات الـ12 (جولة 8) ===")
    exams = COLLEGE.exams
    check("عدد الامتحانات 12 (كانت 7)",
          len(exams) == 12, f"got {len(exams)}")
    by_date = {}
    for e in exams:
        by_date.setdefault(e["date"], []).append(e)
    for e in exams:
        d = date.fromisoformat(e["date"])
        check(f"امتحان {e['subject']} في {e['date']} يوافق "
              f"{WEEKDAY_AR[d.weekday()]}",
              WEEKDAY_AR[d.weekday()] == e["day"])
    e5 = by_date["2026-12-05"][0]
    check("5 ديسمبر: (خارجيين) + قاعة المكتب + رانيا طه",
          e5["subject"] == "تطبيقات العروض التقديمية (خارجيين)"
          and e5["room"] == "قاعة المكتب"
          and "رانيا طه" in e5["instructor"]
          and e5["time"] == "11:00 صباحاً")
    e6 = by_date["2026-12-06"][0]
    check("6 ديسمبر: أحمد الشحات مدرّس ثانٍ",
          "أحمد الشحات" in e6["instructor"])
    e7 = by_date["2026-12-07"][0]
    check("7 ديسمبر: ليلى البنداري مدرّسة ثانية",
          "ليلى البنداري" in e7["instructor"])
    e8 = by_date["2026-12-08"][0]
    check("8 ديسمبر: إنتاج برامج الفيديو 9:00 / شحاتة عبد الحميد / مدرج 2+3",
          e8["subject"] == "إنتاج برامج الفيديو"
          and e8["time"] == "9:00 صباحاً"
          and "شحاتة عبد الحميد" in e8["instructor"]
          and "شاهندة محمد" in e8["instructor"]
          and e8["room"] == "مدرج 2 + مدرج 3")
    d9 = by_date["2026-12-09"]
    check("9 ديسمبر: امتحانان فقط",
          len(d9) == 2, f"got {len(d9)}")
    prog = [e for e in d9 if e["subject"] == "البرمجة (2)"][0]
    check("9 ديسمبر: البرمجة (2) الساعة 1 ظهراً / إيهاب سعد + محمد أحمد",
          prog["time"] == "1:00 ظهراً"
          and "إيهاب سعد" in prog["instructor"]
          and "محمد أحمد" in prog["instructor"]
          and prog["room"] == "مدرج 2 + مدرج 3")
    maint = [e for e in d9 if "صيانة" in e["subject"]][0]
    check("9 ديسمبر: صيانة الحاسب الآلي (خارجيين) 12 ظهراً / قاعة المكتب",
          maint["time"] == "12:00 ظهراً"
          and maint["room"] == "قاعة المكتب")
    e10 = by_date["2026-12-10"][0]
    check("10 ديسمبر: تدريس مصغر 9:00 / أسماء مختار + ياسمين عبد الرحمن",
          e10["subject"] == "تدريس مصغر"
          and e10["time"] == "9:00 صباحاً"
          and "أسماء مختار" in e10["instructor"]
          and "ياسمين عبد الرحمن" in e10["instructor"]
          and e10["room"] == "مدرج 2 + مدرج 3")
    d12 = by_date["2026-12-12"]
    check("12 ديسمبر: امتحانان (حاسب آلي نوافذ + شبكات خارجيين)",
          len(d12) == 2
          and any(e["subject"] == "حاسب آلي (نوافذ)"
                  and e["time"] == "1:00 ظهراً" for e in d12)
          and any("شبكات" in e["subject"]
                  and e["time"] == "12:00 ظهراً"
                  and e["room"] == "قاعة المكتب" for e in d12))
    e13 = by_date["2026-12-13"][0]
    check("13 ديسمبر: تصميم المواقف التعليمية 10:00 / نبيل السيد",
          e13["subject"] == "تصميم المواقف التعليمية"
          and e13["time"] == "10:00 صباحاً"
          and "نبيل السيد" in e13["instructor"]
          and "إسراء هشام" in e13["instructor"])
    e14 = by_date["2026-12-14"][0]
    check("14 ديسمبر: تصميم المواقع الإلكترونية 1 ظهراً / هاني أبو الفتوح",
          e14["subject"] == "تصميم المواقع الإلكترونية"
          and e14["time"] == "1:00 ظهراً"
          and "هاني أبو الفتوح" in e14["instructor"]
          and "أسماء حمدي" in e14["instructor"])
    e15 = by_date["2026-12-15"][0]
    check("15 ديسمبر: التربية العملية 9:00 / لجنة الممتحنين / مدرج 2",
          e15["subject"] == "التربية العملية"
          and e15["time"] == "9:00 صباحاً"
          and e15["room"] == "مدرج 2")
    check("_start_minutes يفهم 12 ساعة: 12 ظهراً=720 و1 ظهراً=780",
          _start_minutes("12:00 ظهراً") == 720
          and _start_minutes("1:00 ظهراً") == 780
          and _start_minutes("11:00 صباحاً") == 660
          and _start_minutes("9:00 - 10:00") == 540)
    text9 = COLLEGE.upcoming_exams_text(date(2026, 12, 8))
    check("قائمة الامتحانات ترتب 12 ظهراً قبل 1 ظهراً في 9 ديسمبر",
          text9.index("صيانة الحاسب الآلي") < text9.index("البرمجة (2)"))
    check("قائمة الامتحانات ترتب 12 ظهراً قبل 1 ظهراً في 12 ديسمبر",
          text9.index("شبكات الحاسب الآلي") < text9.index("حاسب آلي (نوافذ)"))
    check("أقرب امتحان من 8 ديسمبر هو إنتاج برامج الفيديو 9:00",
          COLLEGE.next_exam(date(2026, 12, 8))[0]["subject"]
          == "إنتاج برامج الفيديو")
    check("أقرب امتحان من 9 ديسمبر هو صيانة 12 ظهراً (قبل البرمجة 1 ظهراً)",
          COLLEGE.next_exam(date(2026, 12, 9))[0]["subject"]
          == "صيانة الحاسب الآلي (خارجيين)")
    check("كل امتحان له التاريخ والوقت والقاعة والدكتور",
          all(e.get("date") and e.get("time") and e.get("room")
              and e.get("instructor") for e in exams))
    check("كل محاضرة/سكشن لها instructor غير فارغ",
          all(x.get("instructor") for x in COLLEGE.schedules)
          and all(x.get("instructor") for x in COLLEGE.sections))
    expected_exam_only = {"التربية العملية",
                          "صيانة الحاسب الآلي (خارجيين)",
                          "شبكات الحاسب الآلي (خارجيين)",
                          "تطبيقات العروض التقديمية (خارجيين)"}
    missing = []
    for subj in COLLEGE.exam_subjects():
        if subj in expected_exam_only:
            continue
        if not CollegeData.match_subject(subj,
                                         COLLEGE.lecture_subjects()
                                         + COLLEGE.section_subjects()):
            missing.append(subj)
    check("كل مادة امتحان موجودة في المحاضرات/السكاشن (عدا المتوقع)",
          not missing, f"missing: {missing}")
    seen_slots = {}
    conflict = None
    for lec in COLLEGE.schedules:
        key = (lec.get("day"), lec.get("time"),
               lecture_group(lec))
        if key in seen_slots and seen_slots[key] != lec.get("subject"):
            conflict = (key, seen_slots[key], lec.get("subject"))
        seen_slots[key] = lec.get("subject")
    check("لا تعارض (نفس اليوم+الوقت+المجموعة لمادتين)",
          conflict is None, str(conflict))
    check("السكاشن موحدة مع المحاضرات (لا «البرمجة 2» ولا «التدريس المصغر» بلا تخصص)",
          "البرمجة 2" not in COLLEGE.section_subjects()
          and "التعليم/التدريس المصغر" not in COLLEGE.section_subjects()
          and "البرمجة (2)" in COLLEGE.section_subjects()
          and "التعليم/التدريس المصغر (تخصص)"
          in COLLEGE.section_subjects())
    check("كل مواد السكاشن موجودة في المحاضرات",
          set(COLLEGE.section_subjects())
          <= set(COLLEGE.lecture_subjects()))
    docs = COLLEGE.doctors_text()
    check("/doctors فيه مدرّسا امتحان البرمجة الاثنين",
          "إيهاب سعد" in docs and "محمد أحمد" in docs)
    check("/doctors: «البرمجة (2)» سطر واحد فقط",
          docs.count("• *البرمجة (2)*") == 1)
    check("تنسيق قائمة الدكاترة المحدثة متوازن",
          check_md_balanced(docs))
    check("المصنف: «برمجه 2» سؤال كلية",
          COLLEGE.is_college_question("برمجه 2"))
    check("المصنف: «عايز اعرف برمجه 2» سؤال كلية",
          COLLEGE.is_college_question("عايز اعرف برمجه 2"))
    check("المصنف: «علم النفس» وحده سؤال كلية",
          COLLEGE.is_college_question("علم النفس"))
    check("المصنف: «البرمجة بلغة بايثون» ما زال سؤالاً عاماً",
          not COLLEGE.is_college_question("اشرحلي البرمجة بلغة بايثون"))
    check("المصنف: «التعليم» وحدها لا تكفي",
          not COLLEGE.is_college_question("التعليم"))
    check("المصنف: «فين أقرب مطعم؟» ما زال عاماً",
          not COLLEGE.is_college_question("فين أقرب مطعم؟"))
    check("المصنف: «تاريخ» وحده لا يكفي (قد يقصد تاريخ اليوم)",
          not COLLEGE.is_college_question("تاريخ"))
    check("«برمجه 2» ذكر مادة وحده",
          CollegeData.bare_subject_mention("برمجه 2",
                                           COLLEGE.all_subject_names())
          == "البرمجة (2)")
    check("«عايز اعرف برمجه 2» ذكر مادة وحده",
          CollegeData.bare_subject_mention("عايز اعرف برمجه 2",
                                           COLLEGE.all_subject_names())
          == "البرمجة (2)")
    check("«عايز أتعلم برمجة» ليس ذكر مادة وحده (دردشة عامة)",
          CollegeData.bare_subject_mention("عايز أتعلم برمجة",
                                           COLLEGE.all_subject_names())
          is None)
    summ = COLLEGE.subject_summary("البرمجة (2)", today=date(2026, 12, 3))
    check("ملخص «البرمجة (2)» فيه دكاترتها ومحاضراتها وسكاشنها وامتحانها",
          "📚 *البرمجة (2)*" in summ
          and "إيهاب سعد" in summ and "محمد أحمد" in summ
          and "الخميس" in summ and "معمل 1" in summ
          and "الأربعاء 2026-12-09" in summ
          and "1:00 ظهراً" in summ and "مدرج 2 + مدرج 3" in summ
          and "باقي 6 أيام" in summ)
    check("ملخص المادة متوازن Markdown", check_md_balanced(summ), summ[:300])
    summ_reg = COLLEGE.subject_summary("البرمجة (2)", group=3, section=3,
                                       today=date(2026, 12, 3))
    check("ملخص المادة للمسجل يصفّي حسب مجموعته وسكشنه",
          "12:00 - 13:00" in summ_reg and "سكشن 3" in summ_reg)
    noex = handlers._subject_exam_answer(COLLEGE, "تاريخ التربية ونظام "
                                         "التعليم في مصر", date(2026, 12, 3))
    check("مادة بلا امتحان ترد بوضوح «ملهاش امتحان عملي»",
          "ملهاش امتحان عملي في جدول الامتحانات" in noex
          and "الامتحانات القادمة" not in noex)
    ex = COLLEGE.exam_for_lecture_subject("التعليم/التدريس المصغر (تخصص)")
    check("امتحان «التدريس المصغر (تخصص)» هو تدريس مصغر 10 ديسمبر",
          ex is not None and ex["date"] == "2026-12-10")


def test_logging_setup():
    print("== التيرمنال النظيفة: إعداد السجلات (جولة 6) ==")
    import logging
    bot.setup_logging()
    check("مستوى الجذر WARNING (لا INFO من المكتبات)",
          logging.getLogger().level == logging.WARNING)
    for name in ("httpx", "httpcore", "apscheduler", "telegram",
                 "google_genai", "google_genai.models"):
        check(f"مسجّل {name} على WARNING",
              logging.getLogger(name).level == logging.WARNING)
    check("مسجّل dalili على INFO (رسائل مختصرة فقط)",
          logging.getLogger("dalili").level == logging.INFO)


async def test_safe_edit_reply():
    print("== الرجوع الآمن عند تعديل/رد Markdown (جولة 6) ==")
    msg = RecordingEditMessage()
    await edit_text_safe(msg, "*نص عريض*")
    check("edit_text_safe يرسل Markdown بنجاح",
          msg.edited == "*نص عريض*" and msg.parse_mode == "Markdown")
    msg2 = StrictEditMessage()
    await edit_text_safe(msg2, "**نص عريض** test")
    check("خطأ Markdown في edit يعيد الإرسال كنص عادي",
          msg2.edited == "**نص عريض** test" and msg2.parse_mode is None)
    q = StrictCallbackQuery("file:summarize")
    await edit_text_safe(q, "**ملخص**")
    check("edit_text_safe يعمل مع CallbackQuery ويرجع للنص العادي",
          q.edited is not None and q.edited[0] == "**ملخص**")
    strict = StrictMarkdownMessage()
    await reply_text_safe(strict, "**رد عريض**")
    check("خطأ Markdown في الرد يعيد الإرسال كنص عادي",
          len(strict.replies) == 1 and strict.replies[0][0] == "**رد عريض**")
    plain = FakeMessage()
    await reply_text_safe(plain, "*رد عريض*")
    check("reply_text_safe يرسل Markdown بنجاح",
          len(plain.replies) == 1 and plain.replies[0][0] == "*رد عريض*")


async def test_smart_intents_handlers():
    print("== النوايا الذكية عبر handle_message (جولة 6) ==")
    real_datetime = handlers.datetime

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 2, 8, 0,
                            tzinfo=ZoneInfo("Africa/Cairo"))

    handlers.datetime = FixedDatetime
    try:
        await _test_smart_intents_handlers_inner()
    finally:
        handlers.datetime = real_datetime


async def _test_smart_intents_handlers_inner():
    with tempfile.TemporaryDirectory() as td:
        db = DaliliDB(Path(td) / "smart.db")
        ctx = FakeContext({"college": COLLEGE, "db": db})
        user = FakeUser(777, "أحمد", "ahmed")
        db.upsert_user(777, "ahmed", "أحمد")
        db.link_student(777, "25180381",
                        "احمد السيد احمد عبدالوهاب محمد", 3)
        guest = FakeUser(779, "ضيف", "guest")
        db.upsert_user(779, "guest", "ضيف")

        async def ask(u, text):
            m = FakeMessage(text)
            await handlers.handle_message(FakeUpdate(m, u), ctx)
            return m

        before = handlers.LIMITER.used_today(777)

        m = await ask(user, "صباح الخير")
        check("«صباح الخير» يرد بتحية باسم الطالب وملخص اليوم",
              len(m.replies) >= 1 and "صباح الخير يا احمد" in m.replies[0][0]
              and "النهاردة" in m.replies[0][0])
        m = await ask(user, "سكشني يوم الخميس؟")
        check("«سكشني يوم الخميس؟» يرجع سكشن الخميس فقط",
              len(m.replies) >= 1
              and "التعليم/التدريس المصغر" in m.replies[0][0]
              and "10:40 - 11:25" in m.replies[0][0])
        m = await ask(user, "عندي سكشن يوم السبت؟")
        check("«عندي سكشن يوم السبت؟» يرد مفيش سكشن",
              len(m.replies) >= 1 and "مفيش سكشن ليك يوم السبت" in m.replies[0][0])
        m = await ask(guest, "عندي سكشن بكره؟")
        check("سكشن يوم لغير المسجل يطلب التسجيل",
              len(m.replies) >= 1 and "سجّل" in m.replies[0][0])
        m = await ask(user, "محاضرة البرمجة امتى؟")
        check("«محاضرة البرمجة امتى؟» يرجع اليوم والوقت والقاعة والمدرّس",
              len(m.replies) >= 1 and "البرمجة (2)" in m.replies[0][0]
              and "معمل 1" in m.replies[0][0]
              and "أ/ محمد أحمد" in m.replies[0][0])
        m = await ask(user, "البرمجة فين؟")
        check("«البرمجة فين؟» يرجع مكان المحاضرة",
              len(m.replies) >= 1 and "البرمجة (2)" in m.replies[0][0]
              and "معمل 1" in m.replies[0][0])
        m = await ask(user, "مين بيدرّس علم النفس؟")
        check("«مين بيدرّس علم النفس؟» يرجع المدرّس",
              len(m.replies) >= 1
              and "أ.م.د/ أمل السعيد" in m.replies[0][0])
        m = await ask(user, "امتحان علم النفس امتى؟")
        check("«امتحان علم النفس امتى؟» يرجع امتحان المادة فقط",
              len(m.replies) >= 1
              and "علم نفس النمو" in m.replies[0][0]
              and "2026-12-07" in m.replies[0][0]
              and "قاعة 205" in m.replies[0][0]
              and "تطبيقات العروض" not in m.replies[0][0])
        check("النوايا المباشرة لا تستهلك الحد اليومي",
              handlers.LIMITER.used_today(777) == before,
              f"used {handlers.LIMITER.used_today(777)} vs {before}")
        db.close()


async def test_new_intents_handlers():
    print("== النوايا الجديدة عبر handle_message (جولة 7) ==")
    with tempfile.TemporaryDirectory() as td:
        db = DaliliDB(Path(td) / "new.db")
        ctx = FakeContext({"college": COLLEGE, "db": db})
        user = FakeUser(777, "أحمد", "ahmed")
        db.upsert_user(777, "ahmed", "أحمد")
        db.link_student(777, "25180381",
                        "احمد السيد احمد عبدالوهاب محمد", 3)

        async def ask(u, text):
            m = FakeMessage(text)
            await handlers.handle_message(FakeUpdate(m, u), ctx)
            return m

        before = handlers.LIMITER.used_today(777)

        m = await ask(user, "دكاترة المواد")
        check("زر «دكاترة المواد» يرجع قائمة الدكاترة",
              len(m.replies) >= 1 and "دكاترة المواد" in m.replies[0][0]
              and "أمل السعيد" in m.replies[0][0])
        m = await ask(user, "دكتور أحمد الجندي بيدرّس ايه؟")
        check("«دكتور أحمد الجندي بيدرّس ايه؟» يرجع مواده",
              len(m.replies) >= 1
              and "تطبيقات العروض التقديمية (خارجيين)" in m.replies[0][0]
              and "السبت 2026-12-05" in m.replies[0][0])
        m = await ask(user, "أمل السعيد بتدرّس ايه؟")
        check("«أمل السعيد بتدرّس ايه؟» يرجع موادها",
              len(m.replies) >= 1 and "علم نفس النمو" in m.replies[0][0])
        m = await ask(user, "مين عميد الكلية؟")
        check("«مين عميد الكلية؟» يرجع العميد",
              len(m.replies) >= 1 and "هاني شحته" in m.replies[0][0])
        m = await ask(user, "مين وكيل الكلية؟")
        check("«مين وكيل الكلية؟» يرجع الوكلاء",
              len(m.replies) >= 1 and "غادة شاكر" in m.replies[0][0]
              and "ياسر عبد الرحمن" in m.replies[0][0])
        m = await ask(user, "محاضرة البرمجهه امتى؟")
        check("خطأ إملائي في المادة يقترح «قصدك…؟»",
              len(m.replies) >= 1 and "قصدك" in m.replies[0][0]
              and "البرمجة (2)" in m.replies[0][0])
        m = await ask(user, "جدول يوم الأحد كامل")
        check("«جدول يوم الأحد كامل» يرجع خطة الأحد",
              len(m.replies) >= 1
              and "خطة يوم الأحد" in m.replies[0][0])
        check("النوايا الجديدة لا تستهلك الحد اليومي",
              handlers.LIMITER.used_today(777) == before)
        db.close()


async def test_round8_handlers():
    print("== برمجة 2 وملخص المادة عبر handle_message (جولة 8) ==")
    with tempfile.TemporaryDirectory() as td:
        db = DaliliDB(Path(td) / "r8.db")
        ctx = FakeContext({"college": COLLEGE, "db": db})
        user = FakeUser(777, "أحمد", "ahmed")
        db.upsert_user(777, "ahmed", "أحمد")
        db.link_student(777, "25180381",
                        "احمد السيد احمد عبدالوهاب محمد", 3)

        async def ask(u, text):
            m = FakeMessage(text)
            await handlers.handle_message(FakeUpdate(m, u), ctx)
            return m

        before = handlers.LIMITER.used_today(777)

        m = await ask(user, "برمجه 2")
        check("«برمجه 2» وحدها ترجع ملخص المادة",
              len(m.replies) >= 1
              and "📚 *البرمجة (2)*" in m.replies[0][0]
              and "الأربعاء 2026-12-09" in m.replies[0][0]
              and "1:00 ظهراً" in m.replies[0][0])
        m = await ask(user, "عايز اعرف برمجه 2")
        check("«عايز اعرف برمجه 2» ترجع ملخص المادة",
              len(m.replies) >= 1
              and "📚 *البرمجة (2)*" in m.replies[0][0])
        m = await ask(user, "امتحان برمجه 2 امتى؟")
        check("«امتحان برمجه 2 امتى؟» يرجع امتحان 9 ديسمبر 1 ظهراً",
              len(m.replies) >= 1
              and "الأربعاء 2026-12-09" in m.replies[0][0]
              and "1:00 ظهراً" in m.replies[0][0]
              and "مدرج 2 + مدرج 3" in m.replies[0][0])
        m = await ask(user, "امتحان تاريخ التربية امتى؟")
        check("«امتحان تاريخ التربية امتى؟» يرد «ملهاش امتحان عملي»",
              len(m.replies) >= 1
              and "ملهاش امتحان عملي في جدول الامتحانات" in m.replies[0][0]
              and "الامتحانات القادمة" not in m.replies[0][0])
        m = await ask(user, "امتحان تصميم المواقع امتى؟")
        check("«امتحان تصميم المواقع امتى؟» يرجع 14 ديسمبر 1 ظهراً",
              len(m.replies) >= 1
              and "الاثنين 2026-12-14" in m.replies[0][0]
              and "1:00 ظهراً" in m.replies[0][0])
        yes = handlers._exam_day_answer(COLLEGE, date(2026, 12, 8),
                                        date(2026, 12, 7))
        check("امتحان 8 ديسمبر هو إنتاج برامج الفيديو 9:00",
              "إنتاج برامج الفيديو" in yes
              and "9:00 صباحاً" in yes
              and "شحاتة عبد الحميد" in yes)
        check("نوايا الجولة 8 لا تستهلك الحد اليومي",
              handlers.LIMITER.used_today(777) == before)
        db.close()


async def test_morning_exam_warning():
    print("== تنبيه امتحان بكره في الخطة الصباحية (جولة 6) ==")
    with tempfile.TemporaryDirectory() as td:
        db = DaliliDB(Path(td) / "morning.db")
        db.upsert_user(777, "ahmed", "أحمد")
        db.link_student(777, "25180381",
                        "احمد السيد احمد عبدالوهاب محمد", 3)
        db.set_lecture_reminder(777, True)
        bot_fake = FakeBot()
        ctx = FakeContext({"college": COLLEGE, "db": db})
        ctx.bot = bot_fake
        ctx.application.job_queue = FakeJobQueue()

        real_datetime = handlers.datetime

        class FixedDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime(2026, 12, 4, 5, 30,
                                tzinfo=ZoneInfo("Africa/Cairo"))

        handlers.datetime = FixedDatetime
        try:
            await handlers.daily_lecture_planner(ctx)
        finally:
            handlers.datetime = real_datetime
        sent = [t for _, t in bot_fake.sent]
        check("الخطة الصباحية تُرسل للمستخدم",
              len(sent) >= 1 and "صباح الخير" in sent[0])
        check("الخطة الصباحية فيها تنبيه امتحان بكره",
              len(sent) >= 1
              and "⚠️ *تنبيه: بكره عندك امتحان!*" in sent[0]
              and "تطبيقات العروض التقديمية (خارجيين)" in sent[0]
              and "🕚 11:00 صباحاً" in sent[0]
              and "⏳ *بكره!*" in sent[0])
        db.close()


class _FakePollingApp:

    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = 0

    def run_polling(self):
        self.calls += 1
        if not self.outcomes:
            return
        outcome = self.outcomes.pop(0)
        if outcome is None:
            return
        raise outcome


def test_polling_retry_loop():
    print("== حلقة إعادة محاولة الاستطلاع (ثبات 2026-12-04) ==")
    sleeps = []

    def fake_sleep(seconds):
        sleeps.append(seconds)

    app = _FakePollingApp([
        NetworkError("boom"),
        httpx.RemoteProtocolError("Server disconnected"),
        None,
    ])
    bot.run_polling_with_retry(app, sleep=fake_sleep)
    check("الاستطلاع ينجو من NetworkError ثم RemoteProtocolError",
          app.calls == 3)
    check("التأخير المتزايد 5 ثم 10 ثوانٍ", sleeps == [5, 10])

    sleeps.clear()
    app2 = _FakePollingApp([None])
    bot.run_polling_with_retry(app2, sleep=fake_sleep)
    check("رجوع run_polling الطبيعي ينهي الحلقة فوراً",
          app2.calls == 1 and sleeps == [])

    for stop_exc in (KeyboardInterrupt(), SystemExit(0)):
        app3 = _FakePollingApp([stop_exc])
        try:
            bot.run_polling_with_retry(app3, sleep=fake_sleep)
            raised = None
        except BaseException as exc:
            raised = exc
        check(f"إيقاف نظيف {type(stop_exc).__name__} يخرج من الحلقة",
              isinstance(raised, type(stop_exc)) and app3.calls == 1)

    sleeps.clear()
    app4 = _FakePollingApp([RuntimeError("weird"), None])
    bot.run_polling_with_retry(app4, sleep=fake_sleep)
    check("خطأ غير متوقع خارج الاستطلاع يُعاد محاولته ولا يقتل البروسيس",
          app4.calls == 2 and sleeps == [5])

    sleeps.clear()
    app5 = _FakePollingApp([InvalidToken("bad token")])
    try:
        bot.run_polling_with_retry(app5, sleep=fake_sleep)
        raised5 = None
    except SystemExit as exc:
        raised5 = exc
    check("InvalidToken يخرج فوراً بكود 2 بلا إعادة محاولة",
          isinstance(raised5, SystemExit) and raised5.code == 2
          and app5.calls == 1 and sleeps == [])


class _FakeGenAIResponse:
    def __init__(self, text):
        self.text = text


class _FakeGenAIModels:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = 0

    def generate_content(self, **kwargs):
        self.calls += 1
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class _FakeGenAIClient:
    def __init__(self, outcomes):
        self.models = _FakeGenAIModels(outcomes)


def _ask_with_fake_client(outcomes):
    client = _FakeGenAIClient(outcomes)
    sleeps = []
    old_client_fn = gemini_client._gemini_client
    old_sleep = gemini_client._sleep
    gemini_client._gemini_client = lambda: client
    gemini_client._sleep = sleeps.append
    try:
        try:
            result = gemini_client.ask_gemini("سؤال تجريبي؟", "سياق")
            return result, client, sleeps, None
        except Exception as exc:
            return None, client, sleeps, exc
    finally:
        gemini_client._gemini_client = old_client_fn
        gemini_client._sleep = old_sleep


def test_gemini_retry():
    print("== إعادة محاولة Gemini عند 503/429 ==")
    from google.genai import errors as genai_errors

    def err503():
        return genai_errors.ServerError(
            503, {"error": {"code": 503, "message": "high demand",
                            "status": "UNAVAILABLE"}})

    def err429():
        return genai_errors.ClientError(
            429, {"error": {"code": 429, "message": "quota",
                            "status": "RESOURCE_EXHAUSTED"}})

    answer, client, sleeps, exc = _ask_with_fake_client(
        [err503(), _FakeGenAIResponse("إجابة تجريبية")])
    check("503 ثم نجاح: يرجع الإجابة من المحاولة الثانية",
          answer == "إجابة تجريبية" and exc is None)
    check("503 ثم نجاح: محاولتان ونومة واحدة 2 ثانية",
          client.models.calls == 2 and sleeps == [2.0])

    answer, client, sleeps, exc = _ask_with_fake_client(
        [err429(), _FakeGenAIResponse("تم")])
    check("429 ثم نجاح: يعيد المحاولة ويرجع الإجابة",
          answer == "تم" and client.models.calls == 2)

    answer, client, sleeps, exc = _ask_with_fake_client(
        [err503(), err503(), err503()])
    check("503 دائم: يستسلم بعد 3 محاولات",
          answer is None and client.models.calls == 3
          and sleeps == [2.0, 5.0])
    check("503 دائم: يرفع GeminiError فيها 503",
          isinstance(exc, gemini_client.GeminiError) and "503" in str(exc))

    answer, client, sleeps, exc = _ask_with_fake_client(
        [genai_errors.ServerError(
            400, {"error": {"code": 400, "message": "bad",
                            "status": "INVALID_ARGUMENT"}})])
    check("خطأ دائم 400: محاولة واحدة فقط بلا نوم",
          client.models.calls == 1 and sleeps == []
          and isinstance(exc, gemini_client.GeminiError))


def test_books_search():
    print("== المذاكرة من الكتب: البحث ==")
    check("فهرس الكتب موجود", books.books_db_exists())
    cases = [
        ("التدريس المصغر", "التعليم والتدريس المصغر"),
        ("المونتاج", "إنتاج برامج الفيديو"),
        ("التصوير الرقمي", "إنتاج ومعالجة الصور الرقمية"),
        ("HTML", "تصميم المواقع الإلكترونية"),
        ("نماذج التعلم", "تصميم وإنشاء المواقف التعليمية"),
        ("فرويد", "علم نفس النمو"),
        ("شريط المهام", "حاسب آلي (نوافذ)"),
        ("أساليب دراسة تاريخ التربية", "تاريخ التربية"),
        ("بايثون", "برمجة 2"),
    ]
    for q, want in cases:
        res = books.search_books(q, limit=3)
        check(f"بحث «{q}» يعيد مقطعاً من كتاب {want}",
              bool(res) and res[0]["book"] == want
              and bool((res[0]["text"] or "").strip()))
    check("موضوع وهمي «الكيمياء» بلا نتائج",
          books.search_books("الكيمياء") == [])
    check("بحث فارغ بلا نتائج", books.search_books("") == [])
    blist = books.list_books()
    check("قائمة الكتب فيها المواد التسع", len(blist) == 9)
    check("كل مادة فيها مقاطع مفهرسة",
          all(b["chunks"] > 0 for b in blist))
    chapters = books.get_book_chapters("تصميم المواقع الإلكترونية")
    check("كتاب المواقع فيه 8 محاضرات", len(chapters) == 8)


def test_detect_book_subject():
    print("== المذاكرة من الكتب: كشف المادة ==")
    check("«اشرحلي التدريس المصغر» → التدريس المصغر",
          books.detect_book_subject("اشرحلي التدريس المصغر")
          == "التعليم والتدريس المصغر")
    check("«ايه هو المونتاج؟» → الفيديو",
          books.detect_book_subject("ايه هو المونتاج؟")
          == "إنتاج برامج الفيديو")
    check("«عايز اذاكر بايثون» → برمجة 2",
          books.detect_book_subject("عايز اذاكر بايثون") == "برمجة 2")
    check("«ما هو شريط المهام؟» → حاسب آلي",
          books.detect_book_subject("ما هو شريط المهام؟")
          == "حاسب آلي (نوافذ)")
    check("نص عام بلا مادة → None",
          books.detect_book_subject("الجو حلو النهاردة") is None)


def test_study_intents():
    print("== المذاكرة من الكتب: النوايا ==")
    check("«اشرحلي التدريس المصغر» نيّة مذاكرة",
          handlers._detect_study_intent("اشرحلي التدريس المصغر") is not None)
    check("«ذاكرلي المونتاج» نيّة مذاكرة",
          handlers._detect_study_intent("ذاكرلي المونتاج") is not None)
    check("«لخصلي الفصل الأول في البرمجة» نيّة مذاكرة",
          handlers._detect_study_intent("لخصلي الفصل الأول في البرمجة")
          is not None)
    check("«ما هو الذكاء الاصطناعي؟» ليست مذاكرة (دردشة عامة)",
          handlers._detect_study_intent("ما هو الذكاء الاصطناعي؟") is None)
    check("«ما هو شريط المهام؟» نيّة مذاكرة",
          handlers._detect_study_intent("ما هو شريط المهام؟") is not None)
    check("«اختبرني في البرمجة» نيّة اختبار",
          handlers._detect_quiz_intent("اختبرني في البرمجة") == "البرمجه")
    check("«كمّل» → استكمال",
          handlers._detect_continue("كمّل") == "next")
    check("«واللي بعده؟» → استكمال",
          handlers._detect_continue("واللي بعده؟") == "next")
    check("«لخص اللي فات» → إعادة تلخيص",
          handlers._detect_continue("لخص اللي فات") == "resume")
    check("«بكره عندي ايه؟» ليست استكمال مذاكرة",
          handlers._detect_continue("بكره عندي ايه؟") is None)
    sample = ("السؤال: ما هي لغة البرمجة المستخدمة في المقرر؟\n"
              "1) جافا\n2) بايثون\n3) سي\n4) روبي\n"
              "الإجابة: 2\nالشرح: المقرر يستخدم بايثون.")
    parsed = handlers._parse_quiz_text(sample)
    check("تحليل سؤال اختبار من نص Gemini",
          parsed is not None and parsed["correct"] == 1
          and len(parsed["options"]) == 4
          and parsed["question"].startswith("ما هي"))
    check("نص اختبار ناقص → None",
          handlers._parse_quiz_text("سؤال بلا اختيارات") is None)


def test_study_state():
    print("== المذاكرة من الكتب: حالة المذاكرة ==")
    with tempfile.TemporaryDirectory() as td:
        db = DaliliDB(Path(td) / "test.db")
        check("بلا حالة مذاكرة في البداية",
              db.get_study_state(111) is None)
        db.set_study_state(111, "برمجة 2", "المتغيرات في بايثون",
                           last_page=12)
        st = db.get_study_state(111)
        check("حفظ حالة المذاكرة واسترجاعها",
              st is not None and st["subject"] == "برمجة 2"
              and st["topic"] == "المتغيرات في بايثون"
              and st["last_page"] == 12)
        check("«كمّل» يعيد الموضوع المحفوظ",
              handlers._detect_continue("كمّل") == "next"
              and db.get_study_state(111)["topic"] == "المتغيرات في بايثون")
        nxt = books.get_next_chunk("برمجة 2", 12)
        check("المقطع التالي بعد صفحة 12 موجود ومن نفس المادة",
              nxt is not None and nxt["book"] == "برمجة 2"
              and nxt["page"] > 12)
        db.close()


def test_format_study_answer():
    print("== المذاكرة من الكتب: تنسيق الإجابة ==")
    chunks = [{"book": "برمجة 2", "chapter": None, "page": 12,
               "text": "المتغيرات في بايثون..."}]
    gemini = ("📖 *التعريف / الفكرة*\nالمتغير هو مكان لتخزين قيمة.\n"
              "💡 *الشرح المبسط*\nمثل صندوق له اسم.\n"
              "📝 *مثال من الكتاب*\n`x = 5`\n"
              "⭐ *نقاط مهمة*\n• المتغير له اسم وقيمة.\n"
              "❓ *سؤال سريع للمراجعة*\nما ناتج `x + 1`؟")
    out = books.format_study_answer("المتغيرات في بايثون", chunks, gemini)
    check("التنسيق فيه عنوان الموضوع",
          "*📚 المتغيرات في بايثون*" in out)
    check("التنسيق فيه سطر المصدر",
          "المصدر:" in out and "برمجة 2" in out and "ص 12" in out)
    check("التنسيق Markdown متوازن", check_md_balanced(out))
    check("التنسيق فيه الأقسام الخمسة",
          all(s in out for s in ("التعريف / الفكرة", "الشرح المبسط",
                                 "مثال من الكتاب", "نقاط مهمة",
                                 "سؤال سريع للمراجعة")))
    bad = "نص فيه * نجمة وحيدة"
    out2 = books.format_study_answer("موضوع", chunks, bad)
    check("نص غير متوازن يُنظَّف ولا يكسر Markdown",
          check_md_balanced(out2) and "المصدر:" in out2)


def test_welcome_short():
    print("== الترحيب الجديد ==")
    lines = personality.WELCOME.splitlines()
    check("رسالة الترحيب الجديدة 12 سطراً أو أقل", len(lines) <= 12)
    check("الترحيب يذكر كتب المقررات", "كتب المقررات" in personality.WELCOME)
    check("الترحيب يذكر المطوّر",
          "تيفاا السوري" in personality.WELCOME
          and "@pxxss" in personality.WELCOME)
    check("الـ system prompt فيه وضع المذاكرة من الكتب",
          "المذاكرة من الكتب" in personality.SYSTEM_PROMPT
          and "مش موجود في كتب المقررات" in personality.SYSTEM_PROMPT)
    check("المساعدة فيها قسم المذاكرة وأمثلة",
          "/books" in personality.HELP
          and "اشرحلي التدريس المصغر" in personality.HELP)
    check("رسالة العودة قصيرة كما هي",
          len(personality.WELCOME_BACK.splitlines()) <= 5)


async def test_study_handlers():
    print("== المذاكرة من الكتب: تكامل المعالجات ==")
    with tempfile.TemporaryDirectory() as td:
        db = DaliliDB(Path(td) / "study.db")
        ctx = FakeContext({"college": COLLEGE, "db": db})
        user = FakeUser(888, "مشترك", "sub")
        db.upsert_user(888, "sub", "مشترك")
        db.link_student(888, "25180381",
                        "احمد السيد احمد عبدالوهاب محمد", 3)
        old_limiter = handlers.LIMITER
        handlers.LIMITER = handlers.RateLimiter(20)
        old_ask = handlers.ask_gemini

        def fake_ask(q, ctx_text, history, college_mode):
            return ("📖 *التعريف / الفكرة*\nالتدريس المصغر أسلوب تدريبي.\n"
                    "💡 *الشرح المبسط*\nتدريب قصير على مهارة واحدة.\n"
                    "📝 *مثال من الكتاب*\nدرس مصغر مدته عشر دقائق.\n"
                    "⭐ *نقاط مهمة*\n• مهارة واحدة في كل مرة.\n"
                    "❓ *سؤال سريع للمراجعة*\nما فائدة التدريس المصغر؟")

        handlers.ask_gemini = fake_ask
        try:
            m = FakeMessage("اشرحلي التدريس المصغر")
            await handlers.handle_message(FakeUpdate(m, user), ctx)
            text = " ".join(t for t, _ in m.replies)
            check("«اشرحلي التدريس المصغر» يرد إجابة مذاكرة منسقة",
                  "📚" in text and "المصدر:" in text
                  and "التعليم والتدريس المصغر" in text, text[:200])
            check("سؤال المذاكرة لا يستهلك الحد اليومي",
                  handlers.LIMITER.used_today(888) == 0)
            check("حالة المذاكرة حُفظت بعد الإجابة",
                  db.get_study_state(888) is not None
                  and db.get_study_state(888)["subject"]
                  == "التعليم والتدريس المصغر")
            m2 = _StatusMessage("إيه عاصمة ألمانيا؟")
            await handlers.handle_message(FakeUpdate(m2, user), ctx)
            check("السؤال العام يستهلك من الحد اليومي",
                  handlers.LIMITER.used_today(888) == 1)
            m3 = FakeMessage("اشرحلي الكيمياء")
            await handlers.handle_message(FakeUpdate(m3, user), ctx)
            text3 = " ".join(t for t, _ in m3.replies)
            check("«اشرحلي الكيمياء» يرد «مش موجود في كتب المقررات»",
                  "مش موجود في كتب المقررات" in text3, text3[:200])
            m4 = FakeMessage("/books")
            await handlers.books_cmd(FakeUpdate(m4, user), ctx)
            text4 = " ".join(t for t, _ in m4.replies)
            check("/books يعرض المواد التسع",
                  "كتب المقررات" in text4
                  and "برمجة 2" in text4
                  and m4.replies[0][1] is not None, text4[:200])
            cq = FakeCallbackQuery("book:8")
            await handlers.book_callback(FakeUpdate(m4, user, cq), ctx)
            check("زر مادة يعرض فصولها",
                  cq.edited is not None and "برمجة 2" in cq.edited[0],
                  str(cq.edited)[:200])
            check("زر المادة يثبّت وضع المذاكرة فيها",
                  ctx.user_data.get("study_subject") == "برمجة 2")
            handlers.QUIZ_STATE[888] = {
                "question": "ما هي لغة المقرر؟",
                "options": ["جافا", "بايثون", "سي", "روبي"],
                "correct": 1, "explanation": "المقرر يستخدم بايثون.",
                "answered": False, "subject": "برمجة 2",
                "topic": "بايثون"}
            cq2 = FakeCallbackQuery("quiz:book:1")
            await handlers.book_quiz_callback(
                FakeUpdate(FakeMessage(), user, cq2), ctx)
            check("زر الإجابة الصحيحة يصحح ويشرح",
                  cq2.edited is not None and "✅" in cq2.edited[0]
                  and "صح عليك" in cq2.edited[0], str(cq2.edited)[:200])
            check("الإجابة الثانية على نفس السؤال تُرفض",
                  handlers.QUIZ_STATE[888]["answered"] is True)
        finally:
            handlers.LIMITER = old_limiter
            handlers.ask_gemini = old_ask
            handlers.QUIZ_STATE.pop(888, None)
        db.close()


def main():
    print("اختبارات أوفلاين — بوت دليلي\n")
    test_config()
    test_data_loader()
    test_students()
    test_name_corrections()
    test_college_info()
    test_limits()
    test_database()
    test_personality()
    test_keyboards()
    test_parse_duration()
    test_file_tools()
    test_gemini_client()
    test_contact()
    test_messages_memory()
    test_planner_parse()
    test_planner_day_plan()
    test_group_filtering()
    test_send_long()
    test_format_utils()
    test_markdown_formatting()
    test_smart_intents()
    test_general_chat_and_doctors()
    test_exams_corrected_12()
    test_logging_setup()
    test_polling_retry_loop()
    test_gemini_retry()
    test_bot_identity_file()
    test_rotate_credentials()
    test_custom_limits()
    test_books_search()
    test_detect_book_subject()
    test_study_intents()
    test_study_state()
    test_format_study_answer()
    test_welcome_short()
    asyncio.run(test_study_handlers())
    asyncio.run(test_planner_handlers())
    asyncio.run(test_handler_smoke())
    asyncio.run(test_bot_reply_logging_gaps())
    asyncio.run(test_safe_edit_reply())
    asyncio.run(test_smart_intents_handlers())
    asyncio.run(test_new_intents_handlers())
    asyncio.run(test_round8_handlers())
    asyncio.run(test_morning_exam_warning())
    asyncio.run(test_more_keyboard())
    asyncio.run(test_mycard_during_registration())
    asyncio.run(test_fixname())
    asyncio.run(test_access_guard())
    asyncio.run(test_bot_settings())
    asyncio.run(test_subscriber_limit())
    asyncio.run(test_contact_and_memory())
    print(f"\nالنتيجة: {PASSED} ناجح، {FAILED} فاشل")
    sys.exit(1 if FAILED else 0)


if __name__ == "__main__":
    main()
