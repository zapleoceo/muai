"""Дневные снимки оценок в KV: один документ на день, журнал и планы не меняются."""
from __future__ import annotations

from datetime import date, timedelta

from dashboard.console.studio_team import state as st

STORE = "finance_estimates"


async def saved_on(today: date) -> str | None:
    """Последний снимок. До ночного прохода последним остаётся вчерашний, старше — значит проход не работает."""
    for day in (today, today - timedelta(days=1)):
        if await st.find(STORE, day.isoformat()):
            return day.isoformat()
    return None


async def save(today: date, items: list[dict]) -> bool:
    day = today.isoformat()
    async with st.atomic():
        if await st.find(STORE, day):
            return False
        await st.put(STORE, day, {"id": day, "as_of_day": day, "items": items})
    return True
