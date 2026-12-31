"""Symmetric balance view derived from the existing ledger and calendar."""
from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Query

from dashboard.console.finance import (
    account_identity,
    calendar_expected,
    calendar_facts,
    calendar_links,
    calendar_windows,
    fx_repo,
    irregular,
    ledger,
    overview,
)
from dashboard.console.studio_team import finance_read as fr

router = APIRouter()
ZERO = Decimal(0)


def _label(name: str) -> str:
    return name.strip().casefold()


def _plain(value: Decimal | None) -> str | None:
    return None if value is None else format(value, "f")


def _legacy_id(currency: str, name: str) -> str:
    return account_identity.legacy_id("self", currency, name)


def _accounts(data: dict, first: str) -> dict[str, dict]:
    """Read individual balances; the existing aggregate can carry stale values or assume zero."""
    by_name: dict[tuple[str, str], list[str]] = defaultdict(list)
    accounts = {a["id"]: {**a, "facts": {}, "movement": False} for a in data["account_options"]
                if a.get("owner", "self") == "self"}
    for key, a in accounts.items():
        by_name[a["currency"], _label(a["name"])].append(key)
    report = data["balances"]
    days = report["days"]
    connections = {(a["currency"], _label(a["account"])): a.get("connection") for a in data.get("connections", [])}
    for currency, group in report["currencies"].items():
        for chart in group["accounts"]:
            name = chart["account"]
            label = currency, _label(name)
            possible = by_name[label]
            direct = chart.get("account_id")
            if not direct and len(possible) > 1:
                # A legacy label alone cannot allocate a confirmed balance to either account.
                for key in possible:
                    accounts[key]["ambiguous"] = True
                continue
            key = direct or (possible[0] if possible else _legacy_id(currency, name))
            if key not in accounts:
                accounts[key] = {"id": key, "name": name, "source": connections.get(label) or "Журнал",
                                 "currency": currency, "facts": {}, "movement": False}
            if key not in possible:
                possible.append(key)
            account = accounts[key]
            if source := chart.get("account_source"):
                account["source"] = source
            account["excluded"] = chart["excluded"]
            if chart.get("ambiguous_snapshot"):
                account["ambiguous"] = True
            account["facts"] = {day: Decimal(value) for day, value, estimate in
                                zip(days, chart["values"], chart["estimated"], strict=True)
                                if day >= first and value is not None and not estimate}
            if (balance := chart.get("latest_confirmed")) is not None:
                account["latest_confirmed"] = Decimal(balance)
            elif account["facts"]:
                account["latest_confirmed"] = next(reversed(account["facts"].values()))
    for (currency, name), matches in by_name.items():
        if len(matches) == 1:
            accounts[matches[0]]["legacy_id"] = _legacy_id(currency, name)
    for row in data["items"]:
        if row["movement_day"] < first or ledger.foreign(row):
            continue
        paid = calendar_facts.state(row) == calendar_facts.FACT
        transfer = row.get("status") == "own_transfer" and row.get("kind") == "transfer"
        if not (paid or transfer):
            continue
        keys = (row.get("account_id"), row.get("target_id") if transfer else None)
        for key in keys:
            if key in accounts:
                accounts[key]["movement"] = True
    return accounts


def _attach(entries: list[dict], accounts: dict[str, dict]) -> list[dict]:
    by_name: dict[tuple[str, str], list[str]] = defaultdict(list)
    for key, account in accounts.items():
        by_name[account["currency"], _label(account["name"])].append(key)
    result = []
    for item in entries:
        record = item.get("record") or {}
        resolution = item if "account_id" in item else record
        account = resolution.get("account_id")
        unresolved = "account_id" in resolution and account is None
        name = item.get("account") or record.get("account") or ""
        matches = by_name[item.get("currency"), _label(name)] if name else []
        if not account and not unresolved and len(matches) == 1:
            account = matches[0]
        if account not in accounts or accounts[account]["currency"] != item["currency"]:
            account = None
        result.append({**item, "account_id": account})
    return result


