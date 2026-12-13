"""Проекты, скрытые из пульта владельца (CONSOLE_HIDDEN_PROJECTS); история в БД не трогается."""
from __future__ import annotations

import os

from dashboard.console.areas import normalize

HIDDEN_ENV = "CONSOLE_HIDDEN_PROJECTS"


def hidden_projects() -> frozenset[str]:
    """Список читается на каждый запрос: смена env не требует перезапуска кода."""
    raw = os.environ.get(HIDDEN_ENV, "")
    return frozenset(normalize(part) for part in raw.split(",") if part.strip())


def is_hidden(project: str | None, task_id: str, hidden: frozenset[str]) -> bool:
    """Скрыта, если проект совпал (без регистра и разделителей) или task_id начинается на «ИМЯ-»."""
    if not hidden:
        return False
    if project and normalize(project) in hidden:
        return True
    prefix = task_id.split("-", 1)[0] if "-" in task_id else ""
    return bool(prefix) and normalize(prefix) in hidden
