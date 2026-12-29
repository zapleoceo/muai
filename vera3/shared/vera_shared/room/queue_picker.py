"""Правила выдачи одного вызывающего: какие карточки спросить, их порядок и все проверки карточки с арендой."""
from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass
from typing import Any

from sqlalchemy import String, cast, exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_office import RoomTaskOriginRow
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office import delivered, fitness, pm_lease_refusal
from vera_shared.office.batch_claims import BATCH
from vera_shared.office.batch_delivery import BatchDelivery, Fits
from vera_shared.office.batch_queue import BatchQueue
from vera_shared.office.batch_quota import Gate
from vera_shared.office.batches import Card, batch_mode
from vera_shared.room.claim_gate import answered_questions
from vera_shared.room.lease_check import LeaseIdentity
from vera_shared.room.personal import is_personal, private_recipient
from vera_shared.room.queue_addressing import _addressed_elsewhere, _named_for, _own_label
from vera_shared.room.queue_checks import _still_eligible
from vera_shared.room.queue_filters import (
    _no_live_lease,
    _not_waiting,
    _takeable,
    _unresolved_question,
)
from vera_shared.room.review_guard import review_condition
from vera_shared.room.task_events import record_event
from vera_shared.room.task_view import task_dict
from vera_shared.room.tasks import apply_claim
from vera_shared.timeutil import utc_naive_now

WHOLE_QUEUE = 1000  # batches need every card at once


@dataclass(frozen=True)
class Picker:
    """One caller's queue: which cards may be asked for, their order, and every check of one card with its lease."""
    query: Any
    batches: BatchQueue
    delivery: BatchDelivery | None
    quota: Gate
    ready: Callable[[AsyncSession, RoomTaskRow], Awaitable[bool]]
    take: Callable[..., Awaitable[dict[str, Any] | None]]

    async def prepare(self, s: AsyncSession) -> None:
        """The plan inside the caller's transaction, for a first card that did not come from the queue."""
        ids = await s.scalars(self.query.order_by(
            RoomTaskRow.priority, RoomTaskRow.created_at, RoomTaskRow.task_id).limit(WHOLE_QUEUE))
        await self.batches.prepare(s, list(ids), self.ready)


