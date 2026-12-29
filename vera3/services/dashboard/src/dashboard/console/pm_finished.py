"""A stopped card whose work is done lacks nothing: PM tells the one who ordered it to close it."""
from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office import pm_engine
from vera_shared.room.messages import add_message
from vera_shared.room.source_kind import SERVICE
from vera_shared.room.task_events import record_event

#: These open cards but read no messages, DOT closes such a card.
_SILENT = ("office_dashboard", "intake", pm_engine.PM)
_CLOSER = "dot"


def closer(task: Task) -> str:
    author = task.created_by or ""
    return _CLOSER if not author or author in _SILENT or author.startswith("svc-") else author


async def hand_over(db: AsyncSession, task: Task, block: int, result: str) -> None:
    """Under the card lock. The card stays blocked: only its author knows whether the result is enough."""
    who = closer(task)
    text = f"Работа по заданию закончена, доработка не нужна: {result}"
    await record_event(db, room=task.room, task_id=task.task_id, kind="metadata_updated", agent=pm_engine.PM,
                       source_kind=SERVICE, fencing_token=task.fencing_token, text=f"{text}\nЗакрыть карточку: {who}.",
                       data={"action": "pm_finished", "block": block, "to": who})
    await add_message(db, room=task.room, message_id=f"pm-finished-{block}", from_agent=pm_engine.PM, to_agent=who,
                      task_id=task.task_id, status="request",
                      body=f"{text}\nСверь итог с заданием и закрой карточку {task.task_id}. Если нужно продолжить, верни её в очередь.")
