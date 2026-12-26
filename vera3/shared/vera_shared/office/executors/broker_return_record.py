"""Запись временного возврата: при самоподборе офера нет, причину хранит журнал карточки."""
from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.room.source_kind import SERVICE
from vera_shared.room.task_events import record_event

RETURNED = "broker_returned"


async def record_return(s: AsyncSession, room: str, task_id: str, principal: str, fencing: int,
                        code: str) -> None:
    await record_event(s, room=room, task_id=task_id, kind="watchdog_action", agent=principal,
                       fencing_token=fencing, source_kind=SERVICE,
                       text=f"{principal} вернул карточку по временной причине: {code}",
                       data={"action": RETURNED, "code": code})
