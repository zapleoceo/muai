"""Чужие слова в сообщении владельцу: одна строка без кодов, паролей и живых ссылок."""
from __future__ import annotations

import re

from vera_shared.ingest.event_text import one_line
from vera_shared.login_codes import holds_code
from vera_shared.redact_view import redact_view

HIDDEN = "в сообщении код или пароль, текст не показан"
_LINK = re.compile(r"(?:https?://|www\.)\S+|\b[\w-]+(?:\.[\w-]+)+/\S*", re.I)


def without_links(text: str, limit: int) -> str:
    return one_line(_LINK.sub("[ссылка]", redact_view(text)), limit)


def told(text: str, limit: int) -> str:
    """Одна строка сути. Текст с кодом или паролем не показывается совсем."""
    return HIDDEN if holds_code(text) else without_links(text, limit)
