"""A free card may wait until DOT and Duet compare it with the owner's new answer (`inbox.new_answer`).

A finished check lets the card go as any finished dependency does. A cancelled one never becomes `done`, so its
cancellation takes the wait off, else nobody would ever start the card."""
from __future__ import annotations

from sqlalchemy import String, cast, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.room.task_events import record_event
from vera_shared.room.task_status import FINAL_STATUSES
from vera_shared.timeutil import utc_naive_now

PREFIX = "inbox-answer-"


def check_id(event_id: int) -> str:
    """No "vera-inbox-" in it: that prefix means the first card of an input."""
    return f"{PREFIX}{event_id}"


async def let_go(db: AsyncSession, check: Task, agent: str) -> None:
    """The check is cancelled, its row is locked by the caller."""
    if not check.task_id.startswith(PREFIX):
        return
    waiting = await db.scalars(select(Task).where(
        Task.room == check.room, Task.status.not_in(FINAL_STATUSES),
        cast(Task.depends_on, String).contains(check.task_id, autoescape=True)).order_by(Task.task_id).with_for_update())
    for card in waiting:
        if check.task_id not in card.depends_on:  # a longer number with the same beginning
            continue
        card.depends_on = [dep for dep in card.depends_on if dep != check.task_id]
        card.updated_at = utc_naive_now()
        await record_event(db, room=card.room, task_id=card.task_id, kind="metadata_updated", agent=agent,
                           data={"depends_on": card.depends_on},
                           text=f"Сверка {check.task_id} отменена, карточка больше её не ждёт")
