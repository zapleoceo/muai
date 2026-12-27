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
from vera_shared.inbox import jobs
from vera_shared.inbox.contracts import Row
from vera_shared.inbox.delivery import coordinator, selection
from vera_shared.office import pm_presence
from vera_shared.room.messages import add_message
from vera_shared.room.personal import is_personal
from vera_shared.timeutil import utc_naive_now

MISSES = "pickup_misses"
#: Ticket field. Until then an unread request stays with its session, though its deadline has passed.
WAIT = "wait_until"
EXHAUSTED = "exhausted"
PAUSES = (timedelta(minutes=2), timedelta(minutes=10), timedelta(minutes=30))
LIMIT = len(PAUSES)
#: An excluded session is asked again this often. Short on purpose: an exclusion must not hold a
#: live executor for hours.
RETRY = timedelta(minutes=30)
#: How long a request may stay unread without a declared poll interval. Covers a visit every 10 minutes.
UNREAD = timedelta(minutes=15)
#: Time to answer after the visit that a declared interval promises.
MARGIN = timedelta(minutes=2)
_CLAIMS = ("claimed", "handoff_accept", "offer_accepted")


@dataclass(frozen=True)
class _Backoff:
    misses: Row
    blocked: dict[str, datetime]
    exhausted: list[str]
    avoid: frozenset[str] = frozenset()  # accounts of DOT to pass over, because another one listens and was not asked


async def _bindings(db: AsyncSession, labels: Collection[str]) -> dict[str, list[Instance]]:
    """The latest instance of a session under each account. DOT works under two of them at once."""
    session = Instance.client_info["session"].as_string()
    rows = await db.scalars(select(Instance).where(or_(
        session.in_(labels), and_(session.is_(None), Instance.label.in_(labels))
    )).order_by(Instance.last_seen_at))
    latest: dict[str, dict[str, Instance]] = {}
    for row in rows:
        latest.setdefault((row.client_info or {}).get("session") or row.label, {})[row.principal] = row
    return {label: [found[name] for name in sorted(found)] for label, found in latest.items()}


def _poll(insts: list[Instance], room: str) -> timedelta:
    """The longest poll interval that the session declared under any of its accounts."""
    return timedelta(seconds=max(
        (pm_presence.declared_poll(inst.client_info or {}, inst.epoch, room) for inst in insts), default=0))


def _visit(insts: list[Instance], room: str) -> timedelta:
    """The time in which the session is expected to visit Room and answer."""
    declared = _poll(insts, room)
    return declared + MARGIN if declared else UNREAD


def _read_since(insts: list[Instance], room: str, since: datetime, now: datetime) -> bool:
    """A verified Room poll after this moment. A poll returns every unread message, so the request was read."""
    return any((at := pm_presence.listening_at(inst.client_info or {}, inst.epoch, room, now)) and at > since
               for inst in insts)


def _unread_until(insts: list[Instance], room: str, details: Row, now: datetime) -> datetime | None:
    """When to give up on a request that the session has not read yet. None if it was read or time is up.

    A session that declared its interval works in cycles, so it keeps the whole cycle even after reading."""
    if not insts or not details.get("sent_at"):
        return None
    sent = datetime.fromisoformat(details["sent_at"])
    asked = [inst for inst in insts if inst.principal == details.get("recipient")] or insts
    if not _poll(asked, room) and _read_since(asked, room, sent, now):
        return None
    until = sent + _visit(asked, room)
    return until if now < until else None


async def unread_until(db: AsyncSession, room: str, details: Row, now: datetime) -> datetime | None:
    """The same for the current target of a delivery ticket."""
    label = details.get("target")
    if not label:
        return None
    return _unread_until((await _bindings(db, [label])).get(label, []), room, details, now)


def closes_at(details: Row) -> datetime | None:
    """The end of an outstanding request: the extended wait if there is one, else the deadline."""
    value = details.get(WAIT) or details.get("deadline")
    return datetime.fromisoformat(value) if value else None


