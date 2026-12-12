"""Реализации портов ExecutorPolicy и RulesSource поверх таблиц 073.

Допуск выдаётся принципалу (имени токена), а не экземпляру: экземпляр эфемерен. Перевод
принципалов в executor_id делает ExecutorIndex (реестр SOL B); до него — NoExecutors,
и политика честно отвечает «никому»."""
from __future__ import annotations

from typing import Any

from vera_shared.db.engine import get_session
from vera_shared.office.ports.routing_policy import ExecutorIndex
from vera_shared.office.routing import policy_repo
from vera_shared.office.routing.policy import RoutingRule


class GrantPolicy:
    def __init__(self, executors: ExecutorIndex) -> None:
        self._executors = executors

    async def authorized(self, room: str, project: str) -> frozenset[str]:
        async with get_session() as s:
            principals = policy_repo.principals_of(
                await policy_repo.current_grant(s, room, project))
        if not principals:
            return frozenset()
        return await self._executors.executors_of(principals)


class PgRulesSource:
    async def rules(self, task_type: str) -> tuple[RoutingRule, ...]:
        async with get_session() as s:
            rows = await policy_repo.active_rules(s, task_type)
        return tuple(rule_of(r.task_type, r.version, r.candidates) for r in rows)


def rule_of(task_type: str, version: int, candidates: Any) -> RoutingRule:
    """candidates — непустой список tier; иное — ошибка конфигурации, тень пишет router_error."""
    if not isinstance(candidates, list) or not candidates or not all(
            isinstance(tier, str) and tier for tier in candidates):
        raise ValueError(f"routing rule {task_type} v{version}: candidates must list tiers")
    return RoutingRule(task_type, version, tuple(candidates))
