"""Telegram counts a message in UTF-16 units: one emoji is two."""
from __future__ import annotations

import re

MAX_UNITS = 4096
_LINK = re.compile(r"\[([^\[\]\n]+)\]\((https://[^\s()]+)\)")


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


def hidden_links(text: str) -> tuple[str, list[tuple[int, int, str]]]:
    """`[words](https://address)` as the visible text and its links (offset, length, address) in UTF-16 units."""
    plain, links, at = "", [], 0
    for found in _LINK.finditer(text):
        plain += text[at:found.start()]
        links.append((utf16_len(plain), utf16_len(found[1]), found[2]))
        plain, at = plain + found[1], found.end()
    return plain + text[at:], links
