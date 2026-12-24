"""A brief longer than `next_action` of a card may hold. The step keeps its beginning, `note` and the history all of it."""
from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskRow

NEXT_ACTION_MAX = 2000  # the check of the table
HEAD = "Полное ТЗ в поле note карточки (task_get) и в её истории. Начало:\n"


def card_step(text: str) -> str:
    if len(text) <= NEXT_ACTION_MAX:
        return text
    return HEAD + text[:NEXT_ACTION_MAX - len(HEAD) - 1] + "…"


async def whole_step(db: AsyncSession, task: RoomTaskRow) -> str:
    """The step for a reader that judges the whole goal. An executor may have replaced the note by now."""
    step = task.next_action or ""
    if step.startswith(HEAD) and (pm := await db.get(Item, ("office_pm", task.task_id))):
        return pm.body.get("brief") or step
    return step
