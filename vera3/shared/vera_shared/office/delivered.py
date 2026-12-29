"""A released card that stopped on its remainder goes back for that remainder, not for a second development."""
from __future__ import annotations

from typing import NamedTuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office.full_brief import NEXT_ACTION_MAX, whole_step
from vera_shared.redact_view import redact_view
from vera_shared.room import qa, qa_release
from vera_shared.room.source_kind import SERVICE

MARK = "Код этой карточки уже выпущен: "
_BRIEF = "\n\nПрежнее задание, только для сверки критериев:\n"
_REST = 900
#: The stage that the GitHub reader writes for a pull request whose deployment is confirmed.
DEPLOYED = "выкладка подтверждена, ждёт приёмки"


class Receipt(NamedTuple):
    pr: str
    merge: str


async def _read_on_github(db: AsyncSession, row: Task) -> Event | None:
    """What `pm_release_wait` last read about the pull request. The stage may have changed, so only the last one counts."""
    event = await db.scalar(select(Event).where(
        Event.room == row.room, Event.task_id == row.task_id, Event.kind == "watchdog_action", Event.agent == "watchdog",
        Event.source_kind == SERVICE, Event.data["action"].as_string() == "pr_release_wait",
    ).order_by(Event.id.desc()).limit(1))
    data = event.data if event else {}
    return event if data.get("stage") == DEPLOYED and data.get("merge_sha") and data.get("deploy_run") else None


async def delivery(db: AsyncSession, row: Task) -> Receipt | None:
    """The confirmed release of this card, unless the work has been returned or handed in again since.

    A review is optional, so a release is known from QA or from GitHub. A link or a note alone proves nothing."""
    last, read = await qa.latest(db, row), await _read_on_github(db, row)
    if (last and last.kind == "qa_deployed" and (last.data or {}).get("project") == row.project
            and not await qa_release._back_for_rework(db, row, last)):
        return Receipt(f"https://github.com/zapleoceo/{last.data.get('repo')}/pull/{last.data.get('pr')}",
                       str(last.data.get("merge")))
    if read and not (last and last.id > read.id) and not await qa_release._back_for_rework(db, row, read):
        return Receipt(read.data["pr"], read.data["merge_sha"])
    return None


async def only_rest(db: AsyncSession, row: Task, rest: str | None = None) -> dict[str, bool]:
    """Under the card lock. The mark goes to the event of the return: it does not cancel the confirmed release."""
    if not (receipt := await delivery(db, row)):
        return {}
    step = await whole_step(db, row.room, row.task_id, row.next_action) or ""
    if not (rest is None and step.startswith(MARK)):  # a done dependency: the remainder is already written
        brief = step.partition(_BRIEF)[2] if step.startswith(MARK) else step
        head = (f"{MARK}{receipt.pr}, прод {receipt.merge}. "
                "Заново не разрабатывай и не выпускай. Сверь выпущенную версию и закончи остаток: "
                f"{redact_view(rest or row.note or 'сверка с критериями')[:_REST]}")
        row.next_action = (head + (_BRIEF + brief if brief else ""))[:NEXT_ACTION_MAX]
    return {"verify": True}
