"""Боевой проход диспетчера (E4) — только для проектов канарейки (OFFICE_DISPATCH_CANARY).

Раунды те же, что в тени (0/5/10/15 с): офер пишется только для раунда текущего окна
(current_round) — лучшему исполнителю из ответа Router, которому в этой эпохе ещё не
предлагали, со сроком до конца окна. Окно и срок перепроверяются под блокировкой перед
записью, поэтому пропущенный раунд (не было кандидата) не рождает просроченный офер.
Офер ничего не выдаёт: задачу даёт только CAS office_accept. Запись офера идёт под той же
блокировкой строки задачи, что ручной claim и accept (room #8903), поэтому задача, взятая
иначе, офера не получает. Тень для этих задач пишется своим проходом, как прежде."""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Iterable
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_office_offers import OfficeOfferRow
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office import pm_executor_selection
from vera_shared.office.batch_quota import first_with_quota
from vera_shared.office.batches import batch_mode
from vera_shared.office.dispatch import offer_batches, offers_repo, quota_waits, retry_repo
from vera_shared.office.dispatch.canary import canary_projects, is_canary
from vera_shared.office.dispatch.issue import (
    LAST_OFFER_TTL,
    awaits_executor,
    issue_offer,
    offer_data,
    offer_deadline,
)
from vera_shared.office.dispatch.retry import RETRY_EVERY_S, retry_pass
from vera_shared.office.dispatch.schedule import LAST_ROUND, ROUND_OFFSETS_S, due_at
from vera_shared.office.dispatch.shadow import (
    DISPATCHER_AGENT,
    PASS_INTERVAL_S,
    ROOM,
    decide_bounded,
    pass_snapshot,
    shadow_pass,
)
from vera_shared.office.dispatch.shadow_repo import START_EPOCH
from vera_shared.office.executors.broker_marks import unresolved
from vera_shared.office.executors.broker_return_offers import without_brokers
from vera_shared.office.ports.router import DEFAULT_TASK_TYPE, RouteContext, Router
from vera_shared.room.task_events import record_event
from vera_shared.room.task_store import _locked
from vera_shared.timeutil import utc_naive_now

log = logging.getLogger(__name__)

BATCH = 50


def current_round(created_at: datetime, now: datetime) -> int | None:
    """Раунд, в окне которого сейчас now; вне всех окон — None (пропущенный раунд не догоняют)."""
    for round_no in range(LAST_ROUND, 0, -1):
        if due_at(created_at, round_no) <= now:
            return round_no if now < offer_deadline(created_at, round_no) else None
    return None


async def live_pass(router: Router, *, room: str = ROOM) -> int:
    """Число выданных оферов за проход; без канарейки — 0 без чтения очереди."""
    projects = canary_projects()
    if not projects:
        return 0
    now = utc_naive_now()
    async with get_session() as s:
        # The shadow scan includes unrelated projects and up to 30 minutes of old tasks.
        # Only the current offer window, returned leases and pending expiries matter here.
        since = now - timedelta(seconds=ROUND_OFFSETS_S[-1]) - LAST_OFFER_TTL
        due = await offers_repo.offer_candidates(s, room, since=since, now=now,
                                                  projects=projects, limit=BATCH)
        again = await offers_repo.reopened(s, room, since=since, now=now, limit=BATCH)
    sent = 0
    with pass_snapshot(router):  # реестр исполнителей — один раз на проход
        for task_id in dict.fromkeys([*due, *again]):
            sent += await offer_due(router, room, task_id)
    return sent


