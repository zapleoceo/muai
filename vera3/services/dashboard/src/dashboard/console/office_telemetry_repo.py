"""Только агрегаты и метаданные Офиса; ни одного тела, заголовка или текста вопроса."""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import delete, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_inbox import InboxItemRow as Inbox
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskQuestionRow as Question
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.inbox.clarification import KIND as CLARIFICATION
from vera_shared.office.batch_stages import Key, batch_now, reserved
from vera_shared.room.owner_block import (
    BY_HOLDER,
    BY_OWNER,
    PAUSE_KINDS,
    parse_snooze,
    snooze_event,
)
from vera_shared.room.stall_scope import excluded_projects, off_board
from vera_shared.room.task_status import FINAL_STATUSES

from dashboard.console.office_telemetry_timing import (
    BOUNDARIES,
    agent_label,
    at_iso,
    event_buckets,
    lease_spans,
)
from dashboard.console.office_telemetry_work_repo import work_data

SNAPSHOT_KIND = "office_telemetry_snapshot"
SAMPLE_SECONDS = 300
INBOX_SOURCE = {
    "telegram": "telegram",
    "gmail": "email",
    "outlook": "email",
    "email": "email",
    "voice": "voice",
    "voice_help": "voice",
    "vera_listener": "voice",
    "listener": "voice",
    "slack": "slack",
    "office": "office",
    "chatgpt": "office",
}
_FINAL = FINAL_STATUSES
_MAX_FLOW = 70_000
_MAX_LEASE_EVENTS = 25_000


def _scope(room: str):
    return select(
        Task.task_id,
        Task.created_at,
        Task.updated_at,
        Task.status,
        Task.project,
        Task.refs,
        Task.priority,
        Task.lease_holder.label("holder"),
        Task.lease_until.label("until"),
        Task.fencing_token.label("fence"),
        Task.waiting_until,
        Task.waiting_decision_owner,
        Task.recovery_hold,
        Task.room,
        batch_now(Task).label("batch"),
    ).where(Task.room == room)


async def _tasks(db: AsyncSession, room: str, start: datetime | None) -> list[Any]:
    query = _scope(room)
    active = Task.status.not_in(_FINAL)
    query = query.where(
        active if start is None else or_(active, Task.updated_at >= start)
    )
    excluded = excluded_projects()
    return [
        row
        for row in (await db.execute(query)).all()
        if not off_board(row.task_id, row.project, row.refs, excluded)
    ]


async def _clarifications(
    db: AsyncSession, room: str
) -> tuple[dict[str, str], list[tuple[str | None, str, int]]]:
    receipt = aliased(Item)
    status = Item.body["status"].as_string()
    rows = (
        await db.execute(
            select(
                Item.id,
                status,
                Item.body["asked_by"].as_string(),
                receipt.body["decision"].as_string(),
            )
            .outerjoin(
                receipt,
                (receipt.kind == "inbox_receipt") & (receipt.id == Item.id),
            )
            .where(
                Item.kind == CLARIFICATION,
                Item.body["room"].as_string() == room,
                status.in_(("open", "answered")),
            )
        )
    ).all()
    states, groups = {}, []
    for ref, state, author, decision in rows:
        if state == "open" or decision == "pending":
            states[ref] = state
            groups.append((author, state, 1))
    return states, groups


async def _questions(
    db: AsyncSession,
    room: str,
    active: set[str],
) -> tuple[dict[str, set[str]], list[tuple[str | None, str, int]]]:
    rows = (
        await db.execute(
            select(
                Question.task_id,
                Question.asked_by,
                Question.status,
                func.count(Question.qid),
            )
            .where(
                Question.room == room,
                Question.status.in_(("open", "answered")),
                Question.acked_at.is_(None),
            )
            .group_by(Question.task_id, Question.asked_by, Question.status)
        )
    ).all()
    states: dict[str, set[str]] = defaultdict(set)
    groups = []
    for task_id, author, state, count in rows:
        if task_id in active:
            states[task_id].add(state)
            groups.append((author, state, count))
    return states, groups


