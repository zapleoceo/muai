"""SQL серверного исполнителя брокера: офер с задачей и незакрытая постановка прогона."""
from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_office_offers import OfficeOfferRow
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow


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


@dataclass(frozen=True)
class Submission:
    """Последняя постановка прогона по карточке; run_id нет — ответ брокера не записан."""
    state: str
    key: str
    run_id: int | None
    repo: str | None


async def open_submission(s: AsyncSession, room: str, task_id: str) -> Submission | None:
    """Постановка, судьбу которой Офис не довёл до карточки; None — новый прогон безопасен.

    Освобождение карточки после `submitting` и `settled` закрывает постановку: итог или просьба
    о сверке уже в заметке. `started` без `settled` не закрывает ничто, прогон мог закончиться."""
    ev = RoomTaskEventRow
    row = await s.scalar(select(ev).where(
        ev.room == room, ev.task_id == task_id, ev.kind == "progress",
        ev.data[("broker_run", "state")].as_string().is_not(None),
    ).order_by(ev.id.desc()).limit(1))
    if row is None or row.data is None:
        return None
    mark = row.data["broker_run"]
    if mark["state"] != "started" and await s.scalar(select(exists().where(
            ev.room == room, ev.task_id == task_id, ev.kind == "released",
            ev.fencing_token == row.fencing_token, ev.id > row.id))):
        return None
    return Submission(mark["state"], mark["key"], mark.get("run_id"), mark.get("repo"))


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
