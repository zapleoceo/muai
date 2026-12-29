"""An offer to a session that named its number brings related cards along (docs/office-batches.md).

The offer row stays an offer of one card, the lead. Its companions are only counted, never reserved: they are
picked again inside `office_accept`, by the same rules and the same `BatchDelivery` as in the queue."""
from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Iterable, Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_office_offers import OfficeOfferRow
from vera_shared.db.models_office_registry import OfficeExecutorRow
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
from vera_shared.office import batch_capacity, batch_quota, pm_access
from vera_shared.office.batch_claims import WAIT_LEASE, declined_by, held_batch
from vera_shared.office.batch_delivery import Fits, batch_limit
from vera_shared.office.batch_queue import RECENT
from vera_shared.office.batch_quota import Left
from vera_shared.office.batches import URGENT, Card, batch_mode, related
from vera_shared.office.dispatch import offers_repo
from vera_shared.office.dispatch.retry_repo import with_open_offer
from vera_shared.office.files_in_work import FIELDS
from vera_shared.office.ports.executor import Accepted
from vera_shared.office.registry import registry_repo
from vera_shared.room.lease_check import LeaseIdentity
from vera_shared.room.queue_picker import Picker, picker
from vera_shared.room.task_attention import actionable_leases
from vera_shared.room.task_status import FINAL_STATUSES
from vera_shared.timeutil import utc_naive_now

log = logging.getLogger(__name__)
#: in `offer_sent` of the lead: priorities of all cards, the lead first. No names, the offer is opaque
KEY = "batch_offer"
RULE = ("Это предложение пачки смежных карточек, до приёма ни одна не закреплена. office_accept закрепит все, что ещё "
        "свободны: у каждой свой номер захвата и срок, состав в batch.cards. batch=<число> в office_accept берёт "
        "меньше, batch=1 только первую. Ненужную после приёма верните через room_task_release с причиной в note.")


async def capacity(s: AsyncSession, instance_id: str) -> int:
    """How many cards one offer may bring to this session. 1: as before, it never named a number."""
    if batch_mode() != "on":
        return 1
    row = await s.get(RoomLeaseInstanceRow, instance_id)
    if row is None or pm_access.is_server(row.principal):
        return 1
    return batch_limit(batch_capacity.settle(row, None) or 1)


class OfferBatch:
    """The companions of one lead card for one session, inside the transaction of the caller."""

    def __init__(self, pick: Picker, lead: str, ident: LeaseIdentity) -> None:
        self._pick, self._lead, self._ident = pick, lead, ident

    @classmethod
    async def of(cls, s: AsyncSession, task: RoomTaskRow, principal: str, ident: LeaseIdentity,
                 limit: int, *, accepting: bool = False) -> OfferBatch | None:
        """Before the lead is leased. None: the lead goes alone, as before."""
        if limit < 2 or Card.of(task).area is None:
            return None
        limit = await _limit_with_held(s, task, ident, limit)
        if limit < 2:
            return None
        pick = await picker(s, room=task.room, agent=principal, first=ident, batch=limit, via="offer",
                            spoken=await _offered_to_others(s, task.room, ident.instance_id),
                            joined=await _taken_since_the_offer(s, task) if accepting else ())
        await pick.prepare(s)
        # the dispatcher chose the lead, so no card of the plan has been refused to this session yet
        pick.batches.plan.sort(key=lambda card: card.task_id != task.task_id)
        return cls(pick, task.task_id, ident)

    @property
    def id(self) -> str:
        return self._pick.delivery.id

    async def priorities(self, s: AsyncSession, left: Left) -> list[int]:
        """The same choice without a lease and without a lock."""
        async def look(key: str, fits: Fits) -> Any:
            return await self._pick.take(s, key, self._ident, 0, fits, peek=True)

        return [card.priority for card in await self._pick.delivery.fill(s, self._lead, look, left)]

    async def fill(self, s: AsyncSession, room: str, left: Left) -> None:
        """After the lease of the lead, which stays whatever happens here. left: counted before that lease."""
        async def take(key: str, fits: Fits) -> Any:
            taken = await self._pick.take(s, key, self._ident, int(WAIT_LEASE.total_seconds()), fits)
            if taken:
                await offers_repo.withdraw_open(s, room, key, utc_naive_now(), "accepted")
            return taken

        await _or_alone(s, lambda: self._pick.delivery.fill(s, self._lead, take, left))


async def _or_alone(s: AsyncSession, step: Callable[[], Awaitable[Any]]) -> Any:
    """A failure of the batch never costs the lead: the savepoint takes back all that is half done."""
    try:
        async with s.begin_nested():
            return await step()
    except Exception as exc:
        log.warning("offer without its batch: %s", type(exc).__name__)
        return None


async def on_accept(s: AsyncSession, task: RoomTaskRow, offer: OfficeOfferRow, principal: str, ident: LeaseIdentity,
                    asked: int | None) -> OfferBatch | None:
    """Never more cards than the offer announced. asked: fewer this time, the number the session named stays."""
    async def plan() -> OfferBatch | None:
        most = await capacity(s, ident.instance_id)
        if most < 2 or not (found := (await _announced(s, [offer])).get(offer.offer_id)):
            return None
        return await OfferBatch.of(s, task, principal, ident, min(most, len(found), asked or most), accepting=True)

    return await _or_alone(s, plan) if batch_mode() == "on" else None


