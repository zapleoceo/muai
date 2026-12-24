"""Порт ExecutorDirectory: серверный снимок исполнителей для маршрутизации (room #8686).

Реализует реестр SOL B (office_executors). Снимок только из проверенных сервером
данных; пустой снимок значит «некому» (route → none_eligible), а не разрешение.
Тип элемента — `ExecutorSnapshot` маршрутизации SOL A (office/routing/policy.py)."""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any, Protocol, runtime_checkable

from sqlalchemy.ext.asyncio import AsyncSession


@runtime_checkable
class ExecutorDirectory(Protocol):
    async def snapshots(self, now: datetime) -> tuple[Any, ...]: ...


class EmptyDirectory:
    """До реестра SOL B: никого нет — тень пишет none_eligible, без фиктивной готовности."""

    async def snapshots(self, now: datetime) -> tuple[Any, ...]:
        return ()


@runtime_checkable
class ProjectAccess(Protocol):
    """Подтверждённые доверенной проверкой проекты экземпляра текущей эпохи. session —
    транзакция office_accept: реализация читает в ней, а отзыв берёт исключительную
    блокировку политики (office/routing/policy_lock), поэтому проверка атомарна (#8917)."""

    async def verified(self, executor_id: str, epoch: int, now: datetime, *,
                       session: AsyncSession | None = None) -> frozenset[str]: ...


class ProvenProjects(Protocol):
    """То же доказательство сразу для снимка: epochs — экземпляр и его эпоха. Кого нет в
    ответе, у того доказанных проектов нет."""

    async def proven(self, epochs: Mapping[str, int], now: datetime
                     ) -> dict[str, frozenset[str]]: ...
