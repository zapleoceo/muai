"""Один тяжёлый дозаполнитель Gmail за раз: общий advisory-lock.

Дозаполнение цепочек (V1), текста вложений и денежных фактов (V2) читают одни и те же
письма и квоту Gmail. Лок держится на отдельном соединении, пока идёт прогон; второй
прогон не ждёт, а сообщает, что занято.
"""
from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import text

from vera_shared.db.engine import get_engine

#: Произвольная константа: «backfill писем Gmail».
GMAIL_BACKFILL_KEY = 7_203_098


class BackfillBusy(RuntimeError):
    """Другой дозаполнитель уже идёт."""


@asynccontextmanager
async def exclusive_backfill(key: int = GMAIL_BACKFILL_KEY) -> AsyncIterator[None]:
    async with get_engine().connect() as conn:
        got = (await conn.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": key})).scalar()
        if not got:
            raise BackfillBusy("уже идёт другое дозаполнение писем (advisory lock)")
        try:
            yield
        finally:
            await conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": key})
