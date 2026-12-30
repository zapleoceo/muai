"""Repeat temporary Broker refusals without an attempt or lifetime cutoff.

Retries keep the existing increasing delay and pass budget. Only an accepted
lease starts work; an unresolved run is checked before a replacement starts.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office import pm_owner_choice
from vera_shared.office.dispatch import offers_repo, quota_waits, retry_repo
from vera_shared.office.dispatch.canary import canary_projects, is_canary, offers_missed
from vera_shared.office.dispatch.issue import awaits_executor, issue_offer, offer_deadline
from vera_shared.office.dispatch.schedule import LAST_ROUND
from vera_shared.office.dispatch.shadow import (
    DISPATCHER_AGENT,
    ROOM,
    decide_bounded,
    pass_snapshot,
)
from vera_shared.office.executors.broker_marks import unresolved
from vera_shared.office.executors.broker_returns import pickup_returns
from vera_shared.office.files_in_work import files_busy
from vera_shared.office.ports.router import DEFAULT_TASK_TYPE, RouteContext, Router
from vera_shared.room.queue_addressing import _delivery_reserved
from vera_shared.room.task_store import _locked
from vera_shared.timeutil import utc_naive_now

RETRY_EVERY_S = 15.0
RETRY_BATCH = 20
#: меньше окна раунда (5 с): повторы не должны съесть живой офер
RETRY_BUDGET_S = 2.0
#: растущая пауза до часа; после расписания последняя повторяется
RETRY_DELAYS = tuple(timedelta(minutes=m) for m in (1, 2, 5, 10, 20, 30, 60, 60, 60, 60, 60, 60))
#: уже просмотренные карточки текущего круга, по комнатам
_seen: dict[str, set[str]] = {}


@dataclass(frozen=True)
class RetryPlan:
    epoch: int
    tries: int
    barred: frozenset[str]


def _batch(room: str, waiting: list[str]) -> list[str]:
    """Следующие карточки круга: ранние в очереди не заслоняют остальных."""
    seen = _seen.setdefault(room, set())
    fresh = [task_id for task_id in waiting if task_id not in seen]
    if not fresh:
        seen.clear()
        fresh = waiting
    return fresh[:RETRY_BATCH]


async def retry_pass(router: Router, *, room: str = ROOM) -> int:
    """Число повторных оферов за проход; без канарейки или без единого исполнителя брокера
    в реестре — 0 без чтения очереди."""
    projects = canary_projects()
    if not projects:
        return 0
    async with get_session() as s:
        if not await retry_repo.has_broker_executors(s):
            return 0
        waiting = await retry_repo.candidates(s, room, now=utc_naive_now(), projects=projects,
                                            missed=offers_missed())
    sent, deadline = 0, time.monotonic() + RETRY_BUDGET_S
    with pass_snapshot(router):  # реестр исполнителей — один раз на проход
        for task_id in _batch(room, waiting):
            _seen[room].add(task_id)
            sent += await retry_due(router, room, task_id)
            if time.monotonic() >= deadline:
                break
    return sent


async def _plan(s: AsyncSession, row: RoomTaskRow | None, now: datetime) -> RetryPlan | None:
    """План повтора под блокировкой строки; None — рано или карточка занята."""
    if not awaits_executor(row, now) or not is_canary(row.project):
        return None
    epoch, start = await retry_repo.epoch_start(s, row)
    # sent и accepted текущей эпохи закрывает обычный проход: он же сдвигает эпоху возврата
    if any(o.state in ("sent", "accepted")
           for o in await offers_repo.task_offers(s, row.room, row.task_id, epoch)):
        return None
    past = await retry_repo.history(s, row.room, row.task_id)
    missed = not past.offered and (offers_missed() or past.no_quota)
    if not (past.offered or past.since or missed):
        return None  # ни разу не предлагали, а их раздача выключена
    pause = (timedelta(0) if missed or past.last_quota
             else RETRY_DELAYS[min(past.tries, len(RETRY_DELAYS) - 1)])
    if now < offer_deadline(start, LAST_ROUND) + pause:
        return None
    if (not await offers_repo.can_receive_offer(s, row, now, DISPATCHER_AGENT)
            or await pm_owner_choice.owner_assigned(s, row)
            or await _delivery_reserved(s, row, now, None)
            or await files_busy(s, row, now)):
        return None  # пауза, зависимость, занятые файлы или адресное назначение повтор не тратят
    if (not await unresolved(s, row.room, row.task_id)
            and (await pickup_returns(s, row.room, row.task_id)).submitted):
        return None  # повтор — только серверным исполнителям, а сданную работу они не берут
    return RetryPlan(epoch, past.tries, past.barred)


async def retry_due(router: Router, room: str, task_id: str) -> int:
    async with get_session() as s:
        row, now = await _locked(s, room, task_id), utc_naive_now()
        plan = await _plan(s, row, now)
        if row is None or plan is None:
            return 0
        if not await retry_repo.has_free_broker(s, row.project, now):
            await quota_waits.close(s, row)
            await s.commit()
            return 0  # ждём без Router: таких карточек много, а проход общий с живыми оферами
        project = row.project
    outcome = await decide_bounded(
        router, RouteContext(room, task_id, project, DEFAULT_TASK_TYPE, plan.epoch + 1),
        utc_naive_now())
    if outcome.reason in ("router_timeout", "router_error"):
        return 0
    ranked = outcome.executor_ids if outcome.reason in ("picked", "ranked") else ()
    async with get_session() as s:
        row, now = await _locked(s, room, task_id), utc_naive_now()
        if row is None or row.project != project or await _plan(s, row, now) != plan:
            return 0  # пока решали, карточку взяли, предложили или изменили
        target = await _free_target(s, row, ranked, plan, now)
        await quota_waits.close(s, row)
        if target is None:
            await s.commit()
            return 0
        epoch = offers_repo.advance_epoch(
            await offers_repo.dispatch_row(s, room, task_id), now)
        await issue_offer(s, row, target, epoch, 1, now, now, retry=plan.tries + 1)
        await s.commit()
    return 1


async def _free_target(s: AsyncSession, row: RoomTaskRow, ranked: tuple[str, ...],
                       plan: RetryPlan, now: datetime) -> str | None:
    ranked, _ = await retry_repo.split_busy(s, row.project, ranked)
    brokers = await retry_repo.free_projects(s, ranked)
    # открытый офер другой карточки займёт исполнителя: второй сжёг бы повтор на «занят»
    offered = await retry_repo.with_open_offer(s, brokers, now)
    ranked = await offers_repo.offerable(s, row, tuple(e for e in ranked if e in brokers), plan.barred, now)
    return next((e for e in ranked if e not in offered), None)