def _binding(insts: list[Instance]) -> list:
    """Changes on a new registration, not when another account of the same session becomes more active."""
    pairs = [[inst.instance_id, inst.epoch] for inst in insts]
    return pairs[0] if len(pairs) == 1 else pairs


async def _contact_since(db: AsyncSession, task: Task, label: str, insts: list[Instance],
                         since: datetime) -> bool:
    """The session claimed any task or posted an ack on this card. Polling alone proves no readiness."""
    if not insts:
        return False
    idents = [inst.instance_id for inst in insts]
    principals = [inst.principal for inst in insts]
    if await db.scalar(select(Message.id).where(
            Message.room == task.room, Message.task_id == task.task_id, Message.status == "ack",
            Message.from_session == label, Message.from_agent.in_(principals),
            Message.created_at > since).limit(1)):
        return True
    # An accepted offer names only the instance. A claim may omit the session.
    author = or_(and_(Event.session == label, Event.agent.in_(principals)),
                 Event.data["executor_id"].as_string().in_(idents),
                 Event.data["instance_id"].as_string().in_(idents))
    return bool(await db.scalar(select(Event.id).where(
        Event.room == task.room, Event.kind.in_(_CLAIMS), Event.at > since, author).limit(1)))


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
    old = {key for key in ("deadline", "sent_at", WAIT) if (details.get("deadline") or moment) <= moment}
    kept = {key: value for key, value in details.items() if key not in old}
    at = details.get("unanswered_at", {}).get(label) or details.get("deadline") or moment
    if at <= moment:
        kept["unanswered"] = [name for name in details.get("unanswered", ()) if name != label]
        kept["unanswered_at"] = {name: at for name, at in details.get("unanswered_at", {}).items() if name != label}
    record = (details.get(MISSES) or {}).get(label)
    if record and record["at"] <= moment:
        kept[MISSES] = {name: value for name, value in details[MISSES].items() if name != label}
    return kept


async def _next(db: AsyncSession, task: Task, label: str, insts: list[Instance], record: Row | None,
                binding: list | None, at: datetime, manual: bool, account: str | None,
                unread: bool) -> Row:
    """An unread request starts a pause, but it is not a miss of the session."""
    step = 0 if unread else 1
    fresh: Row = {"count": step, "at": jobs.stamp(at), "binding": binding,
                  "accounts": [account] if account else [], "unread": unread}
    if not record or record["binding"] != binding:
        return fresh
    if (record["count"] >= LIMIT and not manual
            and await _contact_since(db, task, label, insts, datetime.fromisoformat(record["at"]))):
        return fresh
    # A missed slow retry continues the same exclusion, so its alert is not repeated.
    accounts = sorted({*record.get("accounts", ()), *fresh["accounts"]})
    return {**record, **fresh, "accounts": accounts, "count": min(record["count"] + step, LIMIT)}


def _asked(label: str, record: Row, insts: list[Instance], room: str, now: datetime,
           dots: Collection[str] | None) -> frozenset[str]:
    """Accounts of DOT that missed the card while its session under another account listens and was not asked."""
    asked = frozenset(record.get("accounts", ()))
    listening = {inst.principal for inst in insts if (dots is None or inst.principal in dots)
                 and pm_presence.listening_at(inst.client_info or {}, inst.epoch, room, now)}
    return asked if label == "DOT" and asked and listening - asked else frozenset()


