"""Прогноз по плану платежей на N дней: приход, расход и сальдо по валютам, плюс итог в USD по курсу."""
from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from dashboard.console.financier import deps_ledger, deps_plan
from dashboard.console.financier.deps import Unavailable


async def compute(refs: set[str], today: date, days: int = 30) -> dict[str, Any] | Unavailable:
    feed = await deps_plan.open_plan(refs, today - timedelta(days=days), today + timedelta(days=days))
    if isinstance(feed, Unavailable):
        return feed
    sums: dict[str, dict[str, Decimal]] = defaultdict(lambda: {"in": Decimal(0), "out": Decimal(0)})
    for item in feed:
        if item.get("amount") is None:
            continue
        side = "in" if item["direction"] == "owed_to_me" else "out"
        sums[(item.get("currency") or "").upper()][side] += Decimal(str(item["amount"]))
    usd: Decimal | None = Decimal(0)
    for currency, s in sums.items():
        net = s["in"] - s["out"]
        rate = Decimal(1) if currency == "USD" else await _usd_rate(currency)
        usd = None if usd is None or rate is None else usd + net * rate
    return {"days": days, "items": len(feed),
            "by_currency": {c: {**s, "net": s["in"] - s["out"]} for c, s in sums.items()},
            "net_usd": usd}


async def _usd_rate(currency: str) -> Decimal | None:
    found = await deps_ledger.fx_rate(currency, "USD")
    if isinstance(found, Unavailable) or not found.get("rate"):
        return None
    return Decimal(str(found["rate"]))
