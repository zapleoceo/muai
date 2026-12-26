"""Do not offer submitted work to another executor while PM checks the handoff."""
from __future__ import annotations

from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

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


#: A hand-in and everything that is newer news than it: a later block, release, QA verdict or activity.
_HAND_IN_NEWS = ("review", "blocked", "released", *SUBMISSIONS, *REVIEW_END)


def hand_in_news() -> Any:
    """SQL condition for `owner_block.last_events`: the last of these events, by id, is the one for `handed_in`."""
    return Event.kind.in_(_HAND_IN_NEWS)


def handed_in(last: tuple[Any, ...] | None) -> bool:
    """The last `hand_in_news` event (id, kind, …) of a card: is the card still handed in for review?"""
    return last is not None and last[1] == "review"


async def under_review(db: AsyncSession, row: Task) -> bool:
    return bool(await db.scalar(select(review_condition(row.room, row.task_id))))