def _band(item: dict) -> tuple[Decimal, Decimal, Decimal] | None:
    amount = item.get("amount")
    if amount is None or item.get("floating"):
        return None
    minimum, maximum = item.get("min"), item.get("max")
    if item.get("estimate") and (minimum is None or maximum is None):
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
    low, center, high = _band(item) or (ZERO, ZERO, ZERO)
    # A historical date range is a timing envelope, not a promise to move cash on the latest date.
    start = max(first, item.get("due_start") or item["day"])
    end = max(first, item.get("due_end") or item["day"])
    mid = min(end, max(start, item["day"]))
    if item["direction"] == "out":
        return -(high if day >= start else ZERO), -(center if day >= mid else ZERO), -(low if day >= end else ZERO)
    return low if day >= end else ZERO, center if day >= mid else ZERO, high if day >= start else ZERO


def build(data: dict, entries: list[dict], today: date, radius: int, *, currency: str,
          sources: frozenset[str] = frozenset(), account_ids: frozenset[str] = frozenset(),
          rate_details: dict[str, dict]) -> dict:
    anchor = today.isoformat()
    first = today - timedelta(days=radius)
    dates = [(first + timedelta(days=i)).isoformat() for i in range(2 * radius + 1)]
    accounts = _accounts(data, dates[0])
    # Existing calendar already matches plans against actual payments, and keeps mismatches separate.
    relevant = [e for e in entries if not e["outside"] and dates[radius + 1] <= (e.get("window_end") or e.get("due_end") or e["day"])
                and (e.get("window_start") or e.get("due_start") or e["day"]) <= dates[-1]]
    attached = _attach(relevant, accounts)
    by_account: dict[str, list[dict]] = defaultdict(list)
    for item in attached:
        if item["account_id"]:
            by_account[item["account_id"]].append(item)
    roster = []
    for account in accounts.values():
        key = account["id"]
        if (account.get("latest_confirmed") == ZERO and not account["movement"]
                and not any(account["facts"].values()) and not by_account[key]):
            continue
        roster.append(account)
    roster.sort(key=lambda a: (a["source"], _label(a["name"]), a["currency"], a["id"]))
    aliases = {a["legacy_id"]: a["id"] for a in roster if a.get("legacy_id") and a["legacy_id"] not in accounts}
    account_ids = frozenset(aliases.get(key, key) for key in account_ids)
    selected = [a for a in roster if (currency == "ALL" or a["currency"] == currency)
                and (not sources or a["source"] in sources)
                and (a["id"] in account_ids if account_ids else not a.get("excluded"))]
    selected_ids = {a["id"] for a in selected}
    codes = {a["currency"] for a in selected}
    rates: dict[str, Decimal | None] = {}
    approximate_rates, stale_rates = [], []
    for code in sorted(codes):
        if currency != "ALL":
            rates[code] = Decimal(1)
            continue
        quote = rate_details[code]
        if quote.get("approximate"):
            rates[code] = None
            approximate_rates.append(code)
        elif quote["gap"] or quote["rate"] is None:
            rates[code] = None
        else:
            rates[code] = Decimal(quote["rate"])
            if quote.get("stale"):
                stale_rates.append({"currency": code, "quoted_at": quote.get("quoted_at")})
    observations = [[a["facts"].get(d) for a in selected] for d in dates[:radius + 1]]
    facts = [_plain(_point(values, selected, rates)) for values in observations]
    scoped = [item for item in attached if item["account_id"] in selected_ids]
    unavailable = sum(1 for item in attached if not item["account_id"] and (currency == "ALL" or item["currency"] == currency))
    included = [item for item in scoped if item["status"] == calendar_expected.EXPECTED
                and not item["unconfirmed"] and _band(item) is not None]
    actual = {a["id"]: a["facts"].get(anchor) for a in selected}
    cumulative: dict[str, list[dict]] = defaultdict(list)
    for item in included:
        if item.get("window_start") and item.get("window_end"):
            for day in dates[radius + 1:]:
                cumulative[item["account_id"]].extend(calendar_windows.on([item], day))
        else:
            cumulative[item["account_id"]].append(item)
    first_future = dates[radius + 1]
    future = []
    for day in dates[radius + 1:]:
        low, center, high = [], [], []
        for account in selected:
            base = actual[account["id"]]
            pieces = [_adjust(item, day, first_future) for item in cumulative[account["id"]]]
            for index, target in enumerate((low, center, high)):
                target.append(base + sum((p[index] for p in pieces), ZERO) if base is not None else None)
        active = [item for item in included if (item.get("window_start") or item.get("due_start") or item["day"]) <= day
                  <= (item.get("window_end") or item.get("due_end") or item["day"])]
        future.append({"low": _plain(_point(low, selected, rates)) if included else None,
                       "center": _plain(_point(center, selected, rates)) if included else None,
                       "high": _plain(_point(high, selected, rates)) if included else None,
                       "items": [{"title": item["title"], "kind": item["kind"]} for item in active[:8]],
                       "item_count": len(active)})
    return {"today": anchor, "radius": radius, "dates": dates, "actual": facts, "forecast": future,
            "actual_coverage": [sum(v is not None for v in day) for day in observations],
            "account_filter": sorted(account_ids),
            "accounts": [{k: a[k] for k in ("id", "name", "currency", "source")} for a in roster],
            "coverage": {"selected": len(selected), "anchored": sum(v is not None for v in actual.values()),
                         "planned": sum(not e["estimate"] for e in included), "estimated": sum(e["estimate"] for e in included),
                         "unmodelled": len(scoped) - len(included), "unassigned": unavailable,
                         "ambiguous": sum(bool(a.get("ambiguous")) for a in selected),
                         "missing_rates": sorted(code for code in codes if rates[code] is None and code not in approximate_rates),
                         "approximate_rates": approximate_rates, "stale_rates": stale_rates}}