async def offer_due(router: Router, room: str, task_id: str) -> int:
    async with get_session() as s:
        row = await _locked(s, room, task_id)
        now = utc_naive_now()
        if not awaits_executor(row, now) or not is_canary(row.project):
            return 0
        dispatch = await offers_repo.dispatch_row(s, room, task_id)
        epoch = dispatch.offer_epoch
        offers = await offers_repo.task_offers(s, room, task_id, epoch)
        if any(o.state == "accepted" for o in offers):
            # Задача снова open без живой аренды: принятая аренда кончилась release-ом.
            # Новая эпоха гасит старый офер и повтор его Accepted; раунды — с этого момента.
            epoch = offers_repo.advance_epoch(dispatch, now)
            log.info("office dispatch: %s/%s reopened, offer epoch %s", room, task_id, epoch)
            offers = []
        await _expire(s, offers, now)
        start = row.created_at if epoch == START_EPOCH else dispatch.updated_at
        if epoch == START_EPOCH and current_round(start, now) is None:
            start = await offers_repo.first_offer_start(s, row, now)
        round_no = current_round(start, now)
        if (any(o.state == "sent" for o in offers) or round_no is None
                or round_no in {o.round for o in offers}):
            await s.commit()
            return 0
        if not await offers_repo.can_receive_offer(s, row, now, DISPATCHER_AGENT):
            await s.commit()
            return 0
        project = row.project
        await s.commit()  # Router читает своими сессиями: лок строки на время решения не держим
    outcome = await decide_bounded(router, RouteContext(room, task_id, project, DEFAULT_TASK_TYPE,
                                                 epoch), now)
    sent = 0
    if outcome.reason in ("picked", "ranked") and outcome.executor_ids:
        sent = await _send(room, task_id, epoch, round_no, start, outcome.executor_ids, project)
    if not sent and batch_mode() == "on":
        await _note_quota(room, task_id)
    return sent


async def _note_quota(room: str, task_id: str) -> None:
    """Карточку, которой помешал только запас подписки, после последнего раунда по этой записи найдёт retry."""
    async with get_session() as s:
        row, now = await _locked(s, room, task_id), utc_naive_now()
        if (not awaits_executor(row, now) or not is_canary(row.project)
                or not await offers_repo.can_receive_offer(s, row, now, DISPATCHER_AGENT)):
            return
        offers = await offers_repo.task_offers(s, room, task_id, await offers_repo.dispatch_epoch(
            s, room, task_id, create=False) or START_EPOCH)
        if any(o.state == "sent" for o in offers):
            return
        barred = (await retry_repo.history(s, room, task_id)).barred
        await quota_waits.note(s, row, await quota_waits.withheld(s, row, barred, now))
        await s.commit()


async def _send(room: str, task_id: str, epoch: int, round_no: int, start: datetime,
                ranked: tuple[str, ...], project: str | None) -> int:
    async with get_session() as s:
        row = await _locked(s, room, task_id)
        now = utc_naive_now()
        offers = await offers_repo.task_offers(s, room, task_id, epoch)
        if (not awaits_executor(row, now) or not is_canary(row.project)
                or row.project != project
                or await offers_repo.dispatch_epoch(s, room, task_id, create=False) != epoch
                or current_round(start, now) != round_no
                or any(o.round == round_no or o.state == "sent" for o in offers)):
            return 0  # пока решали: задачу взяли, канарейку сняли, окно раунда прошло
        if (epoch == START_EPOCH and start != row.created_at
                and start != await offers_repo.first_offer_start(s, row, now)):
            return 0  # the task's readiness changed while the router was running
        # only in the first round: silence about the batch must not cost the companions all their offers
        if round_no == 1 and await offer_batches.goes_with_another(s, row, now):
            return 0
        # Кто уже принимал задачу и вернул её в open, в новой эпохе её не получает:
        # иначе тот же отказ (нет сессии, нет workspace) крутился бы каждый проход.
        # Исполнителю брокера, вернувшему её по временной причине, она вернётся повтором.
        # Возврат человеком снимает прежние отказы. Карточку с неразобранным прогоном получает
        # только исполнитель брокера, хоть тот же самый: он прежний прогон доведёт или закроет.
        past = await retry_repo.history(s, room, task_id)
        pending = await unresolved(s, room, task_id)
        returned = set() if pending else await offers_repo.earlier_acceptors(
            s, room, task_id, epoch, after=past.reopened_epoch)
        ranked = await pm_executor_selection.eligible(s, row, now, ranked)
        ranked, busy = await retry_repo.split_busy(s, row.project, ranked)
        tried = {o.executor_id for o in offers}
        if pending or epoch in past.retry_epochs:
            brokers = await retry_repo.free_projects(s, ranked)
            ranked = tuple(e for e in ranked if e in brokers)
        if pending:
            ranked = await offers_repo.submitter_first(s, room, task_id, ranked)
        else:
            ranked = await without_brokers(s, row, ranked)
        if epoch in past.retry_epochs:  # повтор — только исполнителям брокера и по разу
            eligible = [e for e in ranked if e not in past.barred and e not in tried]
        else:
            eligible = [e for e in ranked if e not in returned]
        eligible = await offer_batches.other_sessions_first(s, row, eligible, now)
        if not await offers_repo.can_receive_offer(s, row, now, DISPATCHER_AGENT):
            return 0
        skipped = [e for e in busy if e not in returned]
        if skipped and epoch not in past.skipped_epochs | past.retry_epochs:
            await retry_repo.record_busy(s, row, epoch, skipped)
        if not eligible:
            await s.commit()
            return 0
        target = await first_with_quota(
            s, (room, task_id), [e for e in eligible if e not in tried] or eligible[:1])
        if target is None:  # the card stays in the queue, the next round looks again
            await s.commit()
            return 0
        await issue_offer(s, row, target, epoch, round_no, start, now)
        await s.commit()
    return 1


