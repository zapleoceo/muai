"""Forecast only independently evidenced café payouts; never create ledger income."""
from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from statistics import median

from vera_shared.finance.plan_rules import add_months, due_day

from dashboard.console.finance import purpose

HISTORY_MONTHS = 12
MIN_MONTHS = 3
RECENT_MONTHS = 3
ZERO = Decimal(0)


def _proven(row: dict) -> bool:
    # poster_rows.item sets income only for a live, owned positive DIVIDEND with
    # verified full payee proof, or a separately confirmed purpose. Ownership alone is not proof.
    return (row.get("origin") == "deposit" and row.get("kind") == "dividend"
            and (row.get("dividend_forecast_confirmed") is True or row.get("poster_direction") == "income")
            and row.get("status") == "reference"
            and row.get("account_owner") == "self" and bool(row.get("currency"))
            and Decimal(row.get("amount") or "0") > ZERO)


def _possible_duplicate(row: dict, booked: list[dict]) -> bool:
    if row.get("match"):
        return True
    at = date.fromisoformat(row["movement_day"])
    return any(other.get("currency") == row["currency"]
               and Decimal(other.get("amount") or "0") == Decimal(row["amount"])
               and abs((date.fromisoformat(other["movement_day"]) - at).days) <= 3
               for other in booked)


def _dividend_purpose(row: dict) -> bool:
    text = " ".join(str(row.get(field) or "") for field in ("title", "category", "explanation"))
    said = " ".join(str(tx.get(field) or "") for tx in (row.get("txs") or [])
                    for field in ("description", "explanation"))
    return purpose.of(f"{text} {said}") == purpose.DIVIDEND


def read(book: list[dict], expected: list[dict], months: list[str], today: date) -> list[dict]:
    """Positive proven months in a bounded complete history support only a low-confidence interval."""
    booked = [row for row in book if row.get("origin") in ("ledger", "statement", "candidate")
              and row.get("kind") == "income" and row.get("movement_day")
              and not row.get("outside_owner") and row.get("account_owner") != "other"]
    samples: dict[str, dict[str, list[dict]]] = defaultdict(lambda: defaultdict(list))
    observed: set[tuple[str, str]] = set()
    for row in book:
        if _proven(row):
            samples[row["currency"]][row["movement_day"][:7]].append(row)
        # An owned reference in the target month may already be the payout,
        # even if purpose proof is still missing. Do not forecast it again.
        if (row.get("origin") == "deposit" and row.get("kind") == "dividend"
                and row.get("account_owner") == "self" and row.get("status") == "reference"):
            observed.add((row["currency"], row["movement_day"][:7]))
    today_month = today.isoformat()[:7]
    complete = [add_months(today_month, -n) for n in range(1, HISTORY_MONTHS + 1)]
    found = []
    for currency, periods in samples.items():
        history = sorted(key for key in complete if key in periods)
        if len(history) < MIN_MONTHS:
            continue
        for month in months:
            if (month < today_month or (currency, month) in observed
                    or history[-1] < add_months(month, -RECENT_MONTHS)):
                continue
            rows = [row for key in history for row in periods[key]]
            # If any matched or potentially matching bank income exists, let the ordinary
            # ledger forecast decide. Do not estimate another inflow from the reference.
            if any(_possible_duplicate(row, booked) for row in rows):
                continue
            if any(e.get("direction") == "in" and e.get("currency") == currency
                   and _dividend_purpose(e) and e.get("day", "")[:7] == month for e in expected):
                continue
            if any(e.get("currency") == currency and _dividend_purpose(e)
                   and e["movement_day"][:7] == month for e in booked):
                continue
            totals = [sum((Decimal(row["amount"]) for row in periods[key]), ZERO) for key in history]
            start = max(date.fromisoformat(month + "-01"), today + timedelta(days=1))
            end = due_day(month, 31)
            if start > end:
                continue
            found.append({
                "key": f"dividend-estimate:{currency}:{month}", "day": end.isoformat(),
                "due_start": start.isoformat(), "due_end": end.isoformat(), "timing_window": True,
                "floating": True, "kind": "Оценка дивидендов",
                "title": "Дивиденды кафе", "direction": "in", "currency": currency,
                "amount": str(median(totals)), "min": "0", "max": str(max(totals)),
                "estimate": True, "unconfirmed": False, "outside": False, "status": "expected",
                "account_id": None, "confidence": "low", "category": purpose.DIVIDEND,
                "evidence_months": len(history), "latest_evidence_month": history[-1],
                "basis": (f"Подтверждённые выплаты в {len(history)} из {HISTORY_MONTHS} завершённых месяцев,"
                          f" последние в {history[-1]}; прочие месяцы неизвестны, не ноль."
                          " Окно срока, не обещанная дата."),
            })
    return found


def unresolved(book: list[dict]) -> int:
    """A recorded ownership decision alone does not verify a dividend payout."""
    return sum(row.get("origin") == "deposit" and row.get("kind") == "dividend"
               and row.get("account_owner") == "self" and row.get("status") == "reference"
               and not _proven(row) for row in book)
