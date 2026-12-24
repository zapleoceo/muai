"""Реестр SOL B как порты ExecutorDirectory и ExecutorIndex для SolRouter.

Снимок — только проверенное сервером: статус и окно готовности текущей эпохи экземпляра,
живые аренды экземпляра, квота, tier из серверного конфига (на момент снимка). Проекты —
только подтверждённые доверенной серверной проверкой (порт ProjectAccess); заявка клиента
из office_hello не в счёт, и пока проверки нет, проектов нет — route() отвечает
none_eligible (room #8791)."""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.office.ports.executor_directory import ProvenProjects
from vera_shared.office.registry import registry_repo as repo
from vera_shared.office.registry.rows import naive_at
from vera_shared.office.registry.tiers import tier_of
from vera_shared.office.routing.policy import ExecutorSnapshot


class NoVerifiedAccess:
    """Нет доверенной проверки доступа к проекту — возможность неизвестна, проект не в снимке."""

    async def verified(self, executor_id: str, epoch: int, now: datetime, *,
                       session: AsyncSession | None = None) -> frozenset[str]:
        del session  # проверки нет — читать нечего
        return frozenset()

    async def proven(self, epochs: Mapping[str, int], now: datetime
                     ) -> dict[str, frozenset[str]]:
        return {}


class PgExecutorDirectory:
    def __init__(self, access: ProvenProjects | None = None) -> None:
        self._access = access or NoVerifiedAccess()

    async def snapshots(self, now: datetime) -> tuple[ExecutorSnapshot, ...]:
        at = naive_at(now)
        async with get_session() as s:
            rows = await repo.current_executors(s)
            leases = await repo.live_leases(s, [r.executor_id for r in rows], at)
        proven = await self._access.proven({r.executor_id: r.epoch for r in rows}, now)
        views: list[ExecutorSnapshot] = []
        for r in rows:
            views.append(ExecutorSnapshot(
                executor_id=r.executor_id, tier=tier_of(r.principal),
                status=r.status,  # type: ignore[arg-type]
                quota_state=r.quota_state,  # type: ignore[arg-type]
                ready_until=r.ready_until,
                projects_available=proven.get(r.executor_id, frozenset()),
                active_leases=leases.get(r.executor_id, 0), max_parallel=r.max_parallel,
                paused_until=r.paused_until))
        return tuple(views)


class PgExecutorIndex:
    async def executors_of(self, principals: frozenset[str]) -> frozenset[str]:
        async with get_session() as s:
            rows = await repo.current_executors(s, principals=principals)
        return frozenset(r.executor_id for r in rows)
