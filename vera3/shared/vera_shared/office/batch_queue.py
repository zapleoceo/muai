"""The queue of one executor in the order of batches. What is ready is decided by the caller."""
from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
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
from vera_shared.office.files_in_work import FIELDS, Ready, Waiting, in_work
from vera_shared.office.self_pickup import in_self_pickup
from vera_shared.timeutil import utc_naive_now

log = logging.getLogger(__name__)
#: a finished card keeps its executor in the batch this long
RECENT = timedelta(hours=12)
LOCK_KEY = 7_365_020_402
_logged: dict[str, str] = {}


@dataclass(frozen=True)
class Work:
    """What is in work now, as the executor who asks sees it."""
    held: list[Card]
    others: list[Card]
    running: frozenset[str]

    @property
    def cards(self) -> list[Card]:
        return [*self.held, *self.others]


class BatchQueue:
    """`walk` plans once and gives the order, `enter` and `allows` check one card inside its claim.

    Two executors who asked at once saw the same free batches. `enter` lets their claims through one
    by one, so the second one already sees the lease of the first and turns to another batch."""

    def __init__(self, *, room: str, agent: str, instance_id: str | None, session: str | None = None,
                 parallel: bool = False, mode: BatchMode | None = None) -> None:
        """parallel: it works on its own cards at the same time, so their files are busy for it too."""
        self.mode = batch_mode() if mode is None else mode
        self.files_busy = False  # some card was passed over because of its files
        self._room, self._agent, self._instance, self._session = room, agent, instance_id, session
        self._parallel = parallel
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
            work, cards = await self._look(s, queue)
        self._waiting = Waiting(self._room, cards, ready)
        self._known_taken = {card.task_id for card in cards if self._place(card, work) == TAKEN}
        for task_id in (key for key in queue if key in work.running):
            yield task_id  # the run is already there, its broker only has to finish it
        for card in self._in_order(cards, work):
            if card.task_id in work.running:
                continue
            async with get_session() as s:
                free = await self._files_free(s, card, work)
            if free:
                yield card.task_id
        self._known_taken |= set(self._last)
        for task_id in self._last:
            yield task_id

    async def enter(self, s: AsyncSession) -> None:
        """First thing in the claiming transaction: whoever waits here holds no other lock."""
        if self.mode == "on" and s.get_bind().dialect.name == "postgresql":
            await s.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": LOCK_KEY})

    async def allows(self, s: AsyncSession, row: RoomTaskRow) -> bool:
        """The plan may be older than the lease of a neighbour: look at the work again."""
        if self.mode != "on":
            return True
        work, card = await self._work(s, utc_naive_now()), Card.of(row)
        if card.task_id in work.running:
            return True
        if not await self._files_free(s, card, work):
            return False
        if (card.priority == URGENT or card.task_id in self._known_taken
                or self._place(card, work) != TAKEN):
            return True
        self._last.append(card.task_id)
        return False

    async def _look(self, s: AsyncSession, ids: list[str]) -> tuple[Work, list[Card]]:
        now, task = utc_naive_now(), RoomTaskRow
        cards = [Card.of(row) for row in await s.execute(select(*FIELDS).where(
            task.room == self._room, task.task_id.in_(ids)))]
        self._finished = await self._done(s, now)
        return await self._work(s, now), cards

    async def _work(self, s: AsyncSession, now: datetime) -> Work:
        rows = await in_work(s, self._room, now)
        held, others = [], []
        for row in rows:
            (held if self._holds(row) else others).append(Card.of(row))
        return Work(held, others, frozenset(row.task_id for row in rows if row.running))

    async def _files_free(self, s: AsyncSession, card: Card, work: Work) -> bool:
        if not card.area or not card.files:
            return True
        if waits_for_files(card, self._busy(work)) or await self._waiting.before(s, card, work.cards):
            self.files_busy = True
            return False
        return True

    def _busy(self, work: Work) -> list[Card]:
        return work.cards if self._parallel else work.others

    def _place(self, card: Card, work: Work) -> int:
        return place(card, held=work.held, finished=self._finished, others=work.others)

    def _in_order(self, cards: Iterable[Card], work: Work) -> list[Card]:
        return sorted(cards, key=lambda card: (
            card.priority != URGENT, self._place(card, work), card.queue_key))

    def _holds(self, row: Any) -> bool:
        if row.lease_holder != self._agent:
            return False
        if self._instance or row.holder_instance:
            return row.holder_instance == self._instance
        return row.holder_session == self._session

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
        withheld = [card for card in cards if waits_for_files(card, self._busy(work))]
        free = [card for card in cards if card not in withheld]
        mates = [card for card in free[1:] if related(free[0], card)]
        plan = f"next={_ids(free[:1])} batch={_ids(free[:1] + mates)} withheld={_ids(withheld)}"
        who = self._instance or self._agent
        if _logged.get(who) != plan:
            _logged[who] = plan
            log.info("batch plan for %s: %s", who, plan)


def _ids(cards: Iterable[Card]) -> str:
    return "+".join(card.task_id for card in cards) or "-"


async def _nobody(_s: AsyncSession, _row: RoomTaskRow) -> bool:
    return False
