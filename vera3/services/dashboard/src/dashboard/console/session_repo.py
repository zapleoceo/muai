"""Отозванные входы пульта: sid → когда отозван. Таблица живёт дольше процесса."""
from __future__ import annotations

from datetime import timedelta

from sqlalchemy import delete
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleRevokedSessionRow
from vera_shared.timeutil import utc_naive_now


async def is_revoked(sid: str) -> bool:
    async with get_session() as s:
        return await s.get(ConsoleRevokedSessionRow, sid) is not None


async def revoke(sid: str, *, keep_s: int) -> None:
    """INSERT … ON CONFLICT DO NOTHING: повторный и параллельный выход одного sid безопасны.

    Заодно убираются записи старше полного срока сессии — такие куки и так мертвы.
    """
    now = utc_naive_now()
    async with get_session() as s:
        await s.execute(delete(ConsoleRevokedSessionRow)
                        .where(ConsoleRevokedSessionRow.revoked_at < now - timedelta(seconds=keep_s)))
        insert = pg_insert if s.bind.dialect.name == "postgresql" else sqlite_insert
        await s.execute(insert(ConsoleRevokedSessionRow).values(sid=sid, revoked_at=now)
                        .on_conflict_do_nothing(index_elements=["sid"]))
        await s.commit()
