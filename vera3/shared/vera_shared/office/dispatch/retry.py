"""Повтор офера исполнителю брокера после временного отказа: занят, квота, брокер молчал.

Обычные раунды эпохи идут как прежде. Если карточка после них свободна, а исполнитель
брокера не взял её по временной причине, она предлагается снова новой эпохой: один офер,
растущая пауза, не больше len(RETRY_DELAYS) повторов. Повтор тратится только на свободного
исполнителя; пока проект занят, карточка ждёт, но не дольше WAIT_LIMIT. На пределе в
карточку один раз пишется причина. Аренду, как и раньше, даёт только office_accept, поэтому
второй прогон из повтора не возникает: карточка с неясной судьбой прогона стоит в blocked."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office import pm_models
from vera_shared.office.dispatch import offers_repo, retry_repo
from vera_shared.office.dispatch.canary import canary_projects, is_canary
from vera_shared.office.dispatch.issue import awaits_executor, issue_offer, offer_deadline
from vera_shared.office.dispatch.schedule import LAST_ROUND
from vera_shared.office.dispatch.shadow import DISPATCHER_AGENT, ROOM, decide_bounded
from vera_shared.office.ports.router import DEFAULT_TASK_TYPE, RouteContext, Router
from vera_shared.room.source_kind import SERVICE
from vera_shared.room.task_events import record_event
from vera_shared.room.task_queue import _delivery_reserved
from vera_shared.room.task_store import _locked
from vera_shared.timeutil import utc_naive_now

RETRY_EVERY_S = 15.0
#: в сумме около семи часов: дольше одного прогона и пятичасового окна подписки
RETRY_DELAYS = tuple(timedelta(minutes=m) for m in (1, 2, 5, 10, 20, 30, 60, 60, 60, 60, 60, 60))
WAIT_LIMIT = timedelta(hours=24)
MAX_NOTE = 4000


@dataclass(frozen=True)
class RetryPlan:
    epoch: int
    start: datetime
    attempts: int
    barred: frozenset[str]


async def retry_pass(router: Router, *, room: str = ROOM) -> int:
    """Число повторных оферов за проход; без канарейки — 0 без чтения очереди."""
    projects = canary_projects()
    if not projects:
        return 0
    async with get_session() as s:
        waiting = await retry_repo.candidates(s, room, now=utc_naive_now(), projects=projects)
    sent = 0
    for task_id in waiting:
        sent += await retry_due(router, room, task_id)
    return sent


async def _plan(s: AsyncSession, row: RoomTaskRow | None, now: datetime) -> RetryPlan | None:
    """План повтора под блокировкой строки; None — рано, карточка занята или закрыта пределом."""
    if not awaits_executor(row, now) or not is_canary(row.project):
        return None
    current = await retry_repo.epoch_start(s, row)
    if current is None:
        return None
    epoch, start = current
    # sent и accepted текущей эпохи закрывает обычный проход: он же сдвигает эпоху возврата
    if any(o.state in ("sent", "accepted")
           for o in await offers_repo.task_offers(s, row.room, row.task_id, epoch)):
        return None
    past = await retry_repo.history(s, row.room, row.task_id)
    pause = RETRY_DELAYS[past.attempts] if past.attempts < len(RETRY_DELAYS) else timedelta(0)
    if past.ended or now < offer_deadline(start, LAST_ROUND) + pause:
        return None
    if (not await offers_repo.can_receive_offer(s, row, now, DISPATCHER_AGENT)
            or await pm_models.owner_assigned(s, row)
            or await _delivery_reserved(s, row, now, None)):
        return None  # пауза, зависимость или адресное назначение повтор не тратят
    return RetryPlan(epoch, start, past.attempts, past.barred)


async def retry_due(router: Router, room: str, task_id: str) -> int:
    async with get_session() as s:
        row, now = await _locked(s, room, task_id), utc_naive_now()
        plan = await _plan(s, row, now)
        if row is None or plan is None:
            return 0
        if (plan.attempts < len(RETRY_DELAYS) and now - plan.start < WAIT_LIMIT
                and not await retry_repo.has_free_broker(s, row.project)):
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
        if plan.attempts >= len(RETRY_DELAYS) or (
                target is None and now - plan.start >= WAIT_LIMIT):
            await _give_up(s, row, plan, now)
            await s.commit()
            return 0
        if target is None:
            return 0
        epoch = offers_repo.advance_epoch(await offers_repo.dispatch_row(s, room, task_id), now)
        await issue_offer(s, row, target, epoch, 1, now, now, retry=plan.attempts + 1)
        await s.commit()
    return 1


async def _free_target(s: AsyncSession, row: RoomTaskRow, ranked: tuple[str, ...],
                       plan: RetryPlan, now: datetime) -> str | None:
    ranked = await pm_models.eligible(s, row, now, ranked)
    ranked, _ = await retry_repo.split_busy(s, row.project, ranked)
    brokers = await retry_repo.free_projects(s, ranked)
    # открытый офер другой карточки займёт исполнителя: второй сжёг бы повтор на «занят»
    offered = await retry_repo.with_open_offer(s, brokers, now)
    return next((e for e in ranked
                 if e in brokers and e not in plan.barred and e not in offered), None)


async def _give_up(s: AsyncSession, row: RoomTaskRow, plan: RetryPlan, now: datetime) -> None:
    waited = int((now - plan.start).total_seconds() // 3600)
    why = (f"повторных предложений: {plan.attempts}, исполнитель брокера каждый раз был занят, "
           "без квоты или не ответил" if plan.attempts >= len(RETRY_DELAYS)
           else f"свободного исполнителя брокера нет уже {waited} ч")
    text = f"Автоподбор исполнителя брокера остановлен: {why}. Возьмите карточку вручную."
    row.note = f"{text}\n{row.note}"[:MAX_NOTE] if row.note else text
    await record_event(s, room=row.room, task_id=row.task_id, kind="watchdog_action",
                       agent=DISPATCHER_AGENT, source_kind=SERVICE, text=text,
                       fencing_token=row.fencing_token,
                       data={"action": retry_repo.EXHAUSTED, "attempts": plan.attempts,
                             "offer_epoch": plan.epoch})
