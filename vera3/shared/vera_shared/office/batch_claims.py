"""A batch in hand: which cards one session took together, and what became of them.

The common id lies in the events that gave the leases, so there is no table and nothing to clean up."""
from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import and_, exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.office.batches import Card, batch_mode, bonds, one_after_another
from vera_shared.room.claim_gate import answered_questions
from vera_shared.room.privacy import may_name
from vera_shared.room.task_status import FINAL_STATUSES
from vera_shared.room.task_view import task_dict
from vera_shared.room.work_start import BATCH, CLAIMS

#: a waiting card is free again this long after the last sign of life of its session
WAIT_LEASE = timedelta(minutes=30)
RULE = ("Карточку с непустым after начинайте только после названных в нём: их файлы общие или не указаны. Не отдавайте "
        "такие карточки параллельным субагентам. Продление или отчёт по одной карточке бережёт аренду остальных. "
        "Ненужную карточку сразу верните через room_task_release со status=open и причиной в note, остальные останутся у вас.")
_ENDS = ("done", "released", "cancelled")
HIDDEN = "другая карточка"  # the caller may not learn its number


def _claim_of(claim: Any, card: Any) -> Any:
    return and_(claim.room == card.room, claim.task_id == card.task_id,
                claim.fencing_token == card.fencing_token, claim.kind.in_(CLAIMS))


def _declined(claim: Any) -> Any:
    """The session gave the card back to the queue under the lease of its batch."""
    back = aliased(RoomTaskEventRow)
    return and_(claim.data[BATCH].as_string().is_not(None), exists().where(
        back.room == claim.room, back.task_id == claim.task_id, back.fencing_token == claim.fencing_token,
        back.kind == "released", back.data["status"].as_string() == "open"))


def _batch_query(room: str, task_id: str, fence: int) -> Any:
    claim = aliased(RoomTaskEventRow)
    return select(claim.data[BATCH].as_string()).where(
        claim.room == room, claim.task_id == task_id, claim.fencing_token == fence,
        claim.kind.in_(CLAIMS)).order_by(claim.id.desc()).limit(1)


def _batch_of(row: RoomTaskRow) -> Any:
    return _batch_query(row.room, row.task_id, row.fencing_token).scalar_subquery()


async def batch_id(s: AsyncSession, room: str, task_id: str, fence: int) -> str | None:
    return await s.scalar(_batch_query(room, task_id, fence))


def _leased(task: Any, now: datetime) -> Any:
    return and_(task.lease_until > now, task.lease_holder.is_not(None), task.status.not_in(FINAL_STATUSES))


def _in_hand(row: RoomTaskRow, batch: Any, now: datetime, *columns: Any) -> Any:
    """Cards of the batch (None: of any batch) that the session of this one still holds, in the order they were given."""
    task, claim = RoomTaskRow, aliased(RoomTaskEventRow)
    return select(*(columns or (task,)), *((claim.at,) if columns else ())).join(claim, _claim_of(claim, task)).where(
        task.room == row.room, task.holder_instance == row.holder_instance, _leased(task, now),
        *([task.lease_holder == row.lease_holder] if row.lease_holder else []),
        claim.data[BATCH].as_string().is_not(None) if batch is None else claim.data[BATCH].as_string() == batch).order_by(claim.id)


def _parked(card: Any, now: datetime) -> bool:
    return bool(card.waiting_until and card.waiting_until > now)


async def keep_waiting(s: AsyncSession, row: RoomTaskRow, now: datetime) -> None:
    """The session has just done something with this card, so it is alive and its other cards may wait on.

    A parked card proves no work, so renewing it holds nothing else. One given back is no longer parked in these hands.
    A row that somebody else has locked is skipped: the caller already holds one lock."""
    if batch_mode() != "on" or not row.holder_instance or (row.lease_holder and _parked(row, now)):
        return
    for mate in await s.scalars(_in_hand(row, _batch_of(row), now).where(RoomTaskRow.task_id != row.task_id)
                                .with_for_update(skip_locked=True, of=RoomTaskRow)):
        mate.lease_until = max(mate.lease_until, now + WAIT_LEASE)


def led(held: Sequence[Any], now: datetime) -> Any | None:
    """The one card the session leads out of the cards in work of its batch, in the order they were given.

    The one with the latest report, without reports the first one given.
    A parked card is led only when all are parked, otherwise the rest would be held in silence."""
    held = [card for card in held if not _parked(card, now)] or held
    reported = [card for card in held if card.last_progress_at and card.last_progress_at >= card.at]
    return max(reported, key=lambda card: card.last_progress_at) if reported else next(iter(held), None)


def turn_began(at: datetime, mates: Iterable[tuple[str, datetime]]) -> datetime:
    """Since when a card given at this moment is led. mates: kinds and times of the events of the other cards."""
    later = [(kind, when) for kind, when in mates if when >= at]
    # the first parking counts, not the last: parking one card again and again must not silence the others
    parked = min((when for kind, when in later if kind == "waiting"), default=at)
    return max([at, parked, *(when for kind, when in later if kind in _ENDS)])


