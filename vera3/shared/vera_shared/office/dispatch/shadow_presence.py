"""Вторая выборка тени (каталог присутствия) — после основной и в своём бюджете (Dot #9589).

Сначала весь registry-проход, потом presence: она получает раунды, которые основная
записала в этом проходе, и пишет их с тем же ключом (room, task_id, offer_epoch, round) и
тем же decided_at; реальное время своего решения — отдельно, measured_at. На всю выборку
прохода — один потолок PRESENCE_BUDGET_S: не успели — раунд пишется пропуском
(SKIPPED, measured_at пуст) и больше не догоняется; задержка presence не двигает
ни число, ни ритм registry. Сбой решения по одной карточке — строка ERROR, проход идёт
дальше. Голосовые просьбы (VERA_OWNED_PREFIX) в эту выборку не попадают."""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime

from vera_shared.db.engine import get_session
from vera_shared.office.dispatch import shadow_repo
from vera_shared.office.ports.router import DEFAULT_TASK_TYPE, RouteContext, Router
from vera_shared.timeutil import utc_naive_now

log = logging.getLogger(__name__)

#: на всю выборку presence одного прохода, а не на карточку
PRESENCE_BUDGET_S = 1.0
#: запись пропусков после исчерпания бюджета — своя короткая отсечка
SKIP_WRITE_S = 0.5
SKIPPED = "presence_skipped"
ERROR = "presence_error"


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


@dataclass(frozen=True)
class _Item:
    task: shadow_repo.Candidate
    round: WrittenRound


async def presence_pass(sample: PresenceSample,
                        written: list[tuple[shadow_repo.Candidate, list[WrittenRound]]]) -> int:
    """Число записанных решений presence (без пропусков)."""
    items = [_Item(task, r) for task, rounds in written
             if not task.task_id.startswith(shadow_repo.VERA_OWNED_PREFIX) for r in rounds]
    if not items:
        return 0
    done: list[_Item] = []
    try:
        await asyncio.wait_for(_decide_all(sample, items, done), PRESENCE_BUDGET_S)
    except TimeoutError:
        log.warning("office shadow presence: budget %.1fs spent, %d of %d rounds skipped",
                    PRESENCE_BUDGET_S, len(items) - len(done), len(items))
    except Exception:
        log.exception("office shadow presence: pass failed")
    left = [i for i in items if i not in done]
    if left:
        await _mark_skipped(sample, left)
    return len(done)


async def _decide_all(sample: PresenceSample, items: list[_Item], done: list[_Item]) -> None:
    for item in items:
        await _decide_one(sample, item)
        done.append(item)


async def _decide_one(sample: PresenceSample, item: _Item) -> None:
    task, r = item.task, item.round
    try:
        outcome = await sample.router.decide(RouteContext(
            task.room, task.task_id, task.project, DEFAULT_TASK_TYPE, r.epoch), r.decided_at)
        values = {"reason": outcome.reason, "rule_version": outcome.rule_version,
                  "policy_version": outcome.policy_version,
                  "executor_ids": list(outcome.executor_ids)}
    except Exception:
        log.exception("office shadow presence: decide failed on %s", task.task_id)
        values = {"reason": ERROR, "rule_version": None, "policy_version": None,
                  "executor_ids": []}
    async with get_session() as s:
        await shadow_repo.record_presence(s, **_key(sample, item), **values,
                                          measured_at=utc_naive_now())


async def _mark_skipped(sample: PresenceSample, items: list[_Item]) -> None:
    try:
        async with asyncio.timeout(SKIP_WRITE_S):
            async with get_session() as s:
                for item in items:
                    await shadow_repo.record_presence(
                        s, **_key(sample, item), reason=SKIPPED, rule_version=None,
                        policy_version=None, executor_ids=[], measured_at=None)
    except TimeoutError:
        log.warning("office shadow presence: %d skips not written in time", len(items))
    except Exception:
        log.exception("office shadow presence: writing %d skips failed", len(items))


def _key(sample: PresenceSample, item: _Item) -> dict[str, object]:
    r = item.round
    return {"room": item.task.room, "task_id": item.task.task_id, "offer_epoch": r.epoch,
            "round": r.round, "due_at": r.due_at, "decided_at": r.decided_at,
            "legacy_holder": item.task.legacy_holder, "config": sample.config}
