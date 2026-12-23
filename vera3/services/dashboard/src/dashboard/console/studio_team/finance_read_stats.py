"""Счётчики чтения Финансов при FINANCE_READ=shadow|pg_fallback: документ на режим и день, без сумм и текстов.

Журнал пульта для этого не годится: INFO в нём не виден, а при выкладке он пропадает вместе с контейнером.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Literal

from dashboard.console.studio_team import state as st

log = logging.getLogger("dashboard.finance_read")
STORE = "finance_read_stats"
TIMEOUT_S = 2.0
Outcome = Literal["same", "differ", "table", "stale", "error"]
OUTCOMES: tuple[Outcome, ...] = ("same", "differ", "table", "stale", "error")
PROBLEMS = ("differ", "stale", "error")


async def record(mode: str, outcome: Outcome, *, differ: int = 0, error: str | None = None) -> None:
    """Сбой счётчика не ломает страницу: ответ уже прочитан."""
    try:
        async with asyncio.timeout(TIMEOUT_S), st.atomic():
            day, now = datetime.now(st.TZ).date().isoformat(), st.clock()
            key = f"{mode}:{day}"
            doc = await st.find(STORE, key) or {
                "mode": mode, "day": day, "first_at": now, "documents_differ": 0, **dict.fromkeys(OUTCOMES, 0)}
            doc[outcome] += 1
            doc["documents_differ"] += differ
            doc["at"] = now
            if outcome in PROBLEMS:
                doc["last_problem"] = {"at": now, "outcome": outcome, "error": error}
            await st.put(STORE, key, doc)
    except Exception as exc:  # noqa: BLE001 — счётчик вторичен, страница важнее
        log.warning("finance_read stats not saved: %s", type(exc).__name__)
