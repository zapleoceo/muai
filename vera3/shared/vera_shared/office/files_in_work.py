"""Cards whose files somebody changes now, and free cards that have to wait for them."""
from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import and_, func, or_, select, true
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.office.auto_release import NAME as RELEASE
from vera_shared.office.batches import (
    Card,
    ahead,
    batch_mode,
    related,
    share_files,
    waits_for_files,
)
from vera_shared.office.executors.broker_marks import (
    UNREAD_MAX_S,
    has_live_mark,
    last_open,
    mark_state,
)
from vera_shared.room.task_status import FINAL_STATUSES

Ready = Callable[[AsyncSession, RoomTaskRow], Awaitable[bool]]
FIELDS = tuple(getattr(RoomTaskRow, name) for name in (
    "task_id", "project", "personal", "priority", "created_at", "paths", "refs", "depends_on"))
#: a broker run is over by its own limit after this, whatever its mark says
RUN_LIMIT = timedelta(seconds=UNREAD_MAX_S)
#: one request looks this far for a waiting card that is really ready: each look takes several queries
MAX_LOOKS = 10
_ENDS = ("done", "released", "lease_expired", "cancelled")


def _mark(event: Any) -> tuple[Any, Any]:
    return event.kind == "progress", mark_state(event).is_not(None)


def _in_project(key: str | None) -> Any:
    return true() if key is None else func.lower(func.trim(RoomTaskRow.project)) == key


async def in_work(s: AsyncSession, room: str, now: datetime, project: str | None = None) -> list[Any]:
    """Leased cards, and cards whose broker run may go on without a lease. project: only of this one.

    A card that the server only releases is left out: it changes no files.
    """
    task, event = RoomTaskRow, RoomTaskEventRow
    # The last mark of a run is also its latest one, so the time alone narrows the whole journal to a few events.
    # Apart from the cards: this runs under the common locks, and one query over both reads every mark there is.
    marked = set(await s.scalars(select(event.task_id).where(
        event.room == room, event.at > now - RUN_LIMIT, last_open(event))))
    running = task.task_id.in_(marked)
    return list((await s.execute(select(
        *FIELDS, task.lease_holder, task.holder_instance, task.holder_session, running.label("running"),
    ).where(task.room == room, _in_project(project), task.status.not_in(FINAL_STATUSES),
            or_(and_(task.lease_until > now, task.lease_holder.is_distinct_from(RELEASE)), running)))).all())


async def related_hands(s: AsyncSession, room: str, task_id: str | None, now: datetime) -> set[str]:
    """Who leads cards related to this one or was asked to: ids of instances and names of sessions in lower case."""
    row = await s.get(RoomTaskRow, (room, task_id)) if task_id and batch_mode() == "on" else None
    if row is None or (card := Card.of(row)).area is None:
        return set()
    task = RoomTaskRow
    leased = and_(task.lease_until > now, task.lease_holder.is_not(None))
    rows = await s.execute(select(*FIELDS, task.holder_instance, task.responsible, leased.label("leased")).where(
        task.room == room, task.task_id != task_id, _in_project(card.area), task.status.not_in(FINAL_STATUSES),
        or_(leased, and_(task.status == "open", task.responsible.is_not(None)))))
    hands = {one.holder_instance if one.leased else one.responsible.casefold()
             for one in rows if related(card, Card.of(one))}
    return hands - {None}


class Waiting:
    """Free cards in the order of the queue. A card that nobody may take now keeps no files."""

    def __init__(self, room: str, cards: Iterable[Card], ready: Ready) -> None:
        self.cards = sorted((card for card in cards if card.names_files),
                            key=lambda card: card.queue_key)
        self._room, self._check = room, ready
        self._ready: dict[str, bool] = {}

    async def before(self, s: AsyncSession, card: Card, busy: list[Card]) -> bool:
        """An earlier card waits for the same files, so this one must not take them first."""
        for other in ahead(card, self.cards, busy):
            if await self.is_ready(s, other.task_id):
                return True
        return False

    async def is_ready(self, s: AsyncSession, task_id: str) -> bool:
        if task_id not in self._ready:
            if len(self._ready) >= MAX_LOOKS:
                return False
            row = await s.get(RoomTaskRow, (self._room, task_id))
            self._ready[task_id] = row is not None and await self._check(s, row)
        return self._ready[task_id]


async def files_wait(s: AsyncSession, row: RoomTaskRow, now: datetime, ready: Ready) -> bool:
    """The rule itself keeps this free card waiting: its files are in work or kept for an earlier card."""
    card = Card.of(row)
    if batch_mode() != "on" or not card.names_files:
        return False
    busy = await _busy(s, row, now)
    return waits_for_files(card, busy) or await Waiting(
        row.room, await _free_before(s, row, now), ready).before(s, card, busy)


async def files_busy(s: AsyncSession, row: RoomTaskRow, now: datetime) -> bool:
    """Somebody changes the files of this free card now, so an offer of it could not be accepted."""
    if batch_mode() != "on":
        return False
    card = Card.of(row)
    return card.names_files and waits_for_files(card, await _busy(s, row, now))


async def _busy(s: AsyncSession, row: RoomTaskRow, now: datetime) -> list[Card]:
    return [Card.of(other) for other in await in_work(s, row.room, now, Card.of(row).project)
            if other.task_id != row.task_id]


async def files_free_since(s: AsyncSession, row: RoomTaskRow, after: datetime, now: datetime) -> datetime | None:
    """When the last work on the files of this card, or of the cards that waited before it, ended.
    None: it ended before `after`."""
    card, task, event = Card.of(row), RoomTaskRow, aliased(RoomTaskEventRow)
    if batch_mode() != "on" or not card.names_files:
        return None
    wanted = [card, *(other for other in await _free_before(s, row, now) if share_files(card, other))]
    ended = await s.execute(select(*FIELDS, event.kind, event.at).join(event, and_(
        event.room == task.room, event.task_id == task.task_id)).where(
            task.room == row.room, task.task_id != row.task_id, _in_project(card.project),
            or_(and_(event.kind.in_(_ENDS), event.at > after),
                and_(*_mark(event), event.at > after - RUN_LIMIT, has_live_mark()))))
    times = [at for other in ended
             if (at := other.at if other.kind in _ENDS else other.at + RUN_LIMIT) <= now
             and any(share_files(one, Card.of(other)) for one in wanted)]
    return max(times, default=None)


async def _free_before(s: AsyncSession, row: RoomTaskRow, now: datetime) -> list[Card]:
    task = RoomTaskRow
    rows = await s.execute(select(*FIELDS).where(
        task.room == row.room, task.task_id != row.task_id, _in_project(Card.of(row).project),
        task.status == "open", task.auto_pickup.is_(True), task.recovery_hold.is_(False),
        task.pending_handoff_to.is_(None), task.priority <= row.priority,
        or_(task.lease_until.is_(None), task.lease_until <= now),
        or_(task.waiting_until.is_(None), task.waiting_until <= now)))
    return [Card.of(other) for other in rows]
