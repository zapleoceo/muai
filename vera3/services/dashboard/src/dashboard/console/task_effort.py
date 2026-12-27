"""Read-only work and usage evidence for one Office card, without message bodies."""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

from sqlalchemy import select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.room.intervals import WORK, build_segments
from vera_shared.room.owner_block import (
    BY_OWNER,
    PAUSE_KINDS,
    SNOOZE_ACTION,
    parse_snooze,
)
from vera_shared.room.work_start import start_marks

from dashboard.console import card_accounting_repo as repo
from dashboard.console.card_accounting import measure
from dashboard.console.card_tokens import SESSION


def timeline(events, lease_until: datetime | None, now: datetime) -> tuple[list, list]:
    """Executor segments and the owner's holds that stop the clock for all of them."""
    # Owner actions affect every lane. In particular, a resume by the owner
    # cannot start another executor lane or override an executor's own pause.
    lanes, holds = [], []
    paused = snooze = None
    for event in events:
        if event.kind in PAUSE_KINDS and event.by == BY_OWNER:
            if event.kind == "paused":
                paused = paused or event.at
            elif paused is not None:
                holds.append((paused, event.at))
                paused = None
        elif event.kind == "watchdog_action" and event.action == SNOOZE_ACTION:
            if snooze:
                holds.append((snooze[0], min(snooze[1], event.at)))
            until = parse_snooze({"until": event.until})
            snooze = (event.at, until) if until and until > event.at else None
        elif event.kind == "waiting":
            lanes.append(SimpleNamespace(kind=event.kind, agent=event.agent, session=event.session,
                                         at=event.at, data={"until_seconds": event.wait_s}))
        else:
            lanes.append(event)
    if paused:
        holds.append((paused, now))
    if snooze:
        holds.append(snooze)
    holds.sort()
    return build_segments(lanes, now=now, lease_until=lease_until), holds


def active_time(span, holds, since: datetime | None = None) -> timedelta:
    """Time without the pauses of the owner. Confirmed work stays whole (`work_law`)."""
    holds = () if span.kind == WORK else holds
    cursor = max(span.start, since) if since else span.start
    active = max(span.end - cursor, timedelta())
    for start, end in holds:
        if start >= span.end:
            break
        left, right = max(start, cursor), min(end, span.end)
        if right > left:
            active -= right - left
            cursor = right
    return active


def _performers(events, lease_until: datetime | None, now: datetime) -> list[dict]:
    """Who had the started card in hand, from when and until when, in the order of time. Not a proof of work."""
    segments, holds = timeline(events, lease_until, now)
    found: dict[str, dict] = {}
    for s in segments:
        if s.holding and active_time(s, holds):
            name = s.session or s.agent
            known = found.setdefault(name, {"name": name, "agent": s.agent, "since": s.start, "until": s.end})
            known["since"], known["until"] = min(known["since"], s.start), max(known["until"], s.end)
    return list(found.values())


def _effort_events(now: datetime):
    return select(
        Event.room, Event.task_id, Event.agent, Event.session, Event.kind, Event.at,
        Event.data["by"].as_string().label("by"),
        Event.data["action"].as_string().label("action"),
        Event.data["until"].as_string().label("until"),
        Event.data["until_seconds"].label("wait_s"),
        Event.data["estimate_hours"].label("estimate_hours"),
        Event.data["previous_estimate_hours"].label("previous_hours"),
        Event.data["estimate_reason"].as_string().label("estimate_reason"), *start_marks(Event),
    ).where(Event.at <= now).order_by(Event.id)


async def load_events(db: AsyncSession, room: str, task_id: str, now: datetime):
    return await db.execute(_effort_events(now).where(Event.room == room, Event.task_id == task_id))


async def load_event_groups(db: AsyncSession, keys: set[tuple[str, str]], now: datetime) -> dict[tuple[str, str], list]:
    found: dict[tuple[str, str], list] = {}
    for event in await db.execute(_effort_events(now).where(tuple_(Event.room, Event.task_id).in_(keys))):
        found.setdefault((event.room, event.task_id), []).append(event)
    return found


async def _tokens(db: AsyncSession, room: str, task_id: str, marks: dict[str, list],
                  now: datetime) -> dict:
    """The sum, whether a part of it may be in the tokens of another card too and whether it is a lower bound."""
    inputs = await repo.read_inputs(db, room, [task_id])
    receipts = (await repo.read_receipts(db, room, [task_id], inputs, now)).get(task_id, [])
    if not receipts or not all(r.counted for r in receipts):
        return {"tokens": None, "tokens_uncertain": False, "tokens_partial": False}
    shared: set[str] = set()
    if any(r.operation == SESSION for r in receipts):
        shared = await repo.read_shared_receipts(db, room, marks, now)
    return {"tokens": sum(r.input + r.tokens_out for r in receipts),
            "tokens_uncertain": any(r.key in shared for r in receipts),
            "tokens_partial": any(r.input_min for r in receipts)}


async def task_effort(db: AsyncSession, room: str, task_id: str, now: datetime, events: list | None = None) -> dict:
    """Recorded work, the time in hand apart from it, who had the card and exact attributed tokens.

    Work and its coverage come from the accounting of the card (`measure`), so both places say the same."""
    card = await repo.read_card(db, room, task_id)
    if card is None:
        return {"performers": [], "performed": [], "work_seconds": None, "work_partial": False, "work_paused": 0, "holding": None,
                "tokens": None, "tokens_uncertain": False, "tokens_partial": False}
    events = list(await load_events(db, room, task_id, now)) if events is None else events
    marks = await repo.read_marks(db, room, [task_id], now)
    measured = measure(card, marks.get(task_id, []), None, [], [], now, set())
    tokens = await _tokens(db, room, task_id, marks, now)
    performed = _performers(events, card.lease_until, now)
    return {"performers": [p["name"] for p in performed], "performed": performed, "work_seconds": measured["work"]["seconds"],
            "work_partial": measured["work"]["partial"], "work_paused": measured["paused_seconds"],
            "holding": measured["holding"],
            **tokens}
