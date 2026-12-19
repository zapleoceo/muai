"""Строка источника под ответом поиска: человеческий заголовок вместо сырого письма."""
from __future__ import annotations


from dashboard.event_text import (
    EventLine,
    snippet_of,
)

SOURCES_SHOWN = 5
TITLE_FROM_BODY_CHARS = 70




def headline(source: str, line: EventLine, title: str) -> str:
    if source == "gmail" and line.subject:
        sender = f" · от {line.who}" if line.who else ""
        return f"{line.subject}{sender}"
    parts = [p for p in (line.who, line.venue) if p]
    if parts:
        return " · ".join(parts)
    # Источники без автора и места (память агента) отличаются только текстом.
    return snippet_of(line.body, TITLE_FROM_BODY_CHARS) or title
