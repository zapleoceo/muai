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
import secrets
from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import TypeGuard

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_office_offers import OfficeOfferRow
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office import pm_models
from vera_shared.office.dispatch import offers_repo
from vera_shared.office.dispatch.canary import canary_projects, is_canary
from vera_shared.office.dispatch.schedule import LAST_ROUND, ROUND_OFFSETS_S, due_at
from vera_shared.office.dispatch.shadow import (
    DISPATCHER_AGENT,
    PASS_INTERVAL_S,
    ROOM,
    decide_bounded,
    shadow_pass,
)
from vera_shared.office.dispatch.shadow_repo import START_EPOCH
from vera_shared.office.ports.router import DEFAULT_TASK_TYPE, RouteContext, Router
from vera_shared.room.task_events import record_event
from vera_shared.room.task_store import _locked
from vera_shared.timeutil import utc_naive_now

log = logging.getLogger(__name__)

BATCH = 50
#: срок офера последнего раунда: дальше задачу ведёт сторож (E6)
LAST_OFFER_TTL = timedelta(seconds=5)


def _expires(created_at: datetime, round_no: int) -> datetime:
    if round_no < LAST_ROUND:
        return due_at(created_at, round_no + 1)
    return due_at(created_at, round_no) + LAST_OFFER_TTL


def current_round(created_at: datetime, now: datetime) -> int | None:
    """Раунд, в окне которого сейчас now; вне всех окон — None (пропущенный раунд не догоняют)."""
    for round_no in range(LAST_ROUND, 0, -1):
        if due_at(created_at, round_no) <= now:
            return round_no if now < _expires(created_at, round_no) else None
    return None


def _waiting(row: RoomTaskRow | None, now: datetime) -> TypeGuard[RoomTaskRow]:
    return bool(row is not None and row.status == "open"
                and not (row.lease_until and row.lease_until > now))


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
    for task_id in dict.fromkeys([*due, *again]):
        sent += await offer_due(router, room, task_id)
    return sent


async def offer_due(router: Router, room: str, task_id: str) -> int:
    async with get_session() as s:
        row = await _locked(s, room, task_id)
        now = utc_naive_now()
        if not _waiting(row, now) or not is_canary(row.project):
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
        round_no = current_round(start, now)
        if (any(o.state == "sent" for o in offers) or round_no is None
                or round_no in {o.round for o in offers}):
            await s.commit()
            return 0
        project = row.project
        await s.commit()  # Router читает своими сессиями: лок строки на время решения не держим
    outcome = await decide_bounded(router, RouteContext(room, task_id, project, DEFAULT_TASK_TYPE,
                                                 epoch), now)
    if outcome.reason not in ("picked", "ranked") or not outcome.executor_ids:
        return 0
    return await _send(room, task_id, epoch, round_no, start, outcome.executor_ids, project)


async def _send(room: str, task_id: str, epoch: int, round_no: int, start: datetime,
                ranked: tuple[str, ...], project: str | None) -> int:
    async with get_session() as s:
        row = await _locked(s, room, task_id)
        now = utc_naive_now()
        offers = await offers_repo.task_offers(s, room, task_id, epoch)
        if (not _waiting(row, now) or not is_canary(row.project)
                or row.project != project
                or await offers_repo.dispatch_epoch(s, room, task_id, create=False) != epoch
                or current_round(start, now) != round_no
                or any(o.round == round_no or o.state == "sent" for o in offers)):
            return 0  # пока решали: задачу взяли, канарейку сняли, окно раунда прошло
        # Кто уже принимал задачу и вернул её в open, в новой эпохе её не получает:
        # иначе тот же отказ (нет сессии, нет workspace) крутился бы каждый проход.
        returned = await offers_repo.earlier_acceptors(s, room, task_id, epoch)
        ranked = await pm_models.eligible(s, row, now, ranked)
        eligible = [e for e in ranked if e not in returned]
        if not eligible or not await offers_repo.can_receive_offer(s, row, now, DISPATCHER_AGENT):
            return 0
        tried = {o.executor_id for o in offers}
        target = next((e for e in eligible if e not in tried), eligible[0])
        await _issue(s, row, target, epoch, round_no, start, now)
        await s.commit()
    return 1


async def reopen_offer(s: AsyncSession, task: RoomTaskRow, now: datetime, *,
                       previous_epoch: int | None, ranked: tuple[str, ...]) -> bool:
    """Offer a stalled delivery again while its still-unclaimed task row is locked."""
    if not _waiting(task, now) or not is_canary(task.project):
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
    ranked = await pm_models.eligible(s, task, now, ranked)
    target = next((executor_id for executor_id in ranked if executor_id not in tried), None)
    if target is None or not await offers_repo.can_receive_offer(s, task, now, DISPATCHER_AGENT):
        return False
    dispatch = await offers_repo.dispatch_row(s, room, task_id)
    epoch = offers_repo.advance_epoch(dispatch, now)
    await _issue(s, task, target, epoch, 1, now, now)
    return True


async def _expire(s: AsyncSession, offers: Iterable[OfficeOfferRow], now: datetime) -> None:
    for offer in offers:
        if offer.state == "sent" and offer.expires_at <= now:
            offer.state, offer.answered_at = "expired", now
            await record_event(s, room=offer.room, task_id=offer.task_id, kind="offer_expired",
                               data=_data(offer))


async def _issue(s: AsyncSession, task: RoomTaskRow, target: str, epoch: int,
                 round_no: int, start: datetime, now: datetime) -> None:
    offer = OfficeOfferRow(offer_id=f"of_{secrets.token_hex(12)}", room=task.room,
                           task_id=task.task_id, executor_id=target, round=round_no,
                           offer_epoch=epoch, state="sent", sent_at=now,
                           expires_at=_expires(start, round_no))
    s.add(offer)
    await record_event(
        s, room=task.room, task_id=task.task_id, kind="offer_sent", data=_data(offer)
    )


def _data(o: OfficeOfferRow) -> dict[str, object]:
    return {"offer_id": o.offer_id, "offer_epoch": o.offer_epoch,
            "executor_id": o.executor_id, "round": o.round}


async def run_forever(router: Router) -> None:
    """При OFFICE_DISPATCH=shadow (проверка — у вызывающего): тень каждый проход, оферы —
    только при непустой канарейке. Сбой одного прохода не валит другой."""
    while True:
        for name, one_pass in (("shadow", shadow_pass), ("live", live_pass)):
            try:
                await one_pass(router)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("office dispatcher: %s pass failed", name)
        await asyncio.sleep(PASS_INTERVAL_S)
