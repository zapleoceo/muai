"""CAS office_accept и office_decline (E4, контракт docs/office-ports.md; Dot room #8903).

Одна транзакция и одна сериализация с ручным claim: сначала строка задачи FOR UPDATE
(`_locked`, как в room_task_claim), затем офер и исполнитель FOR UPDATE. Под этими
блокировками сервер заново проверяет всё, от чего зависит выдача: канарейку проекта,
эпоху оферов, офер (свой, sent, не истёк), отсутствие живой аренды и запретов новой
аренды, и через ту же чистую route() — правило, готовность текущей эпохи экземпляра, квоту и
ёмкость, а для серверного исполнителя ещё допуск и подтверждённый доступ к проекту.
Только затем — аренда на (instance, epoch) и офер accepted с её fencing.

Перепроверка сериализована с отзывом допуска, правила и доступа: разделяемая блокировка
политики (policy_lock) держится до commit, а их запись берёт её исключительной (#8917).
Офер читается только после блокировки задачи (до неё — лишь его адрес, без объекта).

Повтор после потери ACK: тот же подтверждённый экземпляр (instance и epoch) с той же
эпохой офера получает ровно прежний Accepted, если аренда жива и её текущий fencing —
выданный этим accept; аренда не продлевается и новая не выдаётся. Иначе — OfferLost.
Карточка, ставшая личной после accept, повтором отдаётся только тем, кто читает личное.

Сессии, назвавшей число карточек, та же транзакция выдаёт и смежные карточки (offer_batches.py).
Повтор пачку не добирает: её состав читает accepted_batch."""
from __future__ import annotations

from datetime import UTC, datetime
from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_office_offers import OfficeOfferRow
from vera_shared.db.models_office_registry import OfficeExecutorRow
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office import (
    delivered,
    file_barrier,
    fitness,
    pm_access,
    pm_lease_refusal,
    pm_owner_choice,
)
from vera_shared.office.batch_claims import BATCH
from vera_shared.office.dispatch import offers_repo
from vera_shared.office.dispatch.canary import accepts_offers
from vera_shared.office.dispatch.offer_batches import on_accept
from vera_shared.office.executors.broker_marks import BROKER_PREFIX, CLAIMED_MODEL, unresolved
from vera_shared.office.executors.broker_reservations import take_turn
from vera_shared.office.executors.broker_return_state import AUTHOR_FIRST, SUBMITTED
from vera_shared.office.executors.broker_returns import pickup_returns
from vera_shared.office.pick import reserve
from vera_shared.office.pick.rank import limits_exhausted
from vera_shared.office.ports.executor import (
    Accepted,
    DeclineReason,
    NotAllowed,
    OfferLost,
)
from vera_shared.office.ports.executor_directory import ProjectAccess
from vera_shared.office.ports.router import DEFAULT_TASK_TYPE
from vera_shared.office.registry import registry_repo
from vera_shared.office.registry.pg_project_access import PgProjectAccess
from vera_shared.office.registry.refusals import HelloRequired
from vera_shared.office.registry.tiers import tier_of
from vera_shared.office.routing import policy_repo
from vera_shared.office.routing.pg_policy import rule_of
from vera_shared.office.routing.policy import ExecutorSnapshot, RoutingInput, route
from vera_shared.office.routing.policy_lock import hold_policy
from vera_shared.office.routing.project_key import access_key_or_none
from vera_shared.room.lease_check import LeaseIdentity, resolve_instance
from vera_shared.room.task_events import record_event
from vera_shared.room.task_lease import apply_claim
from vera_shared.room.task_store import _locked
from vera_shared.timeutil import utc_naive_now

ACCEPT_LEASE_S = 900


class ModelGate(Protocol):
    """Модель под карточку. Сам шлюз живёт у исполнителя брокера: диспетчеру его модули не нужны."""

    async def reserve(self, s: AsyncSession, task: RoomTaskRow) -> str | None: ...


