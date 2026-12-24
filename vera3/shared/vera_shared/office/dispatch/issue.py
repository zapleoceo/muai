"""Запись одного офера: срок по окну раунда, событие offer_sent. Общая для обычных раундов
(live.py) и повторов после временного отказа (retry.py). Вызывается под блокировкой строки
задачи; офер по-прежнему ничего не выдаёт — задачу даёт только CAS office_accept."""
from __future__ import annotations

import secrets
from datetime import datetime, timedelta
from typing import TypeGuard

from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_office_offers import OfficeOfferRow
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.dispatch.offer_batches import announce
from vera_shared.office.dispatch.schedule import LAST_ROUND, due_at
from vera_shared.room.task_events import record_event

#: срок офера последнего раунда: дальше задачу ведёт сторож (E6)
LAST_OFFER_TTL = timedelta(seconds=5)


def offer_deadline(start: datetime, round_no: int) -> datetime:
    if round_no < LAST_ROUND:
        return due_at(start, round_no + 1)
    return due_at(start, round_no) + LAST_OFFER_TTL


def awaits_executor(row: RoomTaskRow | None, now: datetime) -> TypeGuard[RoomTaskRow]:
    return bool(row is not None and row.status == "open"
                and not (row.lease_until and row.lease_until > now))


async def issue_offer(s: AsyncSession, task: RoomTaskRow, target: str, epoch: int,
                      round_no: int, start: datetime, now: datetime, *,
                      retry: int | None = None) -> None:
    """retry — номер повтора: по нему журнал узнаёт эпоху повтора и считает предел."""
    offer = OfficeOfferRow(offer_id=f"of_{secrets.token_hex(12)}", room=task.room,
                           task_id=task.task_id, executor_id=target, round=round_no,
                           offer_epoch=epoch, state="sent", sent_at=now,
                           expires_at=offer_deadline(start, round_no))
    s.add(offer)
    data = {**offer_data(offer), **await announce(s, task, target)}
    if retry is not None:
        data["retry"] = retry
    await record_event(s, room=task.room, task_id=task.task_id, kind="offer_sent", data=data)


def offer_data(o: OfficeOfferRow) -> dict[str, object]:
    return {"offer_id": o.offer_id, "offer_epoch": o.offer_epoch,
            "executor_id": o.executor_id, "round": o.round}
