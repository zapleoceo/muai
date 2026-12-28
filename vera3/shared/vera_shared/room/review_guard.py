"""Do not offer submitted work to another executor while PM checks the handoff."""
from __future__ import annotations

from typing import Any

from sqlalchemy import BigInteger, String, and_, cast, func, literal, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task

SUBMISSIONS = ("qa_submitted", "qa_running", "qa_fallback", "qa_passed", "qa_rejected", "qa_deployed")
REJECTED = "qa_rejected"
REVIEW_END = ("resumed", "unblocked", "claimed", "handoff_accept", "progress")

VERIFICATION_SLOT = "post_release_verification"


def _revision_json(event: Any) -> Any:
    # The internal marker uses a canonical decimal JSON string, not a number or
    # arbitrary text. Comparing serialized JSON rejects malformed/boolean values
    # on both PostgreSQL and SQLite; no narrowing cast or unsafe integer parse.
    return cast(event.data[VERIFICATION_SLOT]["qa_revision"], String)


def verification_event(event: Any = Event) -> Any:
    return and_(event.kind == "metadata_updated", event.agent == "dot",
                event.source_kind == "agent", _revision_json(event).regexp_match(r'^"[1-9][0-9]*"$'))


def verification_after(revision: Any, room: Any = Task.room, task_id: Any = Task.task_id) -> Any:
    """Only an authenticated, validated explicit return supersedes this exact QA revision."""
    revision = literal(revision, type_=BigInteger) if isinstance(revision, int) else revision
    quoted_revision = literal('"') + cast(revision, String) + literal('"')
    marker = aliased(Event)
    mark = select(marker.id).where(marker.room == room, marker.task_id == task_id,
                                     verification_event(marker), marker.id > revision,
                                     _revision_json(marker) == quoted_revision)
    return mark.exists()


def verification_current(room: Any = Task.room, task_id: Any = Task.task_id) -> Any:
    qa = aliased(Event)
    latest = select(func.max(qa.id)).where(qa.room == room, qa.task_id == task_id,
                                           qa.kind.in_(SUBMISSIONS)).correlate(Task).scalar_subquery()
    return verification_after(latest, room, task_id)


def review_condition(room: Any = Task.room, task_id: Any = Task.task_id) -> Any:
    # A QA submission stays in review even on lease expiry, until QA sends it back.
    # A manual review ends when its executor explicitly resumes activity or QA sends the work back.
    same = (Event.room == room, Event.task_id == task_id)

    def last(*kinds: str, explicit_return: bool = False) -> Any:
        wanted = Event.kind.in_(kinds)
        if explicit_return:
            wanted = or_(wanted, verification_event())
        return func.coalesce(select(Event.kind).where(*same, wanted).order_by(
            Event.id.desc()).limit(1).scalar_subquery(), REJECTED)

    return or_(and_(last(*SUBMISSIONS) != REJECTED, ~verification_current(room, task_id)),
               last("review", REJECTED, *REVIEW_END, explicit_return=True) == "review")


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