async def read(radius: int, currency: str, sources: frozenset[str], account_ids: frozenset[str]) -> dict:
    data = await overview.read(limit=None, named=True, balance_days=radius)
    today = date.fromisoformat(data["balances"]["today"])
    dates = (today + timedelta(days=i) for i in range(radius + 1))
    months = sorted({f"{day:%Y-%m}" for day in dates})
    book = data["items"]
    paid = await calendar_links.paid_links()
    records = await fr.rows(ledger.STORE)
    expected = await calendar_expected.read_months(records, calendar_facts.moves(book, paid), months)
    visible_accounts = [{"account": a["account"], "currency": code, "account_id": a["account_id"]}
                        for code, group in data["balances"]["currencies"].items() for a in group["accounts"]]
    identities = account_identity.Index([*records, *book, *visible_accounts])
    for entry in expected:
        if (record := entry.get("record")) and (name := record.get("account")):
            entry["account_id"] = identities.resolve(record, "account", record.get("account_owner") or "self",
                                                     entry["currency"], name)
    entries = [*expected, *(e for month in months for e in irregular.read(book, expected, month, today, paid=paid))]
    codes = {a["currency"] for a in data["account_options"]} | data["balances"]["currencies"].keys()
    saved_rates = data["balances"]["usd"]["rates"]
    rates = {code: saved_rates.get(code) or await fx_repo.lookup(code, "USD") for code in sorted(codes)} if currency == "ALL" else {}
    return build(data, entries, today, radius, currency=currency, sources=sources, account_ids=account_ids,
                 rate_details=rates)


@router.get("/balance/centered")
async def get_centered(days: Annotated[int, Query(ge=1, le=30)] = 14,
                       currency: Annotated[str, Query(pattern=r"^(?:ALL|[A-Z]{3}|USDT)$")] = "ALL",
                       source: Annotated[list[str] | None, Query(max_length=100)] = None,
                       account: Annotated[list[str] | None, Query(max_length=100)] = None) -> dict:
    return await read(days, currency, frozenset(source or ()), frozenset(account or ()))
