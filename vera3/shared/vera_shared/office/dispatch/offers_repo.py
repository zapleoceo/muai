"""SQL боевых оферов: эпоха задачи, оферы раунда, открытые оферы исполнителя."""
from __future__ import annotations

from collections.abc import Collection, Sequence
from datetime import datetime, timedelta

from sqlalchemy import and_, exists, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from vera_shared.db.models_office_dispatch import OfficeTaskDispatchRow
from vera_shared.db.models_office_offers import OfficeOfferRow
from vera_shared.db.models_office_registry import OfficeExecutorRow
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.office import pm_executor_selection, pm_owner_choice
from vera_shared.office.auto_release import NAME as RELEASE_AGENT
from vera_shared.office.cloud_launchers import CLOUD_AGENTS
from vera_shared.office.cloud_marks import cloud_first
from vera_shared.office.dispatch.canary import canary_projects
from vera_shared.office.dispatch.shadow_repo import START_EPOCH
from vera_shared.office.executors.broker_marks import open_mark, submitter_of
from vera_shared.office.janitor.prs import known_repos
from vera_shared.office.janitor.service import pr_refs_of
from vera_shared.office.routing.project_key import project_key_or_none
from vera_shared.room.queue_checks import _still_eligible
from vera_shared.room.release_wait import exact_release_report
from vera_shared.room.review_guard import review_condition
from vera_shared.room.source_kind import HUMAN, SERVICE
from vera_shared.timeutil import utc_naive_now

#: столько же живёт готовность исполнителя (enrollment.READY_TTL_S): дольше молчит — его нет
SUBMITTER_SILENT = timedelta(minutes=3)
DEPENDENCY_READY = "dependency_ready"
_GONE = ("offline", "disabled", "archived")


async def lock_pm_slot(s: AsyncSession, ident: str) -> tuple[OfficeExecutorRow | None, int]:
    """Serialize PM offers for different cards with each other and with office_accept.

    Skip a contended executor instead of waiting behind another card's choice. Count
    after taking the lock so a committed offer or its replacement lease is visible.
    """
    reg = await s.scalar(select(OfficeExecutorRow).where(
        OfficeExecutorRow.executor_id == ident).with_for_update(skip_locked=True)
        .execution_options(populate_existing=True))
    if not reg:
        return None, 0
    now = utc_naive_now()
    leases = select(func.count()).select_from(RoomTaskRow).where(
        RoomTaskRow.holder_instance == ident, RoomTaskRow.lease_until > now)
    pending = select(func.count()).select_from(OfficeOfferRow).where(
        OfficeOfferRow.executor_id == ident, OfficeOfferRow.state == "sent",
        OfficeOfferRow.expires_at > now)
    used = await s.scalar(select(leases.scalar_subquery() + pending.scalar_subquery()))
    return reg, reg.max_parallel - (used or 0)


async def can_receive_offer(s: AsyncSession, task: RoomTaskRow, now: datetime, agent: str) -> bool:
    """Apply Room's automatic-pickup rules to the locked task at issue and acceptance.
    A card with an unfinished broker run stays eligible here: live, retry and office_accept
    themselves limit it to broker executors."""
    if task.pending_handoff_to or (task.waiting_until and task.waiting_until > now):
        return False
    if (task.responsible in pm_owner_choice.PENDING_ASSIGNEES
            and pm_owner_choice.awaits_pick(task, await pm_owner_choice.policy_for(s, task))):
        return False
    if agent not in CLOUD_AGENTS and agent != "watchdog" and await cloud_first(s, task, now):
        return False
    return await _still_eligible(s, task, now, agent, broker_offer=True)


async def dispatch_row(s: AsyncSession, room: str, task_id: str) -> OfficeTaskDispatchRow:
    """Строка эпохи для боевого прохода: заводится при первом офере (эпоха 1)."""
    row = await s.get(OfficeTaskDispatchRow, (room, task_id), populate_existing=True)
    if row is None:
        row = OfficeTaskDispatchRow(room=room, task_id=task_id, offer_epoch=START_EPOCH)
        s.add(row)
        await s.flush()
    return row


async def dispatch_epoch(s: AsyncSession, room: str, task_id: str, *,
                         create: bool) -> int | None:
    """Текущая эпоха оферов; create=True — боевой проход заводит строку (эпоха 1)."""
    if create:
        return (await dispatch_row(s, room, task_id)).offer_epoch
    row = await s.get(OfficeTaskDispatchRow, (room, task_id), populate_existing=True)
    return row.offer_epoch if row else None


