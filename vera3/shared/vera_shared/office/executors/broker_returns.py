"""Возвраты карточек, взятых серверным исполнителем самому (без офера): след в журнале карточки.

Причина временного возврата офера лежит в самом офере. При самоподборе офера нет, поэтому
её хранит событие watchdog_action с действием RETURNED. Счёт ведётся по принципалу, а не по
экземпляру (после перезапуска экземпляр новый) и начинается заново, когда карточку вернул
человек или владелец закрыл сверенный прогон.

Возврат без временной причины — сдача: серверный исполнитель карточку больше не берёт, пока её не
вернут на доработку. Доработку открывает отказ ОТК с замечаниями или другой агент, который отпустил
карточку в очередь с заметкой «На доработку: …» (REWORK_NOTE). Открытая доработка — один прогон на
всю карточку: сдача любого серверного исполнителя, новая сдача в ОТК или приёмка её закрывают.
Возврат по квоте, обычное освобождение, смена следующего шага и записи сторожа её не открывают.
Доработок у карточки не больше REWORK_LIMIT, дальше решает координатор."""
from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room import RoomTaskEventRow
from vera_shared.office.dispatch.retry_repo import HUMAN_REOPEN
from vera_shared.office.executors.broker_marks import BROKER_PREFIX, CHECKED, mark_state
from vera_shared.room.source_kind import HUMAN, SERVICE
from vera_shared.room.task_events import record_event

RETURNED = "broker_returned"
#: пауза того же исполнителя после временного возврата: растёт и остаётся часовой
PAUSES = tuple(timedelta(minutes=m) for m in (1, 2, 5, 10, 20, 30, 60))
#: доработок у одной карточки, кто бы их ни делал; следующая идёт координатору
REWORK_LIMIT = 3
#: агент сторожа (room/watchdog.py): его записи — не возврат на доработку
WATCHDOG = "watchdog"
#: явный признак доработки в начале заметки: «На доработку: …», «Возврат в очередь на доработку …»
REWORK_NOTE = re.compile(r"\s*(?:возвра\w+\s+(?:в очередь\s+)?)?на доработку\b", re.IGNORECASE)
#: версия снова у проверяющего или принята: прежние замечания больше не ждут исполнителя
_CLOSES = ("qa_submitted", "qa_passed", "qa_deployed", "review")
SUBMITTED = "сдал карточку: снова её вернёт отказ ОТК, возврат на доработку или человек"
OVER_LIMIT = f"доработок больше {REWORK_LIMIT}: карточка у координатора"
#: та же строка, что пишет broker_progress.publication_line: след сдачи до поля handed
_HANDED = re.compile(r"(?:PR (\S+), )?ветка (\S+), SHA ([0-9a-f]{40})")


@dataclass(frozen=True)
class Handed:
    """Последняя сданная версия: ветка, её SHA и PR, если его открыли."""
    branch: str | None
    sha: str | None = None
    pr: str | None = None

    @property
    def line(self) -> str:
        return f"PR {self.pr or 'не открыт'}, ветка {self.branch or 'неизвестна'}, SHA {self.sha or 'неизвестен'}"


@dataclass
class PickupReturns:
    """После последнего возврата карточки человеком. codes: fencing аренды → причина.
    rework — доработка открыта и ещё не сдана, reworks — которая она у карточки, remarks — её
    замечания, handed — последняя сданная версия."""
    codes: dict[int, str] = field(default_factory=dict)
    barred: frozenset[str] = frozenset()
    paused_until: dict[str, datetime] = field(default_factory=dict)
    rework: bool = False
    reworks: int = 0
    remarks: tuple[str, ...] = ()
    handed: Handed | None = None

    @property
    def over_limit(self) -> bool:
        return self.rework and self.reworks > REWORK_LIMIT

    def times(self, codes: Iterable[str], *, besides: int) -> int:
        wanted = set(codes)
        return sum(code in wanted for fence, code in self.codes.items() if fence != besides)

    def refusal(self, principal: str, now: datetime) -> str | None:
        """Почему исполнитель не берёт карточку сейчас, одной строкой; None — берёт."""
        if principal in self.barred:
            return SUBMITTED
        if self.over_limit:
            return OVER_LIMIT
        until = self.paused_until.get(principal)
        if until is not None and now < until:
            return f"пауза после временного возврата до {until:%d.%m %H:%M} UTC"
        return None

    def refuses(self, principal: str, now: datetime) -> bool:
        return self.refusal(principal, now) is not None

    def rework_brief(self) -> str | None:
        """Строка задания прогону-доработке; None — это не доработка."""
        if not self.rework:
            return None
        past = ("Ветка и PR прошлой сдачи не записаны: сверь сделанное по истории карточки."
                if self.handed is None else
                f"Прошлая сдача: {self.handed.line}. Каталог прогона начат с master, прошлых правок "
                "в нём нет: сверь их по PR и перенеси нужное. Брокер откроет новый PR: в итоге "
                "напиши, что он заменяет прошлый. Если прошлый PR прочитать нельзя, напиши об этом "
                "в итоге.")
        return "\n".join((f"Это доработка №{self.reworks} после проверки. {past}",
                          "Исправь замечания проверки:", *self.remarks))


