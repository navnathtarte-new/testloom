"""HTML to plain text for rich-text fields from test-management tools."""
from __future__ import annotations

import html
import re


def html_to_text(value: str) -> str:
    if not value:
        return ""
    text = str(value)
    if "<" not in text and "&" not in text:
        return "\n".join(" ".join(line.split()) for line in text.splitlines()).strip()
    text = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", "", text)
    text = re.sub(r"(?i)<br\s*/?>", "\n", text)
    text = re.sub(r"(?i)<li[^>]*>", "\n- ", text)
    text = re.sub(r"(?i)</(p|div|li|tr|h[1-6]|ul|ol|table)>", "\n", text)
    text = re.sub(r"(?i)</t[dh]>", " | ", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text).replace("\xa0", " ")
    lines = [" ".join(line.split()).strip(" |") for line in text.splitlines()]
    return "\n".join(line for line in lines if line).strip()
