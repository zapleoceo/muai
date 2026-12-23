"""Подписи статусов событий и курсор страницы для «Вера» → «События» (`console/vera/events.py`)."""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any

PAGE_STEP = 50

# events.triage_status → (эмодзи, пояснение).
TRIAGE_STATUS_INFO: dict[str, tuple[str, str]] = {
    "done": ("✓", "обработано триажем (важность/проект/темы проставлены)"),
    "pending": ("⏳", "ждёт очереди на обработку триажем"),
    "processing": ("⏳", "обрабатывается прямо сейчас"),
    "error": ("✗", "ошибка при обработке, будет повторная попытка (см. triage_error)"),
    "dead": ("☠", "превышено число попыток — требует ручного разбора"),
    "superseded": ("≈", "заменено похожим более новым событием (семантический дедуп)"),
    "media_pending": ("🖼", "медиа (фото/голос) ждёт vision/распознавания через брокер"),
    "hidden": ("⊘", "скрыто владельцем через MCP (hide_event): не попадает в поиск и выдачи"),
}
STATUS_LABEL: dict[str, str] = {
    "done": "обработано", "pending": "ждёт обработки", "processing": "обрабатывается",
    "error": "ошибка, повторим", "dead": "требует разбора",
    "superseded": "заменено новым", "media_pending": "ждёт распознавания медиа",
    "hidden": "скрыто",
}


def cursor_of(row: Mapping[str, Any]) -> str:
    return f'{row["occurred_at"].isoformat()}_{row["id"]}'


def parse_cursor(raw: str) -> tuple[datetime, int] | None:
    stamp, _, ident = raw.rpartition("_")
    try:
        return datetime.fromisoformat(stamp), int(ident)
    except ValueError:
        return None
