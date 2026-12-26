"""Do not offer submitted work to another executor while PM checks the handoff."""
from __future__ import annotations

from typing import Any

from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task

SUBMISSIONS = ("qa_submitted", "qa_running", "qa_fallback", "qa_passed", "qa_rejected", "qa_deployed")
REJECTED = "qa_rejected"
REVIEW_END = ("resumed", "unblocked", "claimed", "handoff_accept", "progress")


def review_condition(room: Any = Task.room, task_id: Any = Task.task_id) -> Any:
    # A QA submission stays in review even on lease expiry, until QA sends it back.
    # A manual review ends when its executor explicitly resumes activity or QA sends the work back.
    same = (Event.room == room, Event.task_id == task_id)

    def last(*kinds: str) -> Any:
        return func.coalesce(select(Event.kind).where(*same, Event.kind.in_(kinds)).order_by(
            Event.id.desc()).limit(1).scalar_subquery(), REJECTED)

    return or_(last(*SUBMISSIONS) != REJECTED, last("review", REJECTED, *REVIEW_END) == "review")


def handed_in() -> Any:
    """The event is a hand-in for review and still the last word on its card. A later block or release is newer news."""
    later = aliased(Event)
    return and_(Event.kind == "review", ~exists().where(
        later.room == Event.room, later.task_id == Event.task_id, later.id > Event.id,
        later.kind.in_(("review", "blocked", "released", *SUBMISSIONS, *REVIEW_END))))


async def under_review(db: AsyncSession, row: Task) -> bool:
    return bool(await db.scalar(select(review_condition(row.room, row.task_id))))