async def office_accept(principal: str, instance: str, offer_id: str, offer_epoch: int, *,
                        batch: int | None = None, access: ProjectAccess | None = None,
                        gate: ModelGate | None = None) -> Accepted:
    """batch: сколько карточек взять из предложенной пачки, 1 — только саму карточку офера.
    gate: пределы моделей серверного исполнителя; нет свободной — исключение, и карточка не взята."""
    async with get_session() as s:
        await take_turn(s, always=gate is not None)
        await file_barrier.enter(s)
        ident = await resolve_instance(s, principal, instance)
        if ident is None:
            raise ValueError("office_accept needs the instance handle from room_instance_hello")
        where = await offers_repo.offer_address(s, offer_id)
        if where is None or where[2] != ident.instance_id:
            raise OfferLost("unknown offer")
        task = await _locked(s, where[0], where[1])
        await hold_policy(s, exclusive=False)
        offer = await offers_repo.offer_for_update(s, offer_id)
        executor = await registry_repo.executor_for_update(s, ident.instance_id)
        now = utc_naive_now()  # после блокировок: ожидание лока могло быть долгим
        if task is None or offer is None or offer.executor_id != ident.instance_id:
            raise OfferLost("unknown offer")
        if executor is None:
            raise HelloRequired
        if offer.state == "accepted":
            # The answer carries the card: its mark may be newer than the lease.
            if reason := await pm_lease_refusal.private_refusal(s, task, principal, None, ident):
                raise OfferLost(reason)
            return _replay(offer, offer_epoch, task, ident, now)
        await _check_offer(s, offer, offer_epoch, task, now)
        await _check_eligible(s, task, executor, principal, ident, now,
                              access or PgProjectAccess(task.room))
        if not await offers_repo.can_receive_offer(s, task, now, principal):
            raise OfferLost("task no longer eligible")
        if (not principal.startswith(BROKER_PREFIX)
                and await unresolved(s, task.room, task.task_id)):
            raise OfferLost("an earlier broker run is unresolved")
        if principal.startswith(BROKER_PREFIX) and not await unresolved(s, task.room, task.task_id):
            past = await pickup_returns(s, task.room, task.task_id)
            if past.submitted:
                raise OfferLost(SUBMITTED)  # работу сдали, пока офер ждал
            if past.kept_for(now) not in (None, principal):
                raise OfferLost(AUTHOR_FIRST)
        if reason := await pm_lease_refusal.refusal(s, task, now, principal, None, ident):
            raise OfferLost(reason)
        if await pm_owner_choice.owner_chose_other(s, task, ident.instance_id):
            raise OfferLost("the owner has named another executor")
        if lacking := await fitness.withheld(s, task, ident.instance_id):
            raise OfferLost(str(lacking))  # the passport changed after the offer
        if reason := await file_barrier.refusal(
                s, task, file_barrier.Taker(principal, ident.instance_id), via="offer"):
            raise OfferLost(reason)
        model = await gate.reserve(s, task) if gate is not None else None
        companions = await on_accept(s, task, offer, principal, ident, batch)
        verify = await delivered.before_pickup(s, task, now)
        apply_claim(task, agent=principal, now=now, lease_seconds=ACCEPT_LEASE_S,
                    session=None, account=None, identity=ident)
        offer.state, offer.accepted_fencing, offer.answered_at = (
            "accepted", task.fencing_token, now)
        data = {"offer_id": offer.offer_id, "offer_epoch": offer.offer_epoch,
                "executor_id": offer.executor_id, "round": offer.round}
        await record_event(s, room=task.room, task_id=task.task_id, kind="claimed",
                           agent=principal, fencing_token=task.fencing_token,
                           data={"via": "office_accept", "instance_id": ident.instance_id, **data, **verify,
                                 **({BATCH: companions.id} if companions else {}),
                                 **({CLAIMED_MODEL: model} if model else {})})
        await record_event(s, room=task.room, task_id=task.task_id, kind="offer_accepted",
                           agent=principal, fencing_token=task.fencing_token, data=data)
        await offers_repo.withdraw_open(s, task.room, task.task_id, now, "accepted")
        if companions:
            await companions.fill(s, task.room)
        await s.commit()
        return Accepted(task.task_id, task.fencing_token, ident.instance_id, ident.epoch,
                        task.project, task.title)


def _replay(offer: OfficeOfferRow, offer_epoch: int, task: RoomTaskRow, ident: LeaseIdentity,
            now: datetime) -> Accepted:
    if (offer.offer_epoch == offer_epoch and offer.executor_id == ident.instance_id
            and task.holder_instance == ident.instance_id
            and task.holder_epoch == ident.epoch
            and task.lease_until is not None and task.lease_until > now
            and task.fencing_token == offer.accepted_fencing):
        return Accepted(task.task_id, offer.accepted_fencing, ident.instance_id, ident.epoch,
                        task.project, task.title)
    raise OfferLost("already accepted")


