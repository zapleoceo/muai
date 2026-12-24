"""SQL очереди знаний: замок, курсор, журнал изменений, чтение событий и запись плана. PostgreSQL, миграция 129.

Все функции работают в сессии вызывающего: строки очереди, состояние событий, курсор и
разобранный журнал фиксируются одной транзакцией.
"""
from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models import EventRow
from vera_shared.knowledge.events_view import EventView, event_key
from vera_shared.knowledge.planner import Pair, Plan, Tracked
from vera_shared.knowledge.queue import Cursor, EventState, queue_key

INTAKE_LOCK_KEY = 7_340_129
ARCHIVE = "archive"
_START = datetime(1970, 1, 1)


@dataclass
class ArchiveState:
    cursor: Cursor = field(default_factory=Cursor)
    closed: Counter[Pair] = field(default_factory=Counter)
    updated_at: datetime | None = None


async def try_lock(s: AsyncSession) -> bool:
    """Замок до конца транзакции: падение процесса его снимает. Здесь же потолок времени запросов прохода."""
    await s.execute(text("SELECT set_config('statement_timeout', '15s', true),"
                         " set_config('lock_timeout', '2s', true)"))
    return bool(await s.scalar(text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": INTAKE_LOCK_KEY}))


async def load_archive(s: AsyncSession) -> ArchiveState:
    row = (await s.execute(text(
        "SELECT received_at, event_id, CAST(closed AS text), updated_at FROM knowledge_cursors"
        " WHERE name = :name"), {"name": ARCHIVE})).first()
    if row is None:
        return ArchiveState()
    closed = Counter({(source, account): count for source, account, count in json.loads(row[2])})
    return ArchiveState(Cursor(row[0], row[1]), closed, row[3])


async def save_archive(s: AsyncSession, state: ArchiveState, now: datetime) -> None:
    closed = [[source, account, count] for (source, account), count in sorted(state.closed.items())]
    await s.execute(text(
        "INSERT INTO knowledge_cursors (name, received_at, event_id, closed, updated_at)"
        " VALUES (:name, :at, :event, CAST(:closed AS jsonb), :now)"
        " ON CONFLICT (name) DO UPDATE SET received_at = EXCLUDED.received_at, event_id = EXCLUDED.event_id,"
        " closed = EXCLUDED.closed, updated_at = EXCLUDED.updated_at"),
        {"name": ARCHIVE, "at": state.cursor.received_at, "event": state.cursor.event_id,
         "closed": json.dumps(closed), "now": now})


async def next_changes(s: AsyncSession, limit: int) -> list[tuple[int, int]]:
    """(номер записи, events.id). Незакоммиченные чужие записи не видны и останутся до следующего прохода."""
    rows = await s.execute(text(
        "SELECT id, event_row_id FROM knowledge_changes ORDER BY id LIMIT :n"), {"n": limit})
    return [(row[0], row[1]) for row in rows]


async def drop_changes(s: AsyncSession, change_ids: list[int]) -> None:
    if change_ids:
        await s.execute(text("DELETE FROM knowledge_changes WHERE id = ANY(CAST(:ids AS bigint[]))"),
                        {"ids": change_ids})


async def next_archive(s: AsyncSession, cursor: Cursor, limit: int) -> list[tuple[datetime, int]]:
    rows = await s.execute(text(
        "SELECT received_at, id FROM events"
        " WHERE (received_at, id) > (CAST(:at AS timestamp), CAST(:id AS bigint))"
        " ORDER BY received_at, id LIMIT :n"),
        {"at": cursor.received_at or _START, "id": cursor.event_id, "n": limit})
    return [(row[0], row[1]) for row in rows]


async def load_views(s: AsyncSession, row_ids: Iterable[int]) -> list[EventView]:
    e = EventRow
    rows = await s.execute(select(
        e.id, e.source, e.account, e.source_event_id, e.triage_status, e.occurred_at, e.content_text,
        e.transcript_text, e.importance, e.metadata_, e.triage_metadata).where(e.id.in_(list(row_ids))))
    return [EventView(r[0], r[1], r[2], r[3], r[4], r[5], r[6] or "", r[7], r[8],
                      r[9] if isinstance(r[9], dict) else {}, r[10] if isinstance(r[10], dict) else {})
            for r in rows]


async def load_tracked(s: AsyncSession, row_ids: Iterable[int], views: Iterable[EventView]) -> list[Tracked]:
    """Состояния и по строке events, и по ключу: у переименованного события они разные."""
    keys = [event_key(v.source, v.account, v.event_id) for v in views]
    rows = await s.execute(text(
        "SELECT source, account, event_id, event_row_id, revision, seq, retracted FROM knowledge_events"
        " WHERE event_row_id = ANY(CAST(:rows AS bigint[])) OR event_key = ANY(CAST(:keys AS varchar[]))"),
        {"rows": list(row_ids), "keys": keys})
    return [Tracked(r[0], r[1], r[2], r[3], EventState(r[4], r[5], r[6])) for r in rows]


async def write_plan(s: AsyncSession, plan: Plan, now: datetime) -> None:
    """`processed_seq` здесь не трогается: его ведёт обработка."""
    if plan.tracked:
        await s.execute(text(
            "INSERT INTO knowledge_events (event_key, source, account, event_id, event_row_id, revision, seq,"
            " retracted, updated_at) VALUES (:key, :source, :account, :event, :row, :revision, :seq,"
            " :retracted, :now) ON CONFLICT (event_key) DO UPDATE SET event_row_id = EXCLUDED.event_row_id,"
            " revision = EXCLUDED.revision, seq = EXCLUDED.seq, retracted = EXCLUDED.retracted,"
            " updated_at = EXCLUDED.updated_at"),
            [{"key": key, "source": t.source, "account": t.account, "event": t.event_id, "row": t.row_id,
              "revision": t.state.revision, "seq": t.state.seq, "retracted": t.state.retracted, "now": now}
             for key, t in plan.tracked.items()])
    if plan.items:
        await s.execute(text(
            "INSERT INTO knowledge_queue (queue_key, event_key, seq, revision, change, route, reason, priority,"
            " status, created_at, updated_at) VALUES (:key, :event, :seq, :revision, :change, :route, :reason,"
            " :priority, :status, :now, :now)"),
            [{"key": queue_key(i.mutation), "event": i.event_key, "seq": i.mutation.seq,
              "revision": i.mutation.ref.revision, "change": i.mutation.change, "route": i.route,
              "reason": i.reason, "priority": i.priority, "status": i.status, "now": now}
             for i in plan.items])
