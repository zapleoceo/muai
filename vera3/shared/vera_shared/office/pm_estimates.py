"""Work estimates recorded by PM before a development card can be issued."""
from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_console import ConsoleStudioItemRow
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.office.intake_common import office_room
from vera_shared.redact_view import redact_view
from vera_shared.room import estimate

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


async def take_estimate(db: AsyncSession, row: RoomTaskRow) -> dict[str, Any]:
    """A card taken without an estimate starts from the forecast of PM. Returns the journal data."""
    if row.estimate_hours is not None:
        return {}
    initial = shown_estimate((await pm_rows(db, [row])).get((row.room, row.task_id), {}))
    if not initial:
        return {}
    data = estimate.record(row, initial["hours"], initial["reason"])
    return {**data, "estimate_source": "pm"} if data else {}


async def pm_rows(db: AsyncSession, rows: Iterable[RoomTaskRow]) -> dict[tuple[str, str], dict[str, Any]]:
    room = office_room()
    tasks = {row.task_id: row for row in rows if row.room == room and (
        has_pm_ref(row.task_id, row.refs or ()) or row.created_by == "intake")}
    if not tasks:
        return {}
    pm = ConsoleStudioItemRow
    found = dict((await db.execute(select(pm.id, pm.body).where(pm.kind == "office_pm",
                                                               pm.id.in_(tasks)))).all())
    from vera_shared.office.pm_ci_provenance import ci_event_valid

    ids = {body["ci_event_id"] for key, body in found.items()
           if tasks[key].created_by == "intake" and type(body.get("ci_event_id")) is int}
    event = RoomTaskEventRow
    proofs = {row.id: row for row in await db.scalars(select(event).where(event.id.in_(ids)))} if ids else {}
    return {(room, key): body for key, body in found.items()
            if body.get("project") == tasks[key].project
            and (tasks[key].created_by != "intake" or type(body.get("ci_event_id")) is int
                 and ci_event_valid(tasks[key], body, proofs.get(body["ci_event_id"])))}
