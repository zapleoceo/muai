"""Возвраты карточек, взятых серверным исполнителем самому (без офера): след в журнале карточки.

Причина временного возврата офера лежит в самом офере. При самоподборе офера нет, поэтому
её хранит событие watchdog_action с действием RETURNED. Счёт ведётся по принципалу, а не по
экземпляру (после перезапуска экземпляр новый) и начинается заново, когда карточку вернул
человек или владелец закрыл сверенный прогон.

Сданная работа — ветка серверного исполнителя, сдача в ОТК или ручная проверка, кто бы её ни сдал. Её не
берёт ни один серверный исполнитель, пока её не вернут на доработку: отказом ОТК с замечаниями по версии
самого серверного исполнителя (версию живого агента после отказа правит он сам), заметкой
«Возврат на доработку: …» другого агента (REWORK_NOTE) или кнопкой человека. Технический отказ ОТК, квота,
обычное освобождение, смена следующего шага и записи сторожа работу не возвращают.
Доработку закрывает только новая сдача. Сорванный прогон ничего не сдал: замечания остаются, а сам
исполнитель ждёт нового возврата. Доработок у карточки не больше REWORK_LIMIT, дальше решает координатор."""
from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_office_registry import OfficeExecutorRow
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.office.dispatch.retry_repo import CI_RED, HUMAN_REOPEN
from vera_shared.office.executors.broker_marks import BROKER_PREFIX, CHECKED, mark_state
from vera_shared.room.ci_hand_in import CI_MERGED
from vera_shared.room.source_kind import HUMAN, SERVICE
from vera_shared.room.task_events import record_event
from vera_shared.timeutil import utc_naive_now

log = logging.getLogger(__name__)

RETURNED = "broker_returned"
#: пауза того же исполнителя после временного возврата: растёт и остаётся часовой
PAUSES = tuple(timedelta(minutes=m) for m in (1, 2, 5, 10, 20, 30, 60))
#: доработок у одной карточки, кто бы их ни делал; следующая идёт координатору
REWORK_LIMIT = 3
#: агент сторожа (room/watchdog.py): его записи — не возврат на доработку
WATCHDOG = "watchdog"
#: единственный явный признак доработки: так начинается заметка. Смысл других слов Офис не угадывает
REWORK_NOTE = re.compile(r"\s*возврат на доработку:", re.IGNORECASE)
RETURN_HINT = ("Работа уже сдана, серверный исполнитель эту карточку не возьмёт. Нужна доработка: возьми "
               "карточку и верни её с заметкой, которая начинается «Возврат на доработку:», дальше замечания.")
#: столько последних замечаний получает прогон
REMARKS_MAX = 5
#: работа у проверяющего или принята
_HANDED_IN = ("qa_submitted", "qa_passed", "qa_deployed", "review")
SUBMITTED = ("работа сдана: её вернёт отказ ОТК по версии серверного исполнителя, возврат на доработку "
             "или человек")
FAILED = "прогон этого исполнителя уже сорвался: ждёт нового возврата или человека"
#: сколько возвращённая красным CI карточка ждёт того, кто её сдал: дальше берёт любой, без его сессии
AUTHOR_HOLD = timedelta(hours=1)
AUTHOR_FIRST = "красный CI первым исправляет тот, кто сдал работу"
OVER_LIMIT = f"доработок больше {REWORK_LIMIT}: карточка у координатора"
#: та же строка, что пишет broker_progress.publication_line: след сдачи до поля handed
UNCONFIRMED_LINE = "ОТПРАВКА ПРАВОК НЕ ПОДТВЕРЖДЕНА"
_HANDED = re.compile(r"(?:PR (\S+), )?ветка (\S+), SHA ([0-9a-f]{40})")


FROM_BASE = ("Каталог прогона начат с master, прошлых правок в нём нет: сверь их по PR и перенеси нужное. "
             "Офис откроет новый PR и сошлётся в нём на прошлый. Если прошлый PR прочитать нельзя, "
             "напиши об этом в итоге.")


@dataclass(frozen=True)
class Handed:
    """Последняя сданная версия: ветка, её SHA и PR, если его открыли."""
    branch: str | None
    sha: str | None = None
    pr: str | None = None
    session: str | None = None  # сессия CLI, которая это сделала

    @property
    def line(self) -> str:
        return f"PR {self.pr or 'не открыт'}, ветка {self.branch or 'неизвестна'}, SHA {self.sha or 'неизвестен'}"


@dataclass(frozen=True)
class Rework:
    """Задание прогону-доработке: brief пишет Офис, remarks — чужой текст, он идёт блоком данных."""
    brief: str
    remarks: tuple[str, ...] = ()
    replaces: str | None = None  # прежний PR: новый на него сошлётся
    from_base: bool = False  # прошлая ветка уже изменилась под прогоном: начать с основной
    branch: str | None = None  # ветка и коммит прежнего PR, с которых прогон продолжает
    sha: str | None = None
    session: str | None = None  # красный CI: author продолжает свою сессию
    author: str | None = None


