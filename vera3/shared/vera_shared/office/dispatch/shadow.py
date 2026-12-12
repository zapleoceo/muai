"""Теневой проход диспетчера: для каждой ждущей задачи записывает наступившие раунды
с ответом Router. Ничего не назначает и не трогает аренды; идемпотентен (уникальность
раунда), поэтому два прохода сразу или проход после рестарта не дают дублей."""
from __future__ import annotations

import asyncio
import logging
from datetime import timedelta

from vera_shared.db.engine import get_session
from vera_shared.office.dispatch import shadow_repo
from vera_shared.office.dispatch.schedule import due_at, due_rounds
from vera_shared.office.ports.router import DEFAULT_TASK_TYPE, RouteContext, Router
from vera_shared.timeutil import utc_naive_now

log = logging.getLogger(__name__)

ROOM = "main"
DISPATCHER_AGENT = "vera"
WINDOW = timedelta(minutes=30)
BATCH = 50
PASS_INTERVAL_S = 1.0


async def shadow_pass(router: Router, *, room: str = ROOM) -> int:
    """Число записанных раундов за проход."""
    now = utc_naive_now()
    async with get_session() as s:
        waiting = await shadow_repo.candidates(s, room=room, since=now - WINDOW, now=now,
                                               dispatcher_agent=DISPATCHER_AGENT, limit=BATCH)
    written = 0
    for task in waiting:
        written += await _record_due(router, task)
    return written


async def _record_due(router: Router, task: shadow_repo.Candidate) -> int:
    written = 0
    async with get_session() as s:
        epoch = await shadow_repo.offer_epoch(s, task.room, task.task_id)
        done = await shadow_repo.recorded_rounds(s, task.room, task.task_id, epoch)
        now = utc_naive_now()
        for round_no in due_rounds(task.created_at, now, done):
            outcome = await router.decide(RouteContext(
                task.room, task.task_id, task.project, DEFAULT_TASK_TYPE, epoch), now)
            written += await shadow_repo.record(
                s, room=task.room, task_id=task.task_id, offer_epoch=epoch, round=round_no,
                due_at=due_at(task.created_at, round_no), decided_at=now,
                reason=outcome.reason, rule_version=outcome.rule_version,
                executor_ids=list(outcome.executor_ids), legacy_holder=task.legacy_holder)
    return written


async def run_forever(router: Router) -> None:
    """Запускается только при OFFICE_DISPATCH=shadow (проверка — у вызывающего)."""
    while True:
        try:
            await shadow_pass(router)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("office shadow dispatcher: pass failed")
        await asyncio.sleep(PASS_INTERVAL_S)
