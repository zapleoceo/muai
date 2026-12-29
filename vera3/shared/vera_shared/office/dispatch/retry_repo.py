"""SQL повторов для исполнителей брокера: заявка о свободных проектах, история отказов
карточки, карточки с временным отказом или без единого предложения. Обычные исполнители v2 здесь не участвуют.

Отдельной таблицы нет. Временный возврат помечен причиной принятого офера (`returned_*`),
пропуск занятого проекта — событием offer_declined с причиной project_busy, номер повтора —
полем retry события offer_sent, предел — событием watchdog_action offers_exhausted. Счёт
начинается заново, когда карточку вернул человек, владелец закрыл сверенный прогон или по ней
начался настоящий прогон."""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import and_, exists, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from vera_shared.db.models_office_dispatch import OfficeTaskDispatchRow
from vera_shared.db.models_office_offers import OfficeOfferRow
from vera_shared.db.models_office_registry import OfficeExecutorRow
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.office.dispatch.shadow_repo import START_EPOCH
from vera_shared.office.executors.broker_marks import (
    BROKER_PREFIX,
    CHECKED,
    has_live_mark,
    mark_state,
    unresolved,
)
from vera_shared.office.routing.project_key import access_key_or_none, project_key_or_none
from vera_shared.room.review_guard import review_condition
from vera_shared.room.source_kind import HUMAN
from vera_shared.room.task_events import record_event

#: host_fault и run_lost — сбой на сервере брокера (executors/broker_faults.py), не карточки
TEMPORARY = ("busy", "quota", "disabled", "host_fault", "run_lost")
RETURNED = tuple(f"returned_{code}" for code in TEMPORARY)
PROJECT_BUSY = "project_busy"
EXHAUSTED = "offers_exhausted"
#: карточка ждёт только запаса подписки (quota_waits.py)
NO_QUOTA = "no_quota"
#: слот занят или квота исчерпана: такая попытка относится к исполнителю
QUOTA_RETURNS = ("quota", "returned_quota")
SLOT_BUSY = ("busy", "returned_busy", *QUOTA_RETURNS)
#: события, которыми человек возвращает карточку в работу
HUMAN_REOPEN = ("unblocked", "start_approved")
#: сданный PR вернул исполнителю красный CI (broker_ci.py): предложения начинаются заново
CI_RED = "ci_red"
#: замечания проверяющего к сданному PR пришли сообщением (broker_release_queue.py): так же начинают заново
REVIEW_REMARK = "review_remark"
GAVE_UP = "Автоподбор исполнителя брокера остановлен: "


@dataclass(frozen=True)
class RetryHistory:
    """attempts, tries, since и ended — после последнего сброса; эпохи — за всю жизнь карточки."""
    attempts: int
    tries: int
    since: datetime | None
    retry_epochs: frozenset[int]
    skipped_epochs: frozenset[int]
    barred: frozenset[str]
    ended: bool
    reopened_epoch: int  # последняя эпоха оферов до возврата человеком
    offered: bool  # исполнителю брокера карточку хоть раз предлагали
    no_quota: bool = False  # предложению хоть раз помешал только запас подписки
    last_quota: bool = False  # последний раунд остановился именно из-за квоты


def without_give_up(note: str | None) -> str:
    """Заметка без строки о прекращении автоподбора: её пишет Офис, а не автор карточки."""
    text = note or ""
    return text.partition("\n")[2] if text.startswith(GAVE_UP) else text


def _resets(event: Any) -> Any:
    return or_(and_(event.kind.in_(HUMAN_REOPEN), or_(
                   event.source_kind == HUMAN, event.data["action"].as_string().in_((CI_RED, REVIEW_REMARK)))),
               and_(event.kind == "progress", or_(
                   mark_state(event) == "started",
                   and_(mark_state(event) == CHECKED, event.source_kind == HUMAN))))


async def free_projects(s: AsyncSession, executor_ids: Iterable[str]) -> dict[str, frozenset[str]]:
    """Свободные проекты по последней заявке — только исполнители брокера."""
    ex = OfficeExecutorRow
    rows = await s.execute(select(ex.executor_id, ex.projects_available).where(
        ex.executor_id.in_(list(executor_ids)), ex.principal.startswith(BROKER_PREFIX)))
    return {ident: frozenset(filter(None, map(access_key_or_none, claimed or ())))
            for ident, claimed in rows}


async def has_broker_executors(s: AsyncSession) -> bool:
    """Был ли в реестре хоть один исполнитель брокера: без них повторять некому."""
    return bool(await s.scalar(select(exists().where(
        OfficeExecutorRow.principal.startswith(BROKER_PREFIX)))))


