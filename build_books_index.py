#!/usr/bin/env python3
import json
import re
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from books import BOOKS, normalize_arabic

BASE = Path(__file__).resolve().parent
BOOKS_TXT_DIR = BASE / "data" / "books"
REPORT_PATH = BOOKS_TXT_DIR / "extraction_report.json"
DB_PATH = BASE / "data" / "books.db"

ORDINAL_WORD = {
    1: "الأول", 2: "الثاني", 3: "الثالث", 4: "الرابع", 5: "الخامس",
    6: "السادس", 7: "السابع", 8: "الثامن", 9: "التاسع", 10: "العاشر",
    11: "الحادي عشر", 12: "الثاني عشر",
}
_HEADING_RE = re.compile(r"^(?:\d+\s+)?\W*(?:الفصل|المحاضره)\s*(.*)$")
_PAGE_MARK_RE = re.compile(r"<<<PAGE (\d+)>>>")
_SENTENCE_END = re.compile(r"(?<=[.؟!…])\s+")

_DOTS_RE = re.compile(r"\.{3,}|…{2,}")


def _is_toc_page(lines: list[str]) -> bool:
    dot_lines = 0
    for ln in lines:
        s = ln.strip()
        if not s:
            continue
        if _DOTS_RE.search(s):
            dot_lines += 1
        elif len(s) >= 8 and s.count(".") >= len(s) * 0.8:
            dot_lines += 1
    return dot_lines >= 4


def _ordinal_num(tok: str) -> int | None:
    t = tok
    for _ in range(2):
        if t.startswith("ال"):
            t = t[2:]
        elif t.startswith("ا"):
            t = t[1:]
        else:
            break
    if t == "حادي":
        return 11
    for stem, n in (("ول", 1), ("ثان", 2), ("ثال", 3), ("راب", 4),
                    ("خام", 5), ("ساد", 6), ("ساب", 7), ("ثام", 8),
                    ("تاس", 9), ("عاش", 10)):
        if t.startswith(stem):
            return n
    return None


def _parse_ordinal(tokens: list[str]):
    toks = list(tokens)
    if toks and toks[0] == "ال":
        toks = toks[1:]
    if not toks:
        return None
    if toks[0].lstrip("ال") == "حادي" or _ordinal_num(toks[0]) == 11:
        rest = toks[1:]
        if rest and _ordinal_num(rest[0]) is None and \
                rest[0].lstrip("ال") in ("عشر", "عشره"):
            rest = rest[1:]
        return 11, rest
    n = _ordinal_num(toks[0])
    if n is None:
        return None
    rest = toks[1:]
    if rest and rest[0].lstrip("ال") in ("عشر", "عشره"):
        if n <= 2:
            n = 10 + n
            rest = rest[1:]
    return n, rest


def _clean_title(text: str) -> str:
    t = re.sub(r"\.{2,}", " ", text or "")
    t = re.sub(r"^\d+\s+", "", t)
    t = re.sub(r"\s+", " ", t).strip(" :.-\n")
    return t[:70]


def _next_line_title(norm_lines: list[str], idx: int) -> str:
    if idx + 1 >= len(norm_lines):
        return ""
    nxt = _clean_title(norm_lines[idx + 1])
    if not (2 <= len(nxt) <= 70):
        return ""
    if nxt.endswith("."):
        return ""
    if "الفصل" in nxt or "الفص" in nxt or "اهداف" in nxt:
        return ""
    return nxt


def extract_chapters(pages: list[tuple[int, list[str]]]):
    all_matches: list[dict] = []
    page_is_toc: dict[int, bool] = {}
    for pg, lines in pages:
        norm_lines = [normalize_arabic(ln).strip() for ln in lines]
        page_matches = []
        for idx, nl in enumerate(norm_lines):
            m = _HEADING_RE.match(nl)
            if not m:
                continue
            rest = m.group(1).strip()
            toks = rest.split()
            title_idx = idx
            if not toks:
                if idx + 1 < len(norm_lines):
                    toks = norm_lines[idx + 1].split()
                    title_idx = idx + 1
                else:
                    continue
            parsed = _parse_ordinal(toks)
            if parsed is None and len(toks) == 1 and idx + 1 < len(norm_lines):
                nxt_tok = norm_lines[idx + 1].split()
                if nxt_tok:
                    joined = (toks[0] + nxt_tok[0].rstrip("-")).strip()
                    parsed = _parse_ordinal([joined])
                    title_idx = idx + 1
            if parsed is None:
                continue
            n, rest_toks = parsed
            toc_page = None
            pm = re.match(r"(\d+)\s+", lines[idx].strip())
            if pm:
                toc_page = int(pm.group(1))
            title = _clean_title(" ".join(rest_toks))
            if not title:
                title = _next_line_title(norm_lines, title_idx)
            page_matches.append({"n": n, "title": title, "page": pg,
                                 "toc_page": toc_page})
        distinct = {mm["n"] for mm in page_matches}
        is_toc = (_is_toc_page(lines) or len(distinct) >= 2 or pg <= 6)
        page_is_toc[pg] = is_toc
        all_matches.extend(page_matches)
    chapters: dict[int, dict] = {}
    for mm in sorted(all_matches, key=lambda x: x["page"]):
        n = mm["n"]
        if n in chapters:
            continue
        is_toc = page_is_toc.get(mm["page"], False)
        if not is_toc:
            chapters[n] = {"n": n, "title": mm["title"], "page": mm["page"]}
    for mm in sorted(all_matches, key=lambda x: x["page"]):
        n = mm["n"]
        if n in chapters:
            continue
        page = mm["toc_page"] if page_is_toc.get(mm["page"], False) else mm["page"]
        chapters[n] = {"n": n, "title": mm["title"], "page": page}
    out = [chapters[n] for n in sorted(chapters)]
    return out, [c for c in out if c.get("page") is None]