@dataclass
class PickupReturns:
    """После последнего возврата карточки человеком. codes: fencing аренды → причина.
    barred — чей прогон сорвался, by_broker — последнюю версию сдал серверный
    исполнитель, submitted — работа сдана и не возвращена, returned_id — событие последнего возврата,
    rework — доработка открыта и ещё не сдана, reworks — которая она у карточки,
    remarks — её замечания, handed — последняя сданная версия,
    base_moved — ветка прошлого PR изменилась под прогоном этой доработки,
    author — кому красный CI вернул его сдачу, до author_until карточка ждёт его."""
    codes: dict[int, str] = field(default_factory=dict)
    barred: frozenset[str] = frozenset()
    paused_until: dict[str, datetime] = field(default_factory=dict)
    by_broker: bool = False
    submitted: bool = False
    returned_id: int = 0
    rework: bool = False
    reworks: int = 0
    remarks: tuple[str, ...] = ()
    handed: Handed | None = None
    base_moved: bool = False
    author: str | None = None
    author_until: datetime | None = None

    @property
    def over_limit(self) -> bool:
        return self.rework and self.reworks > REWORK_LIMIT

    def times(self, codes: Iterable[str], *, besides: int) -> int:
        wanted = set(codes)
        return sum(code in wanted for fence, code in self.codes.items() if fence != besides)

    def refusal(self, principal: str, now: datetime) -> str | None:
        """Почему исполнитель не берёт карточку сейчас, одной строкой; None — берёт."""
        if self.submitted:
            return SUBMITTED
        if self.over_limit:
            return OVER_LIMIT
        if principal in self.barred:
            return FAILED
        if self.kept_for(now) not in (None, principal):
            return AUTHOR_FIRST
        return self.resting(principal, now)

    def kept_for(self, now: datetime) -> str | None:
        """Чью сдачу вернул красный CI, пока карточка ждёт этого исполнителя."""
        return self.author if self.author_until is not None and now < self.author_until else None

    def resting(self, principal: str, now: datetime) -> str | None:
        """Пауза после временного возврата действует и для карточки со своим прогоном."""
        until = self.paused_until.get(principal)
        if until is not None and now < until:
            return f"пауза после временного возврата до {until:%d.%m %H:%M} UTC"
        return None

    def refuses(self, principal: str, now: datetime) -> bool:
        return self.refusal(principal, now) is not None

    def rework_brief(self) -> Rework | None:
        """Что прогон-доработка узнаёт о прошлой сдаче; None — это не доработка."""
        if not self.rework:
            return None
        past = ("Ветка и PR прошлой сдачи не записаны: сверь сделанное по истории карточки."
                if self.handed is None else
                f"Прошлая сдача: {self.handed.line}. {FROM_BASE}")
        why = "полный CI красный" if self.author else "после проверки"
        return Rework(f"Это доработка №{self.reworks}, {why}. {past}" if self.author else
                      f"Это доработка №{self.reworks} {why}. {past}", self.remarks,
                      self.handed.pr if self.handed else None, self.base_moved,
                      session=self.handed.session if self.author and self.handed else None, author=self.author)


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


def _same_version(new: Handed, last: Handed | None) -> bool:
    """Тот же код, что сдал исполнитель. Новый SHA в его PR — уже версия того, кто её сдал."""
    if last is None:
        return False
    return new.sha == last.sha if new.sha and last.sha else new.pr == last.pr


def _handed_of(data: dict[str, Any] | None, note: str | None) -> Handed | None:
    mark = ((data or {}).get("broker_run") or {}).get("handed")
    if mark:
        return Handed(mark.get("branch"), mark.get("sha"), mark.get("pr"),
                      ((data or {}).get("broker_run") or {}).get("session"))
    found = _HANDED.search(note or "") if UNCONFIRMED_LINE not in (note or "") else None
    return Handed(found[2], found[3], found[1]) if found else None


