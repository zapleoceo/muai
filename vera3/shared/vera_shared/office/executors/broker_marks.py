"""След прогона брокера в журнале карточки (поле broker_run события progress): только чтение.
Нужен исполнителю, диспетчеру и воротам аренды, поэтому здесь нет других модулей исполнителя.

Правило «постановка не закрыта» одно на всех (`last_open`). `refused` (брокер точно ничего не
создал) и `checked` (прогон сверен или истёк срок сверки) закрывают её сами, `settled` — вместе с освобождением
карточки той же арендой. `submitting` и `started` закрывает `checked` по истечении срока сверки."""
from __future__ import annotations

import json
from hashlib import sha256
from typing import Any

from sqlalchemy import and_, exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow

BROKER_PREFIX = "broker-"
#: поле события `claimed` с моделью, под которую взята карточка
CLAIMED_MODEL = "run_model"
#: столько без единого ответа о событиях — прогон давно кончился по своему сроку (три часа,
#: BrokerRunRequest.wall_timeout_s)
UNREAD_MAX_S = 11_700
#: постановка закрыта после сверки либо по истечении срока
CHECKED = "checked"
_CLOSED = ("refused", CHECKED)
_STATE = ("broker_run", "state")
_KEY = ("broker_run", "key")
_MODEL = ("broker_run", "model", "launched")


def mark_state(event: Any) -> Any:
    return event.data[_STATE].as_string()


def card_sha(card: dict[str, Any] | None) -> str | None:
    """Отпечаток текста карточки: сам текст лежит только в событии `submitting`."""
    if card is None:
        return None
    return sha256(json.dumps(card, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def run_name(mark: RoomTaskEventRow) -> str:
    run = (mark.data or {})["broker_run"]
    if run.get("run_id"):
        return f"broker run {run['run_id']}"
    return f"broker submission {run['key']} (run number unknown)"


def submitter_of(mark: RoomTaskEventRow) -> str | None:
    """Кто поставил прогон первым: брокер узнаёт ключ только вместе с его профилем."""
    return (mark.data or {})["broker_run"].get("principal") or mark.agent


def unfinished(mark: RoomTaskEventRow) -> bool:
    """Конца прогона Офис не видел, в том числе когда номер не записан: прогон с этим ключом мог
    начаться. Запись могла устареть."""
    return (mark.data or {})["broker_run"]["state"] != "settled"


def last_open(ev: Any) -> Any:
    """SQL-условие: событие — последний след карточки, и постановка не закрыта."""
    newer, freed = aliased(RoomTaskEventRow), aliased(RoomTaskEventRow)
    is_newer = exists().where(
        newer.room == ev.room, newer.task_id == ev.task_id, newer.id > ev.id,
        newer.kind == "progress", mark_state(newer).is_not(None)).correlate(ev)
    released = exists().where(
        freed.room == ev.room, freed.task_id == ev.task_id, freed.id > ev.id,
        freed.kind == "released", freed.fencing_token == ev.fencing_token).correlate(ev)
    return and_(ev.kind == "progress", mark_state(ev).is_not(None),
                mark_state(ev).not_in(_CLOSED),
                or_(mark_state(ev) != "settled", ~released), ~is_newer)


async def open_mark(s: AsyncSession, room: str, task_id: str) -> RoomTaskEventRow | None:
    """Последняя постановка, не доведённая до карточки; None — новый прогон безопасен."""
    ev = RoomTaskEventRow
    return await s.scalar(select(ev).where(ev.room == room, ev.task_id == task_id,
                                           last_open(ev)))


async def unresolved(s: AsyncSession, room: str, task_id: str) -> bool:
    return await open_mark(s, room, task_id) is not None


def has_live_mark() -> Any:
    """То же правило условием для выборки карточек (RoomTaskRow)."""
    ev = RoomTaskEventRow
    return exists().where(ev.room == RoomTaskRow.room, ev.task_id == RoomTaskRow.task_id,
                          last_open(ev))


async def _submitting(s: AsyncSession, mark: RoomTaskEventRow) -> dict[str, Any]:
    """Запись о самой постановке этого прогона: в ней лежат тексты задания."""
    run, ev = (mark.data or {})["broker_run"], RoomTaskEventRow
    data = await s.scalar(select(ev.data).where(
        ev.room == mark.room, ev.task_id == mark.task_id, ev.id <= mark.id,
        ev.kind == "progress", mark_state(ev) == "submitting",
        ev.data[_KEY].as_string() == run["key"]).order_by(ev.id.desc()).limit(1))
    return data["broker_run"] if data else {}


async def submitted_card(s: AsyncSession, mark: RoomTaskEventRow) -> dict[str, Any] | None:
    """Текст, с которым ставился прогон; None — его нет или он не тот, что записан в следе."""
    card = (await _submitting(s, mark)).get("card")
    return card if card_sha(card) == (mark.data or {})["broker_run"].get("card_sha") else None


async def submitted_rework(s: AsyncSession, mark: RoomTaskEventRow) -> dict[str, Any] | None:
    """Доработка, с которой ставился прогон: повтор с тем же ключом обязан нести тот же текст."""
    return (await _submitting(s, mark)).get("rework")


async def submitted_model(s: AsyncSession, mark: RoomTaskEventRow) -> dict[str, Any] | None:
    """Модель из последней записи самого автора постановки. След мог продолжить другой исполнитель:
    его модель автору не подходит, а со своей он найдёт уже идущий прогон."""
    ev = RoomTaskEventRow
    data = await s.scalar(select(ev.data).where(
        ev.room == mark.room, ev.task_id == mark.task_id, ev.id <= mark.id,
        ev.kind == "progress", ev.agent == submitter_of(mark),
        ev.data[_KEY].as_string() == (mark.data or {})["broker_run"]["key"],
        ev.data[_MODEL].as_string().is_not(None)).order_by(ev.id.desc()).limit(1))
    return data["broker_run"]["model"] if data else None
