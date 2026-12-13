"""SQL боевых оферов: эпоха задачи, оферы раунда, открытые оферы исполнителя."""
from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import and_, exists, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_office_dispatch import OfficeTaskDispatchRow
from vera_shared.db.models_office_offers import OfficeOfferRow
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.dispatch.shadow_repo import START_EPOCH


async def dispatch_row(s: AsyncSession, room: str, task_id: str) -> OfficeTaskDispatchRow:
    """Строка эпохи для боевого прохода: заводится при первом офере (эпоха 1)."""
    row = await s.get(OfficeTaskDispatchRow, (room, task_id), populate_existing=True)
    if row is None:
        row = OfficeTaskDispatchRow(room=room, task_id=task_id, offer_epoch=START_EPOCH)
        s.add(row)
        await s.flush()
    return row


async def dispatch_epoch(s: AsyncSession, room: str, task_id: str, *,
                         create: bool) -> int | None:
    """Текущая эпоха оферов; create=True — боевой проход заводит строку (эпоха 1)."""
    if create:
        return (await dispatch_row(s, room, task_id)).offer_epoch
    row = await s.get(OfficeTaskDispatchRow, (room, task_id), populate_existing=True)
    return row.offer_epoch if row else None


def advance_epoch(row: OfficeTaskDispatchRow, now: datetime) -> int:
    """Новая эпоха с момента now: оферы и Accepted прошлой эпохи больше не действуют."""
    row.offer_epoch += 1
    row.updated_at = now
    return row.offer_epoch


async def reopened(s: AsyncSession, room: str, *, since: datetime, now: datetime,
                   limit: int) -> list[str]:
    """Свободные open-задачи, уже бывшие в боевом проходе: принятые в текущей эпохе
    (их аренда кончилась — задачу вернули в open) или с эпохой, начатой внутри окна.
    Окно по created_at их не видит, если задача старше WINDOW."""
    accepted = exists().where(
        OfficeOfferRow.room == OfficeTaskDispatchRow.room,
        OfficeOfferRow.task_id == OfficeTaskDispatchRow.task_id,
        OfficeOfferRow.offer_epoch == OfficeTaskDispatchRow.offer_epoch,
        OfficeOfferRow.state == "accepted")
    rows = await s.execute(select(RoomTaskRow.task_id).join(OfficeTaskDispatchRow, and_(
        OfficeTaskDispatchRow.room == RoomTaskRow.room,
        OfficeTaskDispatchRow.task_id == RoomTaskRow.task_id)).where(
        RoomTaskRow.room == room, RoomTaskRow.status == "open",
        or_(RoomTaskRow.lease_until.is_(None), RoomTaskRow.lease_until <= now),
        or_(accepted, and_(OfficeTaskDispatchRow.offer_epoch > START_EPOCH,
                           OfficeTaskDispatchRow.updated_at >= since)),
    ).order_by(OfficeTaskDispatchRow.updated_at).limit(limit))
    return list(rows.scalars())


async def task_offers(s: AsyncSession, room: str, task_id: str,
                      epoch: int) -> Sequence[OfficeOfferRow]:
    return (await s.execute(select(OfficeOfferRow).where(
        OfficeOfferRow.room == room, OfficeOfferRow.task_id == task_id,
        OfficeOfferRow.offer_epoch == epoch).order_by(OfficeOfferRow.round)
        .with_for_update())).scalars().all()


async def earlier_acceptors(s: AsyncSession, room: str, task_id: str, epoch: int) -> set[str]:
    return set((await s.execute(select(OfficeOfferRow.executor_id).where(
        OfficeOfferRow.room == room, OfficeOfferRow.task_id == task_id,
        OfficeOfferRow.offer_epoch < epoch, OfficeOfferRow.state == "accepted"))).scalars())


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
