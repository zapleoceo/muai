"""What really happens to each card of a batch, for people who look at the board (docs/office-batches.md).

All cards of a batch are leased at once, and a lease is not the start of work. The stage says which of them has been
started, which one only waits and which one went back to the queue. Order and turn come from `batch_claims`,
the proof of a start from `work_start`."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.office.batch_claims import (
    _ENDS,
    BATCH,
    CLAIMS,
    _batch_query,
    _before,
    _claim_of,
    _declined,
    _leased,
    _parked,
    led,
    turn_began,
)
from vera_shared.room.attention import DEFAULT_STALE_WINDOW
from vera_shared.room.privacy import reading_as
from vera_shared.room.work_start import REPORT, RUN_NOTE, confirms_start

StageName = Literal["given", "next", "active", "waiting", "parked", "blocked", "returned"]
Key = tuple[str, str]
NOT_STARTED: tuple[StageName, ...] = ("given", "next", "waiting")
_STOPS = ("blocked", "question")


@dataclass(frozen=True)
class Stage:
    """since: when the stage began, for given and waiting when the card was given, None if the journal does not say."""
    name: StageName
    since: datetime | None
    reported: bool = False  # the session has written a report while it held this batch
    after: tuple[str, ...] = ()  # cards that go first, batch_claims.HIDDEN instead of a personal one
    started: bool = False  # a report or a start of a run: only such a card is counted as work
    overdue: bool = False  # its turn came long ago, but nothing confirms the start


@dataclass(frozen=True)
class _Card:
    row: RoomTaskRow
    at: datetime  # of the lease in force: a reconnect gives a new one
    batch: str
    returned: bool

    @property
    def key(self) -> Key:
        return self.row.room, self.row.task_id

    @property
    def last_progress_at(self) -> datetime | None:
        return self.row.last_progress_at

    @property
    def waiting_until(self) -> datetime | None:
        return self.row.waiting_until


async def _cards(s: AsyncSession, now: datetime) -> list[_Card]:
    """Cards of all batches that are in hand or back in the queue, in the order they were given."""
    task, claim = RoomTaskRow, aliased(RoomTaskEventRow)
    batch, declined = claim.data[BATCH].as_string(), _declined(claim)
    back = and_(task.status == "open", task.lease_holder.is_(None), declined)
    rows = await s.execute(select(task, claim.at, batch, declined).join(claim, _claim_of(claim, task)).where(
        batch.is_not(None), or_(and_(_leased(task, now), task.holder_instance.is_not(None)), back)).order_by(claim.id))
    return [_Card(row, at, ident, bool(gone) and row.lease_holder is None) for row, at, ident, gone in rows]


async def _journal(s: AsyncSession, cards: list[_Card]) -> dict[str, list[tuple[Key, str, datetime]]]:
    """Events of these batches in the order of time. Of cards that have left a batch only the end and the waits count."""
    event, claim = RoomTaskEventRow, aliased(RoomTaskEventRow)
    batch = claim.data[BATCH].as_string()
    held = [card.at for card in cards if not card.returned]
    turns = [and_(event.kind.in_((*_ENDS, "waiting")), event.at >= min(held))] if held else []
    rows = await s.execute(select(batch, event.room, event.task_id, event.kind, event.at).join(claim, and_(
        claim.room == event.room, claim.task_id == event.task_id, claim.fencing_token == event.fencing_token,
        claim.kind.in_(CLAIMS))).where(
            batch.in_({card.batch for card in cards}), event.room.in_({card.row.room for card in cards}),
            or_(event.kind.in_((*CLAIMS, *_ENDS, *_STOPS, "waiting")), confirms_start(event)),
            or_(event.task_id.in_({card.row.task_id for card in cards}), *turns)).order_by(event.at, event.id))
    found = defaultdict(list)
    for ident, room, task_id, kind, at in rows:
        found[ident].append(((room, task_id), kind, at))
    return found


def _deadline(card: _Card, since: datetime) -> datetime:
    """As in `attention`, but the silence is counted from the turn of the card and not from the moment it was given."""
    checkpoint = card.row.next_checkpoint_at
    return checkpoint if checkpoint and checkpoint > card.at else since + DEFAULT_STALE_WINDOW


def _stage(card: _Card, session: list[_Card], journal: list[tuple[Key, str, datetime]], now: datetime) -> Stage:
    """session: cards of batches in the same hands, in the order they were given."""
    def times(*kinds: str) -> list[datetime]:
        return [at for key, kind, at in journal if key == card.key and kind in kinds]

    marks = times(REPORT, RUN_NOTE)
    reported, started, given = bool(times(REPORT)), bool(marks), min(times(*CLAIMS), default=card.at)
    if card.returned:
        return Stage("returned", max(times("released"), default=None), reported, started=started)
    if _parked(card, now):
        return Stage("parked", max(times("waiting"), default=None), reported, started=started)
    if card.row.status == "blocked":
        return Stage("blocked", max(times(*_STOPS), default=None), reported, started=started)
    after = tuple(_before(card.row, [mate.row for mate in session[:session.index(card)]], now))
    if started:  # a fact, even when the card was started out of turn
        return Stage("active", marks[0], reported, after, started=True)
    if after:
        return Stage("waiting", given, after=after)
    if led([mate for mate in session if mate.batch == card.batch and mate.row.status == "in_progress"], now) is card:
        since = turn_began(card.at, [(kind, at) for key, kind, at in journal if key != card.key])
        return Stage("next", since, overdue=_deadline(card, since) <= now)
    return Stage("given", given)


async def batch_stages(s: AsyncSession, keys: Collection[Key], now: datetime) -> dict[Key, Stage]:
    """Stages of those of the cards that belong to a batch. Two queries for any number of cards.

    Many people may look at the board, so the number of a personal card is told to nobody."""
    cards = await _cards(s, now)
    batches = {card.batch for card in cards if card.key in keys}
    cards = [card for card in cards if card.batch in batches]
    if not cards:
        return {}
    journal = await _journal(s, cards)
    hands: dict[Any, list[_Card]] = defaultdict(list)
    for card in cards:
        if not card.returned:
            hands[card.row.room, card.row.holder_instance, card.row.lease_holder].append(card)
    with reading_as(personal=False):
        return {card.key: _stage(card, hands[card.row.room, card.row.holder_instance, card.row.lease_holder],
                                 journal[card.batch], now) for card in cards if card.key in keys}


async def reserved(s: AsyncSession, held: Iterable[tuple[Any, str | None]], now: datetime) -> set[Key]:
    """Held cards whose work has not begun. held: cards with the batch of their lease (`batch_now`).
    Without batches there is no query."""
    keys = {(task.room, task.task_id) for task, batch in held if batch}
    found = await batch_stages(s, keys, now) if keys else {}
    return {key for key, stage in found.items() if stage.name != "returned" and not stage.started}


def batch_now(task: Any) -> Any:
    """SQL column: the batch of the present lease of a card, NULL without a holder."""
    batch = _batch_query(task.room, task.task_id, task.fencing_token).scalar_subquery()
    return case((task.lease_holder.is_not(None), batch))


async def batch_mates(s: AsyncSession, batches: Iterable[str], now: datetime) -> set[Key]:
    """Cards whose stage may have changed together with a card of these batches."""
    batches = set(batches)
    return {card.key for card in await _cards(s, now) if card.batch in batches}


def batch_at(event: Any, task: Any) -> Any:
    """SQL column: the batch in which the event happened. An event that names no lease goes to the present one."""
    fence = func.coalesce(event.fencing_token, task.fencing_token)
    return _batch_query(event.room, event.task_id, fence).scalar_subquery()
