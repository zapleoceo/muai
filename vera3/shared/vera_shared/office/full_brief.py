"""A brief longer than `next_action` of a card may hold. The step keeps its beginning.

All of it stays in the document `office_pm` and in the history: `note` belongs to the executors and gets replaced."""
from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_console import ConsoleStudioItemRow as Item

NEXT_ACTION_MAX = 2000  # the check of the table
HEAD = "Полное ТЗ в поле full_brief (task_get) и в истории карточки. Начало:\n"


def card_step(text: str) -> str:
    if len(text) <= NEXT_ACTION_MAX:
        return text
    return HEAD + text[:NEXT_ACTION_MAX - len(HEAD) - 1] + "…"


async def whole_step(db: AsyncSession, task_id: str, step: str | None) -> str | None:
    """`next_action` for a reader that needs all of it: the executor, the reviewer, the rules about the owner."""
    if step and step.startswith(HEAD) and (pm := await db.get(Item, ("office_pm", task_id))):
        return pm.body.get("brief") or step
    return step
