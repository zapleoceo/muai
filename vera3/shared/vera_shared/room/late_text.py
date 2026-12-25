"""What a late holder wrote stays in the history of the card even when the card may not be continued."""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.room.task_events import record_event

LATE_TEXT = "late_text"
KEPT = " Текст записи сохранён в истории карточки, повторять его не нужно."


async def keep_text(s: AsyncSession, row: RoomTaskRow, agent: str, text: str | None) -> str:
    """Commits: the refusal that follows rolls everything else back. Not a progress entry, the card did not move."""
    if not (text := (text or "").strip()):
        return ""
    last = await s.scalar(select(Event).where(
        Event.room == row.room, Event.task_id == row.task_id, Event.agent == agent,
        Event.fencing_token == row.fencing_token).order_by(Event.id.desc()).limit(1))
    if not (last and LATE_TEXT in (last.data or {}) and last.text == text):  # the agent may repeat the call
        await record_event(s, room=row.room, task_id=row.task_id, kind="metadata_updated", agent=agent,
                           session=row.holder_session, account=row.holder_account,
                           fencing_token=row.fencing_token, text=text, data={LATE_TEXT: True})
        await s.commit()
    return KEPT
