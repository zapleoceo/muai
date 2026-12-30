"""Исходная просьба для журнала и защита от повтора при неясном исходе."""
from __future__ import annotations

from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.intake_common import CLOSED
from vera_shared.office.outbound_journal import _uncertain
from vera_shared.office.outbound_message import SendRefused
from vera_shared.office.owner_task import owner_words


async def _one_at_a_time(db: AsyncSession, digest: str) -> None:
    """Две карточки не начнут одно сообщение вместе. Берётся после строки карточки, до конца транзакции."""
    if db.get_bind().dialect.name == "postgresql":
        await db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                         {"key": f"outbound:{digest}"})


async def _agent_may(db: AsyncSession, row: RoomTaskRow, send: dict[str, Any]) -> None:
    """Не начинать дубликат доставки с неизвестным исходом."""
    await _one_at_a_time(db, send["digest"])
    if await _uncertain(db, row.room, row.task_id, send["key"], send["digest"]):
        raise SendRefused("earlier_attempt_unknown_check_history")


async def _open_words(db: AsyncSession, row: RoomTaskRow) -> str | None:
    return None if row.status in CLOSED else await owner_words(db, row)


async def words_of(room: str, task_id: str) -> str | None:
    """Исходная просьба владельца для проверяющего; None — карточка не его или закрыта."""
    async with get_session() as db:
        row = await db.get(RoomTaskRow, (room, task_id))
        return await _open_words(db, row) if row else None
