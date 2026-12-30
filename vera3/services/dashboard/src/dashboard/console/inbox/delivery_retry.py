"""Legacy failed deliveries return to automatic recovery."""
from __future__ import annotations

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.inbox.wake import FAILED
from vera_shared.office.intake_common import office_room


async def renewed(db: AsyncSession, job: Item, task: Task) -> bool:
    """An old exhausted delivery is eligible again without a manual action."""
    return job.body.get("state") == FAILED


async def retry_delivery(task_id: str) -> dict[str, bool]:
    """The operation of the Pult for a card whose delivery stopped after errors."""
    from dashboard.console.inbox import delivery_recovery

    if not await delivery_recovery.recheck_delivery(office_room(), task_id, manual=True):
        raise HTTPException(409, "Доставку этой карточки не нужно или нельзя повторить")
    return {"queued": True}
