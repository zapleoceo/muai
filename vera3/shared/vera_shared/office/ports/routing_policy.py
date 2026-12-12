"""Порты серверной политики маршрутизации (room #8734, #8755).

ExecutorPolicy — кому из исполнителей разрешена задача проекта в комнате; выдаёт только
сервер (токены, ACL), не клиент. Пустой ответ значит «никому», а не «всем». RulesSource —
активные версионированные правила маршрутизации по типу задачи. Реализации — реестр и
пульт; до них DenyAllPolicy и NoRules."""
from __future__ import annotations

from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class ExecutorPolicy(Protocol):
    async def authorized(self, room: str, project: str) -> frozenset[str]: ...


@runtime_checkable
class RulesSource(Protocol):
    async def rules(self, task_type: str) -> tuple[Any, ...]: ...


class DenyAllPolicy:
    async def authorized(self, room: str, project: str) -> frozenset[str]:
        return frozenset()


class NoRules:
    async def rules(self, task_type: str) -> tuple[Any, ...]:
        return ()
