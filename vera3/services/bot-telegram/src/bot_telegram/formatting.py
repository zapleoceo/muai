"""Telegram answers and fallback entities share one escaped, length-checked version."""
from __future__ import annotations

import logging
import re
from html import unescape
from typing import Any

from vera_shared.telegram_text import MAX_UNITS, clip, utf16_len
from vera_shared.voice_help.chat_echo import visible_text

from bot_telegram.message_style import owner_html

TELEGRAM_MAX_CHARS = MAX_UNITS
log = logging.getLogger(__name__)
_ANCHOR = re.compile(r'<a href="([^"]+)">([^<]+)</a>')


def format_reply(raw_answer: str, provider: str | None, cost_usd: float,
                 n_results: int, n_history: int) -> str:
    """Keep diagnostics out of the owner's message. Never log the answer."""
    log.debug("Telegram reply provider=%r cost_usd=%.4f results=%d history=%d",
              provider, cost_usd, n_results, n_history)
    return owner_html(raw_answer or "(пустой ответ)", "reply")


def plain_fallback(html: str) -> tuple[str, dict[str, Any]]:
    """Rebuild text_link entities from our escaped anchors, without a second editing pass."""
    entities = []
    offset = previous = 0
    for found in _ANCHOR.finditer(html):
        offset += utf16_len(visible_text(html[previous:found.start()]))
        size = utf16_len(unescape(found[2]))
        entities.append({"type": "text_link", "offset": offset, "length": size, "url": unescape(found[1])})
        offset += size
        previous = found.end()
    return visible_text(html), {"entities": entities} if entities else {}


def format_error(exc: BaseException) -> str:
    """Текст ошибки для Telegram — БЕЗ HTML-тегов, всегда шлётся plain."""
    return clip(f"⚠ Ошибка: {exc}", 4000)
