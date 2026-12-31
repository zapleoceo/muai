"""Комментарии владельца к карточке. Они лежат в журнале, но показываются отдельно от него."""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow

NOTE_ID = "owner_note_id"


async def load_comments(s: AsyncSession, room: str, task_id: str) -> list[Event]:
    """От старых к новым."""
    return list(await s.scalars(select(Event).where(
        Event.room == room, Event.task_id == task_id, Event.kind == "metadata_updated", Event.agent == "owner",
        Event.data[NOTE_ID].as_string().is_not(None)).order_by(Event.id)))


async def comment_texts(s: AsyncSession, row: RoomTaskRow) -> tuple[str, ...]:
    return tuple(event.text for event in await load_comments(s, row.room, row.task_id) if event.text)
