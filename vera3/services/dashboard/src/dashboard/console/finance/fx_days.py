"""Курс дня для сверки письма в одной валюте со списанием в другой. День записывается один раз и больше не меняется."""
from __future__ import annotations

import logging
from collections.abc import Mapping
from decimal import Decimal

from dashboard.console.finance import fx_sources as src
from dashboard.console.finance import ledger, same_purchase
from dashboard.console.studio_team import state as st

log = logging.getLogger(__name__)
STORE = "finance_fx_day"
Days = Mapping[str, Mapping[str, str]]


async def load() -> Days:
    return {doc["id"]: doc["usd"] for doc in await st.rows(STORE)}


def rate(days: Days, day: str, base: str, quote: str) -> Decimal | None:
    """Сколько `quote` стоил один `base` в этот день. Курса дня нет — `None`, соседний не подставляется."""
    known = {"USD": "1", **days.get(day, {})}
    return Decimal(known[quote]) / Decimal(known[base]) if base in known and quote in known else None


def wanted(book: list[dict]) -> set[str]:
    """Дни писем, у чьего счёта есть списания в другой валюте."""
    rows = [r for r in book if same_purchase.live(r) and r.get("account")]
    spent = {(r["account"].casefold(), r["currency"]) for r in rows if not same_purchase.letter(r)}
    return {same_purchase.day_of(r) for r in rows if same_purchase.letter(r)
            and any(name == r["account"].casefold() and code != r["currency"] for name, code in spent)}


async def fill() -> int:
    """Дочитывает недостающие дни. Не ответил источник — день попробует следующий проход."""
    missing = wanted(await st.rows(ledger.STORE)) - (await load()).keys()
    saved = 0
    for day in sorted(missing):
        try:
            found = await src.usd_on(day)
        except src.FAILURES as exc:
            log.warning("fx day: %s", type(exc).__name__)
            continue
        await st.put(STORE, day, {"usd": found})
        saved += 1
    return saved
