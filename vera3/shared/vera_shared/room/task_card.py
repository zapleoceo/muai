"""Одна карточка целиком: поля, внимание, вопросы и последние записи журнала."""
from __future__ import annotations

from typing import Any

from sqlalchemy import select

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskEventRow
from vera_shared.office.full_brief import whole_step
from vera_shared.room.comments import load_comments
from vera_shared.room.question_view import list_questions
from vera_shared.room.task_attention import tasks_with_attention
from vera_shared.room.task_errors import TaskNotFound
from vera_shared.room.task_events import event_dict
from vera_shared.room.task_store import get_task_row
from vera_shared.timeutil import utc_naive_now


async def read_card(*, room: str, task_id: str, events: int) -> dict[str, Any]:
    """Только чтение. Записи журнала идут от старых к новым, берутся последние `events`."""
    async with get_session() as s:
        row = await get_task_row(s, room, task_id)
        if row is None:
            raise TaskNotFound(room, task_id)
        [card] = await tasks_with_attention(s, [row], utc_naive_now())
        if (whole := await whole_step(s, room, task_id, row.next_action)) != row.next_action:
            card["full_brief"] = whole
        if comments := await load_comments(s, room, task_id):
            card["comments"] = [{"at": e.at.isoformat(), "text": e.text} for e in comments]
        latest = (await s.execute(select(RoomTaskEventRow).where(
            RoomTaskEventRow.room == room, RoomTaskEventRow.task_id == task_id,
        ).order_by(RoomTaskEventRow.id.desc()).limit(events))).scalars().all()
        return {"task": card, "questions": await list_questions(s, room, task_id),
                "events": [event_dict(event) for event in reversed(latest)]}