async def _check_offer(s: AsyncSession, offer: OfficeOfferRow, offer_epoch: int, task: RoomTaskRow,
                       now: datetime) -> None:
    if offer.state != "sent":
        raise OfferLost(offer.state)
    if offer.offer_epoch != offer_epoch:
        raise OfferLost("epoch mismatch")
    if offer.expires_at <= now:
        raise OfferLost("expired")
    if not accepts_offers(task.project):
        raise OfferLost("canary off")
    current = await offers_repo.dispatch_epoch(s, task.room, task.task_id, create=False)
    if current != offer.offer_epoch:
        raise OfferLost("epoch moved")
    if task.status != "open" or (task.lease_until and task.lease_until > now):
        raise OfferLost("task taken")


async def _check_eligible(s: AsyncSession, task: RoomTaskRow, executor: OfficeExecutorRow,
                          principal: str, ident: LeaseIdentity, now: datetime,
                          access: ProjectAccess, *, running: bool = False) -> None:
    """Те же правила, что у маршрутизации, но над заблокированными строками этой транзакции.
    running — прогон уже идёт: его доводят и при остатке меньше порога."""
    project = access_key_or_none(task.project)
    if (project is None or executor.principal != principal
            or executor.epoch != ident.epoch):
        raise NotAllowed("executor or project changed")
    rows = await policy_repo.active_rules(s, DEFAULT_TASK_TYPE)
    rules = tuple(rule_of(r.task_type, r.version, r.candidates) for r in rows)
    leases = await registry_repo.live_leases(s, [executor.executor_id], now)
    at = now.replace(tzinfo=UTC)
    keep = 0.0 if running else (await reserve.current(s)).percent
    if limits_exhausted(executor.quota_state, executor.limits or (), at, keep):
        raise NotAllowed("none_eligible")
    # Допуск и доказанный доступ обязательны только серверному исполнителю: он работает без человека.
    allowed, projects = True, frozenset({project})
    if pm_access.is_server(principal):
        grant = await policy_repo.current_grant(s, task.room, project)
        allowed = principal in policy_repo.principals_of(grant)
        projects = frozenset(filter(None, map(access_key_or_none, await access.verified(
            executor.executor_id, executor.epoch, at, session=s))))
    view = ExecutorSnapshot(
        executor_id=executor.executor_id, tier=tier_of(principal),
        status=executor.status,  # type: ignore[arg-type]
        quota_state=executor.quota_state,  # type: ignore[arg-type]
        ready_until=_aware(executor.ready_until), paused_until=_aware(executor.paused_until),
        projects_available=projects,
        active_leases=leases.get(executor.executor_id, 0), max_parallel=executor.max_parallel)
    decision = route(RoutingInput(DEFAULT_TASK_TYPE, project, ident.epoch,
                                  frozenset({executor.executor_id}) if allowed else frozenset()),
                     rules, (view,), now=at)
    if decision.reason != "ranked":
        raise NotAllowed(decision.reason)


def _aware(at: datetime | None) -> datetime | None:
    return at.replace(tzinfo=UTC) if at is not None and at.utcoffset() is None else at


async def office_decline(principal: str, instance: str, offer_id: str, offer_epoch: int,
                         reason: DeclineReason) -> str:
    async with get_session() as s:
        ident = await resolve_instance(s, principal, instance)
        if ident is None:
            raise ValueError("office_decline needs the instance handle from room_instance_hello")
        where = await offers_repo.offer_address(s, offer_id)
        if where is None or where[2] != ident.instance_id:
            raise OfferLost("unknown offer")
        await _locked(s, where[0], where[1])
        offer = await offers_repo.offer_for_update(s, offer_id)
        if (offer is None or offer.executor_id != ident.instance_id or offer.state != "sent"
                or offer.offer_epoch != offer_epoch):
            raise OfferLost(offer.state if offer else "unknown offer")
        now = utc_naive_now()
        offer.state, offer.reason, offer.answered_at = "declined", reason, now
        await record_event(s, room=offer.room, task_id=offer.task_id, kind="offer_declined",
                           agent=principal, data={"offer_id": offer.offer_id,
                                                  "offer_epoch": offer.offer_epoch,
                                                  "executor_id": offer.executor_id,
                                                  "round": offer.round, "reason": reason})
        await s.commit()
        return "declined"
