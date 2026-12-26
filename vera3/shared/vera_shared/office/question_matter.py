"""What a question on a card is about, named by the executor in the field `matter` (`decision_kind`).

A kind of the owner is settled only by him. When none is named, the usual rules of `pm_consent` hold."""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskQuestionRow as Question
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office.decision_kind import KINDS, STEPS, for_owner
from vera_shared.office.owner_task import from_outsider


async def named(db: AsyncSession, question: Question) -> set[str]:
    """The kinds are in the history of the card: the question itself or its repeat with the field."""
    if question.qid is None:  # not saved yet, the history knows nothing about it
        return set()
    matter = Event.data["matter"].as_string()
    return set(await db.scalars(select(matter).where(
        Event.room == question.room, Event.task_id == question.task_id, Event.agent == question.asked_by,
        Event.kind.in_(("question", "metadata_updated")), Event.data["qid"].as_integer() == question.qid,
        matter.in_(KINDS))))


async def owner_only(db: AsyncSession, question: Question) -> bool:
    """No agent answers it, Duet and DOT included."""
    return for_owner(await named(db, question))


async def owner_at_once(db: AsyncSession, task: Task, question: Question) -> bool:
    """A step asked for by an outsider goes to the owner without a check by Duet and DOT."""
    return await from_outsider(db, task) and not (await named(db, question)).isdisjoint(STEPS)
