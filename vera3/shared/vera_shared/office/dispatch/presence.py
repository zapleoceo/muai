"""Каталог присутствия — вторая выборка тени (OFFICE_SHADOW_PRESENCE), рядом с реестром.

Реестр SOL B пуст, пока исполнители не ходят в office_hello/office_wait (runner
выключен, Dot не регистрируется), и тень всегда отвечает none_eligible. Чтобы суточная
сверка что-то доказывала, тень видит принципалов из OFFICE_EXECUTOR_TIERS так, как их
видно в комнате: готов, если за PRESENCE_WINDOW писал в комнату или работал с задачами;
проекты — те, куда его пускает текущий допуск. Это заявка, а не проверка: такой каталог
никогда не попадает в боевой проход (оферы, accept) и не подменяет основную тень на
реестре: решения пишутся в office_dispatch_shadow_presence (миграция 083) с config.
executor_id — `presence:<принципал>`."""
from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta

from vera_shared.db.engine import get_session
from vera_shared.office.dispatch import presence_repo as repo
from vera_shared.office.registry.rows import naive_at
from vera_shared.office.registry.tiers import ENV, parse_tiers, tier_of
from vera_shared.office.routing.policy import ExecutorSnapshot

PRESENCE_WINDOW = timedelta(minutes=15)
PREFIX = "presence:"
#: присутствие ничего не говорит о загрузке; предел параллельности тень не выдумывает
UNBOUNDED = 1_000_000


def presence_id(principal: str) -> str:
    return f"{PREFIX}{principal}"


def presence_config(since: str) -> str:
    """Настройка выборки в каждой строке результата: окно, tiers и время включения."""
    minutes = int(PRESENCE_WINDOW.total_seconds() // 60)
    tiers = ",".join(f"{p}:{t}" for p, t in sorted(parse_tiers(os.environ.get(ENV)).items()))
    return f"presence window={minutes}m tiers={tiers} on_since={since}"[:200]


def _principals() -> frozenset[str]:
    return frozenset(parse_tiers(os.environ.get(ENV)))


class PresenceDirectory:
    def __init__(self, room: str) -> None:
        self._room = room

    async def snapshots(self, now: datetime) -> tuple[ExecutorSnapshot, ...]:
        principals = _principals()
        if not principals:
            return ()
        at = naive_at(now)
        async with get_session() as s:
            seen = await repo.last_seen(s, self._room, principals, at - PRESENCE_WINDOW)
            leases = await repo.live_leases(s, self._room, principals, at)
            grants = await repo.granted_projects(s, self._room)
        views = []
        for principal in sorted(principals):
            last = seen.get(principal)
            ready_until = (last + PRESENCE_WINDOW).replace(tzinfo=UTC) if last else None
            views.append(ExecutorSnapshot(
                executor_id=presence_id(principal), tier=tier_of(principal),
                status="ready" if ready_until and ready_until > now else "offline",
                quota_state="ok", ready_until=ready_until,
                projects_available=frozenset(p for p, who in grants.items() if principal in who),
                active_leases=leases.get(principal, 0), max_parallel=UNBOUNDED))
        return tuple(views)


class PresenceIndex:
    async def executors_of(self, principals: frozenset[str]) -> frozenset[str]:
        return frozenset(presence_id(p) for p in principals & _principals())
