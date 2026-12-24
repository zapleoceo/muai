"""Owner calendar: forecast from the confirmed personal ledger plus confirmed daily movements."""
import logging
import os
import time
from calendar import monthrange
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal
from statistics import median
from typing import Annotated

from fastapi import APIRouter, Query

from dashboard.console.finance import ledger, overview
from dashboard.console.studio_team import finance_read as fr
from dashboard.console.studio_team import state as st

router = APIRouter()
log = logging.getLogger(__name__)
_NIGHTLY_FLAG = "VERA_FINANCE_CALENDAR_NIGHTLY"
_SNAPSHOT = "finance_calendar_snapshot"
_next_check = 0.0
_SALARY = {"salary", "payroll", "зарплата", "заработная плата", "заробітна плата"}


def _salary(row):
    title = row["title"].strip().casefold()
    category = row.get("category", "").strip().casefold()
    return category in _SALARY or any(title == tag or title.startswith(tag + " ") for tag in _SALARY)


def _eligible(row, current):
    return (row.get("kind") == "income" and not row.get("archived") and not row.get("reopened")
            and row.get("classification") not in ("hold", "declined", "refund", "transfer", "bill")
            and row.get("payer", "self") == row.get("account_owner", "self") == "self"
            and row["day"] <= current)


def _forecast_group(key, group, month, current):
    title, _, currency, salary = key
    year, number = map(int, month.split("-"))
    start = date(year, number, 1)
    history = defaultdict(list)
    for row in group:
        history[row["day"][:7]].append(row)
    previous = [ledger._month(start, -i) for i in range(1, 7)]
    # Exactly one deposit per month establishes a recurring series. Don't combine
    # multiple same-label sources or extrapolate a sporadic deposit.
    recurring = all(len(history[p]) == 1 for p in previous[:3])
    samples = [history[p][0] for p in previous if len(history[p]) == 1]
    regular_days = [int(row["day"][-2:]) for row in samples]
    recurring = recurring and max(regular_days) - min(regular_days) <= 6
    category = "salary" if salary else "regular" if recurring else "irregular"
    common = {"title": title, "currency": currency, "category": category}
    if history[month]:
        return [
            {**common, "key": row["id"], "title": row["title"], "day": row["day"],
             "start": row["day"], "end": row["day"], "status": "received", "amount": row["amount"],
             "min": None, "max": None, "sample_count": 0}
            for row in history[month]
        ]
    if month < current[:7] or (not salary and not recurring) or not samples:
        return []
    limit = monthrange(year, number)[1]
    typical = 10 if salary else int(median(regular_days))
    days = [typical - 2, typical + 2, *regular_days] if salary else regular_days
    def iso(n):
        return date(year, number, max(1, min(n, limit))).isoformat()
    values = [Decimal(row["amount"]) for row in samples]
    return [{
        **common, "key": f"projection-{group[0]['id']}", "title": group[0]["title"],
        "day": iso(typical), "start": iso(min(days)), "end": iso(max(days)),
        "status": "awaiting_evidence" if iso(max(days)) < current else "forecast",
        "amount": None, "min": str(min(values)), "max": str(max(values)), "sample_count": len(values),
    }]


def build_forecast(rows: list[dict], month: str, today: date | None = None) -> dict:
    """Derive each month without creating plans or writing financial records."""
    date_today = today or ledger.today()
    current = date_today.isoformat()
    start, _ = ledger.period(month or current[:7])
    month = start.isoformat()[:7]
    cutoff = ledger._month(start, -6)
    groups = defaultdict(list)
    for row in rows:
        if _eligible(row, current) and cutoff <= row["day"][:7] <= month:
            groups[(row["title"].strip().casefold(), row.get("account", "").strip().casefold(),
                    row["currency"], _salary(row))].append(row)
    incomes = [entry for key, group in groups.items()
               for entry in _forecast_group(key, group, month, current)]
    if month >= current[:7] and not any(item["category"] == "salary" for item in incomes):
        incomes.append({"key": "salary-date-only", "title": "Зарплата", "currency": None,
                        "category": "salary", "day": month + "-10", "start": month + "-08",
                        "end": month + "-12", "amount": None, "min": None, "max": None,
                        "sample_count": 0, "status": "awaiting_evidence" if month + "-12" < current else "forecast"})
    return {"month": month, "today": current, "as_of_day": current,
            "incomes": sorted(incomes, key=lambda x: (x["day"], x["title"], x["key"]))}


