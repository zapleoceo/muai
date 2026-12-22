"""Повтор офера исполнителю брокера после временного отказа: занят, квота, выключен, брокер
молчал, сбой сервера.

Обычные раунды эпохи идут как прежде. Если карточка после них свободна, а исполнитель
брокера не взял её по временной причине, она предлагается снова новой эпохой: один офер,
растущая пауза, не больше len(RETRY_DELAYS) попыток. Попытка тратится только на свободного
исполнителя; пока слот или проект занят, карточка ждёт, но не дольше WAIT_LIMIT. На пределе в
карточку один раз пишется причина, и о ней уходит одно сообщение. Проход ограничен числом карточек
и временем: он идёт в одном цикле с живыми оферами; остальные карточки достаются следующим проходам.
Аренду, как и раньше, даёт только office_accept, поэтому
второй прогон из повтора не возникает: карточка с неясной судьбой прогона стоит в blocked."""
from __future__ import annotations

import time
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
from vera_shared.office.executors.broker_alerts import alert_gave_up
from vera_shared.office.ports.router import DEFAULT_TASK_TYPE, RouteContext, Router
from vera_shared.room.source_kind import SERVICE
from vera_shared.room.task_events import record_event
from vera_shared.room.task_queue import _delivery_reserved
from vera_shared.room.task_store import _locked
from vera_shared.timeutil import utc_naive_now

RETRY_EVERY_S = 15.0
RETRY_BATCH = 20
#: меньше окна раунда (5 с): повторы не должны съесть живой офер
RETRY_BUDGET_S = 2.0
#: в сумме около семи часов: дольше одного прогона и пятичасового окна подписки
RETRY_DELAYS = tuple(timedelta(minutes=m) for m in (1, 2, 5, 10, 20, 30, 60, 60, 60, 60, 60, 60))
WAIT_LIMIT = timedelta(hours=24)
#: уже просмотренные карточки текущего круга, по комнатам
_seen: dict[str, set[str]] = {}


@dataclass(frozen=True)
class RetryPlan:
    epoch: int
    since: datetime
    attempts: int
    tries: int
    barred: frozenset[str]

    @property
    def spent(self) -> bool:
        return self.attempts >= len(RETRY_DELAYS)

    def overdue(self, now: datetime) -> bool:
        return now - self.since >= WAIT_LIMIT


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
        waiting = await retry_repo.candidates(s, room, now=utc_naive_now(), projects=projects)
    sent, deadline = 0, time.monotonic() + RETRY_BUDGET_S
    for task_id in _batch(room, waiting):
        _seen[room].add(task_id)
        sent += await retry_due(router, room, task_id)
        if time.monotonic() >= deadline:
            break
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
    pause = (timedelta(0) if past.attempts >= len(RETRY_DELAYS)
             else RETRY_DELAYS[min(past.tries, len(RETRY_DELAYS) - 1)])
    if past.ended or now < offer_deadline(start, LAST_ROUND) + pause:
        return None
    if (not await offers_repo.can_receive_offer(s, row, now, DISPATCHER_AGENT)
            or await pm_models.owner_assigned(s, row)
            or await _delivery_reserved(s, row, now, None)):
        return None  # пауза, зависимость или адресное назначение повтор не тратят
    return RetryPlan(epoch, past.since or start, past.attempts, past.tries, past.barred)


async def retry_due(router: Router, room: str, task_id: str) -> int:
    async with get_session() as s:
        row, now = await _locked(s, room, task_id), utc_naive_now()
        plan = await _plan(s, row, now)
        if row is None or plan is None:
            return 0
        if (not plan.spent and not plan.overdue(now)
                and not await retry_repo.has_free_broker(s, row.project, now)):
            return 0  # ждём без Router: таких карточек много, а проход общий с живыми оферами
        project = row.project
    outcome = await decide_bounded(
        router, RouteContext(room, task_id, project, DEFAULT_TASK_TYPE, plan.epoch + 1),
        utc_naive_now())
    if outcome.reason in ("router_timeout", "router_error"):
        return 0
    ranked = outcome.executor_ids if outcome.reason in ("picked", "ranked") else ()
    why: str | None = None
    async with get_session() as s:
        row, now = await _locked(s, room, task_id), utc_naive_now()
        if row is None or row.project != project or await _plan(s, row, now) != plan:
            return 0  # пока решали, карточку взяли, предложили или изменили
        target = await _free_target(s, row, ranked, plan, now)
        if plan.spent or (plan.overdue(now)
                          and (target is None or plan.tries >= len(RETRY_DELAYS))):
            why = await _give_up(s, row, plan, now)
        elif target is None:
            return 0
        else:
            epoch = offers_repo.advance_epoch(
                await offers_repo.dispatch_row(s, room, task_id), now)
            await issue_offer(s, row, target, epoch, 1, now, now, retry=plan.tries + 1)
        await s.commit()
    if why is None:
        return 1
    await alert_gave_up(DISPATCHER_AGENT, room, task_id, plan.epoch, why)  # строка уже свободна
    return 0


async def _free_target(s: AsyncSession, row: RoomTaskRow, ranked: tuple[str, ...],
                       plan: RetryPlan, now: datetime) -> str | None:
    ranked = await pm_models.eligible(s, row, now, ranked)
    ranked, _ = await retry_repo.split_busy(s, row.project, ranked)
    brokers = await retry_repo.free_projects(s, ranked)
    # открытый офер другой карточки займёт исполнителя: второй сжёг бы повтор на «занят»
    offered = await retry_repo.with_open_offer(s, brokers, now)
    ranked = await offers_repo.submitter_first(
        s, row.room, row.task_id,
        tuple(e for e in ranked if e in brokers and e not in plan.barred))
    return next((e for e in ranked if e not in offered), None)


async def _give_up(s: AsyncSession, row: RoomTaskRow, plan: RetryPlan, now: datetime) -> str:
    """Пишет предел в карточку и возвращает причину."""
    waited = int((now - plan.since).total_seconds() // 3600)
    why = (f"повторных предложений: {plan.attempts}, исполнитель брокера каждый раз был "
           "без квоты, выключен или не ответил" if plan.spent
           else f"свободного исполнителя брокера нет уже {waited} ч")
    text = f"{retry_repo.GAVE_UP}{why}. Возьмите карточку вручную."
    note = retry_repo.without_give_up(row.note)
    row.note = f"{text}\n{note}" if note else text
    await record_event(s, room=row.room, task_id=row.task_id, kind="watchdog_action",
                       agent=DISPATCHER_AGENT, source_kind=SERVICE, text=text,
                       fencing_token=row.fencing_token,
                       data={"action": retry_repo.EXHAUSTED, "attempts": plan.attempts,
                             "offer_epoch": plan.epoch})
    return why
