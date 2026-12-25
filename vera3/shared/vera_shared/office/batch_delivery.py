"""Several related cards for one request: each has its own lease, token and event, and one common id."""
from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Collection
from datetime import datetime
from typing import Any
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room import RoomTaskRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
from vera_shared.office import fitness
from vera_shared.office.batch_queue import BatchQueue
from vera_shared.office.batch_quota import Left, Why
from vera_shared.office.batches import URGENT, Card, related, waits_for_files
from vera_shared.office.file_barrier import Work
from vera_shared.office.files_in_work import MAX_LOOKS
from vera_shared.office.pm_presence import LISTENER, detached, pool_ready
from vera_shared.room.task_status import FINAL_STATUSES
from vera_shared.timeutil import utc_naive_now

log = logging.getLogger(__name__)
#: the longest lease is 4 hours, about an hour for each card. A dead session holds no more than this
MAX_CARDS = 4
Fits = Callable[[Card], bool]
Take = Callable[[str, Fits], Awaitable[Any]]


def batch_limit(asked: int, left: int = MAX_CARDS) -> int:
    """The only place that limits a batch, its first card included. left: what the subscription still carries."""
    return max(1, min(asked, MAX_CARDS, left))


class BatchDelivery:
    """Fills one answer inside the transaction that took the first card, under the same common lock."""

    def __init__(self, queue: BatchQueue, asked: int, *, room: str, instance_id: str,
                 spoken: Collection[str] = (), joined: Collection[str] = ()) -> None:
        """Both are for an offer. spoken: cards on offer to other sessions now, they are not for this batch.
        joined: cards taken since the offer. One that went to another session does not call off the rest."""
        self.id = f"batch-{uuid4().hex[:12]}"
        self._queue, self._limit = queue, batch_limit(asked)
        self._room, self._me, self._spoken = room, instance_id, frozenset(spoken)
        self._joined = frozenset(joined)
        self.limited: Why | None = None  # why the last batch is smaller than the session asked for

    async def fill(self, s: AsyncSession, first: str, take: Take, left: Left) -> list[Card]:
        """take: the same checks and the same lease as for a single card. left: counted before the first one."""
        batch = [card for card in self._queue.plan if card.task_id == first]
        tried, now = {first}, utc_naive_now()
        if self._limit > 1 and any(self._mates(batch, [], tried)):
            if (limit := self._allowed(left)) < 2:
                return batch
            work = await self._queue.work(s, now)  # the lock is ours, so nobody adds to it meanwhile
            others = [card for card in work.others if card.task_id not in self._joined]
            idle = await self._idle(s, first, now)
            while len(batch) < limit and (mate := next(self._mates(batch, others, tried), None)):
                tried.add(mate.task_id)
                if mate.priority != URGENT and await self._urgent_elsewhere(s, batch, work):
                    break
                if not await self._leaves_enough(s, mate, batch, work.busy, idle):
                    continue
                fresh: list[Card] = []

                def fits(card: Card, fresh: list[Card] = fresh) -> bool:  # the plan may be older than the card
                    fresh[:] = [card]
                    return self._belongs(card, batch, others)

                if await _try(s, mate.task_id, fits, take):
                    batch.append(fresh[0])
        return batch

    def _allowed(self, left: Left) -> int:
        limit = batch_limit(self._limit, left.cards)
        self.limited = left.why if limit < self._limit else None
        if self.limited:
            log.info("%s limited to %d: %s", self.id, limit, self.limited)
        return limit

    @staticmethod
    def _belongs(card: Card, batch: list[Card], others: list[Card]) -> bool:
        """A card that continues the work of another session is left to that session."""
        return any(related(card, one) for one in batch) and not any(related(card, one) for one in others)

    def _mates(self, batch: list[Card], others: list[Card], tried: set[str]) -> Any:
        return (card for card in self._queue.plan
                if card.task_id not in tried | self._spoken and self._belongs(card, batch, others))

    async def _urgent_elsewhere(self, s: AsyncSession, batch: list[Card], work: Work) -> bool:
        """A free P0 outside the batch is next for this session, so it must not stand behind the batch.

        The plan starts with every P0. Those before the first card were refused to this session just now."""
        for card in self._queue.plan[self._queue.plan.index(batch[0]) + 1:]:
            if (card.priority == URGENT and card.area and card.task_id not in self._spoken
                    and not self._belongs(card, batch, [])
                    and not waits_for_files(card, work.busy) and await self._queue.is_ready(s, card.task_id)):
                return True
        return False

    async def _idle(self, s: AsyncSession, first: str, now: datetime) -> int:
        """Other sessions that wait for common work now, hold nothing and could do this kind of work."""
        inst, task = RoomLeaseInstanceRow, RoomTaskRow
        rows = await s.execute(select(inst.instance_id, inst.epoch, inst.client_info, inst.last_seen_at).where(
            inst.instance_id != self._me, inst.client_info[LISTENER]["pool"].as_boolean().is_(True),
            inst.instance_id.not_in(select(task.holder_instance).where(
                task.holder_instance.is_not(None), task.lease_until > now,
                task.status.not_in(FINAL_STATUSES)))))
        asking = [ident for ident, epoch, info, seen in rows
                  if pool_ready(info, epoch, self._room, now) and not detached(info, epoch, seen, now)]
        row = await s.get(RoomTaskRow, (self._room, first))
        found = 0
        for ident in asking[:MAX_LOOKS]:
            found += not await fitness.withheld(s, row, ident)
        return found

    async def _leaves_enough(self, s: AsyncSession, mate: Card, batch: list[Card], busy: list[Card],
                             idle: int) -> bool:
        """Every idle session keeps a ready card of this area that it could start right now.

        A card that shares files with the batch has to wait for it anyway, so taking it costs nobody a thing."""
        if not idle or waits_for_files(mate, batch):
            return True
        left: list[Card] = []
        # relatives come last: the next one of them may join the batch, and readiness is looked up only MAX_LOOKS times
        for card in sorted(self._queue.plan, key=lambda card: self._belongs(card, batch, [])):
            if (card.area != mate.area or card.task_id == mate.task_id or card in batch
                    or waits_for_files(card, (*batch, mate, *busy, *left))):
                continue
            if await self._queue.is_ready(s, card.task_id):
                left.append(card)
                if len(left) >= idle:
                    return True
        return False


async def _try(s: AsyncSession, task_id: str, fits: Fits, take: Take) -> Any:
    """A failure on one card takes back this card only, the leases of the others stay."""
    try:
        async with s.begin_nested():
            return await take(task_id, fits)
    except Exception as exc:
        log.warning("batch card left out: %s", type(exc).__name__)
        return None
