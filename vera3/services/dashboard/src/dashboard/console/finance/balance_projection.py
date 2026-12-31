"""Project a fixed group of accounts across the Calendar balance chart."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from decimal import Decimal

from dashboard.console.finance import calendar_windows

ZERO = Decimal(0)


def _plain(value: Decimal | None) -> str | None:
    return None if value is None else format(value, "f")


def band(item: dict) -> tuple[Decimal, Decimal, Decimal] | None:
    amount = item.get("amount")
    if amount is None or item.get("floating"):
        return None
    minimum, maximum = item.get("min"), item.get("max")
    if item.get("estimate") and not item.get("owner_estimate") and (minimum is None or maximum is None):
        return None
    low, high = Decimal(minimum or amount), Decimal(maximum or amount)
    center = min(high, max(low, Decimal(amount)))
    return low, center, high


def _point(values: list[Decimal | None], accounts: list[dict], rates: dict[str, Decimal | None]) -> Decimal | None:
    if not values or any(v is None or (v != 0 and rates.get(a["currency"]) is None)
                         for v, a in zip(values, accounts, strict=True)):
        return None
    return sum((v * (rates[a["currency"]] or ZERO) for v, a in zip(values, accounts, strict=True)
                if v is not None and v != 0), ZERO)


def _adjust(item: dict, day: str, first: str) -> tuple[Decimal, Decimal, Decimal]:
    low, center, high = band(item) or (ZERO, ZERO, ZERO)
    # A historical date range is a timing envelope, not a promise to move cash on the latest date.
    start = max(first, item.get("due_start") or item["day"])
    end = max(first, item.get("due_end") or item["day"])
    mid = min(end, max(start, item["day"]))
    if item["direction"] == "out":
        return -(high if day >= start else ZERO), -(center if day >= mid else ZERO), -(low if day >= end else ZERO)
    return low if day >= end else ZERO, center if day >= mid else ZERO, high if day >= start else ZERO


def _shown(item: dict, day: str) -> dict:
    """Позиция дня; у недельного окна видна только доля этого дня."""
    part = calendar_windows.on([item], day)[0] if item.get("window_start") and item.get("window_end") else item
    return {**{k: part[k] for k in ("title", "kind", "estimate", "direction", "currency", "amount", "min", "max")},
            "confidence": item.get("confidence")}


def series(selected: list[dict], included: list[dict], dates: list[str], radius: int,
           rates: dict[str, Decimal | None], flows: Sequence[dict] = ()) -> dict:
    """`flows` — счета без остатка: их движения меняют общую сумму, сам остаток не выдумывается."""
    anchor = dates[radius]
    observations = [[a["facts"].get(d) for a in selected] for d in dates[:radius + 1]]
    facts = [_plain(_point(values, selected, rates)) for values in observations]
    ahead = [*selected, *flows]
    actual = {**{a["id"]: a["facts"].get(anchor) for a in selected}, **{a["id"]: ZERO for a in flows}}
    cumulative: dict[str, list[dict]] = defaultdict(list)
    for item in included:
        if item.get("window_start") and item.get("window_end"):
            for day in dates[radius + 1:]:
                cumulative[item["account_id"]].extend(calendar_windows.on([item], day))
        else:
            cumulative[item["account_id"]].append(item)
    first_future = dates[radius + 1]
    planned = any(not item["estimate"] for item in included)
    future = []
    for day in dates[radius + 1:]:
        low, center, high = [], [], []
        for account in ahead:
            base = actual[account["id"]]
            pieces = [_adjust(item, day, first_future) for item in cumulative[account["id"]]]
            for index, target in enumerate((low, center, high)):
                target.append(base + sum((p[index] for p in pieces), ZERO) if base is not None else None)
        active = [item for item in included if (item.get("window_start") or item.get("due_start") or item["day"]) <= day
                  <= (item.get("window_end") or item.get("due_end") or item["day"])]
        plans = [base + sum((_adjust(p, day, first_future)[1] for p in cumulative[a["id"]] if not p["estimate"]), ZERO)
                 if (base := actual[a["id"]]) is not None else None for a in ahead]
        future.append({"low": _plain(_point(low, ahead, rates)),
                       "center": _plain(_point(center, ahead, rates)),
                       "high": _plain(_point(high, ahead, rates)),
                       "plan": _plain(_point(plans, ahead, rates)) if planned else None,
                       "items": [_shown(item, day) for item in active[:8]],
                       "item_count": len(active)})
    return {"actual": facts, "forecast": future,
            "actual_coverage": [sum(v is not None for v in day) for day in observations]}


def partial(selected: list[dict], included: list[dict], dates: list[str], radius: int,
            rates: dict[str, Decimal | None]) -> dict | None:
    anchor = dates[radius]
    known = [a for a in selected if a["facts"].get(anchor) is not None and rates[a["currency"]] is not None]
    if not known or len(known) == len(selected):
        return None
    # Keep the same accounts throughout so accounts appearing and disappearing do not look like cash flows.
    keys = {a["id"] for a in known}
    priced = [item for item in included if rates.get(item["currency"]) is not None]
    flows = {item["account_id"]: {"id": item["account_id"], "currency": item["currency"]}
             for item in priced if item["account_id"] not in keys}
    return {"count": len(known), "without_balance": sum(item["account_id"] in flows for item in priced),
            **series(known, priced, dates, radius, rates, list(flows.values()))}
