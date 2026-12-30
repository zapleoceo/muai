"""Возвраты карточек, взятых серверным исполнителем самому (без офера): след в журнале карточки.

Причина временного возврата офера лежит в самом офере. При самоподборе офера нет, поэтому
её хранит событие watchdog_action с действием RETURNED. Счёт ведётся по принципалу, а не по
экземпляру (после перезапуска экземпляр новый) и начинается заново, когда карточку вернул
человек или владелец закрыл сверенный прогон.

Сданная работа — ветка серверного исполнителя или ручная проверка, кто бы её ни сдал. Сдача в ОТК и его
заключение — совет: они уточняют версию, но сданной карточку не делают. Замечания отказа получает тот,
кто возьмёт карточку следующим. Сданную работу не берёт ни один серверный исполнитель, пока её не вернут
на доработку: отказом ОТК с замечаниями по версии самого серверного исполнителя, заметкой
«Возврат на доработку: …» другого агента (REWORK_NOTE) или кнопкой человека. Технический отказ ОТК, квота,
обычное освобождение, смена следующего шага и записи сторожа работу не возвращают.
Доработку закрывает только новая сдача. Сорванный прогон ничего не сдал: замечания остаются, а сам
исполнитель ждёт нового возврата. Число доработок не ограничивает возврат в очередь."""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import and_, or_, select
from sqlalchemy.engine import Result
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room import RoomTaskEventRow
from vera_shared.office.auto_release import HAND_IN, NAME
from vera_shared.office.auto_release.words import NEXT_STEP
from vera_shared.office.dispatch.retry_repo import CI_RED, HUMAN_REOPEN, REVIEW_REMARK
from vera_shared.office.executors.broker_answers import ANSWER_REWORK
from vera_shared.office.executors.broker_marks import BROKER_PREFIX, CHECKED, mark_state
from vera_shared.office.executors.broker_return_kinds import (
    Handed,
    checked_version,
    handed_of,
    rework_remarks,
    same_version,
)
from vera_shared.office.executors.broker_return_record import RETURNED
from vera_shared.office.executors.broker_return_state import PickupReturns
from vera_shared.room.ci_hand_in import CI_MERGED
from vera_shared.room.source_kind import HUMAN

#: пауза того же исполнителя после временного возврата: растёт и остаётся часовой
PAUSES = tuple(timedelta(minutes=m) for m in (1, 2, 5, 10, 20, 30, 60))
#: столько последних замечаний получает прогон
REMARKS_MAX = 5
#: ОТК смотрит версию или принял её: карточку это не держит
_ADVISED = ("qa_submitted", "qa_passed", "qa_deployed")
#: сколько возвращённая красным CI карточка ждёт того, кто её сдал: дальше берёт любой, без его сессии
AUTHOR_HOLD = timedelta(hours=1)


def _reopened_by_person() -> Any:
    ev = RoomTaskEventRow
    return or_(and_(ev.source_kind == HUMAN, ev.kind.in_(HUMAN_REOPEN)),
               and_(ev.kind == "progress", mark_state(ev) == CHECKED))


async def _journal(s: AsyncSession, room: str, task_id: str) -> Result[Any]:
    """События карточки, которые решают подбор, по порядку."""
    ev = RoomTaskEventRow
    return await s.execute(select(
        ev.id, ev.at, ev.kind, ev.agent, ev.fencing_token, ev.text, ev.data,
        _reopened_by_person().label("reset"),
    ).where(
        ev.room == room, ev.task_id == task_id,
        or_(ev.kind.in_(("claimed", "rebind", "released", "qa_rejected", "review", *_ADVISED)), _reopened_by_person(),
            and_(ev.kind.in_(("watchdog_action", "unblocked", "waiting")),
                 ev.data["action"].as_string().in_((RETURNED, CI_RED, REVIEW_REMARK, CI_MERGED))),
            and_(ev.kind == "unblocked", ev.data["answer_replaced"].as_boolean().is_(True)),
            and_(ev.kind == "progress", mark_state(ev) == "settled"),
            and_(ev.kind == "metadata_updated", ev.agent == NAME, ev.data["action"].as_string() == NEXT_STEP),
            and_(ev.kind == "metadata_updated", ev.data["action"].as_string() == HAND_IN,
                 ev.data["sha"].as_string().is_not(None))),
    ).order_by(ev.id))


