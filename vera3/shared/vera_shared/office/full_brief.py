"""A brief longer than `next_action` of a card may hold. The step keeps its beginning.

All of it stays in the history of the card: `note` belongs to the executors and gets replaced."""
from __future__ import annotations

import re

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.room.source_kind import SERVICE
from vera_shared.room.task_events import record_event

NEXT_ACTION_MAX = 2000  # the check of the table
HEAD = "Полное ТЗ в поле full_brief (task_get) и в истории карточки. Начало:\n"
# The fields of a brief of the PM, each on its own line as «name: content».
FIELDS = ("Цель", "Сейчас", "Нужно", "Контекст", "Зависимости и доступы", "Критерии", "Тесты", "Проверка в проде")
_NAMES = re.compile(rf"^(?:{'|'.join(FIELDS)}):", re.M)
WRITER, ACTION = "office_dashboard", "full_brief"  # the entry with all of the text


def without_names(text: str) -> str:
    """Only the content of the fields: the name «Зависимости и доступы» says nothing about the work."""
    return _NAMES.sub("", text)


def card_step(text: str) -> str:
    if len(text) <= NEXT_ACTION_MAX:
        return text
    return HEAD + text[:NEXT_ACTION_MAX - len(HEAD) - 1] + "…"


async def save_step(db: AsyncSession, row: RoomTaskRow, text: str) -> None:
    step = card_step(text)
    if step == row.next_action:
        return
    if step != text:
        await record_event(db, room=row.room, task_id=row.task_id, kind="metadata_updated",
                           agent=WRITER, source_kind=SERVICE, fencing_token=row.fencing_token,
                           text=text, data={"action": ACTION})
    row.next_action = step


async def whole_step(db: AsyncSession, room: str, task_id: str, step: str | None) -> str | None:
    """`next_action` for a reader that needs all of it: the executor, the reviewer, the rules about the owner.

    Only the entry that `office_pm.issue` left in this very card counts, and only while the step is its beginning.
    Another room may have a card with the same number, and anybody may type the same first line."""
    if not step or not step.startswith(HEAD):
        return step
    text = await db.scalar(select(Event.text).where(
        Event.room == room, Event.task_id == task_id, Event.kind == "metadata_updated", Event.source_kind == "service",
        Event.agent == WRITER, Event.data["action"].as_string() == ACTION).order_by(Event.id.desc()).limit(1))
    return text if text and card_step(text) == step else step
