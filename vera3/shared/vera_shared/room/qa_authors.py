"""Who worked on a card: the holders in its journal and everyone who submitted its code."""
from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from sqlalchemy import select

from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.room.late_text import LATE_TEXT
from vera_shared.room.work_start import RUN, RUN_NOTE

Worker = tuple[str, str | None]  # account and instance id
_TAKEN = ("claimed", "rebind", "handoff_accept")
_WORK = ("progress", "review", "qa_submitted", "done")


def _worked(event: Any, data: dict[str, Any]) -> bool:
    if event.kind == "released" or event.kind == "handoff_offer" and data.get("action") == "offer":
        # the note of an offer made by the owner is not the holder's
        return bool((event.text or "").strip()) and data.get("initiated_by") != "owner"
    return event.kind in _WORK or event.kind == RUN_NOTE and (RUN in data or LATE_TEXT in data)


def _authors(row: Task, events: Iterable[Any]) -> list[Worker]:
    """A holder is an author unless he gave the card away without a single record of work or a note.

    Otherwise a coordinator that only passes cards on could not check them, and nobody would be left."""
    found: list[Worker] = [(row.lease_holder, row.holder_instance)] if row.lease_holder else []
    holder: Worker | None = None
    for event in events:
        data = event.data or {}
        if event.kind in _TAKEN and event.agent:
            instance = data.get("to_instance") or data.get("instance_id")
            if event.fencing_token == row.fencing_token and event.agent == row.lease_holder:
                instance = row.holder_instance  # some entries do not name the instance
            taker = (event.agent, instance)
            if holder and holder != taker and event.kind != "handoff_accept":
                found.append(holder)
            holder = taker
        elif holder and event.agent == holder[0] and _worked(event, data):
            found.append(holder)
        if event.kind == "released":
            holder = None
        if event.kind == "qa_submitted" and data.get("developer"):
            found.append((data["developer"], data.get("developer_instance")))
    if holder:
        found.append(holder)
    return list(dict.fromkeys(found))


async def workers_of(db, rows: list[Task]) -> dict[str, list[Worker]]:
    journal: dict[str, list[Any]] = {row.task_id: [] for row in rows}
    if rows:
        for event in await db.execute(select(
                Event.task_id, Event.kind, Event.agent, Event.fencing_token, Event.data, Event.text).where(
                Event.room == rows[0].room, Event.task_id.in_(journal),
                Event.kind.in_((*_TAKEN, *_WORK, RUN_NOTE, "handoff_offer", "released"))).order_by(Event.id)):
            journal[event.task_id].append(event)
    return {row.task_id: _authors(row, journal[row.task_id]) for row in rows}
