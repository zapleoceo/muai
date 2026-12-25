"""По расписанию обновляет текущие курсы."""
from __future__ import annotations

import asyncio
import logging

from dashboard.console.finance import fx_days, fx_service, ledger, same_purchase
from dashboard.console.studio_team import state as st
from dashboard.loops import pause

log = logging.getLogger(__name__)
HOUR = 3600
RETRY = 600


async def tick() -> int:
    report = await fx_service.collect()
    await fx_days.fill(same_purchase.rate_days(await st.rows(ledger.STORE)))
    return RETRY if any(isinstance(v, str) for v in report.values()) else HOUR


async def loop() -> None:
    while True:
        try:
            delay = await tick()
        except Exception as exc:  # noqa: BLE001 — воркер не должен падать
            log.warning("fx worker: %s", type(exc).__name__)
            delay = RETRY
        await pause(delay)
