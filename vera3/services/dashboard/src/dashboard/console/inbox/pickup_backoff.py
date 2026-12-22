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
from vera_shared.timeutil import utc_naive_now

from dashboard.console.inbox import coordinator, jobs, selection
from dashboard.console.inbox.policy import Row

MISSES = "pickup_misses"
EXHAUSTED = "exhausted"
PAUSES = (timedelta(minutes=2), timedelta(minutes=10), timedelta(minutes=30))
LIMIT = len(PAUSES)
RETRY = timedelta(hours=3)
_CLAIMS = ("claimed", "handoff_accept", "offer_accepted")


@dataclass(frozen=True)
class _Backoff:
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
    # An accepted offer names only the instance. A claim may omit the session.
    author = or_(and_(Event.session == label, Event.agent == inst.principal),
                 Event.data["executor_id"].as_string() == inst.instance_id,
                 Event.data["instance_id"].as_string() == inst.instance_id)
    return bool(await db.scalar(select(Event.id).where(
        Event.room == room, Event.kind.in_(_CLAIMS), Event.at > since, author).limit(1)))


async def assigned_at(db: AsyncSession, task: Task) -> datetime | None:
    """When a person last put the current recipient on this card."""
    last = await db.scalar(select(Event).where(
        Event.room == task.room, Event.task_id == task.task_id, Event.kind == "metadata_updated",
        Event.data["after"]["responsible"].as_string().is_not(None)
    ).order_by(Event.id.desc()).limit(1))
    if not last or last.source_kind != "human" or last.data["after"]["responsible"] != task.responsible:
        return None
    return last.at


def forget(details: Row, label: str, since: datetime) -> Row:
    """A new choice by a person starts clean. Requests missed before it must not delay this one."""
    moment = jobs.stamp(since)
    old = {key for key in ("deadline", "sent_at") if (details.get("deadline") or moment) <= moment}
    kept = {key: value for key, value in details.items() if key not in old}
    at = details.get("unanswered_at", {}).get(label) or details.get("deadline") or moment
    if at <= moment:
        kept["unanswered"] = [name for name in details.get("unanswered", ()) if name != label]
        kept["unanswered_at"] = {name: at for name, at in details.get("unanswered_at", {}).items() if name != label}
    record = (details.get(MISSES) or {}).get(label)
    if record and record["at"] <= moment:
        kept[MISSES] = {name: value for name, value in details[MISSES].items() if name != label}
    return kept


async def _next(db: AsyncSession, room: str, label: str, inst: Instance | None, record: Row | None,
                binding: list | None, at: datetime, manual: bool) -> Row:
    fresh = {"count": 1, "at": jobs.stamp(at), "binding": binding}
    if not record or record["binding"] != binding:
        return fresh
    if (record["count"] >= LIMIT and not manual
            and await _claimed_since(db, room, label, inst, datetime.fromisoformat(record["at"]))):
        return fresh
    # A missed slow retry continues the same exclusion, so its alert is not repeated.
    return {**record, **fresh, "count": min(record["count"] + 1, LIMIT)}


async def assess(db: AsyncSession, task: Task, details: Row, missed: Mapping[str, datetime],
                 now: datetime, *, manual: bool = False) -> _Backoff:
    """Count each missed deadline once. Return the sessions that must not be asked yet.

    A third miss excludes the session until it registers again or claims any task. Until then it is
    asked once per RETRY, because it may be the only suitable one. An owner's manual choice has no
    alternative recipient, so it is only slowed down."""
    previous = details.get(MISSES) or {}
    labels = sorted({*previous, *missed})
    if not labels:
        return _Backoff({}, {}, [])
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
            record = await _next(db, task.room, label, inst, record, binding, at, manual)
        misses[label] = record
        since = datetime.fromisoformat(record["at"])
        renewed = record["binding"] != binding
        out = (record["count"] >= LIMIT and not renewed and not manual
               and not await _claimed_since(db, task.room, label, inst, since))
        pause = RETRY if out else PAUSES[0] if renewed else PAUSES[min(record["count"], LIMIT) - 1]
        if out:
            excluded.append(label)
        elif now < since + pause:
            cooling = True
        if now < since + pause:
            blocked[label] = since
    return _Backoff(misses, blocked, [] if cooling else excluded)


def unavailable(backoff: _Backoff, busy: Collection[str]) -> list[str]:
    """Nobody is left only if no other suitable session is merely busy."""
    others = set(busy).difference(backoff.blocked, backoff.exhausted)
    return [] if others else backoff.exhausted


def reason(names: Collection[str]) -> str:
    return (f"Три запроса подряд остались без ответа: {', '.join(names)}. Следующий запрос им не раньше чем "
            f"через {RETRY // timedelta(hours=1)} ч, если они на связи. Новая регистрация или взятая задача снимает "
            "паузу раньше. Нужен другой исполнитель на связи.")


async def settle(db: AsyncSession, task: Task, body: Row, exhausted: list[str]) -> Row:
    """Keep the exhausted list on the ticket. Alert the coordinator once per exclusion of a session."""
    body = {key: value for key, value in body.items() if key != EXHAUSTED}
    if not exhausted:
        return body
    misses = body[MISSES]
    fresh = [name for name in exhausted if not misses[name].get("notified")]
    # The coordinator shares the developer account. The owner sees the reason of a private card in Office.
    if fresh and not pm_models.private_project(task.project):
        target, _ = await coordinator.choose(db, utc_naive_now(), selection.PM)
        request = selection.pickup_request(task.room, task.task_id, target, coordinator.RECIPIENT,
                                           attempt=body.get("attempt", 0), reserve=True)
        request["message_id"] += "-exhausted"
        if not await db.scalar(select(Message.id).where(
                Message.room == task.room, Message.message_id == request["message_id"])):
            await add_message(db, **request)
    told = {name: {**misses[name], "notified": True} for name in fresh}
    return {**body, EXHAUSTED: exhausted, MISSES: {**misses, **told}}
