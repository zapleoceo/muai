"""Owner-only accounting. No prompt, response, sender or task text is selected."""

from __future__ import annotations

import re
from datetime import datetime, time, timedelta
from types import SimpleNamespace
from typing import Any

from sqlalchemy import String, and_, cast, select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.engine import get_session
from vera_shared.db.models import UsageLogRow as Call
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.inbox.repo import event_task_links
from vera_shared.office.intake_common import office_room
from vera_shared.room.intervals import WORK, build_segments
from vera_shared.timeutil import utc_naive_now

_AGENTS = {
    "server-dispatcher": "D1",
    "inbox-dispatch": "Диспетчер Пульта",
    "triage": "Сортировка",
    "embed": "Индексация",
    "search": "Поиск",
    "agent_loop": "Поиск",
    "media_vision": "Медиа",
    "voice_session": "Голосовая сессия",
    "identity": "Граф",
    "rel_extract": "Граф",
    "rel_verify": "Граф",
    "pair_roles": "Граф",
}
Row = dict[str, Any]


def _label(value: str | None) -> str:
    if not value or not re.fullmatch(r"[\w./:+-]{1,128}", value):
        return ""
    return "" if re.search(r"[0-9a-fA-F]{24}|\d{12}", value) else value


def _bucket(key: tuple[str, ...]) -> Row:
    day, agent, task, operation, model = key
    return {
        "day": day,
        "agent": agent,
        "task": task,
        "operation": operation,
        "model": model,
        "calls": 0,
        "measured": 0,
        "timed": 0,
        "priced": 0,
        "cached": 0,
        "failed": 0,
        "repeats": 0,
        "repeat_tokens": 0,
        "repeat_usd": 0.0,
        "repeat_priced": 0,
        "input": 0,
        "output": 0,
        "cache": 0,
        "usd": 0.0,
        "work_ms": 0,
        "latency_ms": 0,
    }


class _Report:
    def __init__(self, offset: timedelta):
        self.offset = offset
        self.rows: dict[tuple[str, ...], Row] = {}
        self.seen: set[tuple[str, str, str, str, int]] = set()

    def row(self, at: datetime, agent: str, task: str, operation: str, model: str = "") -> Row:
        key = ((at + self.offset).date().isoformat(), agent, task, operation, model)
        if key not in self.rows:
            self.rows[key] = _bucket(key)
        return self.rows[key]

    def call(self, c: Any) -> None:
        meta = c.meter or {}
        op = _label(c.workflow) or "unknown"
        agent = _label(meta.get("agent")) or _AGENTS.get(op, "Без агента")
        task = _label(meta.get("task") or c.linked_task)
        row = self.row(c.created_at, agent, task, op, _label(meta.get("served")))
        row["calls"] += 1
        row["failed"] += int(not c.success)
        # Legacy zero was also written for null cost. Never promote that to a confirmed price.
        priced = meta.get("priced", c.cost_usd > 0)
        if priced:
            row["priced"] += 1
            row["usd"] += c.cost_usd
        if meta.get("timed", bool(c.latency_ms)):
            row["latency_ms"] += c.latency_ms or 0
            row["timed"] += 1
        row["measured"] += int(meta.get("counted", bool(c.tokens_in or c.tokens_out)))
        row["input"] += c.tokens_in
        row["output"] += c.tokens_out
        if meta.get("cache") is not None:
            row["cached"] += 1
            row["cache"] += meta["cache"]
        # Same item and operation, different receipts. A repeated task alone is not proof.
        item = meta.get("item") or c.event_id
        if item is not None:
            key = (op, agent, task, c.capability, item)
            if key in self.seen:
                row["repeats"] += 1
                row["repeat_tokens"] += c.tokens_in + c.tokens_out
                if priced:
                    row["repeat_priced"] += 1
                    row["repeat_usd"] += c.cost_usd
            self.seen.add(key)

    def work(self, task_id: str, events: list[Any], start: datetime, now: datetime) -> None:
        for span in build_segments(events, now=now, lease_until=events[-1].lease_until):
            if span.kind != WORK:
                continue
            at, stop = max(span.start, start), min(span.end, now)
            agent = _label(span.session) or _label(span.agent) or "Без агента"
            while at < stop:
                tomorrow = (at + self.offset).date() + timedelta(days=1)
                end = min(stop, datetime.combine(tomorrow, time.min) - self.offset)
                row = self.row(at, agent, _label(task_id), "office-work")
                row["work_ms"] += round((end - at).total_seconds() * 1000)
                at = end


async def _work(db: AsyncSession, report: _Report, start: datetime, now: datetime) -> None:
    # Include earlier events on touched tasks so a pause before midnight stays a pause.
    stmt = (
        select(
            Event.task_id,
            Event.agent,
            Event.session,
            Event.kind,
            Event.at,
            Event.data["until_seconds"].label("wait_s"),
            Task.lease_until,
        )
        .join(Task, and_(Task.task_id == Event.task_id, Task.room == Event.room))
        .where(Event.room == office_room(), Task.updated_at >= start, Event.at <= now)
        .order_by(Event.task_id, Event.id)
    )
    stream = await db.stream(stmt.execution_options(yield_per=1000))
    # Keep just one task's history at a time.
    group = []
    async for event in stream:
        if group and event.task_id != group[-1].task_id:
            report.work(group[-1].task_id, group, start, now)
            group = []
        group.append(SimpleNamespace(**event._mapping, data={"until_seconds": event.wait_s}))
    if group:
        report.work(group[-1].task_id, group, start, now)


async def agent_usage(days: int, offset_minutes: int) -> Row:
    """Calendar days in the selected UTC offset, including the current partial day."""
    now = utc_naive_now()
    offset = timedelta(minutes=offset_minutes)
    start = datetime.combine((now + offset).date(), time.min) - offset - timedelta(days=days - 1)
    report = _Report(offset)
    async with get_session() as db:
        links = event_task_links()
        stmt = (
            select(
                Call.created_at,
                links.c.task_id.label("linked_task"),
                Call.workflow,
                Call.capability,
                Call.event_id,
                Call.tokens_in,
                Call.tokens_out,
                Call.cost_usd,
                Call.latency_ms,
                Call.success,
                Call.meter,
            )
            # Batch calls (including triage) can carry only the first event ID.
            # Only operations with a verified one-event contract may use this join.
            .outerjoin(
                links,
                and_(
                    Call.workflow.in_(("media_vision", "rel_verify")),
                    links.c.source_ref == cast(Call.event_id, String),
                ),
            )
            .where(Call.created_at >= start, Call.created_at <= now)
            .order_by(Call.created_at, Call.id)
        )
        async for call in await db.stream(stmt.execution_options(yield_per=1000)):
            report.call(call)
        await _work(db, report, start, now)
    return {
        "days": [(start + offset + timedelta(days=i)).date().isoformat() for i in range(days)],
        "as_of": now.isoformat() + "Z",
        "rows": list(report.rows.values()),
    }
