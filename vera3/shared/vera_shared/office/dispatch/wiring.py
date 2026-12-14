"""Сборка Router для диспетчера: SolRouter над серверной политикой, правилами и
реестром SOL B (каталог исполнителей и перевод принципалов в executor_id). Тест может
подменить реестр заглушками.

OFFICE_SHADOW_DIRECTORY выбирает каталог только для теневого прохода: `presence`
(по умолчанию) — присутствие в комнате (`presence.py`), `registry` — реестр SOL B, как
у боевого прохода. Боевой проход всегда на реестре."""
from __future__ import annotations

import logging
import os

from vera_shared.office.dispatch.presence import PresenceDirectory, PresenceIndex
from vera_shared.office.dispatch.route_adapter import SolRouter
from vera_shared.office.dispatch.shadow import ROOM
from vera_shared.office.ports.executor_directory import ExecutorDirectory
from vera_shared.office.ports.routing_policy import ExecutorIndex
from vera_shared.office.registry.directory import PgExecutorDirectory, PgExecutorIndex
from vera_shared.office.routing.pg_policy import GrantPolicy, PgRulesSource

log = logging.getLogger(__name__)

SHADOW_DIRECTORY_ENV = "OFFICE_SHADOW_DIRECTORY"
SHADOW_DIRECTORIES = ("presence", "registry")


def shadow_router(*, executors: ExecutorIndex | None = None,
                  directory: ExecutorDirectory | None = None) -> SolRouter:
    return SolRouter(room=ROOM, projects=None,
                     policy=GrantPolicy(executors or PgExecutorIndex()), rules=PgRulesSource(),
                     directory=directory or PgExecutorDirectory())


def shadow_directory() -> str:
    raw = (os.environ.get(SHADOW_DIRECTORY_ENV) or "presence").strip().lower()
    if raw not in SHADOW_DIRECTORIES:
        raise ValueError(f"{SHADOW_DIRECTORY_ENV} must be one of {SHADOW_DIRECTORIES}, got {raw!r}")
    return raw


def shadow_only_router() -> SolRouter:
    """Router теневого прохода; боевой проход берёт `shadow_router()` — реестр. Неверное
    значение флага не роняет бот (в нём голос и уведомления): тень остаётся на реестре."""
    try:
        directory = shadow_directory()
    except ValueError:
        log.error("office shadow: bad %s, shadow stays on the registry", SHADOW_DIRECTORY_ENV)
        directory = "registry"
    if directory == "registry":
        return shadow_router()
    return shadow_router(executors=PresenceIndex(), directory=PresenceDirectory(ROOM))
