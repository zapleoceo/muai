"""Карточка Финансиста для экрана «Агенты» (A3): жив, модель, очередь, последний ночной пересчёт, ошибки.

Только чтение. Прогонов ещё не было — `alive=None`: это «нет данных», а не «не жив».
Журнал прогонов не читается — `available=False`, остальное видно, ошибка в журнале службы.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from typing import Any

from pydantic import BaseModel
from sqlalchemy.exc import SQLAlchemyError

from dashboard.console.finance import bybit_setup, review_queue
from dashboard.console.financier import (
    backlog_state,
    deps_io,
    flag,
    runs,
    suggestions,
)
from dashboard.console.financier.service import DAILY_EVERY_S

log = logging.getLogger(__name__)
ALIVE_WITHIN = timedelta(seconds=3 * DAILY_EVERY_S)
ERRORS = 5


class FinancierError(BaseModel):
    at: datetime
    kind: str
    error_kind: str | None = None


class FinancierCard(BaseModel):
    enabled: bool
    available: bool = True
    alive: bool | None = None
    model: str | None = None
    queue: int = 0
    inbox_count: int = 0
    pair_groups: int = 0
    pair_review: list[dict[str, Any]] = []
    open_suggestions: int = 0
    last_daily_at: datetime | None = None
    last_nightly_at: datetime | None = None
    nightly: dict[str, Any] = {}
    errors: list[FinancierError] = []
    backlog: dict[str, Any] = {}


async def _review() -> dict[str, Any]:
    async with bybit_setup.active(optional=True):
        return await review_queue.latest()


async def financier_card(now: datetime) -> FinancierCard:
    # Чтения не зависят друг от друга: по очереди карточка ждала каждый обмен с базой отдельно.
    review, inbox_count, open_suggestions, backlog = await asyncio.gather(
        _review(), deps_io.inbox_count(), suggestions.count(), backlog_state.state())
    groups = [row["pair_review"] for row in review["items"] if row["open"] and row.get("pair_review")]
    card = FinancierCard(enabled=flag.enabled(), queue=review["count"], inbox_count=inbox_count,
                         pair_groups=len(groups), pair_review=groups,
                         open_suggestions=open_suggestions, backlog=backlog)
    try:
        found, nightly_runs = await asyncio.gather(runs.recent(limit=50), runs.recent("nightly", 1, with_summary=True))
    except SQLAlchemyError:
        log.exception("журнал прогонов Финансиста не прочитан")
        card.available = False
        return card
    if not found:
        return card
    last = found[0]
    card.alive = now - last["finished_at"] <= ALIVE_WITHIN
    card.model = next((r["model"] for r in found if r["model"]), None)
    card.model = await runs.engine_model() or card.model
    daily = next((r for r in found if r["kind"] == "daily" and r["status"] != "error"), None)
    nightly = nightly_runs[0] if nightly_runs else None
    card.last_daily_at = daily["finished_at"] if daily else None
    if nightly:
        card.last_nightly_at = nightly["finished_at"]
        s = nightly["summary"] or {}
        card.nightly = {k: s.get(k) for k in ("suggested", "created", "unknown", "rebuilt", "text", "forecast_30d", "insights")}
    card.errors = [FinancierError(at=r["finished_at"], kind=r["kind"], error_kind=r["error_kind"])
                   for r in found if r["status"] == "error"][:ERRORS]
    return card
