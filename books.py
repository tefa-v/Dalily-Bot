#!/usr/bin/env python3
import json
import re
import sqlite3
import unicodedata
from pathlib import Path

import config
from format_utils import SEP, check_md_balanced, escape_md

BOOKS = [
    "التعليم والتدريس المصغر",
    "إنتاج برامج الفيديو",
    "إنتاج ومعالجة الصور الرقمية",
    "تصميم المواقع الإلكترونية",
    "تصميم وإنشاء المواقف التعليمية",
    "علم نفس النمو",
    "حاسب آلي (نوافذ)",
    "تاريخ التربية",
    "برمجة 2",
]

BOOKS_DB_PATH = config.DATA_DIR / "books.db"

_STOPWORDS = {
    "في", "من", "الي", "الى", "عن", "علي", "على", "ما", "هو", "هي",
    "ايه", "ده", "دي", "اللي", "ان", "او", "و", "يا", "ليه", "ازاي",
    "اي", "هل", "كان", "كانت", "انا", "انت", "احنا", "ده", "دي",
}

_DIACRITICS = re.compile(r"[\u064b-\u0652\u0670\u0640]")


def normalize_arabic(text: str) -> str:
    t = unicodedata.normalize("NFKC", str(text or ""))
    t = _DIACRITICS.sub("", t)
    t = re.sub(r"[أإآٱ]", "ا", t)
    t = t.replace("ة", "ه").replace("ى", "ي")
    t = "".join(ch if (ch.isalnum() or ch.isspace()) else " " for ch in t)
    t = re.sub(r"\s+", " ", t).strip()
    return t


_SUBJECT_KEYWORDS: list[tuple[str, str]] = [
    ("تدريس مصغر", "التعليم والتدريس المصغر"),
    ("التدريس المصغر", "التعليم والتدريس المصغر"),
    ("مهارات التدريس", "التعليم والتدريس المصغر"),
    ("مصغر", "التعليم والتدريس المصغر"),
    ("تاريخ التربيه", "تاريخ التربية"),
    ("تاريخ التعليم", "تاريخ التربية"),
    ("علم نفس النمو", "علم نفس النمو"),
    ("فرويد", "علم نفس النمو"),
    ("اريكسون", "علم نفس النمو"),
    ("مراهقه", "علم نفس النمو"),
    ("طفوله", "علم نفس النمو"),
    ("نمو", "علم نفس النمو"),
    ("المواقف التعليميه", "تصميم وإنشاء المواقف التعليمية"),
    ("الموقف التعليمي", "تصميم وإنشاء المواقف التعليمية"),
    ("مواقف", "تصميم وإنشاء المواقف التعليمية"),
    ("تصميم المواقع", "تصميم المواقع الإلكترونية"),
    ("مواقع", "تصميم المواقع الإلكترونية"),
    ("موقع", "تصميم المواقع الإلكترونية"),
    ("html", "تصميم المواقع الإلكترونية"),
    ("مونتاج", "إنتاج برامج الفيديو"),
    ("فيديو", "إنتاج برامج الفيديو"),
    ("فوتوشوب", "إنتاج ومعالجة الصور الرقمية"),
    ("التصوير الرقمي", "إنتاج ومعالجة الصور الرقمية"),
    ("تصوير", "إنتاج ومعالجة الصور الرقمية"),
    ("صور", "إنتاج ومعالجة الصور الرقمية"),
    ("رسومات", "إنتاج ومعالجة الصور الرقمية"),
    ("نوافذ", "حاسب آلي (نوافذ)"),
    ("ويندوز", "حاسب آلي (نوافذ)"),
    ("windows", "حاسب آلي (نوافذ)"),
    ("شريط المهام", "حاسب آلي (نوافذ)"),
    ("سطح المكتب", "حاسب آلي (نوافذ)"),
    ("حاسب", "حاسب آلي (نوافذ)"),
    ("بايثون", "برمجة 2"),
    ("المتغيرات", "برمجة 2"),
    ("برمجه", "برمجة 2"),
    ("برمجة", "برمجة 2"),
    ("كود", "برمجة 2"),
]


def detect_book_subject(text: str) -> str | None:
    t = normalize_arabic(text)
    if not t:
        return None
    padded = f" {t} "
    for kw, subject in _SUBJECT_KEYWORDS:
        if kw in padded:
            return subject
    return None


def books_db_exists() -> bool:
    return BOOKS_DB_PATH.exists()


