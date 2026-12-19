"""Журнал прогонов Финансиста (миграция 108): дневной разбор и ночной пересчёт оставляют запись итога."""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Column,
    DateTime,
    Integer,
    MetaData,
    String,
    Table,
    insert,
    select,
)
from vera_shared.db.engine import get_session
from vera_shared.db.models import JsonType

from dashboard.console.financier.deps import Unavailable, has_table

log = logging.getLogger(__name__)

metadata = MetaData()
runs_table = Table(
    "financier_runs", metadata,
    Column("id", BigInteger().with_variant(Integer(), "sqlite"), primary_key=True, autoincrement=True),
    Column("kind", String(16), nullable=False),
    Column("started_at", DateTime, nullable=False),
    Column("finished_at", DateTime, nullable=False),
    Column("status", String(16), nullable=False),
    Column("summary", JsonType, nullable=False),
    Column("model", String(120)),
    Column("error_kind", String(64)),
)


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


async def recent(kind: str | None = None, limit: int = 10) -> list[dict[str, Any]] | Unavailable:
    if not await has_table("financier_runs"):
        return Unavailable("F8", "миграция 108 не накатана")
    query = select(runs_table).order_by(runs_table.c.finished_at.desc(), runs_table.c.id.desc()).limit(limit)
    if kind:
        query = query.where(runs_table.c.kind == kind)
    async with get_session() as s:
        return [dict(r) for r in (await s.execute(query)).mappings()]


async def daily_cursor() -> int:
    """Последняя разобранная операция: курсор из итога прошлого дневного разбора."""
    last = await recent("daily", 20)
    if isinstance(last, Unavailable):
        return 0
    return next((int(r["summary"]["cursor"]) for r in last if (r["summary"] or {}).get("cursor")), 0)
