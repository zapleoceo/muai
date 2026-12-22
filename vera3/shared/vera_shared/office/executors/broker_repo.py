"""Чтение офера с задачей для серверного исполнителя брокера (только SQL)."""
from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_office_offers import OfficeOfferRow
from vera_shared.db.models_room import RoomTaskRow


@dataclass(frozen=True)
class OfferedTask:
    offer_id: str
    offer_epoch: int
    room: str
    task_id: str
    project: str | None
    title: str | None
    note: str | None
    next_action: str | None = None


async def offered_task(s: AsyncSession, executor_id: str, offer_id: str) -> OfferedTask | None:
    row = (await s.execute(
        select(OfficeOfferRow.offer_epoch, OfficeOfferRow.room, OfficeOfferRow.task_id,
               RoomTaskRow.project, RoomTaskRow.title, RoomTaskRow.note,
               RoomTaskRow.next_action)
        .join(RoomTaskRow, (RoomTaskRow.room == OfficeOfferRow.room)
              & (RoomTaskRow.task_id == OfficeOfferRow.task_id))
        .where(OfficeOfferRow.offer_id == offer_id,
               OfficeOfferRow.executor_id == executor_id))).one_or_none()
    if row is None:
        return None
    return OfferedTask(offer_id, *row)
