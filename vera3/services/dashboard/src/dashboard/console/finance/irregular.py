"""Недельная оценка переменных расходов по подтверждённой истории, без проводок."""
from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from statistics import median

from dashboard.console.finance import calendar_facts, ledger, recurring
from dashboard.console.finance.recurring import Link, Series

WEEKS = 12
MIN_WEEKS = 8
MIN_ACTIVE = 4
ZERO = Decimal(0)


def _monday(day: date) -> date:
    return day - timedelta(days=day.weekday())


def _account(row: dict) -> str:
    return "id:" + str(row["account_id"]) if row.get("account_id") else "name:" + (row.get("account") or "")


def _group(row: dict) -> tuple[str, str, str]:
    return _account(row), row.get("currency") or "", row.get("category") or ""


def _series(book: list[dict], paid: dict[int, Link], today: date) -> dict[str, list[Series]]:
    accounts: dict[str, list[dict]] = defaultdict(list)
    for row in book:
        accounts[_account(row)].append(row)
    return {account: recurring.find(calendar_facts.moves(rows, paid), today) for account, rows in accounts.items()}


def _regular(row: dict, series: dict[str, list[Series]]) -> bool:
    names = {recurring.key(calendar_facts._name(row)), recurring.key(row["title"])}
    return any(s.last.currency == row["currency"] and s.last.direction == "out"
               and s.last.group in names for s in series.get(_account(row), []))


def _planned(row: dict, entries: list[dict]) -> bool:
    account, currency, category = _group(row)
    name = recurring.key(calendar_facts._name(row))
    for entry in entries:
        if entry["direction"] != "out" or entry["outside"] or entry["unconfirmed"]:
            continue
        record = entry.get("record") or {}
        identity = {**record, **{k: entry[k] for k in ("account_id", "account") if entry.get(k)}}
        if entry["currency"] != currency or _account(identity) != account:
            continue
        if record.get("category") == category or name and name == recurring.key(entry["title"]):
            return True
    return False


def _plain(amount: Decimal, share: Decimal) -> str:
    return format((amount * share).quantize(Decimal("0.01")), "f")


def read(book: list[dict], expected: list[dict], month: str, today: date, *, paid: dict[int, Link] | None = None) -> list[dict]:
    """Только будущие недельные окна; редкие категории и короткая история остаются неизвестными."""
    start, end = ledger.period(month)
    if end <= today:
        return []
    paid = paid or {}
    until = _monday(today)
    since = until - timedelta(weeks=WEEKS)
    expected = [e for e in expected if start.isoformat() <= e["day"] < end.isoformat()]
    series = _series(book, paid, today)
    groups: dict[tuple[str, str, str], list[dict]] = defaultdict(list)
    coverage: dict[tuple[str, str], date] = {}
    for row in book:
        day = date.fromisoformat(row["movement_day"])
        if (day >= until or row.get("status") == "own_transfer"
                or calendar_facts.state(row) != calendar_facts.FACT):
            continue
        account, currency, category = _group(row)
        if not (row.get("account_id") or row.get("account")) or not currency:
            continue
        place = account, currency
        coverage[place] = min(coverage.get(place, day), day)
        if (day < since or row.get("kind") != "expense" or not category
                or row.get("repeat") == "monthly" or calendar_facts._link(row, paid)
                or row.get("status") in ("transfer_hint", "own_transfer")
                or row.get("classification") in ("hold", "declined", "offer", "bill")
                or _regular(row, series) or _planned(row, expected)):
            continue
        if row.get("amount") and Decimal(row["amount"]) > ZERO:
            groups[account, currency, category].append(row)
    found = []
    for (account, currency, category), rows in sorted(groups.items()):
        first = max(since, _monday(coverage[account, currency]) + timedelta(weeks=1))
        weeks = (until - first).days // 7
        if weeks < MIN_WEEKS:
            continue
        rows = [r for r in rows if date.fromisoformat(r["movement_day"]) >= first]
        if not rows:
            continue
        label = max(rows, key=lambda row: row["movement_day"])
        typical = median(Decimal(r["amount"]) for r in rows)
        clean = [r for r in rows if Decimal(r["amount"]) <= typical * 3]
        sums: dict[date, Decimal] = defaultdict(Decimal)
        for row in clean:
            sums[_monday(date.fromisoformat(row["movement_day"]))] += Decimal(row["amount"])
        if len(sums) < MIN_ACTIVE:
            continue
        values = [sums[first + timedelta(weeks=n)] for n in range(weeks)]
        center = median(values)
        deviation = median(abs(v - center) for v in values)
        low, high = max(ZERO, center - deviation), center + deviation
        if high == ZERO:
            continue
        cursor = max(start, today + timedelta(days=1))
        while cursor < end:
            through = min(_monday(cursor) + timedelta(days=6), end - timedelta(days=1))
            share = Decimal((through - cursor).days + 1) / 7
            found.append({
                "key": f"irregular:{account}:{currency}:{category}:{cursor}",
                "day": cursor.isoformat(), "window_start": cursor.isoformat(), "window_end": through.isoformat(),
                "title": category, "kind": "Нерегулярные расходы", "classification": "irregular",
                "direction": "out", "amount": _plain(center, share), "min": _plain(low, share), "max": _plain(high, share),
                "currency": currency, "account": label.get("account") or "", "account_id": str(label.get("account_id") or ""),
                "estimate": True, "outside": False, "unconfirmed": False, "status": "expected", "sample_weeks": weeks,
                "excluded_outliers": len(rows) - len(clean),
                "basis": f"Недельная оценка по категории и счёту за {weeks} полных недель: медиана и медианное "
                         "отклонение, включая недели без расходов. Диапазон описывает историю, не гарантию. "
                         "Сезонность не оценена; полнота импорта не подтверждена."})
            cursor = through + timedelta(days=1)
    return found
