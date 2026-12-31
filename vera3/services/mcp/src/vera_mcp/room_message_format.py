"""Transport checks and optional figures for a preview. No truncation and no inferred numbers."""
from __future__ import annotations

import json
import re
from html import escape, unescape
from html.parser import HTMLParser
from typing import Any

from vera_shared import outgoing_format
from vera_shared.telegram_text import MAX_UNITS, hidden_links, utf16_len
from vera_shared.text_limits import MAX_TEXT_CHARS

_LIMITS = {"instagram": 2200, "threads": 500, "telegram_bot": MAX_UNITS, "telegram_user": 3500, "whatsapp": 20_000}
_SOCKET_BYTES = 131_072


class _MailText(HTMLParser):
    """Read the approved HTML without rewriting it or including decorative chart bars."""

    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self.tables = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        del attrs  # Plain mail contains only visible text, never attribute values.
        if tag == "table":
            self.tables += 1
        if tag == "br":
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag == "table":
            self.tables -= 1
        elif self.tables <= 1 and tag in ("tr", "p", "div"):
            self.parts.append("\n")
        elif self.tables == 1 and tag == "th":
            self.parts.append(" — ")

    def handle_data(self, data: str) -> None:
        if self.tables <= 1:
            self.parts.append(data)


def mail_parts(text: str, locked: bool) -> dict[str, str]:
    if not locked or not re.search(r"<(?:br|a|table|p|div|b|i|strong|em|u|s|pre|code)\b", text, re.I):
        return outgoing_format.email_parts(text)
    reader = _MailText()
    reader.feed(text)
    reader.close()
    return {"html": text, "plain": "".join(reader.parts).rstrip("\n")}


def size_issue(text: str, channel: str, *, caption: bool = False, recipient: str | None = None) -> str:
    if channel == "telegram_bot":
        text = unescape(re.sub(r"<[^>]*>", "", text))
    size = utf16_len(text) if channel in ("telegram_user", "telegram_bot", "whatsapp") else len(text)
    limit = _LIMITS.get(channel, MAX_TEXT_CHARS)
    if size > limit:
        return f"Длина сообщения {size} при лимите {limit}. Раздели текст перед отправкой."
    if caption and channel in ("telegram_user", "telegram_bot"):
        visible = hidden_links(text)[0] if channel == "telegram_user" else text
        if utf16_len(visible) > 1024:
            return "Подпись к вложению длиннее 1024 единиц UTF-16. Сократи её перед отправкой."
    if channel == "zalo":
        # The receiver limits the complete JSON request. Preview has no address, so reserve the longest one.
        kind, _, ident = (recipient or "group:" + "0" * 30).strip().partition(":")
        body = json.dumps({"kind": kind, "id": ident, "text": text}, ensure_ascii=False, separators=(",", ":"))
        if len(body.encode()) > _SOCKET_BYTES:
            return "Сообщение не помещается в запрос Zalo. Раздели текст перед отправкой."
    return ""


def add_figures(result: dict[str, Any], items: list[tuple[str, float]], *, markup: str,
                purpose: str, caption: bool) -> None:
    channel = result["channel"]
    bars = len(items) > 1 and purpose in ("report", "post")

    def figures(style: str) -> str:
        if bars:
            return outgoing_format.chart(items, channel=channel, markup=style)
        separator = "<br>" if style == "html" and channel in ("email", "dashboard") else "\n"
        return separator.join(f"{escape(k) if style == 'html' else k} — {v}" for k, v in items)

    join = "<br><br>" if markup == "html" and channel in ("email", "dashboard") else "\n\n"
    section = figures(markup)
    if bars and size_issue(result["text"] + join + section, channel, caption=caption):
        bars = False
        section = figures(markup)
    if channel == "email":
        result["plain"] += "\n\n" + figures("plain")
        result["html"] += join + section
        result["text"] = result["html"]
    else:
        result["text"] += join + section
    result["figures"] = "chart" if bars else "labels"
