"""The queue of one executor in the order of batches. What is ready is decided by the caller."""
from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.office.batches import (
    URGENT,
    BatchMode,
    Card,
    Plan,
    arrange,
    batch_mode,
    waits_for_files,
)
from vera_shared.office.executors.broker_marks import has_live_mark
from vera_shared.office.self_pickup import in_self_pickup
from vera_shared.timeutil import utc_naive_now

log = logging.getLogger(__name__)
#: a finished card keeps its executor in the batch this long
RECENT = timedelta(hours=12)
LOCK_KEY = 7_365_020_402
Ready = Callable[[AsyncSession, RoomTaskRow], Awaitable[bool]]
_logged: dict[str, tuple[Any, ...]] = {}
_FIELDS = tuple(getattr(RoomTaskRow, name) for name in (
    "task_id", "project", "personal", "priority", "created_at", "paths", "refs", "depends_on"))


async def _in_work(s: AsyncSession, room: str, now: datetime) -> list[Any]:
    """Leased cards, and cards whose broker run goes on without a lease."""
    task = RoomTaskRow
    return list((await s.execute(select(
        *_FIELDS, task.lease_holder, task.holder_instance, task.holder_session,
        has_live_mark().label("running"),
    ).where(task.room == room, in_self_pickup(task.project), task.status.not_in(("done", "cancelled")),
            or_(task.lease_until > now, has_live_mark())))).all())


async def held_by_files(s: AsyncSession, row: RoomTaskRow, now: datetime) -> bool:
    """The rule itself keeps this free card waiting, so nobody has to be alarmed."""
    if batch_mode() != "on":
        return False
    return waits_for_files(Card.of(row), [Card.of(other) for other in await _in_work(s, row.room, now)
                                          if other.task_id != row.task_id])


class BatchQueue:
    """`walk` gives the order, `enter` and `allows` repeat the check inside the claiming transaction.

    Two executors who asked at once saw the same free batches. `enter` lets their claims through one
    by one, so the second one already sees the lease of the first and turns to another batch."""

    def __init__(self, *, room: str, agent: str, instance_id: str | None, session: str | None = None,
                 parallel: bool = False, mode: BatchMode | None = None) -> None:
        self.mode = batch_mode() if mode is None else mode
        self._room, self._agent, self._instance, self._session = room, agent, instance_id, session
        self._parallel = parallel
        self._ready: dict[str, Card] = {}
        self._late: list[str] = []
        self._offered_late: set[str] = set()

    async def walk(self, ids: AsyncIterator[str] | Iterable[str], ready: Ready) -> AsyncIterator[str]:
        """Every id once, except cards whose batch was taken meanwhile: those return at the end."""
        if self.mode == "off":
            async for task_id in _each(ids):
                yield task_id
            return
        queue = [task_id async for task_id in _each(ids)]
        if self.mode == "shadow":
            await self._log_plan(queue, ready)
            for task_id in queue:
                yield task_id
            return
        async with get_session() as s:
            running, plan = await self._look(s, queue, ready)
        self._offered_late = set(plan.taken)
        first = [task_id for task_id in queue if task_id in running]
        # the rest was not ready or not free a moment ago: the check under the lock decides and explains
        for task_id in dict.fromkeys((*first, *plan.order, *queue)):
            yield task_id
        self._offered_late |= set(self._late)
        for task_id in self._late:
            yield task_id

    async def enter(self, s: AsyncSession) -> None:
        """First thing in the claiming transaction: whoever waits here holds no other lock."""
        if self.mode == "on" and s.get_bind().dialect.name == "postgresql":
            await s.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": LOCK_KEY})

    async def allows(self, s: AsyncSession, row: RoomTaskRow) -> bool:
        if self.mode != "on":
            return True
        self._ready[row.task_id] = card = Card.of(row)
        running, plan = await self._plan(s)
        if row.task_id in running:
            return True
        if row.task_id in plan.withheld:
            return False
        if (card.priority != URGENT and row.task_id in plan.taken
                and row.task_id not in self._offered_late):
            self._late.append(row.task_id)
            return False
        return True

    async def _look(self, s: AsyncSession, ids: list[str], ready: Ready) -> tuple[set[str], Plan]:
        rows = await s.scalars(select(RoomTaskRow).where(
            RoomTaskRow.room == self._room, RoomTaskRow.task_id.in_(ids)))
        self._ready = {row.task_id: Card.of(row) for row in list(rows) if await ready(s, row)}
        return await self._plan(s)

    async def _plan(self, s: AsyncSession) -> tuple[set[str], Plan]:
        """The unfinished broker runs, and the plan around everything that is in work now."""
        now = utc_naive_now()
        rows = await _in_work(s, self._room, now)
        mine = [Card.of(row) for row in rows if self._holds(row)]
        others = [Card.of(row) for row in rows if not self._holds(row)]
        busy = {row.task_id for row in rows}
        plan = arrange([card for key, card in self._ready.items() if key not in busy], held=mine,
                       finished=await self._finished(s, now), others=others, parallel=self._parallel)
        return {row.task_id for row in rows if row.running}, plan

    def _holds(self, row: Any) -> bool:
        if row.lease_holder != self._agent:
            return False
        if self._instance or row.holder_instance:
            return row.holder_instance == self._instance
        return row.holder_session == self._session

    async def _finished(self, s: AsyncSession, now: datetime) -> list[Card]:
        if not self._instance:
            return []
        task, event = RoomTaskRow, RoomTaskEventRow
        claimed = select(event.task_id).where(
            event.room == self._room, event.kind == "claimed", event.at > now - RECENT,
            event.data["instance_id"].as_string() == self._instance)
        rows = await s.execute(select(*_FIELDS).where(
            task.room == self._room, in_self_pickup(task.project), task.status == "done",
            task.task_id.in_(claimed)))
        return [Card.of(row) for row in rows]

    async def _log_plan(self, ids: list[str], ready: Ready) -> None:
        """Shadow only reports. Its failure must not cost the executor a card."""
        try:
            async with get_session() as s:
                _, plan = await self._look(s, ids, ready)
        except Exception as exc:
            log.warning("batch plan failed: %s", type(exc).__name__)
            return
        who, seen = self._instance or self._agent, (plan.batches, plan.order, plan.withheld)
        if _logged.get(who) != seen:
            _logged[who] = seen
            log.info("batch plan for %s: next=%s batches=%s withheld=%s", who,
                     plan.order[0] if plan.order else "-",
                     " | ".join("+".join(batch) for batch in plan.batches), sorted(plan.withheld))


async def _each(ids: AsyncIterator[str] | Iterable[str]) -> AsyncIterator[str]:
    if isinstance(ids, AsyncIterator):
        async for task_id in ids:
            yield task_id
    else:
        for task_id in ids:
            yield task_id