async def turn(s: AsyncSession, row: RoomTaskRow, batch: str, now: datetime) -> datetime | None:
    """Since when the session leads this card of its batch. None: the card waits, so nobody asks about it."""
    task, event = RoomTaskRow, RoomTaskEventRow
    held = (await s.execute(_in_hand(row, batch, now, task.task_id, task.last_progress_at, task.waiting_until).where(
        task.status == "in_progress"))).all()
    current = led(held, now)
    if current is None or current.task_id != row.task_id:
        return None
    claim = aliased(event)
    mates = await s.execute(select(event.kind, event.at).join(claim, and_(
        claim.room == event.room, claim.task_id == event.task_id, claim.fencing_token == event.fencing_token,
        claim.kind.in_(CLAIMS), claim.data[BATCH].as_string() == batch)).where(
            event.room == row.room, event.task_id != row.task_id, event.at >= current.at,
            event.kind.in_((*_ENDS, "waiting"))))
    return turn_began(current.at, mates.all())


async def declined_by(s: AsyncSession, room: str, instance_id: str, after: datetime) -> set[str]:
    """Cards of its batches that this session gave back. They go to others first."""
    claim = RoomTaskEventRow
    return set(await s.scalars(select(claim.task_id).where(
        claim.room == room, claim.kind.in_(CLAIMS), claim.at > after, _declined(claim),
        or_(claim.data["instance_id"].as_string() == instance_id,
            claim.data["to_instance"].as_string() == instance_id))))


async def untouched_fences(s: AsyncSession, room: str, task_id: str, after: int) -> set[int]:
    """Leases of a batch that ended without any work: the card was only declined, nothing failed."""
    claim, work = RoomTaskEventRow, aliased(RoomTaskEventRow)
    return set(await s.scalars(select(claim.fencing_token).where(
        claim.room == room, claim.task_id == task_id, claim.fencing_token > after, claim.kind.in_(CLAIMS),
        _declined(claim), ~exists().where(
            work.room == claim.room, work.task_id == claim.task_id, work.fencing_token == claim.fencing_token,
            work.kind == "progress"))))


def _before(row: RoomTaskRow, earlier: Iterable[RoomTaskRow], now: datetime) -> list[str]:
    """Cards that have to leave the work first. A blocked or parked one lets the next go on.

    A card this caller may not know about still stands in the way, only its number is not told."""
    card = Card.of(row)
    return list(dict.fromkeys(
        other.task_id if may_name(other) else HIDDEN for other in earlier
        if other.status == "in_progress" and not _parked(other, now) and one_after_another(card, Card.of(other))))


async def not_its_turn(s: AsyncSession, row: RoomTaskRow, now: datetime) -> str | None:
    """Why a result of this card may not be written yet: an earlier card of the batch wants the same files.
    A card the session took beside its batch comes after the batch.

    The server does not see the subagents of a session. A result out of turn is the sign that they ran in parallel."""
    if batch_mode() != "on" or not row.holder_instance:
        return None
    earlier = []
    for other in await s.scalars(_in_hand(row, None, now)):
        if other.task_id == row.task_id:
            break
        earlier.append(other)
    if not (before := _before(row, earlier, now)):
        return None
    return (f"not_your_turn: сначала {', '.join(before)}. Файлы этих карточек общие или не указаны, поэтому они "
            "ведутся по одной. Завершите ту карточку, верните её в очередь, отметьте блокировку или ожидание.")


async def held_batch(s: AsyncSession, row: RoomTaskRow, now: datetime) -> dict[str, Any] | None:
    """The manifest of the batch in hand and the texts of its other cards. The first answer and a repeated
    request read it from the same place, so a lost answer loses nothing."""
    batch = await batch_id(s, row.room, row.task_id, row.fencing_token)
    if batch is None:
        return None
    rows: Sequence[RoomTaskRow] = (await s.scalars(_in_hand(row, batch, now))).all()
    known = [mate for mate in rows if may_name(mate)]
    cards, texts = [], []
    for place, mate in enumerate(rows):
        if mate not in known:
            continue
        before = _before(mate, rows[:place], now)
        cards.append({
            "task_id": mate.task_id, "fencing_token": mate.fencing_token, "lease_until": mate.lease_until.isoformat(),
            "state": "waiting" if before else "active", "after": before,
            "bound_by": bonds(Card.of(mate), [Card.of(other) for other in known if other is not mate])})
        if mate.task_id != row.task_id:
            answered = await answered_questions(s, mate)
            texts.append({**task_dict(mate), **({"answered_questions": answered} if answered else {})})
    return {"id": batch, "rule": RULE, "cards": cards, "tasks": texts}
