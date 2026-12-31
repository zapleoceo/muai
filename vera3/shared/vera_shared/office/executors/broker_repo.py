"""SQL серверного исполнителя брокера: офер с задачей и незакрытая постановка прогона."""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any

from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_office_offers import OfficeOfferRow
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.office.dispatch.retry_repo import without_give_up
from vera_shared.office.executors.broker_answers import run_answers
from vera_shared.office.executors.broker_marks import (
    BROKER_PREFIX,
    open_mark,
    submitted_card,
    submitted_model,
    submitted_rework,
    submitter_of,
)
from vera_shared.office.executors.broker_port import BrokerRunRequest
from vera_shared.office.executors.broker_return_kinds import Rework
from vera_shared.office.executors.broker_returns import pickup_returns
from vera_shared.office.executors.broker_run_state import ModelPick
from vera_shared.office.executors.broker_run_store import rework_of, stored_request
from vera_shared.office.full_brief import whole_step
from vera_shared.room.comments import comment_texts
from vera_shared.room.task_view import brief_apart

#: текст карточки, с которым ставился прогон: по нему видно правку, и им повторяется постановка
CARD_FIELDS = ("project", "title", "next_action", "note")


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
    personal: bool | None = None
    #: доработка после проверки: прошлая сдача (broker_return_state.PickupReturns.rework_brief)
    rework: Rework | None = None
    #: вопросы с непрочитанными ответами и точная версия последнего ответа каждого вопроса
    answers: tuple[dict[str, Any], ...] = ()
    steps: tuple[dict[str, Any], ...] = ()
    #: ТЗ, если в шаге его уже нет, и комментарии владельца
    brief: str | None = None
    comments: tuple[str, ...] = ()


@dataclass(frozen=True)
class Submission:
    """Незакрытая постановка; run_id нет — ответ брокера не записан.

    changed — текст карточки с тех пор правил не Офис; retaken — её брал другой держатель;
    principal — кто её поставил; pick — с какой моделью; rework — с какой доработкой;
    request — точный запрос (broker_run_store), у старых записей его нет."""
    state: str
    key: str
    run_id: int | None
    repo: str | None
    card: dict[str, Any] | None = None
    changed: bool = False
    retaken: bool = False
    principal: str | None = None
    pick: ModelPick | None = None
    rework: Rework | None = None
    request: BrokerRunRequest | None = None


def card_of(task: OfferedTask) -> dict[str, Any]:
    return {name: getattr(task, name) for name in CARD_FIELDS}


async def _same_text(s: AsyncSession, task: OfferedTask, card: dict[str, Any] | None) -> bool:
    if card is None or any(getattr(task, name) != card.get(name)
                           for name in CARD_FIELDS if name != "note"):
        return False
    note = without_give_up(task.note)
    if note == without_give_up(card.get("note")):
        return True
    ev = RoomTaskEventRow  # освобождение само пишет заметку: это не правка человека
    return note == await s.scalar(select(ev.text).where(
        ev.room == task.room, ev.task_id == task.task_id, ev.kind == "released",
        ev.agent.startswith(BROKER_PREFIX)).order_by(ev.id.desc()).limit(1))


async def _taken_since(s: AsyncSession, mark: RoomTaskEventRow) -> bool:
    ev = RoomTaskEventRow
    return bool(await s.scalar(select(exists().where(
        ev.room == mark.room, ev.task_id == mark.task_id, ev.id > mark.id,
        ev.kind.in_(("claimed", "handoff_accept", "rebind")),
        ev.agent.is_not(None), ~ev.agent.startswith(BROKER_PREFIX)))))


async def open_submission(s: AsyncSession, task: OfferedTask) -> Submission | None:
    """Постановка, судьбу которой Офис не довёл до карточки; None — новый прогон безопасен."""
    row = await open_mark(s, task.room, task.task_id)
    if row is None or row.data is None:
        return None
    mark = row.data["broker_run"]
    card = await submitted_card(s, row)
    submitter = submitter_of(row)
    model = await submitted_model(s, row)
    rework = await submitted_rework(s, row)
    return Submission(mark["state"], mark["key"], mark.get("run_id"), mark.get("repo"), card,
                      changed=not await _same_text(s, task, card),
                      retaken=bool(mark.get("retaken")) or await _taken_since(s, row),
                      principal=submitter,
                      pick=ModelPick(**model) if model else None,
                      rework=rework_of(rework), request=await stored_request(s, mark["key"]))


async def offered_task(s: AsyncSession, executor_id: str, offer_id: str) -> OfferedTask | None:
    row = (await s.execute(
        select(OfficeOfferRow.offer_epoch, OfficeOfferRow.room, OfficeOfferRow.task_id,
               RoomTaskRow.project, RoomTaskRow.title, RoomTaskRow.note,
               RoomTaskRow.next_action, RoomTaskRow.personal, RoomTaskRow)
        .join(RoomTaskRow, (RoomTaskRow.room == OfficeOfferRow.room)
              & (RoomTaskRow.task_id == OfficeOfferRow.task_id))
        .where(OfficeOfferRow.offer_id == offer_id,
               OfficeOfferRow.executor_id == executor_id))).one_or_none()
    if row is None:
        return None
    *fields, task = row
    found = OfferedTask(offer_id, *fields, steps=tuple(task.steps or ()))
    return replace(found, next_action=await whole_step(s, found.room, found.task_id, found.next_action),
                   rework=(await pickup_returns(s, found.room, found.task_id)).rework_brief(),
                   answers=await run_answers(s, task), brief=brief_apart(task),
                   comments=await comment_texts(s, task))
