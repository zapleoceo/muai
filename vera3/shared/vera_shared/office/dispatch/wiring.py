"""Сборка Router для теневого диспетчера: SolRouter над серверной политикой, правилами и
реестром SOL B (каталог исполнителей и перевод принципалов в executor_id). Тест может
подменить реестр заглушками. pick_router — agents.pick v2 (O1) над доказанным доступом."""
from __future__ import annotations

from vera_shared.office.dispatch.route_adapter import SolRouter
from vera_shared.office.dispatch.shadow import ROOM
from vera_shared.office.pick.directory import PgPickDirectory
from vera_shared.office.pick.router import PickRouter
from vera_shared.office.ports.executor_directory import ExecutorDirectory
from vera_shared.office.ports.routing_policy import ExecutorIndex
from vera_shared.office.registry.directory import PgExecutorDirectory, PgExecutorIndex
from vera_shared.office.routing.pg_policy import GrantPolicy, PgRulesSource


def shadow_router(*, room: str = ROOM, executors: ExecutorIndex | None = None,
                  directory: ExecutorDirectory | None = None) -> SolRouter:
    return SolRouter(room=room, projects=None,
                     policy=GrantPolicy(executors or PgExecutorIndex()), rules=PgRulesSource(),
                     directory=directory or PgExecutorDirectory())


def pick_router() -> PickRouter:
    return PickRouter(room=ROOM, rules=PgRulesSource(), directory=PgPickDirectory(ROOM))
