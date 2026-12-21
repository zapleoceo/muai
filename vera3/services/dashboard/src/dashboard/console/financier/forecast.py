"""Прогноз по плану платежей на N дней: приход, расход и сальдо по валютам, плюс итог в USD по курсу."""
from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from dashboard.console.financier import deps_ledger, deps_plan
from dashboard.console.financier.deps import Unavailable


async def compute(refs: set[str], today: date, days: int = 30) -> dict[str, Any] | Unavailable:
    if days not in (30, 90):
        raise ValueError("forecast window must be 30 or 90 days")
    through = today + timedelta(days=days - 1)
    overdue_from = today - timedelta(days=days)
    feed = await deps_plan.open_plan(refs, overdue_from, through)
    if isinstance(feed, Unavailable):
        return feed
    sums: dict[str, dict[str, Decimal]] = defaultdict(lambda: {"in": Decimal(0), "out": Decimal(0)})
    overdue: dict[str, dict[str, Decimal]] = defaultdict(lambda: {"in": Decimal(0), "out": Decimal(0)})
    items = overdue_items = estimated_items = unpriced_items = 0
    for item in feed:
        due = item.get("due_on") or item.get("due_latest")
        if isinstance(due, str):
            due = date.fromisoformat(due)
        if not due or not overdue_from <= due <= through:
            continue
        is_overdue = due < today
        overdue_items += int(is_overdue)
        items += int(not is_overdue)
        estimated_items += int(not is_overdue and bool(item.get("amount_is_estimate")))
        currency = (item.get("currency") or "").upper()
        if item.get("amount") is None or not currency:
            unpriced_items += int(not is_overdue)
            continue
        side = "in" if item["direction"] == "owed_to_me" else "out"
        (overdue if is_overdue else sums)[currency][side] += Decimal(str(item["amount"]))
    usd, missing_rates = Decimal(0), []
    for currency, s in sums.items():
        net = s["in"] - s["out"]
        if not net:
            continue
        rate = Decimal(1) if currency == "USD" else await _usd_rate(currency)
        if rate is None:
            missing_rates.append(currency)
        else:
            usd += net * rate
    return {"days": days, "from": today, "through": through, "items": items,
            "by_currency": _nets(sums), "estimated_items": estimated_items, "unpriced_items": unpriced_items,
            "missing_rates": sorted(missing_rates),
            "net_usd": None if missing_rates or unpriced_items else usd,
            "overdue": {"from": overdue_from, "through": today - timedelta(days=1),
                        "items": overdue_items, "by_currency": _nets(overdue)}}


def _nets(sums: dict[str, dict[str, Decimal]]) -> dict[str, dict[str, Decimal]]:
    return {c: {**s, "net": s["in"] - s["out"]} for c, s in sums.items()}


async def _usd_rate(currency: str) -> Decimal | None:
    found = await deps_ledger.fx_rate(currency, "USD")
    if isinstance(found, Unavailable) or not found.get("rate") or found.get("stale") or found.get("approximate"):
        return None
    return Decimal(str(found["rate"]))
