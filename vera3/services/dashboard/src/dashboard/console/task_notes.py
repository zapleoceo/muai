"""Owner annotations are history only, including on cards under manual pause."""
from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.redact_view import redact_view
from vera_shared.room.source_kind import HUMAN
from vera_shared.room.task_events import record_event
from vera_shared.room.tasks import TaskBusy, TaskNotFound
from vera_shared.text_limits import MAX_TEXT_CHARS


class NoteBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    text: str = Field(min_length=1, max_length=MAX_TEXT_CHARS)
    client_id: str = Field(pattern=r"^[a-f0-9]{32}$")


async def append_note(room: str, task_id: str, body: NoteBody) -> None:
    text = redact_view(body.text)
    async with get_session() as db:
        # Serialize retries on this card without acquiring a lease or updating its timestamps.
        if await db.get(RoomTaskRow, (room, task_id), with_for_update=True) is None:
            raise TaskNotFound(room, task_id)
        prior = await db.scalar(select(Event).where(
            Event.room == room, Event.task_id == task_id, Event.kind == "metadata_updated",
            Event.agent == "owner", Event.data["owner_note_id"].as_string() == body.client_id))
        if prior is not None:
            if prior.text != text:
                raise TaskBusy("Под этим ключом уже сохранено другое замечание")
            return
        await record_event(db, room=room, task_id=task_id, agent="owner", source_kind=HUMAN,
                           kind="metadata_updated", text=text, data={"owner_note_id": body.client_id})
