#!/usr/bin/env python3
import re

SEP = "━━━━━━━━━━━━"

_MD_ESCAPES = {"*": r"\*", "_": r"\_", "`": r"\`", "[": r"\["}


def escape_md(text) -> str:
    t = str(text or "")
    t = t.replace("\\", "\\\\")
    return "".join(_MD_ESCAPES.get(ch, ch) for ch in t)


def check_md_balanced(text: str) -> bool:
    if not text:
        return True
    no_code = re.sub(r"`[^`]*`", "", text)
    cleaned = re.sub(r"\\[*_`\[\]]", "", no_code)
    stars = cleaned.count("*")
    underscores = cleaned.count("_")
    ticks = text.count("`")
    return stars % 2 == 0 and underscores % 2 == 0 and ticks % 2 == 0


_CLOCKS = ["🕛", "🕐", "🕑", "🕒", "🕓", "🕔",
           "🕕", "🕖", "🕗", "🕘", "🕙", "🕚"]


def clock_emoji(time_str: str) -> str:
    m = re.match(r"\s*(\d{1,2})", str(time_str or ""))
    if not m:
        return "🕐"
    return _CLOCKS[int(m.group(1)) % 12]
