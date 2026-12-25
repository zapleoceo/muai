"""What a question on a card from an outsider is about. Such a matter is settled only by the owner.

The executor names the kind in the field `matter`. When he did not, the words of the question may still name it."""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskQuestionRow as Question
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office.owner_task import from_outsider
from vera_shared.office.pm_consent import names_matter

MATTERS = ("payment", "new_person", "deletion", "access")


async def named(db: AsyncSession, question: Question) -> bool:
    """The kind is in the history of the card: the question itself or its repeat with the field."""
    return await db.scalar(select(Event.id).where(
        Event.room == question.room, Event.task_id == question.task_id, Event.agent == question.asked_by,
        Event.kind.in_(("question", "metadata_updated")), Event.data["qid"].as_integer() == question.qid,
        Event.data["matter"].as_string().in_(MATTERS)).limit(1)) is not None


async def named_by_executor(db: AsyncSession, task: Task, question: Question) -> bool:
    return await from_outsider(db, task) and await named(db, question)


async def owner_only(db: AsyncSession, task: Task, question: Question) -> bool:
    """No agent answers it, Duet and DOT included."""
    return await from_outsider(db, task) and (names_matter(question.question) or await named(db, question))
