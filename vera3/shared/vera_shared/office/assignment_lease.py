"""Проверка назначения исполнителя без выдачи содержимого карточки."""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.room.task_status import IN_PROGRESS
from vera_shared.timeutil import utc_naive_now


async def assignment_active(
    db: AsyncSession, *, room: str, task_id: str, project: str, role: str, fence: int,
) -> bool:
    """Совпадает ли назначение с текущей действующей арендой в Офисе."""
    if type(fence) is not int:
        return False
    query = select(
        select(Task.task_id).where(
            Task.room == room, Task.task_id == task_id, Task.project == project,
            Task.status == IN_PROGRESS, Task.lease_holder == role, Task.fencing_token == fence,
            Task.lease_until > utc_naive_now(),
        ).exists()
    )
    return bool(await db.scalar(query))
