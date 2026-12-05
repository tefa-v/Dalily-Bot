#!/usr/bin/env python3
import json, re, sys
from pathlib import Path

import fitz

BOOKS = {
    "تدريس مصغر.pdf": "التعليم والتدريس المصغر",
    "انتاج برامج الفيديو.pdf": "إنتاج برامج الفيديو",
    "انتاج ومعالجة الصور والرسومات التعليمية.pdf": "إنتاج ومعالجة الصور الرقمية",
    "تصميم المواقع الالكترونية.pdf": "تصميم المواقع الإلكترونية",
    "تصميم المواقف التعليمية.pdf": "تصميم وإنشاء المواقف التعليمية",
    "علم نفس النمو.pdf": "علم نفس النمو",
    "حاسب آلي نوافذ.pdf": "حاسب آلي (نوافذ)",
    "تاريخ التربية.pdf": "تاريخ التربية",
    "برمجة 2.pdf": "برمجة 2",
}

BASE = Path(__file__).resolve().parent
SRC = BASE / "source" / "books"
OUT = BASE / "data" / "books"
OUT.mkdir(parents=True, exist_ok=True)

def clean_page(text: str) -> str:
    lines = []
    for ln in text.splitlines():
        ln = ln.strip()
        if not ln:
            continue
        if re.fullmatch(r"\d{1,4}", ln):
            continue
        lines.append(ln)
    return "\n".join(lines)

report = []
for fname, subject in BOOKS.items():
    path = SRC / fname
    doc = fitz.open(path)
    npages = doc.page_count
    pages = []
    total_chars = 0
    empty_pages = 0
    for i, page in enumerate(doc):
        t = clean_page(page.get_text("text"))
        total_chars += len(t)
        if len(t) < 20:
            empty_pages += 1
        pages.append(t)
    words = sum(len(p.split()) for p in pages)
    out_path = OUT / (subject + ".txt")
    with open(out_path, "w", encoding="utf-8") as f:
        for i, p in enumerate(pages, start=1):
            f.write(f"\n<<<PAGE {i}>>>\n")
            f.write(p)
            f.write("\n")
    report.append({
        "file": fname, "subject": subject, "pages": npages,
        "chars": total_chars, "words": words,
        "empty_pages": empty_pages,
        "text_layer": empty_pages < npages * 0.5,
        "txt_bytes": out_path.stat().st_size,
    })
    print(f"{subject}: {npages} pages, {words} words, empty={empty_pages}, "
          f"text_layer={empty_pages < npages * 0.5}")
    doc.close()

with open(OUT / "extraction_report.json", "w", encoding="utf-8") as f:
    json.dump(report, f, ensure_ascii=False, indent=2)
print("OK")
