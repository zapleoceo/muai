"""Advisory-замок Postgres уровня сессии: одну работу ведёт один процесс."""
from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import text

from vera_shared.db.engine import get_engine


@asynccontextmanager
async def try_advisory_lock(key: int) -> AsyncIterator[bool]:
    """True — замок взят и держится до выхода, False — его держит другой процесс, не ждём.

    Отдельное соединение в AUTOCOMMIT: открытой транзакции на время прохода нет
    (idle-in-transaction держал бы снимок и мешал вакууму). На не-Postgres (тесты) замка нет."""
    engine = get_engine()
    if engine.dialect.name != "postgresql":
        yield True
        return
    async with engine.connect() as conn:
        conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
        got = bool((await conn.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": key})).scalar_one())
        try:
            yield got
        finally:
            if got:
                await conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": key})
