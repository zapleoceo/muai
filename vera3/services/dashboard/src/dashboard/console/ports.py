"""Порты источников пульта; ограничители E7 — настоящие, `console/guards.py`."""
from __future__ import annotations

from typing import Protocol

from dashboard.console.contracts import GuardMode, GuardsView


class NotAvailable(RuntimeError):
    """Действие требует бэкенда этапа, которого ещё нет."""


class GuardNotFound(LookupError):
    """Ключа нет в каталоге ограничителей: auth/ACL отсюда не выключаются."""


class GuardConflict(RuntimeError):
    """`expected_version` устарела: правило уже изменил кто-то другой."""


class GuardStore(Protocol):
    async def view(self, before: int | None = None) -> GuardsView: ...

    async def set_mode(self, key: str, mode: GuardMode, *, reason: str,
                       expected_version: int) -> None: ...

    async def rollback(self, key: str, to_version: int, *, reason: str,
                       expected_version: int) -> None: ...
