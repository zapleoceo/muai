"""Недельная оценка переменных расходов по всей подтверждённой истории, без проводок."""
from __future__ import annotations

from bisect import bisect_left
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from statistics import median

from dashboard.console.finance import calendar_facts, confidence, ledger, recurring
from dashboard.console.finance.recurring import Link, Series

HALF_LIFE = 13  # недель: квартал назад весит вдвое меньше, вся история остаётся в расчёте
MIN_WEEKS = 4
MIN_ACTIVE = 3
UNNAMED = "Без категории"
SILENT = 8  # столько недель без покупок — категория закончилась, а не подешевела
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
        if category and record.get("category") == category or name and name == recurring.key(entry["title"]):
            return True
    return False


def _variable(row: dict, series: dict[str, list[Series]], expected: list[dict], paid: dict[int, Link]) -> bool:
    """Обычная трата: не регулярный платёж, не план, не перевод и не черновик банка."""
    return not (row.get("kind") != "expense"
                or row.get("repeat") == "monthly" or calendar_facts._link(row, paid)
                or row.get("status") in ("transfer_hint", "own_transfer")
                or row.get("classification") in ("hold", "declined", "offer", "bill")
                or _regular(row, series) or _planned(row, expected))


def _plain(amount: Decimal, share: Decimal) -> str:
    return format((amount * share).quantize(Decimal("0.01")), "f")


def _regular_sizes(amounts: list[Decimal]) -> Decimal:
    """Потолок обычной покупки. Крупная трата разовая, если похожих на неё меньше трёх."""
    ordered = sorted(amounts)
    typical = median(ordered)
    return max(a for a in ordered if a <= typical * 3 or len(ordered) - bisect_left(ordered, a / 2) >= 3)


def _quantile(pairs: list[tuple[Decimal, Decimal]], part: Decimal) -> Decimal:
    goal, passed = sum((w for _, w in pairs), ZERO) * part, ZERO
    for value, weight in sorted(pairs):
        passed += weight
        if passed >= goal:
            return value
    return max(pairs)[0]


def _weekly(values: list[Decimal]) -> tuple[Decimal, Decimal, Decimal, str]:
    """Средняя неделя с весом свежих недель. Среднее, а не медиана: иначе редкая категория пропадает из баланса."""
    half = Decimal("0.5") ** (Decimal(1) / HALF_LIFE)
    pairs = [(v, half ** (len(values) - 1 - n)) for n, v in enumerate(values)]
    center = sum((v * w for v, w in pairs), ZERO) / sum((w for _, w in pairs), ZERO)
    low, high = min(center, _quantile(pairs, Decimal("0.25"))), max(center, _quantile(pairs, Decimal("0.75")))
    sure = confidence.of_weeks(len(values), sum(v > ZERO for v in values), low, center, high)
    if sure == confidence.LOW:
        low, high = min(values), max(values)
    return low, center, high, sure


def profiles(book: list[dict], expected: list[dict], today: date, *, paid: dict[int, Link] | None = None) -> list[dict]:
    """Обычная неделя по счёту, валюте и категории за всю историю; о редком и коротком честно молчим."""
    paid = paid or {}
    until = _monday(today)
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
        if not _variable(row, series, expected, paid):
            continue
        if row.get("amount") and Decimal(row["amount"]) > ZERO:
            groups[account, currency, category].append(row)
    found = []
    for (account, currency, category), rows in sorted(groups.items()):
        first = _monday(coverage[account, currency]) + timedelta(weeks=1)
        rows = [r for r in rows if date.fromisoformat(r["movement_day"]) >= first]
        if not rows:
            continue
        # До первой покупки категории нулей не было: новая привычка не должна казаться дешевле.
        first = _monday(date.fromisoformat(min(r["movement_day"] for r in rows)))
        weeks = (until - first).days // 7
        if weeks < MIN_WEEKS:
            continue
        label = max(rows, key=lambda row: row["movement_day"])
        limit = _regular_sizes([Decimal(r["amount"]) for r in rows])
        clean = [r for r in rows if Decimal(r["amount"]) <= limit]
        sums: dict[date, Decimal] = defaultdict(Decimal)
        for row in clean:
            sums[_monday(date.fromisoformat(row["movement_day"]))] += Decimal(row["amount"])
        if len(sums) < MIN_ACTIVE or max(sums) < until - timedelta(weeks=SILENT):
            continue
        low, center, high, sure = _weekly([sums.get(first + timedelta(weeks=n), ZERO) for n in range(weeks)])
        found.append({"key": f"irregular:{account}:{currency}:{category}", "category": category or UNNAMED, "currency": currency,
                      "account": label.get("account") or "", "account_id": str(label.get("account_id") or ""),
                      "low": low, "center": center, "high": high, "confidence": sure, "sample_weeks": weeks,
                      "since": first.isoformat(), "excluded_outliers": len(rows) - len(clean)})
    return found


def last_week(book: list[dict], today: date, *, paid: dict[int, Link] | None = None) -> tuple[date, list[tuple[dict, list[dict]]]]:
    """Последняя полная неделя против обычной. Обычная считается по неделям до неё, сама неделя себя не оправдывает."""
    paid = paid or {}
    start = _monday(today) - timedelta(weeks=1)
    series = _series(book, paid, today)
    spent: dict[tuple[str, str, str], list[dict]] = defaultdict(list)
    for row in book:
        if (start <= date.fromisoformat(row["movement_day"]) < start + timedelta(weeks=1)
                and calendar_facts.state(row) == calendar_facts.FACT and row.get("amount")
                and _variable(row, series, [], paid)):
            spent[_group(row)].append(row)
    usual = {p["key"]: p for p in profiles(book, [], start, paid=paid)}
    return start, [(usual.get("irregular:" + ":".join(group), {}), rows) for group, rows in sorted(spent.items())]


def read(book: list[dict], expected: list[dict], month: str, today: date, *, paid: dict[int, Link] | None = None) -> list[dict]:
    """Только будущие недельные окна; редкие категории и короткая история остаются неизвестными."""
    start, end = ledger.period(month)
    if end <= today:
        return []
    expected = [e for e in expected if start.isoformat() <= e["day"] < end.isoformat()]
    found = []
    for item in profiles(book, expected, today, paid=paid):
        cursor = max(start, today + timedelta(days=1))
        while cursor < end:
            through = min(_monday(cursor) + timedelta(days=6), end - timedelta(days=1))
            share = Decimal((through - cursor).days + 1) / 7
            found.append({
                "key": f"{item['key']}:{cursor}",
                "day": cursor.isoformat(), "window_start": cursor.isoformat(), "window_end": through.isoformat(),
                "title": item["category"], "kind": "Нерегулярные расходы", "classification": "irregular",
                "direction": "out", "amount": _plain(item["center"], share), "min": _plain(item["low"], share),
                "max": _plain(item["high"], share),
                "estimate": True, "outside": False, "unconfirmed": False, "status": "expected",
                **{k: item[k] for k in ("currency", "account", "account_id", "category", "confidence", "sample_weeks",
                                        "excluded_outliers")},
                "basis": f"Средняя неделя по категории и счёту за {item['sample_weeks']} полных недель, свежие весят больше, "
                         "недели без расходов учтены. Диапазон описывает историю, не гарантию. "
                         "Сезонность не оценена; полнота импорта не подтверждена" + confidence.said(item["confidence"])})
            cursor = through + timedelta(days=1)
    return found
