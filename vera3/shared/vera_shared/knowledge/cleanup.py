"""Уборка очереди знаний: отсеянные и готовые строки живут по сроку (docs/knowledge-wiki.md).

`knowledge_events` не трогается: по нему отсекаются повторы, поэтому убранная строка не вернётся.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.knowledge.intake_repo import try_lock
from vera_shared.timeutil import utc_naive_now

SKIPPED_KEPT = timedelta(days=14)
DONE_KEPT = timedelta(days=30)
#: Индекса по сроку нет, поиск читает всю таблицу: когда убирать нечего, хватает раза в час.
CHECK_EVERY = timedelta(hours=1)
_CURSOR = "cleanup"

# ARRAY(...) вычисляется один раз, поэтому порция не больше LIMIT. Занятые строки ждут.
_DELETE = """
DELETE FROM knowledge_queue WHERE queue_key = ANY(ARRAY(
    SELECT queue_key FROM knowledge_queue
    WHERE (status = 'skipped' AND updated_at < :skipped) OR (status = 'done' AND updated_at < :done)
    LIMIT :n FOR UPDATE SKIP LOCKED))
RETURNING 1"""


async def _checked_at(s: AsyncSession) -> datetime | None:
    found: datetime | None = await s.scalar(
        text("SELECT updated_at FROM knowledge_cursors WHERE name = :name"), {"name": _CURSOR})
    return found


async def drop_expired(limit: int) -> int:
    """→ сколько строк убрано. Своя транзакция: сбой уборки наполнение не откатывает."""
    async with get_session() as s:
        if not await try_lock(s):
            return 0
        now, checked = utc_naive_now(), await _checked_at(s)
        if checked and now - checked < CHECK_EVERY:
            return 0
        rows = await s.execute(text(_DELETE), {
            "skipped": now - SKIPPED_KEPT, "done": now - DONE_KEPT, "n": limit})
        dropped = len(rows.all())
        if dropped < limit:
            await s.execute(text(
                "INSERT INTO knowledge_cursors (name, updated_at) VALUES (:name, :now)"
                " ON CONFLICT (name) DO UPDATE SET updated_at = EXCLUDED.updated_at"),
                {"name": _CURSOR, "now": now})
    return dropped
