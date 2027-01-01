"""Project a fixed group of accounts across the Calendar balance chart."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from datetime import date
from decimal import Decimal

from dashboard.console.finance import calendar_windows

ZERO = Decimal(0)


def _plain(value: Decimal | None) -> str | None:
    return None if value is None else format(value, "f")


def band(item: dict) -> tuple[Decimal, Decimal, Decimal] | None:
    amount = item.get("amount")
    if amount is None or item.get("floating") and not item.get("timing_window"):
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
    if item.get("timing_window"):
        beginning, latest = date.fromisoformat(start), date.fromisoformat(end)
        mid = (beginning + (latest - beginning) // 2).isoformat()
    if item["direction"] == "out":
        return -(high if day >= start else ZERO), -(center if day >= mid else ZERO), -(low if day >= end else ZERO)
    return low if day >= end else ZERO, center if day >= mid else ZERO, high if day >= start else ZERO


def _shown(item: dict, day: str) -> dict:
    """Позиция дня; у недельного окна видна только доля этого дня."""
    part = calendar_windows.on([item], day)[0] if item.get("window_start") and item.get("window_end") else item
    return {**{k: part[k] for k in ("title", "kind", "estimate", "direction", "currency", "amount", "min", "max")},
            "confidence": item.get("confidence"),
            **({"due_start": item["due_start"], "due_end": item["due_end"]} if item.get("timing_window") else {}),
            **({"basis": item["basis"]} if item.get("evidence_months") else {})}


def series(selected: list[dict], included: list[dict], dates: list[str], radius: int,
           rates: dict[str, Decimal | None], flows: Sequence[dict] = (),
           *, anchors: dict[str, Decimal] | None = None) -> dict:
    """`flows` — счета без остатка: их движения меняют общую сумму, сам остаток не выдумывается."""
    anchor = dates[radius]
    observations = [[a["facts"].get(d) for a in selected] for d in dates[:radius + 1]]
    facts = [_plain(_point(values, selected, rates)) for values in observations]
    ahead = [*selected, *flows]
    actual = {**{a["id"]: a["facts"].get(anchor) for a in selected}, **(anchors or {}),
              **{a["id"]: ZERO for a in flows}}
    # The projected starting point is separate from the factual daily values above.
    start_value = _plain(_point([actual[a["id"]] for a in ahead], ahead, rates))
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
    return {"actual": facts, "anchor": start_value, "forecast": future,
            "actual_coverage": [sum(v is not None for v in day) for day in observations]}


def history_as_of(selected: list[dict], days: list[str], rates: dict[str, Decimal | None]) -> list[dict]:
    """Historical known portion only: use evidence at or before each date, never today's anchor backwards."""
    known: dict[str, tuple[str, Decimal]] = {}
    priced = [account for account in selected if rates.get(account["currency"]) is not None]
    result = []
    for day in days:
        for account in priced:
            key = account["id"]
            observed = account["facts"].get(day)
            if observed is not None:
                known[key] = (day, observed)
            elif (point := account.get("as_of", {}).get(day)) and point[0] <= day:
                known[key] = point
        available = [account for account in priced if account["id"] in known]
        carried = [known[a["id"]][0] for a in available if known[a["id"]][0] < day]
        amount = _point([known[a["id"]][1] for a in available], available, rates)
        result.append({"amount": _plain(amount), "count": len(available), "carried": len(carried),
                       "oldest_carried": min(carried, default=None)})
    return result


def partial(selected: list[dict], included: list[dict], dates: list[str], radius: int,
            rates: dict[str, Decimal | None]) -> dict | None:
    anchor = dates[radius]
    known, carried, anchors = [], {}, {}
    for account in selected:
        if rates.get(account["currency"]) is None:
            continue
        value = account["facts"].get(anchor)
        if value is None:
            as_of = account.get("latest_confirmed_day")
            value = account.get("latest_confirmed")
            if not as_of or as_of >= anchor or value is None:
                continue
            carried[account["id"]] = as_of
        known.append(account)
        anchors[account["id"]] = value
    if not known or len(known) == len(selected) and not carried:
        return None
    # Historical facts remain exact and the same subset is used throughout. An older
    # observation only seeds the separate forecast; it is never inserted as today's fact.
    keys = set(anchors)
    priced = [item for item in included if rates.get(item["currency"]) is not None]
    flows = {item["account_id"]: {"id": item["account_id"], "currency": item["currency"]}
             for item in priced if item["account_id"] not in keys}
    return {"count": len(known), "carried": len(carried), "oldest_carried": min(carried.values(), default=None),
            "without_balance": sum(item["account_id"] in flows for item in priced),
            **series(known, priced, dates, radius, rates, list(flows.values()), anchors=anchors)}
