"""Статусы карточки Офиса и их группы. Модуль без зависимостей: его берут и запросы, и сервисы."""
from __future__ import annotations

OPEN, IN_PROGRESS, BLOCKED, DONE, CANCELLED = "open", "in_progress", "blocked", "done", "cancelled"
STATUSES = (OPEN, IN_PROGRESS, BLOCKED, DONE, CANCELLED)
LIVE_STATUSES = (OPEN, IN_PROGRESS, BLOCKED)
#: Держатель ставит сам, не отпуская карточку.
HELD_STATUSES = (IN_PROGRESS, BLOCKED)
#: Держатель ставит, отпуская карточку.
RELEASE_STATUSES = (OPEN, DONE, BLOCKED)
FINAL_STATUSES = (DONE, CANCELLED)
