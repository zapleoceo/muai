"""ProjectAccess поверх ответов исполнителя на пробы доступа (миграция 077).

Проект попадает в снимок, только если результат этой комнаты для экземпляра и эпохи не
истёк и его привязки совпадают с серверной правдой сейчас (access_truth.binding_holds).
С session (транзакция office_accept) читает в ней под FOR SHARE: отзыв workspace берёт
исключительную блокировку политики и ждёт commit идущего accept (#8917).
Канареечный office_accept проверяет результат в комнате задачи. Восстановление
доставки передаёт PgProjectAccess(room) в PgExecutorDirectory для той же проверки."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.office.registry import access_repo as repo
from vera_shared.office.registry.access_probes import binding_of
from vera_shared.office.registry.access_truth import binding_holds
from vera_shared.office.registry.rows import naive_at


class PgProjectAccess:
    def __init__(self, room: str) -> None:
        self._room = room

    async def verified(self, executor_id: str, epoch: int, now: datetime, *,
                       session: AsyncSession | None = None) -> frozenset[str]:
        if session is not None:
            return await self._verified(session, executor_id, epoch, now, for_share=True)
        async with get_session() as s:
            return await self._verified(s, executor_id, epoch, now, for_share=False)

    async def proven(self, epochs: Mapping[str, int], now: datetime
                     ) -> dict[str, frozenset[str]]:
        """Один запрос на всех вместе с проверкой привязок (access_repo.proven_results):
        в реестре сотни старых экземпляров, живых результатов единицы."""
        found: defaultdict[str, set[str]] = defaultdict(set)
        async with get_session() as s:
            for instance_id, epoch, project in await repo.proven_results(
                    s, self._room, naive_at(now)):
                if epochs.get(instance_id) == epoch:
                    found[instance_id].add(project)
        return {executor_id: frozenset(projects) for executor_id, projects in found.items()}

    async def _verified(self, s: AsyncSession, executor_id: str, epoch: int, now: datetime, *,
                        for_share: bool) -> frozenset[str]:
        rows = await repo.results_of(s, self._room, executor_id, epoch, naive_at(now),
                                     for_share=for_share)
        return frozenset([row.project_key for row in rows
                          if await binding_holds(s, binding_of(row))])