async def _limit_with_held(s: AsyncSession, lead: RoomTaskRow, ident: LeaseIdentity, limit: int) -> int:
    """An additional batch fits the slots left by parked leases and other offers."""
    task = RoomTaskRow
    now = utc_naive_now()
    held = list(await s.scalars(select(task).where(
        task.room == lead.room, task.task_id != lead.task_id, task.holder_instance == ident.instance_id,
        task.lease_until > now, task.status.not_in(FINAL_STATUSES))))
    if not held:
        return limit
    if await actionable_leases(s, held, now, ident.epoch):
        return 1
    executor = await s.get(OfficeExecutorRow, ident.instance_id)
    if executor is None:
        return 1
    leased = await registry_repo.live_leases(s, [ident.instance_id], now)
    offer = OfficeOfferRow
    offered = await s.scalar(select(func.count()).select_from(offer).where(
        offer.executor_id == ident.instance_id, offer.state == "sent", offer.expires_at > now,
        or_(offer.room != lead.room, offer.task_id != lead.task_id)))
    return min(limit, executor.max_parallel - leased.get(ident.instance_id, 0) - (offered or 0))


async def _taken_since_the_offer(s: AsyncSession, lead: RoomTaskRow) -> set[str]:
    event = RoomTaskEventRow
    sent = select(func.max(event.id)).where(
        event.room == lead.room, event.task_id == lead.task_id, event.kind == "offer_sent").scalar_subquery()
    return set(await s.scalars(select(event.task_id).where(
        event.id > sent, event.room == lead.room, event.kind.in_(("claimed", "handoff_accept")))))


async def _offered_to_others(s: AsyncSession, room: str, instance_id: str) -> set[str]:
    offer = OfficeOfferRow
    return set(await s.scalars(select(offer.task_id).where(
        offer.room == room, offer.executor_id != instance_id, offer.state == "sent",
        offer.expires_at > utc_naive_now())))


async def announce(s: AsyncSession, task: RoomTaskRow, target: str) -> dict[str, Any]:
    """What the journal of the offer keeps about the batch."""
    async def look() -> list[int]:
        if (most := await capacity(s, target)) < 2:
            return []
        row = await s.get_one(RoomLeaseInstanceRow, target)
        batch = await OfferBatch.of(s, task, row.principal, LeaseIdentity(target, row.epoch), most)
        if batch is None:
            return []
        return await batch.priorities(s, await batch_quota.cards_left(s, target, (task.room, task.task_id)))

    found = await _or_alone(s, look) if batch_mode() == "on" else None
    return {KEY: found} if found and len(found) > 1 else {}


async def _announced(s: AsyncSession, offers: Iterable[OfficeOfferRow]) -> dict[str, list[int]]:
    event, offers = RoomTaskEventRow, list(offers)
    if not offers:
        return {}
    known = {offer.offer_id for offer in offers}
    return {data["offer_id"]: data[KEY] for data in await s.scalars(select(event.data).where(
        event.room.in_({offer.room for offer in offers}), event.task_id.in_({offer.task_id for offer in offers}),
        event.kind == "offer_sent")) if data.get("offer_id") in known and data.get(KEY)}


async def shown(s: AsyncSession, executor_id: str, offers: Sequence[OfficeOfferRow]) -> dict[str, dict[str, Any]]:
    """The opaque manifest of each offer: how many cards and how urgent they are."""
    if not offers or await capacity(s, executor_id) < 2:
        return {}
    return {offer_id: {"cards": len(found), "priorities": found, "rule": RULE}
            for offer_id, found in (await _announced(s, offers)).items()}


async def goes_with_another(s: AsyncSession, row: RoomTaskRow, now: datetime) -> bool:
    """The card belongs to a batch that is on offer now. In its first round it gets no offer of its own,
    otherwise related cards would go to several sessions. A P0 never waits for that."""
    card, task, offer = Card.of(row), RoomTaskRow, OfficeOfferRow
    if batch_mode() != "on" or card.area is None or card.priority == URGENT:
        return False
    sent = list(await s.scalars(select(offer).where(
        offer.room == row.room, offer.task_id != row.task_id, offer.state == "sent", offer.expires_at > now)))
    batches = await _announced(s, sent)
    leads = {one.task_id for one in sent if one.offer_id in batches}
    if not leads:
        return False
    free = [Card.of(other) for other in await s.execute(select(*FIELDS).where(
        task.room == row.room, task.status == "open", or_(task.lease_until.is_(None), task.lease_until <= now)))]
    # from this card outwards, the way BatchDelivery grows a batch from its lead
    family, rest = [card], [other for other in free if other.task_id != row.task_id]
    for one in family:
        family += [other for other in rest if related(one, other)]
        rest = [other for other in rest if other not in family]
    return any(other.task_id in leads for other in family)


async def other_sessions_first(s: AsyncSession, row: RoomTaskRow, ranked: Sequence[str],
                               now: datetime) -> list[str]:
    """Sessions that gave this card of a batch back do not get it again. One that is already thinking about
    an offer stands behind those that are free, so several idle sessions get different batches."""
    if batch_mode() != "on":
        return list(ranked)
    offered = await with_open_offer(s, ranked, now)
    free, asked = [], []
    for ident in ranked:
        if await capacity(s, ident) < 2:
            free.append(ident)
        elif row.task_id not in await declined_by(s, row.room, ident, now - RECENT):
            (asked if ident in offered else free).append(ident)
    return free + asked


async def accepted_batch(offer_id: str, got: Accepted) -> dict[str, Any] | None:
    """The batch behind an accepted offer. The first answer and a repeated one read it from the same place."""
    if batch_mode() != "on":
        return None
    async with get_session() as s:
        where = await offers_repo.offer_address(s, offer_id)
        row = await s.get(RoomTaskRow, where[:2]) if where else None
        if row is None or row.fencing_token != got.fencing_token:  # each new holder gets a new number
            return None
        return await held_batch(s, row, utc_naive_now())
