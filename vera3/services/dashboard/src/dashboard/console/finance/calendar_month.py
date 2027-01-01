"""Календарь Финансов: дни месяца с проведёнными суммами, операции «На разбор» и то, что ожидается. Только чтение."""
from __future__ import annotations

from collections.abc import Mapping
from datetime import timedelta
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Depends, Query

from dashboard.console.finance import (
    balances_usd,
    bybit_setup,
    calendar_expected,
    calendar_facts,
    calendar_links,
    calendar_windows,
    dividend_forecast,
    fx_repo,
    irregular,
    ledger,
    overview,
    review_queue,
)
from dashboard.console.studio_team import finance_read as fr

router = APIRouter()
Rates = Mapping[str, Decimal | None]


def _usd(sums: Mapping[str, Decimal], rates: Rates) -> dict:
    """Точные суммы по валютам и общая примерная в USD. Валюта без курса названа отдельно, а не потеряна."""
    unpriced = sorted(c for c in sums if rates.get(c) is None)
    priced = sum((amount * rate for c, amount in sums.items() if (rate := rates.get(c)) is not None), Decimal(0))
    return {"by": {c: format(amount, "f") for c, amount in sorted(sums.items())},
            "usd": format(priced.quantize(Decimal("0.01")), "f") if len(unpriced) < len(sums) else None, "unpriced": unpriced}


def _sides(sums: calendar_facts.Sums, rates: Rates) -> dict:
    return {side: _usd(sums[side], rates) for side in ("in", "out")}


def _activity(rows: list[dict], rates: Rates) -> dict:
    return {name: _usd(sums, rates) for name, sums in calendar_facts.activity(rows).items()}


def _awaited(entries: list[dict]) -> calendar_facts.Sums:
    sums: calendar_facts.Sums = {"in": {}, "out": {}}
    for e in entries:
        if e["amount"] and e["currency"] and not e["outside"] and not e["unconfirmed"]:
            side = sums[e["direction"]]
            side[e["currency"]] = side.get(e["currency"], Decimal(0)) + Decimal(e["amount"])
    return sums


async def _rates(currencies: set[str]) -> dict[str, Decimal | None]:
    found = {c: await fx_repo.lookup(c, balances_usd.BASE) for c in sorted(currencies)}
    return {c: None if r["gap"] or r["rate"] is None else Decimal(r["rate"]) for c, r in found.items()}


async def read(month: str = "") -> dict:
    start, end = ledger.period(month)
    as_of = ledger.today()
    month, today = f"{start:%Y-%m}", as_of.isoformat()
    records = await fr.rows(ledger.STORE)
    book = (await overview.read(limit=None, named=True))["items"]
    rows = calendar_facts.month_rows(book, (await review_queue.read(month))["items"], month)
    paid = await calendar_links.paid_links()
    moves = calendar_facts.moves(book, paid)
    expected = await calendar_expected.read(records, moves, month)
    for entry in expected:
        if record := entry.get("record"):
            identity = dict(record)
            overview.account_options([identity])
            entry["account_id"] = identity.get("account_id", "")
    months = [month]
    if month == today[:7]:
        months.append(end.isoformat()[:7])
    expected += dividend_forecast.read(book, expected, months, as_of)
    expected += [e for value in months for e in irregular.read(book, expected, value, as_of, paid=paid)]
    expected.sort(key=lambda e: (e["day"], e["title"]))
    rates = await _rates({r["currency"] for r in [*rows, *expected] if r.get("currency")})
    grouped = calendar_facts.by_day(rows)
    days = []
    for number in range((end - start).days):
        day = (start + timedelta(days=number)).isoformat()
        here, ahead = grouped.get(day, []), calendar_windows.on(expected, day)
        days.append({"day": day, "fact": _sides(calendar_facts.totals(here, calendar_facts.FACT), rates),
                     "activity": _activity(here, rates),
                     "review": calendar_facts.counts(here)[calendar_facts.REVIEW], "count": len(here),
                     "expected": _sides(_awaited(ahead), rates), "awaited": len(ahead), "entries": ahead})
    coming = [e for e in expected if e["day"].startswith(month) and e["day"] >= today]
    return {"month": month, "today": today, "days": days, "rows": rows, "expected": expected,
            "totals": {"activity": _activity(rows, rates),
                       "fact": _sides(calendar_facts.totals(rows, calendar_facts.FACT), rates),
                       "review": {"count": calendar_facts.counts(rows)[calendar_facts.REVIEW],
                                  **_sides(calendar_facts.totals(rows, calendar_facts.REVIEW), rates)},
                       "expected": _sides(_awaited(coming), rates)}}


@router.get("/calendar/month", dependencies=[Depends(bybit_setup.settings)])
async def get_month(month: Annotated[str, Query(pattern=r"^(?:[0-9]{4}-[0-9]{2})?$")] = "") -> dict:
    return await read(month)
