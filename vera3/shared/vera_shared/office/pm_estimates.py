"""Work estimates recorded by PM before a development card can be issued."""
from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_console import ConsoleStudioItemRow
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.intake_common import office_room
from vera_shared.redact_view import redact_view

PREPARATION = "Новые — подготовка"
MISSING_ESTIMATE = "PM ещё не записал рабочую оценку с обоснованием."


def has_pm_ref(task_id: str, refs: Iterable) -> bool:
    return any(ref.get("kind") == "source" and ref.get("ref") == "office_pm:" + task_id
               for ref in refs if isinstance(ref, dict))


def shown_estimate(pm: dict[str, Any]) -> dict[str, Any] | None:
    work = pm.get("work_estimate")
    if isinstance(work, dict) and type(work.get("hours")) in (int, float) and isinstance(work.get("reason"), str):
        return {"hours": work["hours"], "reason": redact_view(work["reason"])}
    return None


async def pm_rows(db: AsyncSession, rows: Iterable[RoomTaskRow]) -> dict[tuple[str, str], dict[str, Any]]:
    room = office_room()
    tasks = {row.task_id: row for row in rows if row.room == room and has_pm_ref(row.task_id, row.refs or ())}
    if not tasks:
        return {}
    pm = ConsoleStudioItemRow
    found = await db.execute(select(pm.id, pm.body).where(pm.kind == "office_pm", pm.id.in_(tasks)))
    return {(room, key): body for key, body in found if body.get("project") == tasks[key].project}