_INCOME = {"income", "refund", "receivable"}
_EXPENSE = {"expense", "bill", "payable"}


def _movement(row: dict) -> str | None:
    """Direction of a confirmed personal movement; None for proposals, holds, transfers and others' money."""
    if row.get("outside_owner") or row.get("account_owner", "self") != "self":
        return None
    if row.get("origin") == "statement":
        return None if row.get("status") != "bank" else "income" if row["kind"] == "income" else "expense"
    if row.get("origin") != "ledger" or row.get("payer", "self") != "self":
        return None
    return "income" if row["kind"] in _INCOME else "expense" if row["kind"] in _EXPENSE else None


def movement_days(operations: list[dict], month: str) -> list[dict]:
    """Per day and currency totals of confirmed journal and bank-statement movements of the month.

    Proposals, holds, possible transfers, Poster reference rows and other owners stay out:
    an empty day means no confirmed movement, not a proven absence of operations."""
    totals: dict[tuple[str, str], dict] = {}
    for row in operations:
        day = row.get("movement_day") or row.get("day") or ""
        if not day.startswith(month + "-") or not row.get("amount") or not row.get("currency"):
            continue
        if (side := _movement(row)) is None:
            continue
        entry = totals.setdefault((day, row["currency"]), {
            "day": day, "currency": row["currency"], "income": Decimal(0), "expense": Decimal(0), "count": 0})
        entry[side] += abs(Decimal(row["amount"]))
        entry["count"] += 1
    return [{**entry, "income": format(entry["income"], "f"), "expense": format(entry["expense"], "f")}
            for _, entry in sorted(totals.items())]


async def refresh_forecast(month: str = "") -> dict:
    """Callable for the scheduler; also refresh on read to avoid stale confirmations."""
    return build_forecast(await fr.rows(ledger.STORE), month)


@router.get("/calendar")
async def get_calendar(month: Annotated[str, Query(pattern=r"^(?:[0-9]{4}-[0-9]{2})?$")] = "") -> dict:
    latest = await refresh_forecast(month)
    snapshot = await st.find(_SNAPSHOT, "latest")
    latest["nightly_as_of_day"] = (
        snapshot["as_of_day"] if snapshot and snapshot["month"] == latest["month"] else None
    )
    try:
        latest["days"] = movement_days((await overview.collect())["items"], latest["month"])
    except Exception as exc:  # noqa: BLE001 - the forecast stays usable without daily movements
        log.warning("Finance calendar movements: %s", type(exc).__name__)
        latest["days"] = None
    return latest


async def nightly_refresh(now: datetime | None = None) -> bool:
    """Optional scheduler hook. Keep one derived snapshot, never write to the ledger."""
    local = now.astimezone(st.TZ) if now is not None else datetime.now(st.TZ)
    if local.hour < 2:
        return False
    stamp = local.date().isoformat()
    async with st.atomic():
        previous = await st.find(_SNAPSHOT, "latest")
        if previous and previous["as_of_day"] >= stamp:
            return False
        snapshot = build_forecast(await st.rows(ledger.STORE), stamp[:7], local.date())
        await st.put(_SNAPSHOT, "latest", snapshot)
    return True

async def nightly_tick() -> None:
    """Independent opt-in inside the existing dashboard worker, with bounded retry."""
    global _next_check
    if os.environ.get(_NIGHTLY_FLAG, "0").strip() != "1":
        return
    if (now := time.monotonic()) < _next_check:
        return
    _next_check = now + 60
    try:
        await nightly_refresh()
    except Exception as exc:  # noqa: BLE001 - isolate calendar failures from Studio
        _next_check = now + 300
        log.warning("Finance calendar nightly refresh: %s", type(exc).__name__)
