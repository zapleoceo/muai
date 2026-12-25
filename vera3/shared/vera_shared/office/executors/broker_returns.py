"""Возвраты карточек, взятых серверным исполнителем самому (без офера): след в журнале карточки.

Причина временного возврата офера лежит в самом офере. При самоподборе офера нет, поэтому
её хранит событие watchdog_action с действием RETURNED. Счёт ведётся по принципалу, а не по
экземпляру (после перезапуска экземпляр новый) и начинается заново, когда карточку вернул
человек или владелец закрыл сверенный прогон.

Возврат без временной причины — сдача: тот же исполнитель карточку больше не берёт, пока её не
вернёт человек или другой агент. Другой агент возвращает её на доработку, если после сдачи взял и
отпустил карточку, сменил её следующий шаг или ОТК отказал на SHA этой сдачи. Записи самих
серверных исполнителей и сторожа запрет не снимают: иначе исполнитель снимал бы его сам себе.
Доработок подряд у одного исполнителя не больше REWORK_LIMIT, дальше решает координатор."""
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
#: доработок подряд одним исполнителем; следующую он сам не берёт, карточка идёт координатору
REWORK_LIMIT = 3
#: агент сторожа (room/watchdog.py): его записи — не возврат на доработку
WATCHDOG = "watchdog"
#: заключения ОТК о SHA: отказ возвращает сдачу на доработку, приёмка её закрепляет
QA_VERDICTS = ("qa_rejected", "qa_passed", "qa_deployed")
SUBMITTED = "сдал карточку: снова её вернут человек или другой агент"
OVER_LIMIT = f"доработок подряд больше {REWORK_LIMIT}: карточка у координатора"
_STEP = ("before", "next_action")
#: та же строка, что пишет broker_progress.publication_line: след сдачи до поля handed
_HANDED = re.compile(r"(?:PR (\S+), )?ветка (\S+), SHA ([0-9a-f]{40})")


@dataclass(frozen=True)
class Handed:
    """Что исполнитель сдал: ветка, её SHA и PR, если его открыли."""
    branch: str
    sha: str | None = None
    pr: str | None = None

    @property
    def line(self) -> str:
        return f"PR {self.pr or 'не открыт'}, ветка {self.branch}, SHA {self.sha or 'неизвестен'}"


@dataclass
class PickupReturns:
    """После последнего возврата карточки человеком. codes: fencing аренды → причина.
    reworks — сколько раз подряд исполнителю вернули сданную карточку, handed — его последняя сдача."""
    codes: dict[int, str] = field(default_factory=dict)
    barred: frozenset[str] = frozenset()
    paused_until: dict[str, datetime] = field(default_factory=dict)
    reworks: dict[str, int] = field(default_factory=dict)
    handed: dict[str, Handed] = field(default_factory=dict)

    def times(self, codes: Iterable[str], *, besides: int) -> int:
        wanted = set(codes)
        return sum(code in wanted for fence, code in self.codes.items() if fence != besides)

    def refusal(self, principal: str, now: datetime) -> str | None:
        """Почему исполнитель не берёт карточку сейчас, одной строкой; None — берёт."""
        if principal in self.barred:
            return SUBMITTED
        if self.reworks.get(principal, 0) > REWORK_LIMIT:
            return OVER_LIMIT
        until = self.paused_until.get(principal)
        if until is not None and now < until:
            return f"пауза после временного возврата до {until:%d.%m %H:%M} UTC"
        return None

    def refuses(self, principal: str, now: datetime) -> bool:
        return self.refusal(principal, now) is not None

    def rework_brief(self, principal: str) -> str | None:
        """Строка задания прогону-доработке; None — это не доработка."""
        if not (times := self.reworks.get(principal, 0)):
            return None
        last = self.handed.get(principal)
        if last is None:
            return (f"Это доработка №{times} после проверки. Ветка и PR прошлой сдачи не записаны: "
                    "сверь сделанное по истории карточки и исправь замечания из следующего шага.")
        return (f"Это доработка №{times} после проверки. Прошлая сдача: {last.line}. Каталог прогона "
                "начат с master, прошлых правок в нём нет: сверь их по PR и перенеси нужное, затем "
                "исправь замечания из следующего шага. Брокер откроет новый PR: в итоге напиши, что "
                "он заменяет прошлый. Если прошлый PR прочитать нельзя, напиши об этом в итоге.")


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