def advance_epoch(row: OfficeTaskDispatchRow, now: datetime) -> int:
    """Новая эпоха с момента now: оферы и Accepted прошлой эпохи больше не действуют."""
    row.offer_epoch += 1
    row.updated_at = now
    return row.offer_epoch


async def reopened(s: AsyncSession, room: str, *, since: datetime, now: datetime,
                   limit: int) -> list[str]:
    """Returned leases, current recovery rounds and outstanding offers needing expiry."""
    task, dispatch, offer = RoomTaskRow, OfficeTaskDispatchRow, OfficeOfferRow
    pending = exists().where(
        offer.room == dispatch.room, offer.task_id == dispatch.task_id,
        offer.offer_epoch == dispatch.offer_epoch, offer.state.in_(("accepted", "sent")))
    rows = await s.execute(select(task.task_id, task.project).join(dispatch, and_(
        dispatch.room == task.room, dispatch.task_id == task.task_id)).where(
        task.room == room, task.status == "open", task.auto_pickup.is_(True), ~review_condition(),
        task.pending_handoff_to.is_(None),
        or_(task.lease_until.is_(None), task.lease_until <= now),
        or_(task.waiting_until.is_(None), task.waiting_until <= now),
        or_(pending, and_(dispatch.offer_epoch > START_EPOCH, dispatch.updated_at >= since)),
    ).order_by(dispatch.updated_at, task.task_id))
    projects = canary_projects()
    return [key for key, project in rows if project_key_or_none(project) in projects][:limit]


async def offer_candidates(s: AsyncSession, room: str, *, since: datetime, now: datetime,
                           projects: frozenset[str], limit: int) -> list[str]:
    """Apply the batch size after the canary filter, within the first offer window."""
    task = RoomTaskRow
    event = RoomTaskEventRow
    just_ready = select(event.task_id).where(
        event.room == room, event.at >= since, event.at <= now, _starts_first_window(),
    )
    rows = await s.execute(select(task.task_id, task.project).where(
        task.room == room, task.status == "open", task.auto_pickup.is_(True), ~review_condition(),
        or_(task.created_at >= since, task.task_id.in_(just_ready)),
        task.pending_handoff_to.is_(None),
        or_(task.lease_until.is_(None), task.lease_until <= now),
        or_(task.waiting_until.is_(None), task.waiting_until <= now),
    ).order_by(task.priority, task.created_at, task.task_id))
    return [key for key, project in rows if project_key_or_none(project) in projects][:limit]


def _starts_first_window() -> ColumnElement[bool]:
    event, offer = RoomTaskEventRow, OfficeOfferRow
    # Once the first offer is written, newer readiness events cannot restart its rounds.
    earlier_offer = exists().where(
        offer.room == event.room, offer.task_id == event.task_id, offer.sent_at < event.at,
    )
    return and_(~earlier_offer, or_(
        and_(event.kind == "unblocked", event.agent == "owner", event.source_kind == HUMAN,
             event.data["auto_pickup"].as_boolean().is_(True)),
        and_(event.kind == "watchdog_action", event.agent == "watchdog", event.source_kind == SERVICE, or_(
            event.data["action"].as_string() == DEPENDENCY_READY,
            and_(event.data["action"].as_string() == "pm_requeue",
                 event.text.startswith("Все указанные зависимости выполнены"),
                 event.data["verify"].as_boolean().is_not(True)),
        )),
    ))


async def has_auto_release_receipt(s: AsyncSession, task: RoomTaskRow) -> bool:
    event = RoomTaskEventRow
    return bool(await s.scalar(select(exists().where(
        event.room == task.room, event.task_id == task.task_id, event.kind == "metadata_updated",
        event.agent == RELEASE_AGENT, event.source_kind == SERVICE,
        event.data["action"].as_string() == "auto_release",
        event.data["step"].as_string() == "deployed",
        func.length(event.data["merge"].as_string()) == 40,
        event.data["deploy"].as_string().is_not(None),
    ))))


