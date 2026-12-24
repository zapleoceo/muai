"""Журнал прогонов Финансиста (миграция 108): дневной разбор и ночной пересчёт оставляют запись итога."""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from sqlalchemy import insert, select
from vera_shared.db.engine import get_session
from vera_shared.db.models import UsageLogRow
from vera_shared.llm.agent_registry import CATALOG

from dashboard.console.financier.deps import Unavailable, has_table
from dashboard.console.financier.tables import runs_table

log = logging.getLogger(__name__)


async def record(kind: str, started_at: datetime, finished_at: datetime, status: str,
                 summary: dict[str, Any], model: str | None = None,
                 error_kind: str | None = None) -> int | Unavailable:
    if not await has_table("financier_runs"):
        log.info("financier %s run %s: журнала 108 ещё нет", kind, status)
        return Unavailable("F8", "миграция 108 не накатана")
    async with get_session() as s:
        result = await s.execute(insert(runs_table).values(
            kind=kind, started_at=started_at, finished_at=finished_at, status=status, summary=summary,
            model=model, error_kind=error_kind).returning(runs_table.c.id))
        ident = int(result.scalar_one())
        await s.commit()
    return ident


async def recent(kind: str | None = None, limit: int = 10, *,
                 with_summary: bool = False) -> list[dict[str, Any]] | Unavailable:
    if not await has_table("financier_runs"):
        return Unavailable("F8", "миграция 108 не накатана")
    query = select(runs_table).order_by(runs_table.c.finished_at.desc(), runs_table.c.id.desc()).limit(limit)
    if kind:
        query = query.where(runs_table.c.kind == kind)
    if with_summary:
        query = query.where(runs_table.c.status.in_(("ok", "partial")))
    async with get_session() as s:
        return [dict(r) for r in (await s.execute(query)).mappings()]


async def engine_model() -> str | None:
    """Последняя модель, ответившая роли движка: журнал проходов её не видит, она есть в учёте вызовов."""
    async with get_session() as s:
        return await s.scalar(select(UsageLogRow.model).where(
            UsageLogRow.workflow == CATALOG["finance"][1], UsageLogRow.model != "").order_by(UsageLogRow.id.desc()).limit(1))


async def last_value(kind: str, key: str) -> int:
    """Курсор из итога последнего прогона, где он есть (прогон с ошибкой курсора не несёт)."""
    last = await recent(kind, 20)
    if isinstance(last, Unavailable):
        return 0
    return next((int(r["summary"][key]) for r in last if (r["summary"] or {}).get(key)), 0)
