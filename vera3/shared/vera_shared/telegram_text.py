"""Telegram counts a message in UTF-16 units: one emoji is two."""
from __future__ import annotations

MAX_UNITS = 4096


def utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def clip(text: str, units: int) -> str:
    """At most `units` long, with an ellipsis when cut; a surrogate pair is never split."""
    if utf16_len(text) <= units:
        return text
    if units < 1:
        return ""
    head = text.encode("utf-16-le", "surrogatepass")[:(units - 1) * 2]
    return head.decode("utf-16-le", "ignore").rstrip() + "…"