async def first_offer_start(s: AsyncSession, task: RoomTaskRow, now: datetime) -> datetime:
    """Under the card lock, extend the first offer window only with proven readiness on this fence."""
    if task.lease_holder and task.lease_until is None:
        return task.created_at
    event = RoomTaskEventRow
    at = await s.scalar(select(func.max(event.at)).where(
        event.room == task.room, event.task_id == task.task_id, event.fencing_token == task.fencing_token,
        event.at > task.created_at, event.at <= now, _starts_first_window(),
    ))
    if (at is None or exact_release_report(task) or pr_refs_of(task, known_repos())
            or await has_auto_release_receipt(s, task)):
        return task.created_at
    if await s.scalar(select(event.id).where(
            event.room == task.room, event.task_id == task.task_id, or_(
                event.kind == "qa_deployed",
                and_(event.kind == "watchdog_action",
                     event.data["action"].as_string() == "pr_release_wait",
                     event.data["merge_sha"].as_string().is_not(None),
                     event.data["deploy_run"].as_string().is_not(None)),
            )).limit(1)):
        return task.created_at
    return at


async def task_offers(s: AsyncSession, room: str, task_id: str,
                      epoch: int) -> Sequence[OfficeOfferRow]:
    return (await s.execute(select(OfficeOfferRow).where(
        OfficeOfferRow.room == room, OfficeOfferRow.task_id == task_id,
        OfficeOfferRow.offer_epoch == epoch).order_by(OfficeOfferRow.round)
        .with_for_update())).scalars().all()


def executor_gone(status: str | None, seen: datetime | None, now: datetime) -> bool:
    """Экземпляр остановлен, снят с учёта или давно молчит."""
    return status is None or status in _GONE or seen is None or seen <= now - SUBMITTER_SILENT


async def submitter_first(s: AsyncSession, room: str, task_id: str,
                          ranked: tuple[str, ...]) -> tuple[str, ...]:
    """Карточка с незакрытой постановкой: пока на связи тот, кто её ставил, она идёт только ему.
    Другому исполнителю брокер на тот же ключ ответит 409, и карточка встанет до сверки. Прежний
    занят или на паузе — пусто: карточка ждёт его."""
    if (mark := await open_mark(s, room, task_id)) is None:
        return ranked
    ex = OfficeExecutorRow
    own = {ident: not executor_gone(ex_status, seen, utc_naive_now())
           for ident, ex_status, seen in await s.execute(
               select(ex.executor_id, ex.status, ex.last_seen_at).where(
                   ex.principal == submitter_of(mark)))}
    first = tuple(e for e in ranked if e in own)
    return first or (() if any(own.values()) else ranked)


async def offerable(s: AsyncSession, task: RoomTaskRow, ranked: tuple[str, ...], barred: Collection[str],
                    now: datetime) -> tuple[str, ...]:
    """Кому из ranked вообще можно предложить карточку повтором; свободен ли он, здесь не спрашивается."""
    ranked = await pm_executor_selection.eligible(s, task, now, ranked)
    return await submitter_first(s, task.room, task.task_id, tuple(e for e in ranked if e not in barred))


async def earlier_acceptors(s: AsyncSession, room: str, task_id: str, epoch: int, *,
                            after: int = 0) -> set[str]:
    """after — эпоха, после которой человек вернул карточку: прежние возвраты уже не в счёт."""
    return set((await s.execute(select(OfficeOfferRow.executor_id).where(
        OfficeOfferRow.room == room, OfficeOfferRow.task_id == task_id,
        OfficeOfferRow.offer_epoch < epoch, OfficeOfferRow.offer_epoch > after,
        OfficeOfferRow.state == "accepted"))).scalars())


async def offer_address(s: AsyncSession, offer_id: str) -> tuple[str, str, str] | None:
    """(room, task_id, executor_id) без загрузки объекта: сам офер читается под блокировкой."""
    row = (await s.execute(select(OfficeOfferRow.room, OfficeOfferRow.task_id,
                                  OfficeOfferRow.executor_id)
                           .where(OfficeOfferRow.offer_id == offer_id))).one_or_none()
    return (row[0], row[1], row[2]) if row is not None else None


async def offer_for_update(s: AsyncSession, offer_id: str) -> OfficeOfferRow | None:
    return await s.get(OfficeOfferRow, offer_id, with_for_update=True,
                       populate_existing=True)


async def withdraw_open(s: AsyncSession, room: str, task_id: str, now: datetime,
                        reason: str) -> int:
    """Отзывает ещё не отвеченные оферы задачи (задачу взяли иначе или канарейку сняли)."""
    result = await s.execute(update(OfficeOfferRow).where(
        OfficeOfferRow.room == room, OfficeOfferRow.task_id == task_id,
        OfficeOfferRow.state == "sent").values(state="withdrawn", reason=reason,
                                                answered_at=now))
    return result.rowcount or 0