def _search_terms(query: str) -> list[str]:
    terms = []
    for tok in normalize_arabic(query).split():
        if len(tok) < 2 or tok in _STOPWORDS:
            continue
        terms.append(tok)
    return terms


def _fts_query(terms: list[str], op: str = "AND") -> str:
    return f" {op} ".join('"' + t.replace('"', "") + '"' for t in terms)


def search_books(query: str, subject: str | None = None,
                 limit: int = 5) -> list[dict]:
    terms = _search_terms(query)
    if not terms or not books_db_exists():
        return []
    conn = sqlite3.connect(BOOKS_DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        book_filter = " AND c.book = ?" if subject else ""
        params_base = [subject] if subject else []

        def _run(match_q: str):
            sql = (
                "SELECT c.book AS book, c.chapter AS chapter,"
                " c.page AS page, c.text AS text, c.norm AS norm,"
                " bm25(chunks_fts) AS rank FROM chunks_fts"
                " JOIN chunks c ON c.id = chunks_fts.rowid"
                " WHERE chunks_fts MATCH ?" + book_filter +
                " ORDER BY rank LIMIT 50")
            return conn.execute(sql, [match_q] + params_base).fetchall()

        rows = _run(_fts_query(terms, "AND"))
        if not rows and len(terms) > 1:
            rows = _run(_fts_query(terms, "OR"))

        def _occ(row) -> int:
            norm = row["norm"] or ""
            return sum(norm.count(t) for t in terms)

        kept = [r for r in rows if _occ(r) >= 2]
        if not kept:
            or_rows = _run(_fts_query(terms, "OR"))
            if len(or_rows) >= 5:
                kept = [r for r in rows if _occ(r) >= 1]
        out = []
        for r in kept[:limit]:
            out.append({
                "book": r["book"],
                "chapter": r["chapter"],
                "page": r["page"],
                "text": r["text"],
            })
        return out
    finally:
        conn.close()


def list_books() -> list[dict]:
    if not books_db_exists():
        return []
    conn = sqlite3.connect(BOOKS_DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT subject, pages, words, chunks, chapters, topics"
            " FROM books ORDER BY subject").fetchall()
    except sqlite3.Error:
        return []
    finally:
        conn.close()
    out = []
    for r in rows:
        try:
            chapters = json.loads(r["chapters"] or "[]")
        except ValueError:
            chapters = []
        try:
            topics = json.loads(r["topics"] or "[]")
        except ValueError:
            topics = []
        out.append({
            "subject": r["subject"],
            "pages": r["pages"],
            "words": r["words"],
            "chunks": r["chunks"],
            "chapters": chapters,
            "topics": topics,
        })
    return out


def get_next_chunk(subject: str, after_page: int | None) -> dict | None:
    if not books_db_exists():
        return None
    conn = sqlite3.connect(BOOKS_DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        if after_page is None:
            row = conn.execute(
                "SELECT book, chapter, page, text FROM chunks"
                " WHERE book = ? ORDER BY page, id LIMIT 1",
                (subject,)).fetchone()
        else:
            row = conn.execute(
                "SELECT book, chapter, page, text FROM chunks"
                " WHERE book = ? AND page > ? ORDER BY page, id LIMIT 1",
                (subject, after_page)).fetchone()
    finally:
        conn.close()
    if not row:
        return None
    return {"book": row["book"], "chapter": row["chapter"],
            "page": row["page"], "text": row["text"]}


def get_book_chapters(subject: str) -> list[dict]:
    for b in list_books():
        if b["subject"] == subject:
            return b["chapters"]
    return []


def format_study_answer(topic: str, chunks: list[dict],
                        gemini_text: str) -> str:
    body = (gemini_text or "").strip()
    if body and not check_md_balanced(body):
        body = re.sub(r"[*_]", "", body)
    lines = [f"*📚 {escape_md(topic)}*", SEP]
    if body:
        lines.append(body)
    else:
        lines.append("الموضوع ده موجود في الكتاب — اسألني عنه تاني "
                     "وهشرحهولك بالتفصيل 🙂")
    if chunks:
        seen = []
        for c in chunks[:3]:
            key = (c.get("book"), c.get("page"))
            if key not in seen:
                seen.append(key)
        srcs = "؛ ".join(
            f"كتاب {escape_md(b)} — ص {p}" for b, p in seen)
        lines.append(SEP)
        lines.append(f"المصدر: {srcs}")
    return "\n".join(lines)
