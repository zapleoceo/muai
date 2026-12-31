"""Telegram counts a message in UTF-16 units: one emoji is two."""
from __future__ import annotations

import re
from collections.abc import Iterator

MAX_UNITS = 4096
# Same single level of balanced parentheses as outgoing_format. Never broaden the scheme.
_LINK = re.compile(r"\[([^\[\]\n]+)\]\((https://(?:[^\s()]|\([^()\s]*\))+)\)")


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


def text_runs(text: str) -> Iterator[tuple[str, str | None]]:
    """One parser for the HTML bot and the user client's Telegram entities."""
    at = 0
    for found in _LINK.finditer(text):
        yield text[at:found.start()], None
        yield found[1], found[2]
        at = found.end()
    yield text[at:], None


def hidden_links(text: str) -> tuple[str, list[tuple[int, int, str]]]:
    """`[words](https://address)` as the visible text and its links (offset, length, address) in UTF-16 units."""
    parts, links, at = [], [], 0
    for words, target in text_runs(text):
        length = utf16_len(words)
        if target:
            links.append((at, length, target))
        parts.append(words)
        at += length
    return "".join(parts), links