async def pickup_returns(s: AsyncSession, room: str, task_id: str) -> PickupReturns:
    """Состояние карточки для серверных исполнителей, собранное по журналу."""
    ev = RoomTaskEventRow
    rows = await s.execute(select(
        ev.id, ev.at, ev.kind, ev.agent, ev.fencing_token, ev.text, ev.data,
        _reopened_by_person().label("reset"),
    ).where(
        ev.room == room, ev.task_id == task_id,
        or_(ev.kind.in_(("claimed", "rebind", "released", "qa_rejected", *_HANDED_IN)), _reopened_by_person(),
            and_(ev.kind.in_(("watchdog_action", "unblocked", "waiting")),
                 ev.data["action"].as_string().in_((RETURNED, CI_RED, CI_MERGED))),
            and_(ev.kind == "progress", mark_state(ev) == "settled")),
    ).order_by(ev.id))
    past = PickupReturns()
    taken: dict[int, str] = {}
    settled: dict[int, Handed] = {}
    failed: set[str] = set()
    streak: dict[str, int] = {}
    in_qa = False  # версию судит ОТК: кнопка человека её проверку не отменяет

    def hand_in(version: Handed | None, *, qa: bool) -> None:
        nonlocal in_qa
        past.submitted, past.rework, past.remarks, in_qa = True, False, (), qa
        past.base_moved, past.author, past.author_until = False, None, None
        past.handed = version or past.handed

    def give_back(remarks: tuple[str, ...], *, again: bool) -> None:
        past.reworks += again
        past.submitted, past.rework, past.returned_id = False, True, event_id
        past.base_moved = False
        past.remarks = (*past.remarks, *remarks)[-REMARKS_MAX:]
        failed.clear()

    for event_id, at, kind, agent, fence, text, raw, reset in rows:
        data = raw or {}
        if reset:  # замечания, которых ещё никто не исправил, человек не отменяет
            past.codes, past.paused_until, past.reworks = {}, {}, int(past.rework)
            taken, streak, past.returned_id = {}, {}, event_id
            failed.clear()
            if past.submitted and not in_qa:
                give_back((), again=True)
        elif kind == "claimed":
            if data.get("via") == "next":
                taken[fence] = agent
        elif kind == "rebind":  # тот же прогон под новым экземпляром исполнителя
            if taken.get(data.get("from_fencing")) == agent:
                taken[fence] = agent
        elif kind == "waiting":  # Офис влил master: код тот же, SHA новый
            if past.handed is not None:
                past.handed = replace(past.handed, sha=data["ci"]["head_sha"])
        elif kind == "unblocked":
            give_back((data["remarks"],), again=True)
            past.base_moved = bool(data.get("from_base"))
            past.author, past.author_until = agent, at + AUTHOR_HOLD
        elif kind == "watchdog_action":
            past.codes[fence] = data["code"]
        elif kind == "progress":
            past.base_moved = past.base_moved or bool(data["broker_run"].get("base_moved"))
            if (last := _handed_of(data, None)) is not None:
                settled[fence] = last
            elif past.handed is not None:  # прогон сорвался: следующий начнёт с чистой сессии
                past.handed = replace(past.handed, session=None)
        elif kind in _HANDED_IN:
            version = _checked(data, past.handed) if kind == "qa_submitted" else None
            if version is not None:
                past.by_broker = past.by_broker and _same_version(version, past.handed)
            hand_in(version, qa=kind != "review")
        elif kind == "qa_rejected" and not (past.by_broker and data.get("review")):
            # технический отказ или версия живого агента: он её и правит, вернуть может человек
            in_qa = False
            if data.get("review"):
                past.remarks = (*past.remarks, data["review"])[-REMARKS_MAX:]
        elif (remarks := _remarks(kind, agent, text, data)) is not None:
            # сорванный прогон доработку не закрыл, но новый возврат после него — следующая попытка
            give_back((remarks,), again=not past.rework or bool(failed))
        elif kind == "released" and (agent or "").startswith(BROKER_PREFIX):
            if (last := settled.get(fence) or _handed_of(None, text)) is not None:
                hand_in(last if last.branch else None, qa=False)
                past.by_broker = True
            elif taken.get(fence) == agent and fence in past.codes:
                streak[agent] = streak.get(agent, 0) + 1
                past.paused_until[agent] = at + PAUSES[min(streak[agent], len(PAUSES)) - 1]
            elif taken.get(fence) == agent:
                failed.add(agent)
                past.author_until = None
    past.barred = frozenset(failed)
    return past


async def return_hint(room: str, task_id: str, agent: str, status: str) -> str | None:
    """Подсказка тому, кто вернул в очередь работу серверного исполнителя без признака доработки."""
    if status != "open" or not _other(agent):
        return None
    try:
        async with get_session() as s:
            past = await pickup_returns(s, room, task_id)
    except Exception as exc:  # карточка уже отпущена: сбой подсказки не должен выглядеть отказом
        log.warning("return hint of %s: %s", task_id, type(exc).__name__)
        return None
    return RETURN_HINT if past.by_broker and past.submitted else None


async def without_brokers(s: AsyncSession, task: RoomTaskRow, ranked: tuple[str, ...]) -> tuple[str, ...]:
    """Кому можно предложить карточку: сданную работу серверные исполнители не получают."""
    past = await pickup_returns(s, task.room, task.task_id)
    author = past.kept_for(utc_naive_now())
    if not past.submitted and author is None:
        return ranked
    ex = OfficeExecutorRow
    brokers = dict((await s.execute(select(ex.executor_id, ex.principal).where(
        ex.executor_id.in_(ranked), ex.principal.startswith(BROKER_PREFIX)))).all())
    if not past.submitted:
        return tuple(one for one in ranked if brokers.get(one) == author) or ranked
    return tuple(one for one in ranked if one not in brokers)
