"""Таблица закрытых входов: sha256 номера входа и общая отметка «Выйти везде»."""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ClosedSessionRow, ConsoleRevokedSessionRow
from vera_shared.timeutil import utc_naive_now

ALL = "all"
KEEP = timedelta(days=31)  # дольше самого долгого входа (30 дней)


async def find(key: str, console_sid: str = "") -> tuple[bool, datetime | None]:
    """(закрыт ли этот вход, время последнего «Выйти везде») одним запросом.

    console_sid ищется и в прежней таблице 081: там выходы, записанные до миграции 146."""
    query = select(ClosedSessionRow.session_sha256, ClosedSessionRow.closed_at).where(
        ClosedSessionRow.session_sha256.in_([key, ALL]))
    if console_sid:
        query = query.union_all(select(ConsoleRevokedSessionRow.sid, ConsoleRevokedSessionRow.revoked_at)
                                .where(ConsoleRevokedSessionRow.sid == console_sid))
    async with get_session() as s:
        found = {row[0]: row[1] for row in (await s.execute(query)).all()}
    return bool(found.keys() - {ALL}), found.get(ALL)


async def revoke(key: str, at: datetime | None = None, console_sid: str = "") -> None:
    """Повторный и параллельный выход безопасны. Заодно убираются записи старше KEEP.

    console_sid пишется и в прежнюю таблицу 081: её читает прошлая версия кода после отката."""
    now = utc_naive_now()
    async with get_session() as s:
        await s.execute(delete(ClosedSessionRow).where(ClosedSessionRow.closed_at < now - KEEP))
        insert = pg_insert if s.bind.dialect.name == "postgresql" else sqlite_insert
        row = insert(ClosedSessionRow).values(session_sha256=key, closed_at=at or now)
        await s.execute(row.on_conflict_do_update(
            index_elements=["session_sha256"], set_={"closed_at": row.excluded.closed_at}))
        if console_sid:
            await s.execute(delete(ConsoleRevokedSessionRow).where(ConsoleRevokedSessionRow.revoked_at < now - KEEP))
            await s.execute(insert(ConsoleRevokedSessionRow).values(sid=console_sid, revoked_at=now)
                            .on_conflict_do_nothing(index_elements=["sid"]))
        await s.commit()