async def free_brokers(s: AsyncSession, project: str | None, now: datetime) -> list[str]:
    """Готовые исполнители брокера, у которых этот проект свободен."""
    ex, key = OfficeExecutorRow, access_key_or_none(project)
    claims = await s.execute(select(ex.executor_id, ex.projects_available).where(
        ex.principal.startswith(BROKER_PREFIX), ex.status == "ready", ex.ready_until > now,
        or_(ex.paused_until.is_(None), ex.paused_until <= now)))
    return [ident for ident, claimed in claims if key in map(access_key_or_none, claimed or ())]


async def has_free_broker(s: AsyncSession, project: str | None, now: datetime) -> bool:
    """Дешёвая проверка до Router: готов ли хоть один исполнитель брокера с этим проектом."""
    return bool(await free_brokers(s, project, now))


async def split_busy(s: AsyncSession, project: str | None, ranked: tuple[str, ...]
                     ) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """(кому можно предложить, исполнители брокера с занятым проектом). Заявка только
    убирает кандидата: допуск и доступ она не даёт."""
    key, free = access_key_or_none(project), await free_projects(s, ranked)
    busy = tuple(e for e in ranked if e in free and key not in free[e])
    return tuple(e for e in ranked if e not in busy), busy


async def record_busy(s: AsyncSession, task: RoomTaskRow, epoch: int,
                      executor_ids: Iterable[str]) -> None:
    for executor_id in executor_ids:
        await record_event(s, room=task.room, task_id=task.task_id, kind="offer_declined",
                           data={"offer_epoch": epoch, "executor_id": executor_id,
                                 "reason": PROJECT_BUSY})


async def mark_returned(s: AsyncSession, room: str, task_id: str, executor_id: str,
                        fencing: int, code: str) -> bool:
    """Причина возврата принятой карточки; без пометки возврат считается постоянным.
    False — офера у этой аренды нет: карточку взяли из очереди."""
    if code not in TEMPORARY:
        raise ValueError(f"{code!r} is not a temporary refusal")
    offer = OfficeOfferRow
    marked = await s.execute(update(offer).where(
        offer.room == room, offer.task_id == task_id, offer.executor_id == executor_id,
        offer.state == "accepted", offer.accepted_fencing == fencing,
    ).values(reason=f"returned_{code}"))
    return bool(marked.rowcount)


async def history(s: AsyncSession, room: str, task_id: str) -> RetryHistory:
    offer, ex, ev = OfficeOfferRow, OfficeExecutorRow, RoomTaskEventRow
    events = (await s.execute(select(ev.at, ev.kind, ev.data).where(
        ev.room == room, ev.task_id == task_id,
        or_(ev.kind.in_(("offer_sent", "offer_declined", "watchdog_action")), _resets(ev),
            and_(ev.kind == "claimed", ~ev.agent.startswith(BROKER_PREFIX))),
    ).order_by(ev.id))).all()
    retries: set[int] = set()
    skipped: set[int] = set()
    counted: set[int] = set()
    since: datetime | None = None
    epoch = reopened_epoch = 0
    ended = no_quota = False
    # A later human claim or explicit quota-window closure supersedes an old refusal.
    quota_cleared_epoch = 0
    for at, kind, raw in events:
        data = raw or {}
        if kind == "progress" or kind in HUMAN_REOPEN:
            counted, since, ended = set(), at, False
            # A broker run may start and later exhaust quota in this very epoch.
            # Only a human reopen/check clears its prior offer's refusal.
            if kind in HUMAN_REOPEN or data["broker_run"]["state"] == CHECKED:
                reopened_epoch = epoch
        elif kind == "claimed":  # работу вёл другой держатель: это время — не ожидание
            since = None
            quota_cleared_epoch = epoch
        elif kind == "watchdog_action":
            ended = ended or data.get("action") == EXHAUSTED
            no_quota = no_quota or data.get("action") == NO_QUOTA
            if data.get("action") == NO_QUOTA and data.get("waits") is False:
                quota_cleared_epoch = epoch
        else:
            epoch, since = max(epoch, int(data["offer_epoch"])), since or at
            if kind == "offer_sent" and data.get("retry") is not None:
                retries.add(int(data["offer_epoch"]))
                counted.add(int(data["offer_epoch"]))
            elif kind == "offer_declined" and data.get("reason") == PROJECT_BUSY:
                skipped.add(int(data["offer_epoch"]))
    offers = (await s.execute(select(offer.executor_id, offer.offer_epoch, offer.state,
                                     offer.reason).join(
        ex, ex.executor_id == offer.executor_id).where(
        offer.room == room, offer.task_id == task_id,
        ex.principal.startswith(BROKER_PREFIX)))).all()
    busy = {at_epoch for _, at_epoch, _, reason in offers if reason in SLOT_BUSY}
    barred = {ident for ident, at_epoch, state, reason in offers if at_epoch > reopened_epoch
              and ((state == "declined" and reason not in TEMPORARY)
                   or (state == "accepted" and reason not in RETURNED))}
    if barred and await unresolved(s, room, task_id):
        barred = set()  # прежний прогон разберёт только исполнитель брокера, хоть тот же самый
    latest = [reason for _, at_epoch, _, reason in offers if at_epoch == epoch and at_epoch > max(reopened_epoch, quota_cleared_epoch)]
    last_quota = bool(latest) and all(reason in QUOTA_RETURNS for reason in latest)
    return RetryHistory(len(counted - busy), len(counted), since, frozenset(retries),
                        frozenset(skipped), frozenset(barred), ended, reopened_epoch,
                        bool(offers), no_quota, last_quota)


