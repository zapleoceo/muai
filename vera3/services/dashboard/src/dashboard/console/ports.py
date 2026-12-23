"""Порты источников пульта и заглушка реестра по контракту e0-1.

Реальный адаптер этапа E1 подменит заглушку в `deps.py`, интерфейс не меняется;
ограничители E7 уже настоящие — `console/guards.py`.
"""
from __future__ import annotations

from typing import Protocol

from dashboard.console.contracts import GuardMode, GuardsView, RegistryView


class NotAvailable(RuntimeError):
    """Действие требует бэкенда этапа, которого ещё нет."""


class GuardNotFound(LookupError):
    """Ключа нет в каталоге ограничителей: auth/ACL отсюда не выключаются."""


class GuardConflict(RuntimeError):
    """`expected_version` устарела: правило уже изменил кто-то другой."""


class ExecutorRegistry(Protocol):
    async def snapshot(self) -> RegistryView: ...


class GuardStore(Protocol):
    async def view(self) -> GuardsView: ...

    async def set_mode(self, key: str, mode: GuardMode, *, reason: str,
                       expected_version: int) -> None: ...

    async def rollback(self, key: str, to_version: int, *, reason: str,
                       expected_version: int) -> None: ...


class PendingExecutorRegistry:
    async def snapshot(self) -> RegistryView:
        return RegistryView(available=False, stage="E1")
