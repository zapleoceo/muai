"""Отозванные входы пульта: sid → когда отозван. Таблица живёт дольше процесса."""
from __future__ import annotations

from datetime import timedelta

from sqlalchemy import delete
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleRevokedSessionRow
from vera_shared.timeutil import utc_naive_now


async def is_revoked(sid: str) -> bool:
    async with get_session() as s:
        return await s.get(ConsoleRevokedSessionRow, sid) is not None


async def revoke(sid: str, *, keep_s: int) -> None:
    """Записать отзыв; заодно убрать записи старше полного срока сессии — такие куки и так мертвы."""
    now = utc_naive_now()
    async with get_session() as s:
        await s.execute(delete(ConsoleRevokedSessionRow)
                        .where(ConsoleRevokedSessionRow.revoked_at < now - timedelta(seconds=keep_s)))
        if await s.get(ConsoleRevokedSessionRow, sid) is None:
            s.add(ConsoleRevokedSessionRow(sid=sid, revoked_at=now))
        await s.commit()