def extract_topics(pages: list[tuple[int, list[str]]], limit: int = 8):
    from collections import Counter
    _diac = re.compile(r"[\u064b-\u0652\u0670]")
    counts: Counter = Counter()
    for _pg, lines in pages:
        for ln in lines:
            s = re.sub(r"\s+", " ", ln).strip()
            if not (10 <= len(s) <= 60):
                continue
            if s.endswith(".") or _DOTS_RE.search(s):
                continue
            if s.startswith(":") or s.startswith("ً") or _diac.search(s):
                continue
            if "الفصل" in s or "المحاضره" in s:
                continue
            words = s.split()
            if not (2 <= len(words) <= 8):
                continue
            if any(ch.isdigit() for ch in s):
                continue
            counts[s] += 1
    topics = [t for t, c in counts.most_common(limit * 2)
              if c >= 2][:limit]
    return topics


def _iter_sentences(pages: list[tuple[int, list[str]]]):
    for pg, lines in pages:
        for ln in lines:
            s = re.sub(r"\s+", " ", ln).strip()
            if not s:
                continue
            if len(s) >= 8 and s.count(".") >= len(s) * 0.8:
                continue
            if s in ("-", "--", "___"):
                continue
            for sent in _SENTENCE_END.split(s):
                sent = sent.strip()
                if sent:
                    yield pg, sent


def chunk_book(subject: str, pages, chapters):
    chapter_by_page: dict[int, str] = {}
    current = None
    for ch in chapters:
        pg = ch.get("page")
        if pg is not None:
            label = f"الفصل {ORDINAL_WORD.get(ch['n'], ch['n'])}"
            if ch.get("title"):
                label += f" — {ch['title']}"
            chapter_by_page[pg] = label
    chunks = []
    buf: list[str] = []
    buf_len = 0
    buf_page: int | None = None
    buf_chapter: str | None = None

    def flush():
        nonlocal buf, buf_len, buf_page, buf_chapter
        if not buf:
            return
        text = " ".join(buf)
        chunks.append({
            "book": subject,
            "chapter": buf_chapter,
            "page": buf_page,
            "text": text,
            "norm": normalize_arabic(text),
        })
        buf, buf_len = [], 0
        buf_page, buf_chapter = None, None

    for pg, sent in _iter_sentences(pages):
        if pg in chapter_by_page:
            current = chapter_by_page[pg]
        if buf_page is None:
            buf_page, buf_chapter = pg, current
        if buf_len >= 600 and buf_len + len(sent) + 1 > 900:
            flush()
            buf_page, buf_chapter = pg, current
        buf.append(sent)
        buf_len += len(sent) + 1
    flush()
    return chunks


def build() -> dict:
    report = json.loads(REPORT_PATH.read_text(encoding="utf-8"))
    txt_by_subject = {e["subject"]: f"{e['subject']}.txt" for e in report}

    if DB_PATH.exists():
        DB_PATH.unlink()
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.executescript("""
    CREATE TABLE chunks (
        id      INTEGER PRIMARY KEY AUTOINCREMENT,
        book    TEXT NOT NULL,
        chapter TEXT,
        page    INTEGER,
        text    TEXT NOT NULL,
        norm    TEXT NOT NULL
    );
    CREATE VIRTUAL TABLE chunks_fts USING fts5(
        norm, content='chunks', content_rowid='id',
        tokenize='unicode61');
    CREATE TABLE books (
        subject  TEXT PRIMARY KEY,
        pages    INTEGER,
        words    INTEGER,
        chunks   INTEGER,
        chapters TEXT,
        topics   TEXT
    );
    """)

    summary = {}
    for entry in report:
        subject = entry["subject"]
        txt_path = BOOKS_TXT_DIR / txt_by_subject[subject]
        raw = txt_path.read_text(encoding="utf-8", errors="ignore")
        parts = _PAGE_MARK_RE.split(raw)
        pages: list[tuple[int, list[str]]] = []
        for i in range(1, len(parts), 2):
            pages.append((int(parts[i]), parts[i + 1].splitlines()))
        chapters, _toc = extract_chapters(pages)
        topics = []
        if len(chapters) < 3:
            topics = extract_topics(pages)
        chunks = chunk_book(subject, pages, chapters)
        for c in chunks:
            cur.execute(
                "INSERT INTO chunks (book, chapter, page, text, norm)"
                " VALUES (?, ?, ?, ?, ?)",
                (c["book"], c["chapter"], c["page"], c["text"], c["norm"]))
        cur.execute(
            "INSERT INTO books (subject, pages, words, chunks, chapters,"
            " topics) VALUES (?, ?, ?, ?, ?, ?)",
            (subject, entry["pages"], entry["words"], len(chunks),
             json.dumps(chapters, ensure_ascii=False),
             json.dumps(topics, ensure_ascii=False)))
        summary[subject] = {
            "pages": entry["pages"], "words": entry["words"],
            "chunks": len(chunks),
            "chapters": [(c["n"], c.get("title", ""), c.get("page"))
                         for c in chapters],
            "topics": topics,
        }
        print(f"  {subject}: {entry['pages']} ص، {entry['words']} كلمة، "
              f"{len(chunks)} مقطعاً، {len(chapters)} فصلاً"
              + (f"، {len(topics)} موضوعاً بديلاً" if topics else ""))

    cur.execute("INSERT INTO chunks_fts(chunks_fts) VALUES('rebuild')")
    conn.commit()
    total_chunks = conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
    conn.close()
    print(f"\nتم بناء {DB_PATH} — إجمالي المقاطع: {total_chunks}")
    return summary


if __name__ == "__main__":
    print("بناء فهرس كتب المقررات…")
    build()
