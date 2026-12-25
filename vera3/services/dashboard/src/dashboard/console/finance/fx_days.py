"""Курс дня для сверки письма в одной валюте со списанием в другой. День записывается один раз и больше не меняется."""
from __future__ import annotations

import logging
from collections.abc import Mapping
from decimal import Decimal

from dashboard.console.finance import fx_sources as src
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


async def fill(wanted: set[str]) -> int:
    """Дочитывает недостающие дни. Не ответил источник — день попробует следующий проход."""
    saved = 0
    for day in sorted(wanted - (await load()).keys()):
        try:
            found = await src.usd_on(day)
        except src.FAILURES as exc:
            log.warning("fx day: %s", type(exc).__name__)
            continue
        await st.put(STORE, day, {"usd": found})
        saved += 1
    return saved
