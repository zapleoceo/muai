"""A released card that stopped on its remainder goes back for that remainder, not for a second development."""
from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office.full_brief import NEXT_ACTION_MAX, whole_step
from vera_shared.redact_view import redact_view
from vera_shared.room import qa, qa_release

MARK = "Код этой карточки уже выпущен: "
_BRIEF = "\n\nПрежнее задание, только для сверки критериев:\n"
_REST = 900


async def delivery(db: AsyncSession, row: Task) -> Event | None:
    """The confirmed release of this card, unless the work has been returned since. The rule of final acceptance."""
    event = await qa.latest(db, row)
    if (event and event.kind == "qa_deployed" and (event.data or {}).get("project") == row.project
            and not await qa_release._back_for_rework(db, row, event)):
        return event
    return None


async def only_rest(db: AsyncSession, row: Task, rest: str | None = None) -> dict[str, bool]:
    """Under the card lock. The mark goes to the event of the return: it does not cancel the confirmed release."""
    if not (event := await delivery(db, row)):
        return {}
    step = await whole_step(db, row.room, row.task_id, row.next_action) or ""
    if not (rest is None and step.startswith(MARK)):  # a done dependency: the remainder is already written
        data = event.data
        brief = step.partition(_BRIEF)[2] if step.startswith(MARK) else step
        head = (f"{MARK}https://github.com/zapleoceo/{data.get('repo')}/pull/{data.get('pr')}, прод {data.get('merge')}. "
                "Заново не разрабатывай и не выпускай. Сверь выпущенную версию и закончи остаток: "
                f"{redact_view(rest or row.note or 'сверка с критериями')[:_REST]}")
        row.next_action = (head + (_BRIEF + brief if brief else ""))[:NEXT_ACTION_MAX]
    return {"verify": True}
