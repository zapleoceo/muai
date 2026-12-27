"""SQL очереди знаний: замок, курсор, журнал изменений, чтение событий и запись плана. PostgreSQL, миграция 129.

Все функции работают в сессии вызывающего: строки очереди, состояние событий, курсор и
разобранный журнал фиксируются одной транзакцией.
"""
from __future__ import annotations

import json
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import and_, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models import EventRow
from vera_shared.knowledge.events_view import READY_STATUSES, EventHead, EventView, event_key
from vera_shared.knowledge.planner import Pair, Plan, Tracked
from vera_shared.knowledge.queue import Cursor, EventState, queue_key

INTAKE_LOCK_KEY = 7_340_129
ARCHIVE = "archive"
_START = datetime(1970, 1, 1)
# Explicit durable proof that the first revision was intentionally never queued.
# A zero watermark without a queue row may be a skipped row removed by retention.
# Real processed mutation numbers are positive; 0 means not processed.
_PREFILTERED_INITIAL = -1


@dataclass
class ArchiveState:
    cursor: Cursor = field(default_factory=Cursor)
    closed: Counter[Pair] = field(default_factory=Counter)
    updated_at: datetime | None = None
    #: Сколько потерь журнала уже замечено и номер транзакции, после которой их можно перечитать.
    losses: int = 0
    loss_xid: int | None = None
    #: До какого номера журнал разобран: от него триггер отсчитывает предел.
    floor: int = 0

    def restart(self) -> None:
        """Архив сначала: повторы ничего не пишут."""
        self.cursor, self.closed = Cursor(), Counter()


async def try_lock(s: AsyncSession) -> bool:
    """Замок до конца транзакции: падение процесса его снимает. Здесь же потолок времени запросов прохода."""
    await s.execute(text("SELECT set_config('statement_timeout', '15s', true),"
                         " set_config('lock_timeout', '2s', true)"))
    return bool(await s.scalar(text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": INTAKE_LOCK_KEY}))


async def load_archive(s: AsyncSession) -> ArchiveState:
    row = (await s.execute(text(
        "SELECT received_at, event_id, CAST(closed AS text), updated_at, losses, loss_xid, journal_floor"
        " FROM knowledge_cursors WHERE name = :name"), {"name": ARCHIVE})).first()
    if row is None:
        return ArchiveState()
    closed = Counter({(source, account): count for source, account, count in json.loads(row[2])})
    return ArchiveState(Cursor(row[0], row[1]), closed, row[3], row[4], row[5], row[6])


async def save_archive(s: AsyncSession, state: ArchiveState, now: datetime) -> None:
    closed = [[source, account, count] for (source, account), count in sorted(state.closed.items())]
    await s.execute(text(
        "INSERT INTO knowledge_cursors (name, received_at, event_id, closed, updated_at, losses, loss_xid,"
        " journal_floor)"
        " VALUES (:name, :at, :event, CAST(:closed AS jsonb), :now, :losses, :xid, :floor)"
        " ON CONFLICT (name) DO UPDATE SET received_at = EXCLUDED.received_at, event_id = EXCLUDED.event_id,"
        " closed = EXCLUDED.closed, updated_at = EXCLUDED.updated_at, losses = EXCLUDED.losses,"
        " loss_xid = EXCLUDED.loss_xid, journal_floor = EXCLUDED.journal_floor"),
        {"name": ARCHIVE, "at": state.cursor.received_at, "event": state.cursor.event_id,
         "closed": json.dumps(closed), "now": now, "losses": state.losses, "xid": state.loss_xid, "floor": state.floor})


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


async def load_views(s: AsyncSession, row_ids: Iterable[int],
                     is_open: Callable[[str, str], bool]) -> list[EventHead]:
    """Сначала источник и статус. Текст, метаданные и разбор — вторым запросом и только у открытых и готовых.

    Между запросами событие могли перенести в закрытый источник, поэтому второй сверяет источник, аккаунт и доску."""
    e, board = EventRow, EventRow.metadata_["board_id"].as_string()
    head = (e.id, e.source, e.account, e.source_event_id, e.triage_status, board)
    heads = [EventHead(*row) for row in await s.execute(select(*head).where(e.id.in_(list(row_ids))))]
    ready: dict[tuple[str, str | None, str | None], list[int]] = {}
    for h in heads:
        if h.status in READY_STATUSES and is_open(h.source, h.scope):
            ready.setdefault((h.source, h.account, h.board), []).append(h.row_id)
    if not ready:
        return list(heads)
    rows = await s.execute(select(
        *head, e.occurred_at, e.content_text, e.transcript_text, e.importance, e.metadata_, e.triage_metadata
    ).where(e.triage_status.in_(sorted(READY_STATUSES)), or_(*(
        and_(e.id.in_(ids), e.source == source, e.account.is_not_distinct_from(account),
             board.is_not_distinct_from(on_board)) for (source, account, on_board), ids in ready.items()))))
    full = {r[0]: EventView(
        *r[:6], occurred_at=r[6], text=r[7] or "", transcript=r[8], importance=r[9],
        metadata=r[10] if isinstance(r[10], dict) else {}, triage=r[11] if isinstance(r[11], dict) else {})
        for r in rows}
    return [full.get(h.row_id, h) for h in heads]


async def load_tracked(s: AsyncSession, row_ids: Iterable[int], views: Iterable[EventHead]) -> list[Tracked]:
    """Состояния и по строке events, и по ключу: у переименованного события они разные."""
    keys = [event_key(v.source, v.account, v.event_id) for v in views]
    rows = await s.execute(text(
        "SELECT e.source, e.account, e.event_id, e.event_row_id, e.revision, e.seq, e.retracted,"
        " (e.seq = 1 AND e.processed_seq = :prefiltered AND NOT e.retracted AND NOT EXISTS ("
        " SELECT 1 FROM knowledge_queue q WHERE q.event_key = e.event_key AND q.seq = e.seq))"
        " FROM knowledge_events e WHERE e.event_row_id = ANY(CAST(:rows AS bigint[]))"
        " OR e.event_key = ANY(CAST(:keys AS varchar[]))"),
        {"rows": list(row_ids), "keys": keys, "prefiltered": _PREFILTERED_INITIAL})
    return [Tracked(r[0], r[1], r[2], r[3], EventState(r[4], r[5], r[6]), bool(r[7])) for r in rows]


async def write_plan(s: AsyncSession, plan: Plan, now: datetime) -> None:
    """Отмечаем только первичный предфильтр; реальные номера обработанных мутаций не меняем."""
    if plan.tracked:
        await s.execute(text(
            "INSERT INTO knowledge_events (event_key, source, account, event_id, event_row_id, revision, seq,"
            " retracted, processed_seq, updated_at) VALUES (:key, :source, :account, :event, :row, :revision, :seq,"
            " :retracted, :processed, :now) ON CONFLICT (event_key) DO UPDATE SET event_row_id = EXCLUDED.event_row_id,"
            " revision = EXCLUDED.revision, seq = EXCLUDED.seq, retracted = EXCLUDED.retracted,"
            " processed_seq = CASE WHEN knowledge_events.processed_seq = :prefiltered"
            " THEN EXCLUDED.processed_seq ELSE knowledge_events.processed_seq END,"
            " updated_at = EXCLUDED.updated_at"),
            [{"key": key, "source": t.source, "account": t.account, "event": t.event_id, "row": t.row_id,
              "revision": t.state.revision, "seq": t.state.seq, "retracted": t.state.retracted, "now": now,
              "processed": _PREFILTERED_INITIAL if t.unqueued_initial else 0,
              "prefiltered": _PREFILTERED_INITIAL}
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
