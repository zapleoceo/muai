"""SQL прохода по истории: запуски, выбор событий и отметка «разобрано». Миграция 150."""
from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.knowledge.queue import Change, Mutation, SourceRef

_RUN = ("SELECT id, rule, asked, from_id, next_id, CAST(counts AS text), started_at, finished_at"
        " FROM knowledge_fact_runs WHERE undone_at IS NULL")
# Автора события пишет `links_loop`: выше его курсора тема была бы неверной.
_TOP = "SELECT COALESCE((SELECT event_id FROM link_cursor WHERE name = 'forward'), 0)"
_NEXT = """
SELECT event_key, source, account, event_id, revision, seq, event_row_id FROM knowledge_events
WHERE event_row_id <= :below AND NOT retracted AND (facts_rule IS DISTINCT FROM :rule OR facts_seq IS DISTINCT FROM seq)
ORDER BY event_row_id DESC LIMIT :n FOR UPDATE SKIP LOCKED"""


@dataclass(frozen=True)
class Run:
    """Запуск прохода. `next_id` — курсор: следующее событие ищут отсюда и старше, 0 — история кончилась."""
    id: int
    rule: str
    asked: int
    from_id: int
    next_id: int
    counts: Counter[str] = field(default_factory=Counter)
    started_at: datetime | None = None
    finished_at: datetime | None = None


@dataclass(frozen=True)
class Target:
    """Событие, до которого дошёл проход, и его учтённая мутация."""
    key: str
    mutation: Mutation
    row_id: int


def _run(row: Any) -> Run:
    return Run(*row[:5], Counter(json.loads(row[5])), row[6], row[7])


async def last_run(s: AsyncSession) -> Run | None:
    row = (await s.execute(text(_RUN + " ORDER BY id DESC LIMIT 1"))).first()
    return _run(row) if row else None


async def lock_run(s: AsyncSession, run_id: int) -> Run | None:
    """None — такого запуска нет или его уже отменили."""
    row = (await s.execute(text(_RUN + " AND id = :id FOR UPDATE"), {"id": run_id})).first()
    return _run(row) if row else None


async def top_event(s: AsyncSession) -> int:
    return int(await s.scalar(text(_TOP)) or 0)


async def insert_run(s: AsyncSession, rule: str, asked: int, from_id: int, now: datetime) -> Run:
    run_id = await s.scalar(text(
        "INSERT INTO knowledge_fact_runs (rule, asked, from_id, next_id, started_at)"
        " VALUES (:rule, :asked, :start, :start, :now) RETURNING id"),
        {"rule": rule, "asked": asked, "start": from_id, "now": now})
    return Run(int(run_id or 0), rule, asked, from_id, from_id, started_at=now)


async def save_progress(s: AsyncSession, run_id: int, next_id: int, counts: Counter[str],
                        finished_at: datetime | None) -> None:
    await s.execute(text(
        "UPDATE knowledge_fact_runs SET next_id = :next, counts = CAST(:counts AS jsonb), finished_at = :at"
        " WHERE id = :id"), {"id": run_id, "next": next_id, "counts": json.dumps(counts), "at": finished_at})


async def next_targets(s: AsyncSession, rule: str, below: int, limit: int) -> list[Target]:
    """От новых к старым. Разобранное этим же правилом на этой же мутации пропускается."""
    rows = await s.execute(text(_NEXT), {"below": below, "rule": rule, "n": limit})
    return [Target(r[0], Mutation(SourceRef(r[1], r[2], r[3], r[4]), Change.NEW, r[5]), r[6]) for r in rows]


async def mark_examined(s: AsyncSession, targets: Iterable[Target], rule: str, run_id: int) -> None:
    rows = [{"key": t.key, "seq": t.mutation.seq, "rule": rule, "run": run_id} for t in targets]
    if rows:
        await s.execute(text("UPDATE knowledge_events SET facts_rule = :rule, facts_seq = :seq, facts_run = :run"
                             " WHERE event_key = :key"), rows)


async def forget_events(s: AsyncSession, keys: Iterable[str]) -> None:
    """Событие снова ждёт прохода."""
    await s.execute(text("UPDATE knowledge_events SET facts_rule = NULL, facts_seq = NULL, facts_run = NULL"
                         " WHERE event_key = ANY(CAST(:keys AS varchar[]))"), {"keys": sorted(set(keys))})


async def close_undone(s: AsyncSession, run_id: int, now: datetime) -> int:
    """Снимает отметки запуска. → сколько событий снова ждут прохода."""
    freed = await s.execute(text(
        "UPDATE knowledge_events SET facts_rule = NULL, facts_seq = NULL, facts_run = NULL"
        " WHERE facts_run = :id RETURNING event_key"), {"id": run_id})
    await s.execute(text("UPDATE knowledge_fact_runs SET undone_at = :now WHERE id = :id"),
                    {"id": run_id, "now": now})
    return len(freed.all())
