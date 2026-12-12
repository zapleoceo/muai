"""Порты серверной политики маршрутизации (room #8734, #8755).

ExecutorPolicy — кому из исполнителей разрешена задача проекта в комнате; выдаёт только
сервер (токены, ACL), не клиент. Пустой ответ значит «никому», а не «всем». RulesSource —
активные версионированные правила маршрутизации по типу задачи. ExecutorIndex — какие
executor_id сейчас у допущенных принципалов (реестр SOL B). Реализации — реестр и пульт;
до них DenyAllPolicy, NoRules и NoExecutors."""
from __future__ import annotations

from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class ExecutorPolicy(Protocol):
    async def authorized(self, room: str, project: str) -> frozenset[str]: ...


@runtime_checkable
class RulesSource(Protocol):
    async def rules(self, task_type: str) -> tuple[Any, ...]: ...


@runtime_checkable
class ExecutorIndex(Protocol):
    async def executors_of(self, principals: frozenset[str]) -> frozenset[str]: ...


class DenyAllPolicy:
    async def authorized(self, room: str, project: str) -> frozenset[str]:
        return frozenset()


class NoRules:
    async def rules(self, task_type: str) -> tuple[Any, ...]:
        return ()


class NoExecutors:
    async def executors_of(self, principals: frozenset[str]) -> frozenset[str]:
        return frozenset()