def _new_step(data: dict[str, Any] | None) -> bool:
    """Следующий шаг сменился: update пишет только прежний, правка dot — прежний и новый."""
    before, after = (data or {}).get("before") or {}, (data or {}).get("after")
    return "next_action" in before and (
        after is None or after.get("next_action") != before["next_action"])


def _handed_of(data: dict[str, Any] | None, note: str | None) -> Handed | None:
    mark = ((data or {}).get("broker_run") or {}).get("handed")
    if mark and mark.get("branch"):
        return Handed(mark["branch"], mark.get("sha"), mark.get("pr"))
    found = _HANDED.search(note or "")
    return Handed(found[2], found[3], found[1]) if found else None


async def pickup_returns(s: AsyncSession, room: str, task_id: str) -> PickupReturns:
    """Сдача (возврат без временной причины) запрещает тому же исполнителю брать карточку, пока
    её не вернут на доработку."""
    ev = RoomTaskEventRow
    rows = await s.execute(select(
        ev.at, ev.kind, ev.agent, ev.fencing_token, ev.text, ev.data,
        _reopened_by_person().label("reset"),
    ).where(
        ev.room == room, ev.task_id == task_id,
        or_(ev.kind.in_(("claimed", "released", *QA_VERDICTS)), _reopened_by_person(),
            and_(ev.kind == "watchdog_action", ev.data["action"].as_string() == RETURNED),
            and_(ev.kind == "progress", mark_state(ev) == "settled"),
            and_(ev.kind.in_(("metadata_updated", "progress")),
                 ev.data[_STEP].as_string().is_not(None))),
    ).order_by(ev.id))
    codes: dict[int, str] = {}
    taken: dict[int, str] = {}
    others: dict[int, str] = {}
    settled: dict[int, Handed] = {}
    barred: set[str] = set()
    accepted: set[str] = set()
    paused: dict[str, datetime] = {}
    streak: dict[str, int] = {}
    reworks: dict[str, int] = {}
    handed: dict[str, Handed] = {}

    def back(who: Iterable[str]) -> None:
        for agent in set(who) & barred:
            barred.discard(agent)
            accepted.discard(agent)
            reworks[agent] = reworks.get(agent, 0) + 1

    for at, kind, agent, fence, text, data, reset in rows:
        if reset:
            codes, taken, others, barred, paused, streak = {}, {}, {}, set(), {}, {}
            reworks, handed, accepted = {}, {}, set()
        elif kind == "claimed":
            if (data or {}).get("via") == "next":
                taken[fence] = agent
            elif _other(agent):
                others[fence] = agent
        elif kind == "watchdog_action":
            codes[fence] = data["code"]
        elif kind in QA_VERDICTS:
            sha = (data or {}).get("sha")
            ours = {a for a in barred if sha and a in handed and handed[a].sha == sha}
            if kind == "qa_rejected":
                back(ours)
            else:  # принятую сдачу выпуск отпускает, это не возврат на доработку
                accepted.update(ours)
        elif kind == "released":
            if _other(agent) and others.get(fence) == agent:
                back(barred - accepted)
            elif taken.get(fence) == agent and fence not in codes:
                barred.add(agent)
                accepted.discard(agent)
                # подряд — пока между доработками не сдавал другой исполнитель
                reworks = {agent: reworks[agent]} if agent in reworks else {}
                if (last := settled.get(fence) or _handed_of(None, text)) is not None:
                    handed[agent] = last
                else:  # SHA прошлой сдачи к этой не относится
                    handed.pop(agent, None)
            elif taken.get(fence) == agent:
                streak[agent] = streak.get(agent, 0) + 1
                paused[agent] = at + PAUSES[min(streak[agent], len(PAUSES)) - 1]
        elif kind == "progress" and (last := _handed_of(data, None)) is not None:
            settled[fence] = last
        elif _other(agent) and _new_step(data):
            back(barred)
    return PickupReturns(codes, frozenset(barred), paused, reworks, handed)
