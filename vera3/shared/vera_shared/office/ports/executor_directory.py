"""Порт ExecutorDirectory: серверный снимок исполнителей для маршрутизации (room #8686).

Реализует реестр SOL B (office_executors). Снимок только из проверенных сервером
данных; пустой снимок значит «некому» (route → none_eligible), а не разрешение.
Тип элемента — `ExecutorSnapshot` маршрутизации SOL A (office/routing/policy.py)."""
from __future__ import annotations

from datetime import datetime
from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class ExecutorDirectory(Protocol):
    async def snapshots(self, now: datetime) -> tuple[Any, ...]: ...


class EmptyDirectory:
    """До реестра SOL B: никого нет — тень пишет none_eligible, без фиктивной готовности."""

    async def snapshots(self, now: datetime) -> tuple[Any, ...]:
        return ()
