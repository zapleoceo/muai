"""Теневой проход диспетчера: для каждой ждущей задачи записывает наступившие раунды
с ответом Router. Ничего не назначает, не трогает аренды и office_task_dispatch, не даёт
права на accept; идемпотентен (уникальность раунда), поэтому два прохода сразу или проход
после рестарта не дают дублей. Сбой или зависание Router на одной задаче записывается
как её ответ и не задерживает хвост очереди дольше ROUTER_TIMEOUT_S."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta

from vera_shared.db.engine import get_session
from vera_shared.office.dispatch import shadow_repo
from vera_shared.office.dispatch.schedule import due_at, due_rounds
from vera_shared.office.dispatch.shadow_presence import (
    PresenceSample,
    WrittenRound,
    record_presence_safely,
)
from vera_shared.office.ports.router import (
    DEFAULT_TASK_TYPE,
    RouteContext,
    RouteOutcome,
    Router,
)
from vera_shared.timeutil import utc_naive_now

log = logging.getLogger(__name__)

ROOM = "main"
DISPATCHER_AGENT = "vera"
WINDOW = timedelta(minutes=30)
BATCH = 50
PASS_INTERVAL_S = 1.0
ROUTER_TIMEOUT_S = 0.5


async def shadow_pass(router: Router, *, room: str = ROOM,
                      presence: PresenceSample | None = None) -> int:
    """Число записанных раундов основной выборки (registry) за проход; presence пишется
    рядом в свою таблицу и в счёт не входит."""
    now = utc_naive_now()
    async with get_session() as s:
        waiting = await shadow_repo.candidates(s, room=room, since=now - WINDOW, now=now,
                                               dispatcher_agent=DISPATCHER_AGENT, limit=BATCH)
    written = 0
    for task in waiting:
        rounds = await _record_due(router, task)
        written += len(rounds)
        if presence is not None:
            await record_presence_safely(presence, task, rounds)
    return written


async def decide_bounded(router: Router, ctx: RouteContext, now: datetime) -> RouteOutcome:
    try:
        return await asyncio.wait_for(router.decide(ctx, now), ROUTER_TIMEOUT_S)
    except TimeoutError:
        log.warning("office shadow dispatcher: router timeout on %s", ctx.task_id)
        return RouteOutcome("router_timeout")
    except Exception:
        log.exception("office shadow dispatcher: router failed on %s", ctx.task_id)
        return RouteOutcome("router_error")


async def _record_due(router: Router, task: shadow_repo.Candidate) -> list[WrittenRound]:
    written: list[WrittenRound] = []
    async with get_session() as s:
        epoch = await shadow_repo.offer_epoch(s, task.room, task.task_id)
        done = await shadow_repo.recorded_rounds(s, task.room, task.task_id, epoch)
        now = utc_naive_now()
        for round_no in due_rounds(task.created_at, now, done):
            outcome = await decide_bounded(router, RouteContext(
                task.room, task.task_id, task.project, DEFAULT_TASK_TYPE, epoch), now)
            due = due_at(task.created_at, round_no)
            if await shadow_repo.record(
                    s, room=task.room, task_id=task.task_id, offer_epoch=epoch, round=round_no,
                    due_at=due, decided_at=now,
                    reason=outcome.reason, rule_version=outcome.rule_version,
                    policy_version=outcome.policy_version,
                    executor_ids=list(outcome.executor_ids), legacy_holder=task.legacy_holder):
                written.append(WrittenRound(epoch, round_no, due, now))
    return written