@dataclass
class _Reading:
    """Журнал, прочитанный до текущего события: past и то, из чего оно собирается."""
    past: PickupReturns = field(default_factory=PickupReturns)
    taken: dict[int, str] = field(default_factory=dict)
    settled: dict[int, Handed] = field(default_factory=dict)
    incomplete: dict[int, str] = field(default_factory=dict)
    failed: set[str] = field(default_factory=set)
    streak: dict[str, int] = field(default_factory=dict)
    event_id: int = 0

    def hand_in(self, version: Handed | None) -> None:
        past = self.past
        past.submitted, past.rework, past.remarks = True, False, ()
        past.base_moved, past.author, past.author_until, past.why = False, None, None, None
        past.handed = version or past.handed

    def advised(self, version: Handed | None) -> None:
        """Версию показали ОТК: замечания закрыты. Сдана только работа самого серверного исполнителя."""
        submitted = self.past.submitted or (self.past.rework and self.past.by_broker)
        self.hand_in(version)
        self.past.submitted = submitted

    def give_back(self, remarks: tuple[str, ...], *, again: bool) -> None:
        past = self.past
        past.reworks += again
        past.submitted, past.rework, past.returned_id = False, True, self.event_id
        past.base_moved = False
        past.remarks = (*past.remarks, *remarks)[-REMARKS_MAX:]
        self.failed.clear()

    def reopened(self) -> None:
        """Замечания, которых ещё никто не исправил, человек не отменяет."""
        past = self.past
        past.codes, past.paused_until, past.reworks = {}, {}, int(past.rework)
        self.taken, self.streak, past.returned_id = {}, {}, self.event_id
        self.failed.clear()
        if past.submitted:
            self.give_back((), again=True)

    def progress(self, fence: int, data: dict[str, Any]) -> None:
        past = self.past
        past.base_moved = past.base_moved or bool(data["broker_run"].get("base_moved"))
        if (last := handed_of(data, None)) is not None:
            self.settled[fence] = last
            if reason := data["broker_run"].get("needs_rework"):
                self.incomplete[fence] = reason
        elif past.handed is not None:  # прогон сорвался: следующий начнёт с чистой сессии
            past.handed = replace(past.handed, session=None)

    def released(self, at: datetime, agent: str, fence: int, text: str | None) -> None:
        """Серверный исполнитель отпустил карточку: сдал работу, вернул её на время или сорвался."""
        past = self.past
        if (last := self.settled.get(fence) or handed_of(None, text)) is not None:
            if reason := self.incomplete.get(fence):
                past.handed, past.by_broker = last, False
                self.give_back((reason,), again=True)
                return
            self.hand_in(last if last.branch else None)
            past.by_broker = True
        elif self.taken.get(fence) == agent and fence in past.codes:
            self.streak[agent] = self.streak.get(agent, 0) + 1
            past.paused_until[agent] = at + PAUSES[min(self.streak[agent], len(PAUSES)) - 1]
        elif self.taken.get(fence) == agent:
            self.failed.add(agent)
            past.author_until = None

    def read(self, row: Sequence[Any]) -> None:
        """Следующее событие журнала."""
        self.event_id, at, kind, agent, fence, text, raw, reset = row
        past, data = self.past, raw or {}
        if reset:
            self.reopened()
        elif kind == "claimed":
            if data.get("via") == "next":
                self.taken[fence] = agent
        elif kind == "rebind":  # тот же прогон под новым экземпляром исполнителя
            if self.taken.get(data.get("from_fencing")) == agent:
                self.taken[fence] = agent
        elif kind == "waiting":  # Офис влил master: код тот же, SHA новый
            if past.handed is not None:
                past.handed = replace(past.handed, sha=data["ci"]["head_sha"])
        elif kind == "unblocked":
            if data.get("answer_replaced"):
                self.give_back((ANSWER_REWORK,), again=past.submitted)
                past.author, past.author_until, past.why = None, None, None
                return
            # каждое замечание отдельно: обрезка в задании длинного отчёта CI не съедает слова проверяющего
            self.give_back((data["remarks"], *data.get("more", ())), again=True)
            past.base_moved = bool(data.get("from_base"))
            past.author, past.author_until = agent, at + AUTHOR_HOLD
            past.why = data.get("why")
        elif kind == "watchdog_action":
            past.codes[fence] = data["code"]
        elif kind == "progress":
            self.progress(fence, data)
        elif kind == "metadata_updated" and data.get("action") == NEXT_STEP:
            self.past = PickupReturns(returned_id=self.event_id)
            self.taken.clear()
            self.failed.clear()
            self.streak.clear()
        elif kind == "review":
            self.hand_in(None)
        elif kind in (*_ADVISED, "metadata_updated"):  # второе: PR сдан сразу в автовыпуск, без заявки в ОТК
            submitted, handed = kind in ("qa_submitted", "metadata_updated"), past.handed
            version = checked_version(data, handed) if submitted else None
            self.advised(version)
            if version is not None:
                past.by_broker = past.by_broker and same_version(version, handed)
        elif kind == "qa_rejected" and not (data.get("review") and (past.by_broker or not past.submitted)):
            # технический отказ или чужая версия поверх сданной работы: вернуть её может человек
            if data.get("review"):
                past.remarks = (*past.remarks, data["review"])[-REMARKS_MAX:]
        elif (remarks := rework_remarks(kind, agent, text, data)) is not None:
            # сорванный прогон доработку не закрыл, но новый возврат после него — следующая попытка
            self.give_back((remarks,), again=not past.rework or bool(self.failed))
        elif kind == "released" and (agent or "").startswith(BROKER_PREFIX):
            self.released(at, agent, fence, text)


async def pickup_returns(s: AsyncSession, room: str, task_id: str) -> PickupReturns:
    """Состояние карточки для серверных исполнителей, собранное по журналу."""
    reading = _Reading()
    for row in await _journal(s, room, task_id):
        reading.read(row)
    reading.past.barred = frozenset(reading.failed)
    return reading.past