async def returned_times(s: AsyncSession, room: str, task_id: str, codes: Iterable[str], *,
                         besides: int) -> int:
    """Сколько раз карточка возвращалась по этим причинам с тех пор, как её вернул человек.
    besides — fencing аренды, которая сейчас завершается: её возврат ещё не прошлый."""
    past, offer = await history(s, room, task_id), OfficeOfferRow
    return len((await s.scalars(select(offer.offer_id).where(
        offer.room == room, offer.task_id == task_id, offer.state == "accepted",
        offer.reason.in_([f"returned_{code}" for code in codes]),
        offer.accepted_fencing != besides, offer.offer_epoch > past.reopened_epoch))).all())


async def epoch_start(s: AsyncSession, task: RoomTaskRow) -> tuple[int, datetime]:
    """Эпоха оферов и начало её раундов. Строки нет, если диспетчер пропустил всё первое окно."""
    row = await s.get(OfficeTaskDispatchRow, (task.room, task.task_id), populate_existing=True)
    if row is None:
        return START_EPOCH, task.created_at
    return row.offer_epoch, task.created_at if row.offer_epoch == START_EPOCH else row.updated_at


async def with_open_offer(s: AsyncSession, executor_ids: Iterable[str],
                          now: datetime) -> frozenset[str]:
    offer = OfficeOfferRow
    return frozenset(await s.scalars(select(offer.executor_id).where(
        offer.executor_id.in_(list(executor_ids)), offer.state == "sent",
        offer.expires_at > now)))


async def candidates(s: AsyncSession, room: str, *, now: datetime,
                     projects: frozenset[str], missed: bool = False) -> list[str]:
    """Свободные карточки канарейки, которые исполнитель брокера не взял по временной причине
    или чей прежний прогон ещё не разобран. missed — ещё и те, что ему ни разу не предлагали:
    в первые секунды карточки свободных не было (none_free) или диспетчер не работал."""
    task, offer, ex, ev = RoomTaskRow, OfficeOfferRow, OfficeExecutorRow, RoomTaskEventRow
    later = aliased(RoomTaskEventRow)
    to_broker = and_(offer.room == task.room, offer.task_id == task.task_id,
                     ex.executor_id == offer.executor_id,
                     ex.principal.startswith(BROKER_PREFIX))
    refused = exists().where(
        to_broker,
        or_(offer.state == "expired",
            and_(offer.state == "declined", offer.reason.in_(TEMPORARY)),
            and_(offer.state == "accepted", offer.reason.in_(RETURNED))))
    own = and_(ev.room == task.room, ev.task_id == task.task_id)
    skipped = exists().where(own, ev.kind == "offer_declined",
                             ev.data["reason"].as_string() == PROJECT_BUSY)
    # без квоты офера могло не быть ни одного: карточку вернёт в выборку этот след
    no_quota = exists().where(own, ev.kind == "watchdog_action", ev.data["action"].as_string() == NO_QUOTA)
    ended = exists().where(own, ev.kind == "watchdog_action",
                           ev.data["action"].as_string() == EXHAUSTED,
                           ~exists().where(later.room == ev.room, later.task_id == ev.task_id,
                                           later.id > ev.id, _resets(later)).correlate(ev))
    offered = exists().where(to_broker)
    # след ищется только у карточек, которые исполнителю брокера хоть раз предлагали
    traces = [refused, skipped, no_quota, and_(offered, has_live_mark()), *([~offered] if missed else [])]
    rows = await s.execute(select(task.task_id, task.project).where(
        task.room == room, task.status == "open", task.auto_pickup.is_(True), ~review_condition(),
        task.recovery_hold.is_(False), task.pending_handoff_to.is_(None),
        or_(task.lease_until.is_(None), task.lease_until <= now),
        or_(task.waiting_until.is_(None), task.waiting_until <= now),
        or_(*traces), ~ended,
    ).order_by(task.priority, task.created_at, task.task_id))
    return [key for key, project in rows if project_key_or_none(project) in projects]
