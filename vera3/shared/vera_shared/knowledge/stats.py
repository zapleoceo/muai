"""Счётчики очереди знаний для владельца: сколько поставлено, отсеяно, осталось и насколько отстаём. Только чтение."""
from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import text

from vera_shared.db.engine import get_session
from vera_shared.knowledge.intake_repo import ARCHIVE
from vera_shared.knowledge.journal import count_losses, triggers_on
from vera_shared.timeutil import utc_naive_now

_GROUPS = ("SELECT e.source, q.status, q.route, q.reason, count(*) FROM knowledge_queue q"
           " JOIN knowledge_events e ON e.event_key = q.event_key GROUP BY 1, 2, 3, 4 ORDER BY 1, 2, 3, 4")
_TOTALS = """
SELECT (SELECT count(*) FROM knowledge_events),
       (SELECT count(*) FROM knowledge_events WHERE retracted),
       (SELECT count(*) FROM knowledge_facts),
       (SELECT count(*) FROM knowledge_changes),
       (SELECT min(created_at) FROM knowledge_changes),
       (SELECT min(created_at) FROM knowledge_queue WHERE status = 'pending')"""
# Отозвано в events, а очередь об этом не знает: так видна потеря, которую не посчитал и счётчик.
_MISSED = """
SELECT count(*) FROM knowledge_events k LEFT JOIN events e ON e.id = k.event_row_id
WHERE NOT k.retracted AND k.event_row_id IS NOT NULL AND (e.id IS NULL OR e.triage_status IN ('hidden', 'superseded'))
  AND NOT EXISTS (SELECT 1 FROM knowledge_changes c WHERE c.event_row_id = k.event_row_id)"""
_SIZE = ("SELECT sum(pg_total_relation_size(CAST(name AS regclass))) FROM unnest(ARRAY['knowledge_events',"
         " 'knowledge_queue', 'knowledge_cursors', 'knowledge_changes', 'knowledge_facts']) AS name")
_REMAINING = ("SELECT count(*) FROM events WHERE (received_at, id) >"
              " (CAST(:at AS timestamp), CAST(:id AS bigint))")


@dataclass(frozen=True)
class QueueStats:
    groups: list[tuple[str, str, str, str, int]]
    closed: dict[str, int]
    events: int
    retracted: int
    facts: int
    changes: int
    losses: int
    recovering: bool
    missed: int
    triggers: bool
    size_mb: int
    archive_left: int
    archive_at: datetime | None
    change_lag: timedelta | None
    queue_lag: timedelta | None


async def read_queue_status() -> dict[str, int]:
    """Только итоговые счётчики очереди: без источников, причин и содержимого."""
    async with get_session() as s:
        row = (await s.execute(text("""
            SELECT count(*) AS total,
                   count(*) FILTER (WHERE status = 'pending') AS pending,
                   count(*) FILTER (WHERE status = 'processing') AS processing,
                   count(*) FILTER (WHERE status = 'done') AS done,
                   count(*) FILTER (WHERE status = 'skipped') AS skipped,
                   count(*) FILTER (WHERE status = 'failed') AS failed
            FROM knowledge_queue
        """))).mappings().one()
    return dict(row)


async def read_stats() -> QueueStats:
    """Без текста, имён и аккаунтов: закрытые источники сложены по виду."""
    now = utc_naive_now()
    async with get_session() as s:
        await s.execute(text("SET TRANSACTION READ ONLY"))
        groups = [tuple(row) for row in await s.execute(text(_GROUPS))]
        events, retracted, facts, changes, changed_at, queued_at = (await s.execute(text(_TOTALS))).one()
        cursor = (await s.execute(text(
            "SELECT received_at, event_id, CAST(closed AS text), updated_at, loss_xid, losses"
            " FROM knowledge_cursors WHERE name = :name"), {"name": ARCHIVE})).first()
        losses, size = await count_losses(s), await s.scalar(text(_SIZE))
        missed, triggers = await s.scalar(text(_MISSED)), await triggers_on(s)
        left = await s.scalar(text(_REMAINING), {
            "at": cursor[0] if cursor and cursor[0] else datetime(1970, 1, 1), "id": cursor[1] if cursor else 0})
    closed: Counter[str] = Counter()
    for source, _, count in json.loads(cursor[2]) if cursor else []:
        closed[source] += count
    return QueueStats(groups, dict(closed), events, retracted, facts, changes, losses,
                      losses != (cursor[5] if cursor else 0) or bool(cursor and cursor[4]),
                      missed or 0, triggers,
                      int(size or 0) // 2**20, left or 0, cursor[3] if cursor else None,
                      now - changed_at if changed_at else None,
                      now - queued_at if queued_at else None)


def _lag(value: timedelta | None) -> str:
    return "нет" if value is None else f"{int(value.total_seconds() // 60)} мин"


def format_stats(stats: QueueStats) -> str:
    total: Counter[str] = Counter()
    for _, status, _, _, count in stats.groups:
        total[status] += count
    lines = [
        f"событий учтено: {stats.events}, из них отозвано: {stats.retracted}, версий фактов: {stats.facts}",
        "строк очереди: " + (", ".join(f"{k} {n}" for k, n in sorted(total.items())) or "0"),
        f"архив: осталось {stats.archive_left}, последний проход с записью: "
        + (f"{stats.archive_at:%Y-%m-%d %H:%M} UTC" if stats.archive_at else "не было"),
        f"журнал изменений: ждёт {stats.changes}, самой старой записи {_lag(stats.change_lag)}",
        f"потеряно записей журнала: {stats.losses}" + (", архив ещё не перечитан" if stats.recovering else ""),
        f"отозвано, но не замечено: {stats.missed}, триггеры: " + ("включены" if stats.triggers else "НЕ РАБОТАЮТ"),
        f"таблицы на диске: {stats.size_mb} МБ",
        f"самая старая строка очереди ждёт: {_lag(stats.queue_lag)}",
        "источник / статус / путь / причина / строк:",
        *(f"  {' / '.join(row[:4])} / {row[4]}" for row in stats.groups),
        "пропущено, источник закрыт или неизвестен:",
        *(f"  {source} / {count}" for source, count in sorted(stats.closed.items())),
    ]
    return "\n".join(lines)
