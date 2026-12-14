"""Сборка Router для диспетчера: SolRouter над серверной политикой, правилами и
реестром SOL B (каталог исполнителей и перевод принципалов в executor_id). Тест может
подменить реестр заглушками.

Основная тень и боевой проход — всегда на реестре. OFFICE_SHADOW_PRESENCE (`off` по
умолчанию, `on`) добавляет вторую выборку тени — каталог присутствия (`presence.py`),
она пишется в свою таблицу с настройкой и временем включения в каждой строке и ничего
не подменяет (Dot #9572)."""
from __future__ import annotations

import logging
import os
from datetime import UTC, datetime

from vera_shared.office.dispatch.presence import (
    PresenceDirectory,
    PresenceIndex,
    presence_config,
)
from vera_shared.office.dispatch.route_adapter import SolRouter
from vera_shared.office.dispatch.shadow import ROOM
from vera_shared.office.dispatch.shadow_presence import PresenceSample
from vera_shared.office.ports.executor_directory import ExecutorDirectory
from vera_shared.office.ports.routing_policy import ExecutorIndex
from vera_shared.office.registry.directory import PgExecutorDirectory, PgExecutorIndex
from vera_shared.office.routing.pg_policy import GrantPolicy, PgRulesSource

log = logging.getLogger(__name__)

PRESENCE_ENV = "OFFICE_SHADOW_PRESENCE"


def shadow_router(*, executors: ExecutorIndex | None = None,
                  directory: ExecutorDirectory | None = None) -> SolRouter:
    return SolRouter(room=ROOM, projects=None,
                     policy=GrantPolicy(executors or PgExecutorIndex()), rules=PgRulesSource(),
                     directory=directory or PgExecutorDirectory())


def presence_enabled() -> bool:
    raw = (os.environ.get(PRESENCE_ENV) or "off").strip().lower()
    if raw not in ("on", "off"):
        # Неверное значение не роняет бот (в нём голос и уведомления); выборка выключена.
        log.error("office shadow: %s must be on|off, got %r; presence sample is off",
                  PRESENCE_ENV, raw)
        return False
    return raw == "on"


def presence_sample(now: datetime | None = None) -> PresenceSample | None:
    """Время включения — момент сборки выборки (старт бота с флагом on) — идёт в config."""
    if not presence_enabled():
        return None
    since = (now or datetime.now(UTC)).strftime("%Y-%m-%dT%H:%M:%SZ")
    log.info("office shadow: presence sample on since %s", since)
    return PresenceSample(shadow_router(executors=PresenceIndex(),
                                        directory=PresenceDirectory(ROOM)),
                          presence_config(since))