def _inbox_state(row: Any, questions: dict[str, str]) -> str | None:
    state = questions.get(row.source_ref) if row.source_kind == "event" else None
    if state:
        return "owner" if state == "open" else "answered"
    if row.status == "closed":
        return None
    if row.reaction == "needs_owner":
        return "owner"
    if row.status == "deciding":
        return "review"
    if row.status == "new" or row.decision == "pending":
        return "waiting"
    return None


async def _paused(
    db: AsyncSession, room: str, now: datetime, active: set[str]
) -> tuple[set[str], set[str]]:
    events = (
        await db.execute(
            select(
                Event.task_id,
                Event.kind,
                Event.data["by"].as_string(),
                Event.data["until"].as_string(),
            )
            .where(
                Event.room == room,
                Event.kind.in_(PAUSE_KINDS) | snooze_event(),
            )
            .order_by(Event.id)
        )
    ).all()
    flags: dict[str, set[str]] = defaultdict(set)
    snoozed = set()
    for task_id, kind, who, until in events:
        if task_id not in active:
            continue
        actor = BY_OWNER if who == BY_OWNER else BY_HOLDER
        if kind == "paused":
            flags[task_id].add(actor)
        elif kind == "resumed":
            flags[task_id].discard(actor)
        elif (at := parse_snooze({"until": until})) and at > now:
            snoozed.add(task_id)
        else:
            snoozed.discard(task_id)
    return {task_id for task_id, enabled in flags.items() if enabled}, snoozed


def _task_state(
    row: Any, now: datetime, questions: set[str], paused: bool, snoozed: bool, waiting: set[Key]
) -> str:
    if "open" in questions or row.waiting_decision_owner or row.recovery_hold:
        return "owner"
    if "answered" in questions:
        return "answered"
    if row.status == "blocked":
        return "blocked"
    if paused:
        return "paused"
    if snoozed or (row.waiting_until and row.waiting_until > now):
        return "deferred"
    if row.holder and row.until and row.until > now:
        return "reserved" if (row.room, row.task_id) in waiting else "working"
    return "waiting"


async def _task_origins(db: AsyncSession, room: str) -> set[str]:
    """Recovery also recognizes both the generated identifier and an explicit event ref."""
    rows = await db.execute(select(Task.task_id, Task.refs).where(Task.room == room))
    origins = set()
    for task_id, refs in rows:
        if task_id.startswith("vera-inbox-"):
            origins.add(task_id.removeprefix("vera-inbox-"))
        for ref in refs or []:
            if isinstance(ref, dict) and ref.get("kind") == "event" and ref.get("ref") is not None:
                origins.add(str(ref["ref"]))
    return origins


async def _current(
    db: AsyncSession, room: str, now: datetime, tasks: list[Any]
) -> dict[str, Any]:
    active = [task for task in tasks if task.status not in _FINAL]
    active_ids = {task.task_id for task in active}
    task_questions, room_groups = await _questions(db, room, active_ids)
    paused, snoozed = await _paused(db, room, now, active_ids)
    origins = await _task_origins(db, room)
    inbox_questions, inbox_groups = await _clarifications(db, room)
    inbox_rows = (
        await db.execute(
            select(
                Inbox.source_ref,
                Inbox.source_kind,
                Inbox.status,
                Inbox.reaction,
                Inbox.decision,
                Inbox.task_id,
            ).where(
                or_(
                    Inbox.status.in_(("new", "deciding")),
                    Inbox.reaction == "needs_owner",
                    Inbox.decision == "pending",
                    (Inbox.source_kind == "event")
                    & Inbox.source_ref.in_(tuple(inbox_questions)),
                )
            )
        )
    ).all()
    # The receipt remains in the flow, but a linked task owns the obligation.
    # The mirror's unique (source_kind, source_ref) is the stable receipt key.
    inbox = Counter(
        state
        for row in inbox_rows
        if not row.task_id
        and not (row.source_kind == "event" and row.source_ref in origins)
        and (state := _inbox_state(row, inbox_questions))
    )
    waiting = await reserved(db, ((task, task.batch) for task in active), now)
    task_states = Counter(
        _task_state(
            t, now, task_questions.get(t.task_id, set()), t.task_id in paused, t.task_id in snoozed, waiting
        )
        for t in active
    )
    priority = Counter(
        str(t.priority) if t.priority in (0, 1, 2, 3) else "unknown" for t in active
    )
    by_agent: dict[str, Counter[str]] = defaultdict(Counter)
    for actor, state, count in [*room_groups, *inbox_groups]:
        by_agent[agent_label(actor)][state] += count
    return {
        "inbox": {"total": sum(inbox.values()), "states": dict(inbox)},
        "tasks": {
            "total": len(active),
            "states": dict(task_states),
            "priorities": dict(priority),
        },
        "questions": [
            {"agent": agent, "open": stat["open"], "answered": stat["answered"]}
            for agent, stat in sorted(
                by_agent.items(), key=lambda t: (-sum(t[1].values()), t[0])
            )
        ],
    }


