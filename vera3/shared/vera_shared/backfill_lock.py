"""Один тяжёлый дозаполнитель Gmail за раз: общий advisory-lock.

Дозаполнение цепочек (V1), текста вложений и денежных фактов (V2) читают одни и те же
письма и квоту Gmail. Лок держится на отдельном соединении, пока идёт прогон; второй
прогон не ждёт, а сообщает, что занято.
"""
from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import text

from vera_shared.db.engine import allow_longer, get_engine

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
        # Соединение с замком стоит в открытой транзакции весь прогон (часы):
        # общий idle_in_transaction_session_timeout оборвал бы его и снял замок.
        await allow_longer(conn, idle_s=0)
        try:
            yield
        finally:
            await conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": key})
