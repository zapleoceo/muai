"""Карточка Финансиста для экрана «Агенты» (A3): жив, модель, очередь, последний ночной пересчёт, ошибки.

Только чтение. Нет журнала 108 — `available=False` и `alive=None`: это «нет данных», а не «не жив».
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from pydantic import BaseModel

from dashboard.console.financier import (
    backlog_queue,
    deps,
    deps_io,
    deps_plan,
    flag,
    runs,
    suggestions,
)
from dashboard.console.financier.deps import Unavailable
from dashboard.console.financier.service import DAILY_EVERY_S

ALIVE_WITHIN = timedelta(seconds=3 * DAILY_EVERY_S)
ERRORS = 5


class FinancierError(BaseModel):
    at: datetime
    kind: str
    error_kind: str | None = None


class FinancierCard(BaseModel):
    enabled: bool
    available: bool
    alive: bool | None = None
    model: str | None = None
    queue: int = 0
    open_suggestions: int = 0
    last_daily_at: datetime | None = None
    last_nightly_at: datetime | None = None
    nightly: dict[str, Any] = {}
    errors: list[FinancierError] = []
    dependencies: dict[str, bool] = {}
    backlog: dict[str, Any] = {}


async def dependencies() -> dict[str, bool]:
    return {
        "V2": await deps.has_table("event_money"),
        "F7": not isinstance(await deps_plan.obligations(set()), Unavailable),
        "F5": deps.module("vera_shared.finance.explain_rules") is not None,
        "D3": deps.module("vera_shared.finance.receipts") is not None,
        "H2": deps.prompt_runtime() is not None,
        "F8": await deps.has_table("financier_runs"),
    }


async def financier_card(now: datetime) -> FinancierCard:
    found = await runs.recent(limit=50)
    card = FinancierCard(enabled=flag.enabled(), available=not isinstance(found, Unavailable),
                         queue=await deps_io.inbox_count(), open_suggestions=await suggestions.count(),
                         dependencies=await dependencies(), backlog=await backlog_queue.state())
    if isinstance(found, Unavailable) or not found:
        return card
    last = found[0]
    card.alive = now - last["finished_at"] <= ALIVE_WITHIN
    card.model = next((r["model"] for r in found if r["model"]), None)
    if flag.engine_on():
        card.model = await runs.engine_model() or card.model
    daily = next((r for r in found if r["kind"] == "daily" and r["status"] != "error"), None)
    nightly_runs = await runs.recent("nightly", 1, with_summary=True)
    nightly = nightly_runs[0] if isinstance(nightly_runs, list) and nightly_runs else None
    card.last_daily_at = daily["finished_at"] if daily else None
    if nightly:
        card.last_nightly_at = nightly["finished_at"]
        s = nightly["summary"] or {}
        card.nightly = {k: s.get(k) for k in ("suggested", "created", "unknown", "rebuilt", "text", "missing",
                                             "forecast_30d")}
    card.errors = [FinancierError(at=r["finished_at"], kind=r["kind"], error_kind=r["error_kind"])
                   for r in found if r["status"] == "error"][:ERRORS]
    return card