def _snapshot_id(room: str, at: datetime) -> str:
    boundary = at.replace(minute=at.minute // 5 * 5, second=0, microsecond=0)
    return f"{room}:{at_iso(boundary)}"


async def record_queue_sample(db: AsyncSession, room: str, at: datetime) -> None:
    """Record one observation per five minutes; never fill missed buckets."""
    current = await _current(db, room, at, await _tasks(db, room, None))
    payload = {
        "at": at_iso(at),
        "inbox": current["inbox"]["total"],
        "tasks": current["tasks"]["total"],
    }
    insert = pg_insert if db.bind.dialect.name == "postgresql" else sqlite_insert
    await db.execute(
        insert(Item)
        .values(kind=SNAPSHOT_KIND, id=_snapshot_id(room, at), body=payload)
        .on_conflict_do_nothing(index_elements=[Item.kind, Item.id])
    )
    await db.execute(
        delete(Item).where(
            Item.kind == SNAPSHOT_KIND,
            Item.id >= f"{room}:",
            Item.id < _snapshot_id(room, at - timedelta(days=31)),
        )
    )


async def _history(
    db: AsyncSession, room: str, start: datetime, now: datetime
) -> list[dict[str, Any]]:
    rows = await db.scalars(
        select(Item.body)
        .where(
            Item.kind == SNAPSHOT_KIND,
            Item.id.between(_snapshot_id(room, start), _snapshot_id(room, now)),
        )
        .order_by(Item.id)
    )
    return [row for row in rows if at_iso(start) <= row["at"] <= at_iso(now)]


async def _flow(
    db: AsyncSession,
    room: str,
    start: datetime,
    now: datetime,
    tasks: dict[str, Any],
    hours: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
    incoming = (
        await db.execute(
            select(Inbox.received_at, Inbox.source, Inbox.source_kind, Inbox.source_ref)
            .where(Inbox.received_at.between(start, now))
            .order_by(Inbox.received_at.desc(), Inbox.id.desc())
            .limit(_MAX_FLOW + 1)
        )
    ).all()
    terminal = (
        await db.execute(
            select(Event.task_id, Event.kind, func.min(Event.at))
            .where(
                Event.room == room,
                Event.kind.in_(_FINAL),
                Event.at.between(start, now),
            )
            .group_by(Event.task_id, Event.kind)
            .order_by(func.min(Event.at).desc())
            .limit(_MAX_FLOW + 1)
        )
    ).all()
    # An intake receipt is not a second queued obligation. Every stable
    # source may contribute one arrival, even when it later becomes a task.
    by_origin = {(kind, ref): (at, source) for at, source, kind, ref in incoming[:_MAX_FLOW]}
    detected = [
        (at, INBOX_SOURCE.get((source or kind).lower(), "other"))
        for (kind, _ref), (at, source) in by_origin.items()
    ]
    task_events = [
        (t.created_at, "created")
        for t in tasks.values()
        if start <= t.created_at <= now
    ]
    task_events += [
        (at, kind) for task_id, kind, at in terminal[:_MAX_FLOW] if task_id in tasks
    ]
    return (
        event_buckets(detected, start, now, hours),
        event_buckets(task_events, start, now, hours),
        max(len(incoming), len(terminal)) > _MAX_FLOW,
    )


async def _leases(
    db: AsyncSession, room: str, start: datetime, now: datetime, tasks: dict[str, Any]
) -> dict[str, Any]:
    core = (
        Event.task_id,
        Event.at,
        Event.kind,
        Event.agent,
        Event.fencing_token.label("fence"),
        Event.data["lease_until"].as_string().label("expires"),
        Event.id,
    )
    previous = (
        select(
            *core,
            func.row_number()
            .over(
                partition_by=Event.task_id,
                order_by=(Event.at.desc(), Event.id.desc()),
            )
            .label("rn"),
        )
        .where(Event.room == room, Event.at < start, Event.kind.in_(BOUNDARIES))
        .subquery()
    )
    carry = (
        await db.execute(
            select(previous).where(
                previous.c.rn == 1,
                previous.c.kind.in_(("claimed", "rebind", "handoff_accept")),
            )
        )
    ).all()
    current = (
        await db.execute(
            select(*core)
            .where(
                Event.room == room,
                Event.at.between(start, now),
                Event.kind.in_(BOUNDARIES),
            )
            .order_by(Event.at.desc(), Event.id.desc())
            .limit(_MAX_LEASE_EVENTS + 1)
        )
    ).all()
    if len(current) > _MAX_LEASE_EVENTS:
        # Omitting a middle boundary could join two different leases.
        return {"spans": [], "gaps": 0, "truncated": True}
    events = sorted(
        (e for e in [*carry, *current] if e.task_id in tasks),
        key=lambda e: (e.at, e.id),
    )
    spans, gaps = lease_spans(events, tasks, start=start, now=now)
    return {"spans": spans, "gaps": gaps, "truncated": False}


def _period_metrics(
    history: list[dict[str, Any]], inbox: list[dict[str, Any]],
    task_flow: list[dict[str, Any]], start: datetime, now: datetime, limited: bool,
) -> dict[str, Any]:
    first, last = (history[0], history[-1]) if history else (None, None)
    step = timedelta(seconds=SAMPLE_SECONDS * 1.5)
    stamps = [datetime.fromisoformat(row["at"]).replace(tzinfo=None) for row in history]
    gaps = sum(b - a > step for a, b in zip(stamps, stamps[1:], strict=False))
    coverage = "none"
    if len(stamps) == 1:
        coverage = "single"
    elif stamps:
        coverage = ("continuous" if not gaps and stamps[0] - start <= step
                    and now - stamps[-1] <= step else "partial")
    tasks = Counter()
    for row in task_flow:
        tasks.update(row["counts"])
    return {
        "first": first["at"] if first else None, "last": last["at"] if last else None,
        "gaps": gaps, "coverage": coverage, "flow_limited": limited,
        "inbox": {
            "delta": last["inbox"] - first["inbox"] if len(history) >= 2 else None,
            "arrived": sum(sum(row["counts"].values()) for row in inbox),
        },
        "tasks": {
            "delta": last["tasks"] - first["tasks"] if len(history) >= 2 else None,
            "created": tasks["created"], "done": tasks["done"], "cancelled": tasks["cancelled"],
        },
    }


async def office_telemetry_data(
    db: AsyncSession, room: str, start: datetime, now: datetime, hours: int
) -> dict[str, Any]:
    tasks = await _tasks(db, room, start)
    by_id = {t.task_id: t for t in tasks}
    current = await _current(db, room, now, tasks)
    history = await _history(db, room, start, now)
    inbox, task_flow, flow_limited = await _flow(
        db, room, start, now, by_id, hours
    )
    return {
        "start": at_iso(start),
        "now": at_iso(now),
        "sample_seconds": SAMPLE_SECONDS,
        "current": current,
        "observations": history,
        "period_metrics": _period_metrics(history, inbox, task_flow, start, now, flow_limited),
        "inbox_flow": inbox,
        "task_flow": task_flow,
        "flow_truncated": flow_limited,
        "leases": await _leases(db, room, start, now, by_id),
        "work": await work_data(db, room, start, now, by_id),
    }
