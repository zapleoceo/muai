"""Блок владельца (OB, дизайн §2.7): вопрос, ожидание владельца, пауза владельца.

До срока исполнитель не снимает OB сам. После срока PM возвращает карточку в очередь
без ответа или согласия от имени владельца. Здесь — предикаты и отказ; запись событий разрешения
(маршруты владельца) сюда не входит.
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import and_, case, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskQuestionRow, RoomTaskRow
from vera_shared.timeutil import parse_iso_naive

SNOOZE_ACTION = "owner_snooze"
OWNER_LABELS = frozenset({"owner", "dima"})
BY_HOLDER, BY_OWNER = "holder", "owner"
PAUSE_KINDS = ("paused", "resumed")
#: `data.requeue` события, которым ответ владельца вернул карточку в очередь
ANSWER_REQUEUE = "owner_answer"
#: то же для ответа PM. Согласием владельца не считается
PM_REQUEUE = "pm_answer"
#: вопросы, которые держат блок: open ждёт владельца, answered — подтверждения исполнителем
UNRESOLVED_STATUSES = ("open", "answered")
#: карточек в одной части группового чтения. `room IN (…) AND task_id IN (…)` берёт не больше
#: 2·KEYS_PER_QUERY параметров: ниже предела старых сборок SQLite (999) и asyncpg (32767)
KEYS_PER_QUERY = 400
#: условия `last_events` для пауз: последнее paused/resumed владельца и держателя
OWNER_PAUSE, HOLDER_PAUSE = "owner_pause", "holder_pause"
Key = tuple[str, str]
#: последнее событие карточки по условию: (id, kind, at, data)
LastEvent = tuple[int, str, datetime, dict[str, Any] | None]


class OwnerBlock(RuntimeError):
    """Действие снимало бы блок владельца, а снять его может только владелец."""


@dataclass(frozen=True)
class OwnerBlockState:
    question: bool
    wait: bool
    pause: bool

    @property
    def active(self) -> bool:
        return self.question or self.wait or self.pause

    def reasons(self) -> list[str]:
        return [name for name, on in (("owner_question", self.question),
                                      ("owner_wait", self.wait),
                                      ("owner_pause", self.pause)) if on]


def owner_wait(row: RoomTaskRow) -> bool:
    return (row.waiting_decision_owner or "") in OWNER_LABELS


def clear_all_wait(row: RoomTaskRow) -> None:
    """Обнуляет ожидание при решении владельца либо при истечении его срока."""
    row.waiting_until, row.waiting_reason, row.waiting_decision_owner = None, None, None


def pause_actor(data: dict[str, Any] | None) -> str:
    """Легаси paused/resumed без data.by пишет только set_state под арендой — это держатель."""
    by = (data or {}).get("by")
    return BY_OWNER if by == BY_OWNER else BY_HOLDER


def fold_pauses(events: Iterable[tuple[str, dict[str, Any] | None]]) -> dict[str, bool]:
    """События paused/resumed по возрастанию id -> {holder: на паузе, owner: на паузе}."""
    state = {BY_HOLDER: False, BY_OWNER: False}
    for kind, data in events:
        if kind in PAUSE_KINDS:
            state[pause_actor(data)] = kind == "paused"
    return state


def parse_snooze(data: dict[str, Any]) -> datetime | None:
    try:
        return parse_iso_naive(str(data.get("until")))
    except ValueError:
        return None


def owner_continue_event():
    """Only a recorded owner Continue, never an executor unblock or an answer ACK."""
    e = RoomTaskEventRow
    return and_(e.kind == "unblocked", e.agent == "owner", e.source_kind == "human",
                e.data["by"].as_string() == BY_OWNER,
                e.data["prior_status"].as_string().is_not(None),
                e.data["auto_pickup"].as_string().is_not(None))


def snooze_event():
    e = RoomTaskEventRow
    return or_(and_(e.kind == "watchdog_action", e.data["action"].as_string() == SNOOZE_ACTION),
               owner_continue_event())


async def snooze_until(s: AsyncSession, room: str, task_id: str) -> datetime | None:
    event = RoomTaskEventRow
    data = await s.scalar(select(event.data).where(
        event.room == room, event.task_id == task_id, snooze_event(),
    ).order_by(event.id.desc()).limit(1))
    return parse_snooze(data) if data else None


async def pause_state(s: AsyncSession, room: str, task_id: str) -> dict[str, bool]:
    rows = (await s.execute(select(RoomTaskEventRow.kind, RoomTaskEventRow.data).where(
        RoomTaskEventRow.room == room, RoomTaskEventRow.task_id == task_id,
        RoomTaskEventRow.kind.in_(PAUSE_KINDS)).order_by(RoomTaskEventRow.id))).all()
    return fold_pauses((kind, data) for kind, data in rows)


def answer_requeued(room: Any, task_id: Any) -> Any:
    """Условие SQL: ответ владельца или PM вернул карточку в очередь, и новых вопросов с тех пор нет."""
    e, asked = RoomTaskEventRow, aliased(RoomTaskEventRow)
    newer = exists().where(asked.room == e.room, asked.task_id == e.task_id,
                           asked.kind == "question", asked.id > e.id)
    return exists().where(e.room == room, e.task_id == task_id, e.kind == "unblocked",
                          e.data["requeue"].as_string().in_((ANSWER_REQUEUE, PM_REQUEUE)), ~newer)


async def answer_was_requeued(s: AsyncSession, row: RoomTaskRow) -> bool:
    return bool(await s.scalar(select(answer_requeued(row.room, row.task_id))))


async def unresolved_questions(s: AsyncSession, room: str, task_id: str) -> int:
    """Вопросы в open (ждут владельца) и answered (ждут подтверждения исполнителем)."""
    return (await s.execute(select(func.count()).select_from(RoomTaskQuestionRow).where(
        RoomTaskQuestionRow.room == room, RoomTaskQuestionRow.task_id == task_id,
        RoomTaskQuestionRow.status.in_(UNRESOLVED_STATUSES)))).scalar() or 0


def key_parts(keys: Iterable[Key]) -> list[list[Key]]:
    """Карточки без повторов, частями по `KEYS_PER_QUERY`: групповое чтение — запрос на часть."""
    unique = list(dict.fromkeys(keys))
    return [unique[i:i + KEYS_PER_QUERY] for i in range(0, len(unique), KEYS_PER_QUERY)]


def of_keys(room_col: Any, task_col: Any, part: list[Key]) -> Any:
    """Условие SQL на часть карточек. Комнаты и номера отбираются отдельно, поэтому база может
    вернуть и чужую пару (комната одной карточки, номер другой); читатели её отбрасывают."""
    return and_(room_col.in_(sorted({room for room, _ in part})),
                task_col.in_(sorted({task_id for _, task_id in part})))


def pause_slots() -> dict[str, Any]:
    """Условия последних пауз. Делят события по актору так же, как `pause_actor`:
    `data.by == "owner"` — владелец, всё остальное, в том числе легаси без `by`, — держатель."""
    e = RoomTaskEventRow
    by = e.data["by"].as_string()
    return {OWNER_PAUSE: and_(e.kind.in_(PAUSE_KINDS), by == BY_OWNER),
            HOLDER_PAUSE: and_(e.kind.in_(PAUSE_KINDS), or_(by.is_(None), by != BY_OWNER))}


async def last_events(s: AsyncSession, keys: Iterable[Key], slots: dict[str, Any],
                      ) -> dict[Key, dict[str, LastEvent]]:
    """Для каждой карточки и каждого условия из `slots` — последнее подходящее событие.

    Один запрос на часть `key_parts`, сколько бы ни было карточек и событий: база группирует
    события по карточке, берёт max(id) на условие и отдаёт сами события соединением по id.
    Карточки без подходящих событий в ответе нет."""
    e = RoomTaskEventRow
    found: dict[Key, dict[str, LastEvent]] = {}
    for part in key_parts(keys):
        mine = set(part)
        marks = (func.max(case((cond, e.id))).label(name) for name, cond in slots.items())
        last = (select(e.room, e.task_id, *marks)
                .where(of_keys(e.room, e.task_id, part), or_(*slots.values()))
                .group_by(e.room, e.task_id).subquery())
        evs = {name: aliased(RoomTaskEventRow) for name in slots}
        query = select(last.c.room, last.c.task_id,
                       *(col for ev in evs.values() for col in (ev.id, ev.kind, ev.at, ev.data)))
        query = query.select_from(last)
        for name, ev in evs.items():
            query = query.outerjoin(ev, ev.id == last.c[name])
        for room, task_id, *cols in (await s.execute(query)).all():
            if (room, task_id) in mine:
                found[(room, task_id)] = {name: tuple(cols[4 * n:4 * n + 4])
                                          for n, name in enumerate(evs) if cols[4 * n] is not None}
    return found


def folded_pauses(last: dict[str, LastEvent]) -> dict[str, bool]:
    """`fold_pauses` по последним паузам из `last_events(…, pause_slots())`.

    Состояние актора решает только его последнее paused/resumed, поэтому вся история пауз не
    нужна: свёртка двух последних событий по возрастанию id даёт то же, что свёртка всех."""
    marks = sorted(last[name] for name in (HOLDER_PAUSE, OWNER_PAUSE) if name in last)
    return fold_pauses((kind, data) for _id, kind, _at, data in marks)


def snooze_of(event: LastEvent | None) -> datetime | None:
    """Срок отсрочки по последнему событию `snooze_event`: «Продолжить» владельца её снимает."""
    if event is None:
        return None
    _id, kind, _at, data = event
    return parse_snooze(data) if kind != "unblocked" and data else None


async def unresolved_keys(s: AsyncSession, keys: Iterable[Key]) -> set[Key]:
    """Карточки из `keys` с вопросом в `UNRESOLVED_STATUSES`; запрос на часть `key_parts`."""
    q = RoomTaskQuestionRow
    found: set[Key] = set()
    for part in key_parts(keys):
        mine = set(part)
        rows = (await s.execute(select(q.room, q.task_id).where(
            of_keys(q.room, q.task_id, part), q.status.in_(UNRESOLVED_STATUSES)).distinct())).all()
        found |= {(room, task_id) for room, task_id in rows if (room, task_id) in mine}
    return found


def owner_block_of(row: RoomTaskRow, *, questioned: bool, pauses: dict[str, bool],
                   ) -> OwnerBlockState:
    """Правило блока владельца — одно для одной карточки и для группы."""
    return OwnerBlockState(question=questioned, wait=owner_wait(row), pause=pauses[BY_OWNER])


async def owner_block(s: AsyncSession, row: RoomTaskRow) -> OwnerBlockState:
    return owner_block_of(
        row, questioned=await unresolved_questions(s, row.room, row.task_id) > 0,
        pauses=await pause_state(s, row.room, row.task_id))


async def owner_awaited(s: AsyncSession, row: RoomTaskRow) -> OwnerBlockState:
    """Тот же блок без отвеченных вопросов: выпуску и возврату карточки непрочитанный ответ не мешает."""
    q = RoomTaskQuestionRow
    asked = await s.scalar(select(exists().where(q.room == row.room, q.task_id == row.task_id, q.status == "open")))
    return owner_block_of(row, questioned=bool(asked), pauses=await pause_state(s, row.room, row.task_id))


async def require_no_owner_block(s: AsyncSession, row: RoomTaskRow, action: str,
                                 ) -> None:
    state = await owner_block(s, row)
    if state.active:
        raise OwnerBlock(f"{action}: task {row.task_id!r} awaits the owner "
                         f"({', '.join(state.reasons())}); only the owner's resolution "
                         "event lifts it")