async def picker(s: AsyncSession, *, room: str, agent: str, first: LeaseIdentity | None, project: str | None = None,
                 session: str | None = None, account: str | None = None, lease_seconds: int = 0,
                 skip_ref_prefix: str | None = None, required_ref: str | None = None,
                 created_by: str | None = None, skip_origin: tuple[str, str] | None = None,
                 skip_office_intake: bool = False, visit=None, probe_only: bool = False, relay: bool = False,
                 batch: int | None = None, via: str = "next", spoken: Collection[str] = (),
                 joined: Collection[str] = ()) -> Picker:
    """The one set of rules for `next_task` and for the companions of an offer (`office.dispatch.offer_batches`)."""
    label = await _own_label(s, first, session)
    q = (select(RoomTaskRow.task_id).where(
        RoomTaskRow.room == room, RoomTaskRow.status == "open",
        _takeable(label), _no_live_lease(utc_naive_now()),
        RoomTaskRow.recovery_hold.is_(False), ~_unresolved_question(), ~review_condition(),
        RoomTaskRow.pending_handoff_to.is_(None),
        _not_waiting(utc_naive_now()))
    )
    if project is not None:
        q = q.where(RoomTaskRow.project == project)
    if skip_office_intake:
        q = q.where(~exists().where(RoomTaskOriginRow.room == RoomTaskRow.room,
                                    RoomTaskOriginRow.task_id == RoomTaskRow.task_id))
    if created_by is not None:
        q = q.where(RoomTaskRow.created_by == created_by)
    if skip_origin:
        creator, prefix = skip_origin
        q = q.where(or_(RoomTaskRow.created_by != creator,
                        ~RoomTaskRow.task_id.startswith(prefix, autoescape=True)))
    if skip_ref_prefix:
        # в SQL, иначе первые CANDIDATES уже обработанных задач прячут новые;
        # грубый LIKE по тексту refs, точная проверка префикса — ниже под блокировкой
        q = q.where(~cast(RoomTaskRow.refs, String).contains(skip_ref_prefix))
    if required_ref:
        q = q.where(cast(RoomTaskRow.refs, String).contains(required_ref))
    # a relay does not do the work, but it becomes the holder; a probe takes nothing, shadow has nothing to log
    mode = batch_mode()
    quiet = probe_only and mode == "shadow"
    batches = BatchQueue(room=room, agent=agent, instance_id=first.instance_id if first else None,
                         session=session, mode="off" if relay or quiet else mode, barrier="off" if quiet else mode)

    delivery = (BatchDelivery(batches, batch, room=room, instance_id=first.instance_id, spoken=spoken, joined=joined)
                if batch and first and not probe_only and batches.mode == "on" else None)

    quota = Gate(first.instance_id if first else None)

    async def ready(s: AsyncSession, row: RoomTaskRow) -> bool:
        return await _still_eligible(s, row, utc_naive_now(), agent, named=_named_for(row, label))

    async def take(s: AsyncSession, task_id: str, identity: LeaseIdentity | None, seconds: int = lease_seconds,
                   fits: Fits | None = None, *, peek: bool = False) -> dict[str, Any] | None:
        """Every check of one card and its lease. None: this caller does not get the card now.
        peek: the checks alone, without a lock that would hide the card from a real request."""
        if not (probe_only or peek):
            await batches.enter(s)  # the caller has entered first of all, this only keeps the rule with the lease
        card = select(RoomTaskRow).where(RoomTaskRow.room == room, RoomTaskRow.task_id == task_id)
        row = (await s.execute(
            (card if peek else card.with_for_update(skip_locked=True))
            .execution_options(populate_existing=True))).scalar_one_or_none()
        now = utc_naive_now()  # после блокировки: ожидание могло занять время
        named = row is not None and _named_for(row, label)
        if row is None or not await _still_eligible(s, row, now, agent, named=named):
            if visit:
                visit.reasons.add("ограничения задачи или незавершённые зависимости")
            return None
        if project is not None and row.project != project:
            return None
        if skip_office_intake and await s.get(RoomTaskOriginRow, (room, task_id)):
            return None
        if skip_ref_prefix and any(str(r.get("ref", "")).startswith(skip_ref_prefix)
                                   for r in row.refs or []):
            return None
        if created_by is not None and row.created_by != created_by:
            return None
        if skip_origin and row.created_by == skip_origin[0] and task_id.startswith(skip_origin[1]):
            return None
        if required_ref and not any(
                r.get("ref") == required_ref
                for r in row.refs or []):
            return None
        if await _addressed_elsewhere(s, row, now, identity, named=named):
            if visit:
                visit.reasons.add("адресные назначения")
            return None
        if (named and is_personal(row)
                and not private_recipient(agent, label)
                or await pm_lease_refusal.refusal(s, row, now, agent, session, identity)):
            if visit:
                visit.reasons.add("требования к сессии и доступу")
            return None
        if not relay and (lacking := await fitness.withheld(
                s, row, identity.instance_id if identity else None)):
            if visit:
                visit.reasons.add(f"требования карточек, которых нет в паспорте сессии ({lacking.names})")
            return None
        if fits and not fits(Card.of(row)) or not await batches.allows(s, row):
            return None
        # a companion fits into what was counted for the first card, a relay does not do the work
        if fits is None and not relay and not await quota.opens(s, (room, task_id)):
            return None
        if probe_only or peek:
            return {"available": True}
        answered = await answered_questions(s, row)
        verify = await delivered.before_pickup(s, row, now)
        apply_claim(row, agent=agent, now=now, lease_seconds=seconds,
                    session=session, account=account, identity=identity)
        await record_event(s, room=room, task_id=task_id, kind="claimed", agent=agent,
                           session=session, account=account,
                           fencing_token=row.fencing_token,
                           data={"via": via, **verify, **({"instance_id": identity.instance_id} if identity else {}),
                                 **({BATCH: delivery.id} if delivery else {}),
                                 **({"answered_qids": [a["qid"] for a in answered]} if answered else {})})
        await s.refresh(row)
        return {**task_dict(row), **({"answered_questions": answered} if answered else {})}

    return Picker(q, batches, delivery, quota, ready, take)
