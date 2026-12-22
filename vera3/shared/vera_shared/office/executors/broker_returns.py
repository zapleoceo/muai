"""Возвраты карточек, взятых серверным исполнителем самому (без офера): след в журнале карточки.

Причина временного возврата офера лежит в самом офере. При самоподборе офера нет, поэтому
её хранит событие watchdog_action с действием RETURNED. Счёт ведётся по принципалу, а не по
экземпляру (после перезапуска экземпляр новый) и начинается заново, когда карточку вернул
человек или владелец закрыл сверенный прогон."""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room import RoomTaskEventRow
from vera_shared.office.dispatch.retry_repo import HUMAN_REOPEN
from vera_shared.office.executors.broker_marks import CHECKED, mark_state
from vera_shared.room.source_kind import HUMAN, SERVICE
from vera_shared.room.task_events import record_event

RETURNED = "broker_returned"
#: пауза того же исполнителя после временного возврата: растёт и остаётся часовой
PAUSES = tuple(timedelta(minutes=m) for m in (1, 2, 5, 10, 20, 30, 60))


@dataclass
class PickupReturns:
    """После последнего возврата карточки человеком. codes: fencing аренды → причина."""
    codes: dict[int, str] = field(default_factory=dict)
    barred: frozenset[str] = frozenset()
    paused_until: dict[str, datetime] = field(default_factory=dict)

    def times(self, codes: Iterable[str], *, besides: int) -> int:
        wanted = set(codes)
        return sum(code in wanted for fence, code in self.codes.items() if fence != besides)

    def refuses(self, principal: str, now: datetime) -> bool:
        until = self.paused_until.get(principal)
        return principal in self.barred or (until is not None and now < until)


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


async def pickup_returns(s: AsyncSession, room: str, task_id: str) -> PickupReturns:
    """Возврат без временной причины постоянный: тот же исполнитель карточку больше не берёт."""
    ev = RoomTaskEventRow
    rows = await s.execute(select(ev.at, ev.kind, ev.agent, ev.fencing_token, ev.data).where(
        ev.room == room, ev.task_id == task_id,
        or_(ev.kind.in_(("claimed", "released")), _reopened_by_person(),
            and_(ev.kind == "watchdog_action", ev.data["action"].as_string() == RETURNED)),
    ).order_by(ev.id))
    codes: dict[int, str] = {}
    taken: dict[int, str] = {}
    barred: set[str] = set()
    paused: dict[str, datetime] = {}
    streak: dict[str, int] = {}
    for at, kind, agent, fence, data in rows:
        if kind == "claimed":
            if (data or {}).get("via") == "next":
                taken[fence] = agent
        elif kind == "watchdog_action":
            codes[fence] = data["code"]
        elif kind == "released":
            if taken.get(fence) != agent:
                continue
            if fence not in codes:
                barred.add(agent)
                continue
            streak[agent] = streak.get(agent, 0) + 1
            paused[agent] = at + PAUSES[min(streak[agent], len(PAUSES)) - 1]
        else:
            codes, taken, barred, paused, streak = {}, {}, set(), {}, {}
    return PickupReturns(codes, frozenset(barred), paused)
