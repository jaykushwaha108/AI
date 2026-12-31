from __future__ import annotations

import re
import unicodedata


def clean_for_tts(text: str) -> str:
    """Remove emojis, markdown formatting, smart quotes, and other TTS-unfriendly characters."""
    text = re.sub(r"\*{1,3}(.*?)\*{1,3}", r"\1", text)
    text = re.sub(r"_{1,2}(.*?)_{1,2}", r"\1", text)
    text = re.sub(r"^#{1,6}\s*", "", text, flags=re.MULTILINE)

    for q in ("\u201c", "\u201d", "\u2018", "\u2019", "\u00ab", "\u00bb", "\u2039", "\u203a"):
        text = text.replace(q, "")

    hyphen_variants = "\\-\u2011\u2010\u2012\u2013\u2014\u2015\ufe58\ufe63\uff0d"
    text = re.sub(rf"(\w)[{hyphen_variants}]+(\w)", r"\1 \2", text)
    text = re.sub(rf"[{hyphen_variants}]", " ", text)

    cleaned = []
    for ch in text:
        cat = unicodedata.category(ch)
        cp = ord(ch)
        if cat.startswith(("L", "N", "Z", "M", "P")) or ch in ("\n", " ", ",", ".", "!", "?", ":", ";"):
            cleaned.append(ch)
        elif cat.startswith("S") or (0x1F000 <= cp <= 0x1FFFF) or (0x2600 <= cp <= 0x27BF):
            cleaned.append(" ")
    text = "".join(cleaned)

    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n+", " ", text)
    return text.strip()
