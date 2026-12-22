"""Growing pause between pickup requests that one session leaves unanswered on one card."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models_room import RoomMessageRow as Message
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office import pm_models
from vera_shared.room.messages import add_message

from dashboard.console.inbox import jobs, selection
from dashboard.console.inbox.policy import Row

MISSES = "pickup_misses"
EXHAUSTED = "exhausted"
NOTIFIED = "exhausted_notified"
PAUSES = (timedelta(minutes=2), timedelta(minutes=10), timedelta(minutes=30))
LIMIT = len(PAUSES)
_CLAIMS = ("claimed", "handoff_accept", "offer_accepted")


@dataclass(frozen=True)
class Backoff:
    misses: Row
    blocked: dict[str, datetime]
    exhausted: list[str]


async def _bindings(db: AsyncSession, labels: Collection[str]) -> dict[str, Instance]:
    session = Instance.client_info["session"].as_string()
    rows = await db.scalars(select(Instance).where(or_(
        session.in_(labels), and_(session.is_(None), Instance.label.in_(labels))
    )).order_by(Instance.last_seen_at))
    return {(row.client_info or {}).get("session") or row.label: row for row in rows}


async def _claimed_since(db: AsyncSession, room: str, label: str, inst: Instance | None,
                         since: datetime) -> bool:
    if not inst:
        return False
    # An accepted offer names the instance, not the session.
    author = or_(and_(Event.session == label, Event.agent == inst.principal),
                 Event.data["executor_id"].as_string() == inst.instance_id)
    return bool(await db.scalar(select(Event.id).where(
        Event.room == room, Event.kind.in_(_CLAIMS), Event.at > since, author).limit(1)))


def _count(record: Row | None, binding: list | None, manual: bool) -> int:
    if not record or record["binding"] != binding:
        return 1
    if record["count"] >= LIMIT:
        # Asked again only after a claim, so this is a new series. An owner's choice stays slow.
        return LIMIT if manual else 1
    return record["count"] + 1


async def assess(db: AsyncSession, task: Task, details: Row, missed: Mapping[str, datetime],
                 now: datetime, *, manual: bool = False) -> Backoff:
    """Count each missed deadline once. Return the sessions that must not be asked yet.

    A third miss excludes the session until it registers again or claims any task. An owner's
    manual choice has no alternative recipient, so it is only slowed down."""
    previous = details.get(MISSES) or {}
    labels = sorted({*previous, *missed})
    if not labels:
        return Backoff({}, {}, [])
    bound = await _bindings(db, labels)
    misses: Row = {}
    blocked: dict[str, datetime] = {}
    excluded = []
    cooling = False
    for label in labels:
        record, inst = previous.get(label), bound.get(label)
        binding = [inst.instance_id, inst.epoch] if inst else record and record["binding"]
        at = missed.get(label)
        if at and (not record or jobs.stamp(at) > record["at"]):
            record = {"count": _count(record, binding, manual), "at": jobs.stamp(at), "binding": binding}
        misses[label] = record
        since = datetime.fromisoformat(record["at"])
        renewed = record["binding"] != binding
        pause = PAUSES[0] if renewed else PAUSES[min(record["count"], LIMIT) - 1]
        out = (record["count"] >= LIMIT and not renewed and not manual
               and not await _claimed_since(db, task.room, label, inst, since))
        if out:
            excluded.append(label)
        elif now < since + pause:
            cooling = True
        if out or now < since + pause:
            blocked[label] = since
    return Backoff(misses, blocked, [] if cooling else excluded)


def reason(names: Collection[str]) -> str:
    return (f"Три запроса подряд остались без ответа: {', '.join(names)}. Повторных запросов этим сессиям не будет, "
            "пока они не зарегистрируются заново или не возьмут задачу. Нужен другой исполнитель на связи.")


async def settle(db: AsyncSession, task: Task, body: Row, exhausted: list[str]) -> Row:
    """Keep the exhausted list on the ticket. Alert the coordinator once per excluded session."""
    body = {key: value for key, value in body.items() if key != EXHAUSTED}
    if not exhausted:
        return body
    known = set(body.get(NOTIFIED, ()))
    # The coordinator shares the developer account. A private card stays with its visible reason.
    if not known.issuperset(exhausted) and not pm_models.private_project(task.project):
        request = selection.pickup_request(task.room, task.task_id, selection.PM, "dot",
                                           attempt=body.get("attempt", 0), reserve=True)
        request["message_id"] += "-exhausted"
        if not await db.scalar(select(Message.id).where(
                Message.room == task.room, Message.message_id == request["message_id"])):
            await add_message(db, **request)
    return {**body, EXHAUSTED: exhausted, NOTIFIED: sorted(known.union(exhausted))}