async def record_return(s: AsyncSession, room: str, task_id: str, principal: str, fencing: int,
                        code: str) -> None:
    await record_event(s, room=room, task_id=task_id, kind="watchdog_action", agent=principal,
                       fencing_token=fencing, source_kind=SERVICE,
                       text=f"{principal} вернул карточку по временной причине: {code}",
                       data={"action": RETURNED, "code": code})


def _reopened_by_person() -> Any:
    ev = RoomTaskEventRow
    return and_(ev.source_kind == HUMAN, or_(
        ev.kind.in_(HUMAN_REOPEN), and_(ev.kind == "progress", mark_state(ev) == CHECKED)))


def _other(agent: str | None) -> bool:
    """Агент, чья запись может вернуть карточку на доработку."""
    return bool(agent) and not agent.startswith(BROKER_PREFIX) and agent != WATCHDOG


def _remarks(kind: str, agent: str | None, text: str | None, data: dict[str, Any]) -> str | None:
    """Замечания, с которыми карточку вернули на доработку; None — это не такой возврат."""
    if kind == "qa_rejected":
        return data.get("review")  # без заключения отказ технический: код никто не судил
    if (kind == "released" and _other(agent) and data.get("status") == "open"
            and not data.get("executor_quota") and REWORK_NOTE.match(text or "")):
        return text
    return None


def _checked(data: dict[str, Any], last: Handed | None) -> Handed:
    """Версия, которую сдали в ОТК: её мог дописать и не серверный исполнитель."""
    url = f"https://github.com/zapleoceo/{data.get('repo')}/pull/{data.get('pr')}"
    same = last is not None and (last.pr == url or last.sha == data.get("sha"))
    return Handed(last.branch if last and same else None, data.get("sha"), url)


def _handed_of(data: dict[str, Any] | None, note: str | None) -> Handed | None:
    mark = ((data or {}).get("broker_run") or {}).get("handed")
    if mark and mark.get("branch"):
        return Handed(mark["branch"], mark.get("sha"), mark.get("pr"))
    found = _HANDED.search(note or "")
    return Handed(found[2], found[3], found[1]) if found else None


async def pickup_returns(s: AsyncSession, room: str, task_id: str) -> PickupReturns:
    """Состояние карточки для серверных исполнителей, собранное по журналу."""
    ev = RoomTaskEventRow
    rows = await s.execute(select(
        ev.at, ev.kind, ev.agent, ev.fencing_token, ev.text, ev.data,
        _reopened_by_person().label("reset"),
    ).where(
        ev.room == room, ev.task_id == task_id,
        or_(ev.kind.in_(("claimed", "released", "qa_rejected", *_CLOSES)), _reopened_by_person(),
            and_(ev.kind == "watchdog_action", ev.data["action"].as_string() == RETURNED),
            and_(ev.kind == "progress", mark_state(ev) == "settled")),
    ).order_by(ev.id))
    past = PickupReturns()
    taken: dict[int, str] = {}
    settled: dict[int, Handed] = {}
    submitters: set[str] = set()
    streak: dict[str, int] = {}
    submitted = False  # хоть раз сдавал серверный исполнитель: чужие карточки ему не возвращают
    for at, kind, agent, fence, text, raw, reset in rows:
        data = raw or {}
        if reset:  # замечания, которых ещё никто не исправил, человек не отменяет
            past.codes, past.paused_until, past.reworks = {}, {}, int(past.rework)
            taken, submitters, streak = {}, set(), {}
        elif kind == "claimed":
            if data.get("via") == "next":
                taken[fence] = agent
        elif kind == "watchdog_action":
            past.codes[fence] = data["code"]
        elif kind == "progress":
            if (last := _handed_of(data, None)) is not None:
                settled[fence] = last
        elif kind in _CLOSES:
            past.rework, past.remarks = False, ()
            if kind == "qa_submitted":
                past.handed = _checked(data, past.handed)
        elif (remarks := _remarks(kind, agent, text, data)) is not None:
            if submitted:
                past.reworks += not past.rework
                past.rework, past.remarks = True, (*past.remarks, remarks)
        elif kind == "released" and taken.get(fence) == agent:
            if fence in past.codes:
                streak[agent] = streak.get(agent, 0) + 1
                past.paused_until[agent] = at + PAUSES[min(streak[agent], len(PAUSES)) - 1]
            else:
                submitted = True
                submitters.add(agent)
                past.rework, past.remarks = False, ()
                past.handed = settled.get(fence) or _handed_of(None, text) or past.handed
    past.barred = frozenset() if past.rework else frozenset(submitters)
    return past
