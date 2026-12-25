"""Who may check a submission and for how long. Any registered agent may, except its author."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select

from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.room.lease_instances import resolve_instance
from vera_shared.room.task_errors import TaskBusy

RESERVE = timedelta(minutes=20)
LEASE = timedelta(minutes=90)
Worker = tuple[str, str | None]  # account and instance id


def same_worker(one: Worker, other: Worker) -> bool:
    """Many sessions share one account, so the instance decides. An unknown one does not prove independence."""
    return one[0] == other[0] and (not one[1] or not other[1] or one[1] == other[1])


def is_author(who: Worker, authors: list[Worker]) -> bool:
    return any(same_worker(who, author) for author in authors)


def verdict_by(data: dict[str, Any]) -> list[Worker]:
    """Everyone whose opinion the verdict carries."""
    return [(name, data.get("reviewer_instance")) for name in (data.get("reviewer"), data.get("reviewed_by")) if name]


async def authors_of(db, rows: list[Task]) -> dict[str, list[Worker]]:
    """The holder of each card and everyone who ever submitted its code. The cards are of one room."""
    found: dict[str, list[Worker]] = {
        row.task_id: [(row.lease_holder, row.holder_instance)] if row.lease_holder else [] for row in rows}
    if rows:
        events = await db.execute(select(Event.task_id, Event.data).where(
            Event.room == rows[0].room, Event.task_id.in_(found), Event.kind == "qa_submitted"))
        for task_id, data in events:
            if (data or {}).get("developer"):
                found[task_id].append((data["developer"], data.get("developer_instance")))
    return found


async def reviewer_of(db, agent: str, handle: str | None) -> Worker:
    """A given handle is verified, so nobody can sign as another session of the account."""
    identity = await resolve_instance(db, agent, handle)
    return agent, identity.instance_id if identity else None


async def require_independent(db, row: Task, who: Worker) -> None:
    if is_author(who, (await authors_of(db, [row]))[row.task_id]):
        hint = "" if who[1] else " Другая сессия того же имени должна передать свой instance."
        raise TaskBusy("Свою работу проверить нельзя: её держит или сдавал этот же исполнитель. "
                       f"Нужен другой агент.{hint}")


def reserved_until(event: Event) -> datetime:
    return event.at + (LEASE if event.kind == "qa_running" else RESERVE)


def reserve_over(event: Event, now: datetime) -> bool:
    """Nobody has to wait for this reviewer any longer. His verdict still counts until another one takes the card."""
    return event.kind in ("qa_fallback", "qa_running") and reserved_until(event) <= now


def back_to_server(event: Event, now: datetime) -> bool:
    """Only a silent person gives the card back. A technical failure would repeat, so it waits for a person."""
    return event.kind == "qa_fallback" and bool(event.data.get("manual")) and reserve_over(event, now)


def reserved_by(event: Event, who: Worker) -> bool:
    return event.data.get("recipient") == who[0] and same_worker(who, (who[0], event.data.get("recipient_instance")))


def free_for_person(event: Event, now: datetime) -> bool:
    """A new submission, an offer after a technical failure, or a review whose reserve ran out."""
    return (event.kind == "qa_submitted" or event.kind == "qa_fallback" and not event.data.get("manual")
            or reserve_over(event, now))
