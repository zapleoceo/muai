"""SQL боевых оферов: эпоха задачи, оферы раунда, открытые оферы исполнителя."""
from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_office_dispatch import OfficeTaskDispatchRow
from vera_shared.db.models_office_offers import OfficeOfferRow
from vera_shared.office.dispatch.shadow_repo import START_EPOCH


async def dispatch_epoch(s: AsyncSession, room: str, task_id: str, *,
                         create: bool) -> int | None:
    """Текущая эпоха оферов; create=True — боевой проход заводит строку (эпоха 1)."""
    row = await s.get(OfficeTaskDispatchRow, (room, task_id))
    if row is None and create:
        row = OfficeTaskDispatchRow(room=room, task_id=task_id, offer_epoch=START_EPOCH)
        s.add(row)
        await s.flush()
    return row.offer_epoch if row else None


async def task_offers(s: AsyncSession, room: str, task_id: str,
                      epoch: int) -> Sequence[OfficeOfferRow]:
    return (await s.execute(select(OfficeOfferRow).where(
        OfficeOfferRow.room == room, OfficeOfferRow.task_id == task_id,
        OfficeOfferRow.offer_epoch == epoch).order_by(OfficeOfferRow.round)
        .with_for_update())).scalars().all()


async def offer_address(s: AsyncSession, offer_id: str) -> tuple[str, str, str] | None:
    """(room, task_id, executor_id) без загрузки объекта: сам офер читается под блокировкой."""
    row = (await s.execute(select(OfficeOfferRow.room, OfficeOfferRow.task_id,
                                  OfficeOfferRow.executor_id)
                           .where(OfficeOfferRow.offer_id == offer_id))).one_or_none()
    return (row[0], row[1], row[2]) if row is not None else None


async def offer_for_update(s: AsyncSession, offer_id: str) -> OfficeOfferRow | None:
    return await s.get(OfficeOfferRow, offer_id, with_for_update=True,
                       populate_existing=True)


async def withdraw_open(s: AsyncSession, room: str, task_id: str, now: datetime,
                        reason: str) -> int:
    """Отзывает ещё не отвеченные оферы задачи (задачу взяли иначе или канарейку сняли)."""
    result = await s.execute(update(OfficeOfferRow).where(
        OfficeOfferRow.room == room, OfficeOfferRow.task_id == task_id,
        OfficeOfferRow.state == "sent").values(state="withdrawn", reason=reason,
                                                answered_at=now))
    return result.rowcount or 0
