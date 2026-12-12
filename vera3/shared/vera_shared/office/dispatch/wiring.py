"""Сборка Router для теневого диспетчера: SolRouter над серверной политикой и правилами.

Каталог исполнителей и перевод принципалов в executor_id — реестр SOL B; пока его нет,
EmptyDirectory и NoExecutors: тень пишет честное none_authorized / no_rule, а не готовность."""
from __future__ import annotations

from vera_shared.office.dispatch.route_adapter import SolRouter
from vera_shared.office.dispatch.shadow import ROOM
from vera_shared.office.ports.executor_directory import EmptyDirectory, ExecutorDirectory
from vera_shared.office.ports.routing_policy import ExecutorIndex, NoExecutors
from vera_shared.office.routing.pg_policy import GrantPolicy, PgRulesSource


def shadow_router(*, executors: ExecutorIndex | None = None,
                  directory: ExecutorDirectory | None = None) -> SolRouter:
    return SolRouter(room=ROOM, projects=None,
                     policy=GrantPolicy(executors or NoExecutors()), rules=PgRulesSource(),
                     directory=directory or EmptyDirectory())
