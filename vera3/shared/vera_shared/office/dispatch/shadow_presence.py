"""Вторая выборка тени (каталог присутствия) — изолированно от основной (Dot #9572).

Пишет только те раунды, которые основная выборка (registry) записала в этом же проходе,
с тем же ключом (room, task_id, offer_epoch, round) и тем же decided_at — это и есть
одновременный замер; раунды до включения выборки она не догоняет. Свой таймаут на
карточку и свой перехват ошибок: сбой или задержка presence не прерывает registry-проход.
Голосовые просьбы (VERA_OWNED_PREFIX) в эту выборку не попадают; основную не трогает."""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime

from vera_shared.db.engine import get_session
from vera_shared.office.dispatch import shadow_repo
from vera_shared.office.ports.router import DEFAULT_TASK_TYPE, RouteContext, RouteOutcome, Router

log = logging.getLogger(__name__)

#: на всю карточку: решения всех её раундов и запись
PRESENCE_TIMEOUT_S = 1.0


@dataclass(frozen=True)
class PresenceSample:
    """Router на каталоге присутствия и настройка выборки для каждой строки результата."""
    router: Router
    config: str


@dataclass(frozen=True)
class WrittenRound:
    """Раунд, записанный основной выборкой в этом проходе."""
    epoch: int
    round: int
    due_at: datetime
    decided_at: datetime


async def record_presence_safely(sample: PresenceSample, task: shadow_repo.Candidate,
                                 rounds: list[WrittenRound]) -> int:
    if not rounds or task.task_id.startswith(shadow_repo.VERA_OWNED_PREFIX):
        return 0
    try:
        return await asyncio.wait_for(_record(sample, task, rounds), PRESENCE_TIMEOUT_S)
    except TimeoutError:
        log.warning("office shadow presence: timeout on %s", task.task_id)
    except Exception:
        log.exception("office shadow presence: failed on %s", task.task_id)
    return 0


async def _decide(router: Router, task: shadow_repo.Candidate, epoch: int,
                  at: datetime) -> RouteOutcome:
    return await router.decide(RouteContext(task.room, task.task_id, task.project,
                                            DEFAULT_TASK_TYPE, epoch), at)


async def _record(sample: PresenceSample, task: shadow_repo.Candidate,
                  rounds: list[WrittenRound]) -> int:
    written = 0
    async with get_session() as s:
        for r in rounds:
            outcome = await _decide(sample.router, task, r.epoch, r.decided_at)
            written += await shadow_repo.record_presence(
                s, room=task.room, task_id=task.task_id, offer_epoch=r.epoch, round=r.round,
                due_at=r.due_at, decided_at=r.decided_at, reason=outcome.reason,
                rule_version=outcome.rule_version, policy_version=outcome.policy_version,
                executor_ids=list(outcome.executor_ids), legacy_holder=task.legacy_holder,
                config=sample.config)
    return written
