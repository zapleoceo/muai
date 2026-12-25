"""Таблица закрытых входов: sha256 номера входа и общая отметка «Выйти везде»."""
from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta

from sqlalchemy import delete, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ClosedSessionRow, ConsoleRevokedSessionRow
from vera_shared.timeutil import utc_naive_now

ALL = "all"
KEEP = timedelta(days=31)  # дольше самого долгого входа (30 дней)
LOCK_KEY = 147_903_001  # выдача входа и выход идут по одному


async def find(key: str, console_sid: str = "") -> tuple[bool, datetime | None]:
    """(закрыт ли этот вход, время последнего «Выйти везде») одним запросом.

    console_sid ищется и в прежней таблице 081: там выходы, записанные до миграции 147."""
    async with get_session() as s:
        return await _find(s, key, console_sid)


async def admit[T](key: str, decide: Callable[[bool, datetime | None], T]) -> T:
    """Ответ `find` и решение о новом входе под общим замком с `revoke`."""
    async with get_session() as s:
        await _lock(s)
        return decide(*await _find(s, key, ""))


async def revoke(key: str, at: Callable[[], datetime] = utc_naive_now, console_sid: str = "") -> datetime:
    """Повторный и параллельный выход безопасны. Время берётся уже под замком. Старше KEEP удаляется.

    console_sid пишется и в прежнюю таблицу 081: её читает прошлая версия кода после отката."""
    async with get_session() as s:
        await _lock(s)
        now, closed_at = utc_naive_now(), at()
        await s.execute(delete(ClosedSessionRow).where(ClosedSessionRow.closed_at < now - KEEP))
        insert = pg_insert if s.bind.dialect.name == "postgresql" else sqlite_insert
        row = insert(ClosedSessionRow).values(session_sha256=key, closed_at=closed_at)
        await s.execute(row.on_conflict_do_update(
            index_elements=["session_sha256"], set_={"closed_at": row.excluded.closed_at}))
        if console_sid:
            await s.execute(delete(ConsoleRevokedSessionRow).where(ConsoleRevokedSessionRow.revoked_at < now - KEEP))
            await s.execute(insert(ConsoleRevokedSessionRow).values(sid=console_sid, revoked_at=now)
                            .on_conflict_do_nothing(index_elements=["sid"]))
        await s.commit()
    return closed_at


async def _lock(s: AsyncSession) -> None:
    if s.bind.dialect.name == "postgresql":
        await s.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": LOCK_KEY})


async def _find(s: AsyncSession, key: str, console_sid: str) -> tuple[bool, datetime | None]:
    query = select(ClosedSessionRow.session_sha256, ClosedSessionRow.closed_at).where(
        ClosedSessionRow.session_sha256.in_([key, ALL]))
    if console_sid:
        query = query.union_all(select(ConsoleRevokedSessionRow.sid, ConsoleRevokedSessionRow.revoked_at)
                                .where(ConsoleRevokedSessionRow.sid == console_sid))
    found = {row[0]: row[1] for row in (await s.execute(query)).all()}
    return bool(found.keys() - {ALL}), found.get(ALL)
