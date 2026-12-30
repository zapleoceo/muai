"""PM closes completed work in the same transaction as its decision."""
from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office import pm_engine
from vera_shared.room.source_kind import SERVICE
from vera_shared.room.task_events import record_event
from vera_shared.room.task_lifecycle import release_held


async def complete(db: AsyncSession, task: Task, block: int, result: str, note: str) -> None:
    """The caller locks the card and rechecks the block before completing it."""
    await record_event(db, room=task.room, task_id=task.task_id, kind="metadata_updated", agent=pm_engine.PM,
                       source_kind=SERVICE, fencing_token=task.fencing_token,
                       text=f"Работа по заданию закончена, доработка не нужна: {result}",
                       data={"action": "pm_finished", "block": block})
    await release_held(db, task, status="done", note=note, owner_result=result)
