"""The queue of one executor in the order of batches. What is ready is decided by the caller."""
from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Iterable
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.office import file_barrier
from vera_shared.office.batch_claims import declined_by
from vera_shared.office.batches import (
    TAKEN,
    URGENT,
    BatchMode,
    Card,
    batch_mode,
    place,
    related,
    waits_for_files,
)
from vera_shared.office.file_barrier import Taker, Work
from vera_shared.office.files_in_work import FIELDS, Ready, Waiting, in_work
from vera_shared.office.self_pickup import in_self_pickup
from vera_shared.timeutil import utc_naive_now

log = logging.getLogger(__name__)
#: a finished card keeps its executor in the batch this long
RECENT = timedelta(hours=12)
BUSY = "файлы карточек, которые сейчас меняет другой исполнитель"
_logged: dict[str, str] = {}


class BatchQueue:
    """`walk` plans once and gives the order, `enter` and `allows` check one card inside its claim.

    Two executors who asked at once saw the same free batches. `enter` lets their claims through one
    by one, so the second one already sees the lease of the first and turns to another batch."""

    def __init__(self, *, room: str, agent: str, instance_id: str | None, session: str | None = None,
                 mode: BatchMode | None = None, barrier: BatchMode | None = None) -> None:
        """mode: the order of the queue. barrier: the check of files, which holds for a relay too."""
        self.mode = batch_mode() if mode is None else mode
        self.barrier = batch_mode() if barrier is None else barrier
        self.files_busy: str | None = None  # the most urgent card passed over because of its files
        self.plan: list[Card] = []  # cards of the queue in the order of this executor
        self._room, self._who, self._taker = room, instance_id or agent, Taker(agent, instance_id, session)
        self._instance = instance_id
        self._finished: list[Card] = []
        self._waiting = Waiting(room, (), _nobody)
        self._last: list[str] = []
        self._known_taken: set[str] = set()

    async def walk(self, ids: AsyncIterator[str], ready: Ready) -> AsyncIterator[str]:
        """Cards that wait for files are left out. A batch taken by another executor comes last."""
        if self.mode == "off":
            async for task_id in ids:
                yield task_id
            return
        queue = [task_id async for task_id in ids]
        if self.mode == "shadow":
            await self._log_plan(queue)
            for task_id in queue:
                yield task_id
            return
        async with get_session() as s:
            work = await self.prepare(s, queue, ready)
        for task_id in (key for key in queue if key in work.running):
            yield task_id  # the run is already there, its broker only has to finish it
        for card in self.plan:
            async with get_session() as s:
                free = await self._files_free(s, card, work)
            if free:
                yield card.task_id
        self._known_taken |= set(self._last)
        for task_id in self._last:
            yield task_id

    async def prepare(self, s: AsyncSession, queue: list[str], ready: Ready) -> Work:
        """Fills `plan`. A card with a run that goes on without a lease is not in it."""
        work, cards = await self._look(s, queue)
        returned = await self._returned(s)
        self._waiting = Waiting(self._room, cards, ready)
        self._known_taken = {card.task_id for card in cards if self._place(card, work) == TAKEN}
        self.plan = [card for card in self._in_order(cards, work)
                     if card.task_id not in work.running and card.task_id not in returned]
        return work

    async def enter(self, s: AsyncSession) -> None:
        await file_barrier.enter(s, self.barrier)

    async def allows(self, s: AsyncSession, row: RoomTaskRow) -> bool:
        """The plan may be older than the lease of a neighbour: look at the work again."""
        if self.mode != "on":
            reason = await file_barrier.refusal(s, row, self._taker, via="next", mode=self.barrier)
            self.files_busy = self.files_busy or reason and BUSY
            return reason is None
        work, card = await self.work(s, utc_naive_now()), Card.of(row)
        if await file_barrier.refusal(s, row, self._taker, via="next", work=work, mode="on"):
            self._note(card, work)
            return False
        if card.task_id in work.running:
            return True
        if not await self._files_free(s, card, work):
            return False
        if (card.priority == URGENT or card.task_id in self._known_taken
                or self._place(card, work) != TAKEN):
            return True
        self._last.append(card.task_id)
        return False

    async def is_ready(self, s: AsyncSession, task_id: str) -> bool:
        return await self._waiting.is_ready(s, task_id)

    async def _look(self, s: AsyncSession, ids: list[str]) -> tuple[Work, list[Card]]:
        now, task = utc_naive_now(), RoomTaskRow
        cards = [Card.of(row) for row in await s.execute(select(*FIELDS).where(
            task.room == self._room, task.task_id.in_(ids)))]
        self._finished = await self._done(s, now)
        return await self.work(s, now), cards

    async def work(self, s: AsyncSession, now: datetime) -> Work:
        return Work.of(await in_work(s, self._room, now), self._taker)

    async def _files_free(self, s: AsyncSession, card: Card, work: Work) -> bool:
        if not card.may_wait:
            return True
        if waits_for_files(card, work.busy) or await self._waiting.before(s, card, work.cards):
            self._note(card, work)
            return False
        return True

    def _note(self, card: Card, work: Work) -> None:
        if self.files_busy:
            return
        holder = work.holder(card)
        named = card.area and holder and holder.task_id in work.named
        self.files_busy = BUSY + (f" ({'срочная ' if card.priority == URGENT else ''}{card.task_id} "
                                  f"ждёт {holder.task_id})" if named else "")

    def _place(self, card: Card, work: Work) -> int:
        return place(card, held=work.held, finished=self._finished, others=work.others)

    def _in_order(self, cards: Iterable[Card], work: Work) -> list[Card]:
        return sorted(cards, key=lambda card: (
            card.priority != URGENT, self._place(card, work), card.queue_key))

    async def _done(self, s: AsyncSession, now: datetime) -> list[Card]:
        if not self._instance:
            return []
        task, event = RoomTaskRow, RoomTaskEventRow
        claimed = select(event.task_id).where(
            event.room == self._room, event.kind == "claimed", event.at > now - RECENT,
            event.data["instance_id"].as_string() == self._instance)
        return [Card.of(row) for row in await s.execute(select(*FIELDS).where(
            task.room == self._room, in_self_pickup(task.project), task.status == "done",
            task.task_id.in_(claimed)))]

    async def _returned(self, s: AsyncSession) -> set[str]:
        if not self._instance:
            return set()
        return await declined_by(s, self._room, self._instance, utc_naive_now() - RECENT)

    async def _log_plan(self, ids: list[str]) -> None:
        """Shadow only reports. Its failure must not cost the executor a card."""
        try:
            async with get_session() as s:
                work, cards = await self._look(s, ids)
        except Exception as exc:
            log.warning("batch plan failed: %s", type(exc).__name__)
            return
        # cards without an area are personal or belong to Jira: not even their ids go to the log
        cards = [card for card in self._in_order(cards, work) if card.area]
        withheld = [card for card in cards if waits_for_files(card, work.busy)]
        free = [card for card in cards if card not in withheld]
        mates = [card for card in free[1:] if related(free[0], card)]
        plan = f"next={_ids(free[:1])} batch={_ids(free[:1] + mates)} withheld={_ids(withheld)}"
        if _logged.get(self._who) != plan:
            _logged[self._who] = plan
            log.info("batch plan for %s: %s", self._who, plan)


def _ids(cards: Iterable[Card]) -> str:
    return "+".join(card.task_id for card in cards) or "-"


async def _nobody(_s: AsyncSession, _row: RoomTaskRow) -> bool:
    return False
