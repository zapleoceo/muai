"""Статистика источников агентов (миграция 104, H2): подсказка helps_with в каталоге хаба.

Счёт свой у каждого агента: `helps_with(agent)` читает только строки этого агента.
`report_useful` идемпотентен: повтор отчёта того же прогона ничего не прибавляет и
первую отметку прогона не перезаписывает.
"""
from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_hub import HubSourceReportRow, HubSourceStatRow
from vera_shared.timeutil import utc_naive_now

HELPS_LIMIT = 3
_STAT = HubSourceStatRow.__table__


def _insert(session: AsyncSession, table: Any) -> Any:
    dialect = postgresql if session.bind.dialect.name == "postgresql" else sqlite
    return dialect.insert(table)


async def record_source_call(agent: str, connector: str, purpose: str, ms: int) -> None:
    """Вызов через hub_call с целью: +1 вызов и скользящее среднее длительности."""
    now = utc_naive_now()
    async with get_session() as session:
        stmt = _insert(session, _STAT).values(agent=agent, purpose=purpose, connector=connector,
                                              calls=1, useful=0, avg_ms=ms, updated_at=now)
        stmt = stmt.on_conflict_do_update(
            index_elements=["agent", "purpose", "connector"],
            set_={"calls": _STAT.c.calls + 1,
                  "avg_ms": (_STAT.c.avg_ms * _STAT.c.calls + ms) / (_STAT.c.calls + 1),
                  "updated_at": now})
        await session.execute(stmt)
        await session.commit()


async def report_useful(agent: str, run_id: str,
                        items: Iterable[tuple[str, str, bool]]) -> int:
    """Отметки прогона (коннектор, цель, пригодился). Возвращает число новых отметок."""
    now = utc_naive_now()
    added = 0
    async with get_session() as session:
        for connector, purpose, useful in items:
            stmt = _insert(session, HubSourceReportRow.__table__).values(
                agent=agent, run_id=run_id, connector=connector, purpose=purpose,
                useful=useful, created_at=now).on_conflict_do_nothing()
            if (await session.execute(stmt)).rowcount != 1:
                continue
            added += 1
            if not useful:
                continue
            bump = _insert(session, _STAT).values(
                agent=agent, purpose=purpose, connector=connector, calls=0, useful=1, avg_ms=0,
                last_useful_at=now, updated_at=now)
            await session.execute(bump.on_conflict_do_update(
                index_elements=["agent", "purpose", "connector"],
                set_={"useful": _STAT.c.useful + 1, "last_useful_at": now, "updated_at": now}))
        await session.commit()
    return added


async def helps_with(agent: str, limit: int = HELPS_LIMIT) -> dict[str, list[str]]:
    """Коннектор → цели, для которых он чаще всего пригождался этому агенту."""
    async with get_session() as session:
        rows = (await session.execute(
            select(HubSourceStatRow.connector, HubSourceStatRow.purpose)
            .where(HubSourceStatRow.agent == agent, HubSourceStatRow.useful > 0)
            .order_by(HubSourceStatRow.connector, HubSourceStatRow.useful.desc(),
                      HubSourceStatRow.purpose))).all()
    out: dict[str, list[str]] = {}
    for connector, purpose in rows:
        bucket = out.setdefault(connector, [])
        if len(bucket) < limit:
            bucket.append(purpose)
    return out
