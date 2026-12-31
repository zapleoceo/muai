"""Раз в сутки сохраняет оценки по всей истории: регулярные доходы и расходы, средние траты по категориям."""
from __future__ import annotations

import logging
import time
from datetime import date, datetime

from vera_shared import flags

from dashboard.console.finance import (
    balance_forecast,
    bybit_setup,
    calendar_expected,
    calendar_links,
    estimates_store,
    irregular,
    ledger,
    overview,
)
from dashboard.console.studio_team import state as st

log = logging.getLogger("dashboard.finance_estimates")
FLAG = "VERA_FINANCE_CALENDAR_NIGHTLY"
FROM_HOUR = 2
MONTHS = 4  # в квартальном ряду следующий срок не дальше
FIELDS = ("title", "category", "account_id", "account", "currency", "direction", "amount", "min", "max", "confidence")
_next_check = 0.0


def _regular(expected: list[dict]) -> list[dict]:
    """Ближайший срок каждого ряда; план владельца и сомнительный повтор оценкой не считаются."""
    found: dict[str, dict] = {}
    for entry in expected:
        if (not entry.get("confidence") or entry["unconfirmed"] or entry["outside"]
                or entry["status"] != calendar_expected.EXPECTED):
            continue
        found.setdefault(entry["key"].rpartition(":")[0], {
            "type": "regular", **{k: entry.get(k) for k in FIELDS}, "day": entry["day"],
            "due_start": entry["due_start"], "due_end": entry["due_end"], "samples": entry["samples"]})
    return list(found.values())


def _variable(profiles: list[dict]) -> list[dict]:
    return [{"type": "weekly", "title": p["category"], "direction": "out",
             **{k: p[k] for k in ("category", "account_id", "account", "currency", "confidence", "since")},
             **{name: format(p[k], ".2f") for name, k in (("amount", "center"), ("min", "low"), ("max", "high"))},
             "samples": p["sample_weeks"], "excluded_outliers": p["excluded_outliers"]} for p in profiles]


async def compute(today: date) -> list[dict]:
    async with bybit_setup.active(optional=True):
        data = await overview.read(limit=None, named=True, balance_days=1)
    paid = await calendar_links.paid_links()
    months = [ledger._month(today.replace(day=1), n) for n in range(MONTHS)]
    expected = await balance_forecast.expect(data, months, paid)
    return _regular(expected) + _variable(irregular.profiles(data["items"], [], today, paid=paid))


async def nightly(now: datetime | None = None) -> bool:
    local = now.astimezone(st.TZ) if now is not None else datetime.now(st.TZ)
    today = local.date()
    if local.hour < FROM_HOUR or await estimates_store.saved_on(today) == today.isoformat():
        return False
    return await estimates_store.save(today, await compute(today))


async def estimates_tick() -> None:
    """Сбой оценок не мешает календарю и Студии; повтор через пять минут."""
    global _next_check
    if not flags.on(FLAG) or (now := time.monotonic()) < _next_check:
        return
    _next_check = now + 60
    try:
        if await nightly():
            log.info("Finance daily estimates saved")
    except Exception as exc:  # noqa: BLE001 - isolate finance failures from Studio
        _next_check = now + 300
        log.warning("Finance daily estimates: %s", type(exc).__name__)
