"""Do not offer submitted work to another executor while PM checks the handoff."""
from __future__ import annotations

from typing import Any

from sqlalchemy import exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task

SUBMISSIONS = ("qa_submitted", "qa_running", "qa_fallback", "qa_passed", "qa_rejected", "qa_deployed")
REVIEW_END = ("resumed", "unblocked", "claimed", "handoff_accept", "progress")


def review_condition(room: Any = Task.room, task_id: Any = Task.task_id) -> Any:
    # QA submissions stay with the original revision even on lease expiry.
    # A manual review ends when its executor explicitly resumes activity.
    same = (Event.room == room, Event.task_id == task_id)
    submitted = exists().where(*same, Event.kind.in_(SUBMISSIONS))
    last = select(Event.kind).where(*same, Event.kind.in_(("review", *REVIEW_END))
                                    ).order_by(Event.id.desc()).limit(1).scalar_subquery()
    return or_(submitted, func.coalesce(last, "") == "review")


async def under_review(db: AsyncSession, row: Task) -> bool:
    return bool(await db.scalar(select(review_condition(row.room, row.task_id))))