async def reopen_offer(s: AsyncSession, task: RoomTaskRow, now: datetime, *,
                       previous_epoch: int | None, ranked: tuple[str, ...]) -> bool:
    """Offer a stalled delivery again while its still-unclaimed task row is locked."""
    if not awaits_executor(task, now) or not is_canary(task.project):
        return False
    room, task_id = task.room, task.task_id
    if await offers_repo.dispatch_epoch(s, room, task_id, create=False) != previous_epoch:
        return False
    offers = (
        await offers_repo.task_offers(s, room, task_id, previous_epoch) if previous_epoch else ()
    )
    await _expire(s, offers, now)
    if any(o.state == "sent" for o in offers):
        return False
    # A running executor's heartbeat alone does not make it a new recipient.
    tried = set(await s.scalars(select(OfficeOfferRow.executor_id).where(
        OfficeOfferRow.room == room, OfficeOfferRow.task_id == task_id).distinct()))
    ranked = await pm_executor_selection.eligible(s, task, now, ranked)
    ranked, _ = await retry_repo.split_busy(s, task.project, ranked)
    if await unresolved(s, room, task_id):
        brokers = await retry_repo.free_projects(s, ranked)
        ranked = await offers_repo.submitter_first(
            s, room, task_id, tuple(e for e in ranked if e in brokers and e not in tried))
    else:
        ranked = await without_brokers(s, task, ranked)
    target = await first_with_quota(s, (room, task_id), [one for one in ranked if one not in tried])
    if target is None or not await offers_repo.can_receive_offer(s, task, now, DISPATCHER_AGENT):
        return False
    dispatch = await offers_repo.dispatch_row(s, room, task_id)
    epoch = offers_repo.advance_epoch(dispatch, now)
    await issue_offer(s, task, target, epoch, 1, now, now)
    return True


async def _expire(s: AsyncSession, offers: Iterable[OfficeOfferRow], now: datetime) -> None:
    for offer in offers:
        if offer.state == "sent" and offer.expires_at <= now:
            offer.state, offer.answered_at = "expired", now
            await record_event(s, room=offer.room, task_id=offer.task_id, kind="offer_expired",
                               data=offer_data(offer))


async def _run_pass(name: str, one_pass: Callable[[Router], Awaitable[int]], router: Router) -> None:
    try:
        await one_pass(router)
    except Exception:
        log.exception("office dispatcher: %s pass failed", name)


async def _shadow_forever(router: Router) -> None:
    while True:
        await _run_pass("shadow", shadow_pass, router)
        await asyncio.sleep(PASS_INTERVAL_S)


async def run_forever(router: Router) -> None:
    """Боевые оферы и повторы идут своим циклом, независимо от скорости тени."""
    shadow = asyncio.create_task(_shadow_forever(router))
    retry_at = time.monotonic()
    try:
        while True:
            await _run_pass("live", live_pass, router)
            if time.monotonic() >= retry_at:
                retry_at = time.monotonic() + RETRY_EVERY_S
                await _run_pass("retry", retry_pass, router)
            await asyncio.sleep(PASS_INTERVAL_S)
    finally:
        shadow.cancel()
        await asyncio.gather(shadow, return_exceptions=True)
