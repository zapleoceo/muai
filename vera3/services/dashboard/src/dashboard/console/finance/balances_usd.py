"""Общий вид остатков в USD: итог выбранных счетов каждой валюты по сегодняшнему курсу.

Истории курсов нет (F2), поэтому все дни пересчитываются одним текущим курсом, и это подписано.
Нет курса валюты — её вклад неизвестен, линия итога на всех днях разорвана; подстановок нет.
"""
from __future__ import annotations

from decimal import Decimal

from dashboard.console.finance import fx_repo

BASE = "USD"


def combine(report: dict, rates: dict[str, dict]) -> dict:
    """report — ответ `balances.timeline`; rates — ответы `fx_repo.lookup(<валюта>, USD)`."""
    days = report["days"]
    parts, gaps = [], []
    for code, group in sorted(report["currencies"].items()):
        if all(a["excluded"] for a in group["accounts"]):
            continue
        rate = rates[code]
        known = [Decimal(v) for v in group["totals"] if v is not None]
        if known and not any(known):  # ноль остаётся нулём при любом курсе
            parts.append((Decimal(0), group["totals"]))
            continue
        if rate["gap"] or rate["rate"] is None:
            gaps.append({"currency": code, "reason": rate["reason"]})
            continue
        parts.append((Decimal(rate["rate"]), group["totals"]))
    totals: list[str | None] = []
    for i in range(len(days)):
        items = [t[i] for _, t in parts]
        broken = gaps or not items or None in items
        totals.append(None if broken else format(sum(Decimal(v) * r for (r, _), v in zip(parts, items)).quantize(Decimal("0.01")), "f"))
    missing = []  # счета, вошедшие в сегодняшний итог последним подтверждённым остатком (без единого остатка — нулём)
    for code, group in sorted(report["currencies"].items()):
        for account in group["accounts"]:
            values, estimated = account["values"], account["estimated"]
            if account["excluded"] or not values:
                continue
            confirmed = [v is not None and not e for v, e in zip(values, estimated, strict=True)]
            if confirmed[-1]:
                continue
            last = [d for d, ok in zip(days, confirmed, strict=True) if ok]
            missing.append({"currency": code, "account": account["account"], "last_known": last[-1] if last else None})
    since = {}
    for code in rates:
        known = [d for d, v in zip(days, report["currencies"][code]["totals"], strict=True) if v is not None]
        since[code] = known[0] if known else None  # первый день, на который остаток валюты известен
    included = [g["carried"] for g in report["currencies"].values() if g.get("carried")]
    carried = [any(c[i] for c in included) for i in range(len(days))]
    return {"currency": BASE, "days": days, "totals": totals, "carried": carried, "gaps": gaps, "since": since, "missing": missing,
            "rates": {c: {k: r[k] for k in ("rate", "source", "quoted_at", "stale", "approximate", "gap", "reason")}
                      for c, r in rates.items()}}


async def build(report: dict) -> dict:
    """Общий вид по тому же отчёту, что рисует «Финансы → История»: те же подтверждённые личные счета."""
    codes = [c for c, g in report["currencies"].items() if not all(a["excluded"] for a in g["accounts"])]
    return combine(report, {c: await fx_repo.lookup(c, BASE) for c in codes})
