"""PM closes completed work in the same transaction as its decision."""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office import pm_engine
from vera_shared.office.auto_release import ACTION, DEPLOYED, NAME
from vera_shared.room.source_kind import SERVICE
from vera_shared.room.task_events import record_event
from vera_shared.room.task_lifecycle import release_held


async def has_release_remainder(db: AsyncSession, block: Event) -> bool:
    """Auto-release blocks only for an explicit remainder after confirming the deployment."""
    if block.agent != NAME or block.kind != "released" or (block.data or {}).get("status") != "blocked":
        return False
    return bool(await db.scalar(select(Event.id).where(
        Event.room == block.room, Event.task_id == block.task_id, Event.id < block.id,
        Event.fencing_token == block.fencing_token, Event.kind == "metadata_updated",
        Event.agent == NAME, Event.source_kind == SERVICE, Event.data["action"].as_string() == ACTION,
        Event.data["step"].as_string() == DEPLOYED).limit(1)))


async def complete(db: AsyncSession, task: Task, block: int, result: str, note: str) -> None:
    """The caller locks the card and rechecks the block before completing it."""
    await record_event(db, room=task.room, task_id=task.task_id, kind="metadata_updated", agent=pm_engine.PM,
                       source_kind=SERVICE, fencing_token=task.fencing_token,
                       text=f"Работа по заданию закончена, доработка не нужна: {result}",
                       data={"action": "pm_finished", "block": block})
    await release_held(db, task, status="done", note=note, owner_result=result)
