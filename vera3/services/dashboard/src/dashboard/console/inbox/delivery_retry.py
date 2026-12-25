"""A delivery that used up its attempts starts again by hand, or when the card is free or has another executor."""
from __future__ import annotations

from datetime import datetime

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.inbox.wake import FAILED
from vera_shared.office.intake_common import office_room

FREED = ("released", "lease_expired", "unblocked", "resumed")


async def renewed(db: AsyncSession, job: Item, task: Task) -> bool:
    """The card has changed since the last failure, so the cause may be gone."""
    body = job.body
    if body.get("state") != FAILED or not body.get("failed_at"):
        return False
    if "failed_for" in body and body["failed_for"] != task.responsible:
        return True
    return bool(await db.scalar(select(Event.id).where(
        Event.room == task.room, Event.task_id == task.task_id, Event.kind.in_(FREED),
        Event.at > datetime.fromisoformat(body["failed_at"])).limit(1)))


async def retry_delivery(task_id: str) -> dict[str, bool]:
    """The operation of the Pult for a card whose delivery stopped after errors."""
    from dashboard.console.inbox import delivery_recovery

    if not await delivery_recovery.recheck_delivery(office_room(), task_id, manual=True):
        raise HTTPException(409, "Доставку этой карточки не нужно или нельзя повторить")
    return {"queued": True}
