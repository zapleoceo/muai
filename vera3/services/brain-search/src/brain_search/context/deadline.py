"""Дедлайн ответа контекста: каждая часть получает остаток бюджета, опоздавшая — пустая.

Агент (диспетчер Входящих, Финансы) ждёт контекст не дольше `budget_ms`. Часть, не
уложившаяся в остаток, отдаёт пустое значение и помечает ответ `degraded`; сам вызов
не падает. Postgres ограничивается тем же остатком (statement_timeout), чтобы
опоздавший запрос не продолжал грузить базу после ответа.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from time import monotonic
from typing import TypeVar

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

log = logging.getLogger(__name__)
T = TypeVar("T")

#: Ниже этого запрос в базу не начинаем: ответ всё равно опоздает.
MIN_STATEMENT_MS = 50
_TIMEOUT_SQL = text("SELECT set_config('statement_timeout', :ms, true)")


class Deadline:
    def __init__(self, budget_ms: int) -> None:
        self._end = monotonic() + budget_ms / 1000
        self.degraded = False

    def remaining_ms(self) -> int:
        return max(0, int((self._end - monotonic()) * 1000))

    async def limit(self, s: AsyncSession) -> None:
        """statement_timeout на транзакцию сессии = остаток бюджета."""
        if s.bind is not None and s.bind.dialect.name == "postgresql":
            await s.execute(_TIMEOUT_SQL, {"ms": str(max(MIN_STATEMENT_MS, self.remaining_ms()))})

    async def run(self, part: str, step: Callable[[], Awaitable[T]], fallback: T) -> T:
        left = self.remaining_ms()
        if left < MIN_STATEMENT_MS:
            self.degraded = True
            return fallback
        try:
            return await asyncio.wait_for(step(), left / 1000)
        except (TimeoutError, DBAPIError) as e:
            log.warning("контекст: часть %s не уложилась: %s", part, type(e).__name__)
            self.degraded = True
            return fallback