async def assess(db: AsyncSession, task: Task, details: Row, missed: Mapping[str, datetime],
                 now: datetime, *, manual: bool = False,
                 dots: Collection[str] | None = None) -> _Backoff:
    """Count each missed deadline once. Return the sessions that must not be asked yet.

    A third miss excludes the session until it registers again, claims any task or acknowledges this
    card in a message. Until then it is asked once per RETRY, because it may be the only suitable one.
    Such a contact shortens any pause to the first one. Without it no pause is shorter than the
    declared poll interval. An owner's manual choice has no alternative recipient, so it is only
    slowed down.

    A request that moved to somebody else before the session read it is not a miss. The session is
    asked again after its next poll or after the time of one visit.

    DOT keeps one count, but a pause does not hold back its other account that was not asked yet.
    dots names the accounts of DOT that fit the card, None means any."""
    previous = details.get(MISSES) or {}
    labels = sorted({*previous, *missed})
    if not labels:
        return _Backoff({}, {}, [])
    bound = await _bindings(db, labels)
    misses: Row = {}
    blocked: dict[str, datetime] = {}
    excluded = []
    cooling = False
    avoid: frozenset[str] = frozenset()
    for label in labels:
        record, insts = previous.get(label), bound.get(label, [])
        binding = _binding(insts) if insts else record and record["binding"]
        at = missed.get(label)
        if at and (not record or jobs.stamp(at) > record["at"]):
            account = details.get("recipient") if label == details.get("target") else None
            unread = label == details.get("target") and bool(_unread_until(insts, task.room, details, now))
            record = await _next(db, task, label, insts, record, binding, at, manual, account, unread)
        misses[label] = record
        since = datetime.fromisoformat(record["at"])
        renewed = record["binding"] != binding
        proven = renewed or await _contact_since(db, task, label, insts, since)
        out = record["count"] >= LIMIT and not proven and not manual
        polled = _read_since(insts, task.room, since, now)
        if out:
            pause = RETRY
        elif proven or record.get("unread") and polled:
            pause = PAUSES[0]
        elif record.get("unread"):
            pause = _visit(insts, task.room)
        else:
            pause = PAUSES[max(min(record["count"], LIMIT), 1) - 1]
        if not proven and not polled:
            # The next request lands after the next declared poll, never hours later.
            pause = max(pause, _poll(insts, task.room))
        if now < since + pause and (asked := _asked(label, record, insts, task.room, now, dots)):
            avoid = asked
            continue
        if out:
            excluded.append(label)
        elif now < since + pause:
            cooling = True
        if now < since + pause:
            blocked[label] = since
    return _Backoff(misses, blocked, [] if cooling else excluded, avoid)


def unavailable(backoff: _Backoff, busy: Collection[str]) -> list[str]:
    """Nobody is left only if no other suitable session is merely busy."""
    others = set(busy).difference(backoff.blocked, backoff.exhausted)
    return [] if others else backoff.exhausted


def reason(names: Collection[str]) -> str:
    return (f"Три запроса подряд остались без ответа: {', '.join(names)}. Следующий запрос им не раньше чем "
            f"через {RETRY // timedelta(minutes=1)} мин, если они на связи. Новая регистрация или взятая задача "
            "снимает паузу раньше. Нужен другой исполнитель на связи.")


async def settle(db: AsyncSession, task: Task, body: Row, exhausted: list[str]) -> Row:
    """Keep the exhausted list on the ticket. Alert the coordinator once per exclusion of a session."""
    body = {key: value for key, value in body.items() if key != EXHAUSTED}
    if not exhausted:
        return body
    misses = body[MISSES]
    fresh = [name for name in exhausted if not misses[name].get("notified")]
    # The coordinator shares the developer account. The owner sees the reason of a private card in Office.
    if fresh and not is_personal(task):
        pick = await coordinator.choose(db, utc_naive_now(), selection.PM)
        if not pick.recipient:
            return {**body, EXHAUSTED: exhausted}  # nobody is told yet, the next pass tries again
        request = selection.pickup_request(task.room, task.task_id, pick.name, pick.recipient,
                                           attempt=body.get("attempt", 0), reserve=True)
        request["message_id"] += "-exhausted"
        if not await db.scalar(select(Message.id).where(
                Message.room == task.room, Message.message_id == request["message_id"])):
            await add_message(db, **request)
    told = {name: {**misses[name], "notified": True} for name in fresh}
    return {**body, EXHAUSTED: exhausted, MISSES: {**misses, **told}}
