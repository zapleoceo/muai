"""PM itself returns the remarks of QA on a blocked card that nobody holds."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office.dispatch.offers_repo import withdraw_open
from vera_shared.office.pm_recovery import _busy_elsewhere, _event_counts, _held_back
from vera_shared.room.attention import Attention
from vera_shared.room.review_guard import REJECTED, SUBMISSIONS
from vera_shared.room.source_kind import SERVICE
from vera_shared.room.task_events import record_event
from vera_shared.room.task_lease import clear_holder_wait
from vera_shared.room.transitions import By, return_to_queue

ACTION = "pm_requeue"
REMARKS = "ОТК вернул работу, исполнителя у карточки нет. PM вернул её в очередь вместе с замечаниями"


def held(row: Task, now: datetime) -> bool:
    return bool(row.lease_holder and row.lease_until and row.lease_until > now)


async def _remarks(db: AsyncSession, row: Task) -> bool:
    """The last thing that happened to the work is a refusal of QA that nobody has taken up since.

    Only a refusal with a review counts. A technical one has judged no code, so there is nothing to rework."""
    last = await db.scalar(select(Event).where(
        Event.room == row.room, Event.task_id == row.task_id, or_(
            Event.kind.in_((*SUBMISSIONS, "review", "claimed", "handoff_accept")),
            and_(Event.kind == "watchdog_action", Event.data["action"].as_string() == ACTION)),
    ).order_by(Event.id.desc()).limit(1))
    return bool(last and last.kind == REJECTED and (last.data or {}).get("review"))


async def requeue(db: AsyncSession, row: Task, label: Attention, now: datetime) -> str | None:
    """Remarks of QA go back to work. The caller holds the card lock, the guards are those of `pm_recovery.recover`.

    A block with any other reason stays: a lack of access is not solved by handing the card to somebody else."""
    if (row.status != "blocked" or not row.auto_pickup or held(row, now) or row.pending_handoff_to
            or row.waiting_decision_owner or row.waiting_until and row.waiting_until > now
            or _held_back(row, label, now, control=False) or not _event_counts(row, label)):
        return None
    if not await _remarks(db, row) or await _busy_elsewhere(db, row, now):
        return None
    await give_back(db, row, now, REMARKS, {"from": label.state, "block": "remarks"})
    return REMARKS


async def give_back(db: AsyncSession, row: Task, now: datetime, text: str, data: dict[str, Any]) -> None:
    """The card returns to the queue with the reason in its journal. The caller has checked the guards."""
    previous = row.lease_holder
    await withdraw_open(db, row.room, row.task_id, now, "pm_requeue")
    clear_holder_wait(row)
    return_to_queue(row, by=By.PM, now=now)
    await record_event(db, room=row.room, task_id=row.task_id, kind="watchdog_action", agent="watchdog",
                       source_kind=SERVICE, text=text, fencing_token=row.fencing_token,
                       data={"action": ACTION, "previous_holder": previous, "auto_pickup": row.auto_pickup, **data})
