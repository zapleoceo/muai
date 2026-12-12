"""Порты источников, которых ещё нет в системе, и заглушки по контракту e0-1.

Реальный адаптер этапа E1/E7 подменяет заглушку в `deps.py`, интерфейс не меняется.
"""
from __future__ import annotations

from typing import Protocol

from dashboard.console.contracts import GuardMode, GuardsView, RegistryView


class NotAvailable(RuntimeError):
    """Действие требует бэкенда этапа, которого ещё нет."""


class GuardConflict(RuntimeError):
    """`expected_version` устарела: правило уже изменил кто-то другой."""


class ExecutorRegistry(Protocol):
    async def snapshot(self) -> RegistryView: ...


class GuardStore(Protocol):
    async def view(self) -> GuardsView: ...

    async def set_mode(self, key: str, mode: GuardMode, *, reason: str,
                       expected_version: int, changed_by: str) -> None: ...

    async def rollback(self, key: str, to_version: int, *, reason: str,
                       expected_version: int, changed_by: str) -> None: ...


class PendingExecutorRegistry:
    async def snapshot(self) -> RegistryView:
        return RegistryView(available=False, stage="E1")


class PendingGuardStore:
    async def view(self) -> GuardsView:
        return GuardsView(available=False, stage="E7")

    async def set_mode(self, key: str, mode: GuardMode, *, reason: str,
                       expected_version: int, changed_by: str) -> None:
        raise NotAvailable("ограничители появятся с этапом E7")

    async def rollback(self, key: str, to_version: int, *, reason: str,
                       expected_version: int, changed_by: str) -> None:
        raise NotAvailable("ограничители появятся с этапом E7")
