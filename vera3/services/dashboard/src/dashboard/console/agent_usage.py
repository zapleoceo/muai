"""Owner-only accounting. No prompt, response, sender or task text is selected."""

from __future__ import annotations

import re
from datetime import datetime, time, timedelta
from functools import lru_cache
from types import SimpleNamespace
from typing import Any

from sqlalchemy import String, and_, cast, select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.engine import get_session
from vera_shared.db.models import UsageLogRow as Call
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.inbox.repo import event_task_links
from vera_shared.llm.employee_roles import ROLES, role_for_tool
from vera_shared.llm.usage_receipts import billing_evidence, whole_input
from vera_shared.office.intake_common import office_room
from vera_shared.room.intervals import UNKNOWN, WORK, build_segments
from vera_shared.room.work_start import start_marks
from vera_shared.timeutil import utc_naive_now

_AGENTS = {
    "server-dispatcher": "D1",
    "inbox-dispatch": "Диспетчер Пульта",
    "triage": "Разбор событий Веры",
    "embed": "Поисковый индекс Веры",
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


def public_label(value: str | None) -> str:
    if not value or not re.fullmatch(r"[\w./:+-]{1,128}", value):
        return ""
    return "" if re.search(r"[0-9a-fA-F]{24}|\d{12}", value) else value


def _bucket(key: tuple[str, ...], billing: str = "unknown") -> Row:
    day, agent, task, operation, model = key
    return {
        "day": day,
        "billing": billing,
        "agent": agent,
        "task": task,
        "operation": operation,
        "model": model,
        "calls": 0,
        "measured": 0,
        "timed": 0,
        "priced": 0,
        "cached": 0,
        "cache_hits": 0,
        "cache_input": 0,
        "cache_matched": 0,
        "failed": 0,
        "repeats": 0,
        "repeat_tokens": 0,
        "repeat_short": 0,
        "repeat_usd": 0.0,
        "repeat_priced": 0,
        "input": 0,
        "short": 0,  # receipts whose input is only a lower bound
        "output": 0,
        "cache": 0,
        "usd": 0.0,
        "work_ms": 0,
        "held_ms": 0,
        "unknown_ms": 0,
        "latency_ms": 0,
    }


class _Report:
    def __init__(self, offset: timedelta):
        self.offset = offset
        self.label = lru_cache(maxsize=2048)(public_label)
        self.rows: dict[tuple[str, ...], Row] = {}
        self.seen: set[tuple[str, str, str, str, int]] = set()

    def row(self, at: datetime, agent: str, task: str, operation: str, model: str = "",
            billing: str = "unknown") -> Row:
        key = ((at + self.offset).date().isoformat(), agent, task, operation, model)
        group = (*key, billing)
        if group not in self.rows:
            self.rows[group] = _bucket(key, billing)
        return self.rows[group]

    def call(self, c: Any) -> None:
        at, linked, workflow, capability, event_id, tokens_in, tokens_out, provider, latency, success, meter = c
        meta = meter or {}
        read = meta.get("cache")
        counted = meta.get("counted", bool(tokens_in or tokens_out))
        tokens_in, short = whole_input(tokens_in, provider, meta) if counted else (tokens_in, False)
        op = self.label(workflow) or "unknown"
        tool = self.label(meta.get("agent"))
        role = role_for_tool(tool)
        agent = ROLES[role][0] if role else tool or _AGENTS.get(op, "Без агента")
        task = self.label(meta.get("task") or linked)
        billing, billed = billing_evidence(meta, provider)
        row = self.row(at, agent, task, op, self.label(meta.get("served")), billing)
        row["calls"] += 1
        row["failed"] += int(not success)
        if billed is not None:
            row["priced"] += 1
            row["usd"] += billed
        if meta.get("timed", bool(latency)):
            row["latency_ms"] += latency or 0
            row["timed"] += 1
        row["measured"] += int(counted)
        row["input"] += tokens_in
        row["short"] += int(short)
        row["output"] += tokens_out
        if type(read) is int and 0 <= read <= tokens_in:
            row["cached"] += 1
            row["cache"] += read
            row["cache_hits"] += int(read > 0)
            # A CLI run can bundle turns where only some report cache usage.
            # The share is of the whole input: a lower bound would make it too big.
            if op != "office-run" and not short and meta.get("counted") and tokens_in:
                row["cache_input"] += tokens_in
                row["cache_matched"] += read
        # Same item and operation, different receipts. A repeated task alone is not proof.
        item = meta.get("item") or event_id
        if item is not None:
            key = (op, agent, task, capability, item)
            if key in self.seen:
                row["repeats"] += 1
                row["repeat_tokens"] += tokens_in + tokens_out
                row["repeat_short"] += int(short)
                if billed is not None:
                    row["repeat_priced"] += 1
                    row["repeat_usd"] += billed
            self.seen.add(key)

    def work(self, task_id: str, events: list[Any], start: datetime, now: datetime,
             lease_until: datetime | None) -> None:
        for span in build_segments(events, now=now, lease_until=lease_until):
            if not span.holding and span.kind != UNKNOWN:
                continue
            at, stop = max(span.start, start), min(span.end, now)
            agent = self.label(span.session) or self.label(span.agent) or "Без агента"
            while at < stop:
                tomorrow = (at + self.offset).date() + timedelta(days=1)
                end = min(stop, datetime.combine(tomorrow, time.min) - self.offset)
                row = self.row(at, agent, self.label(task_id), "office-work")
                spent = round((end - at).total_seconds() * 1000)
                row["held_ms" if span.holding else "unknown_ms"] += spent
                row["work_ms"] += spent * (span.kind == WORK)
                at = end


async def _work(db: AsyncSession, report: _Report, start: datetime, now: datetime) -> None:
    # Include earlier events on touched tasks so a pause before midnight stays a pause.
    columns = start_marks(Event)
    names = [column.key for column in columns]
    stmt = (
        select(
            Event.task_id,
            Event.agent,
            Event.session,
            Event.kind,
            Event.at,
            Event.data["until_seconds"].label("wait_s"),
            Task.lease_until,
            *columns,
        )
        .join(Task, and_(Task.task_id == Event.task_id, Task.room == Event.room))
        .where(Event.room == office_room(), Task.updated_at >= start, Event.at <= now)
        .order_by(Event.task_id, Event.id)
    )
    stream = await db.stream(stmt.execution_options(yield_per=2000))
    # Keep one task's history. Avoid a mapping and an async iteration step for each journal event.
    group = []
    current = None
    lease = None
    async for batch in stream.partitions(2000):
        for task_id, agent, session, kind, at, wait_s, until, *marks in batch:
            if group and task_id != current:
                report.work(current, group, start, now, lease)
                group = []
            current, lease = task_id, until
            data = {"until_seconds": wait_s} if wait_s is not None else None
            group.append(SimpleNamespace(agent=agent, session=session, kind=kind, at=at, data=data,
                                         **dict(zip(names, marks, strict=True))))
    if group:
        report.work(current, group, start, now, lease)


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
                Call.provider,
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
        stream = await db.stream(stmt.execution_options(yield_per=2000))
        async for batch in stream.partitions(2000):
            for call in batch:
                report.call(call)
        await _work(db, report, start, now)
    return {
        "days": [(start + offset + timedelta(days=i)).date().isoformat() for i in range(days)],
        "as_of": now.isoformat() + "Z",
        "rows": list(report.rows.values()),
    }
