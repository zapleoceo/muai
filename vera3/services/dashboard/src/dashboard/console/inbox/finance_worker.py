"""Раз в минуту переносит новые операции Финансов во Входящие, пока включён FINANCE_INBOX=on."""
from __future__ import annotations

import asyncio
import logging

from vera_shared.inbox import finance_intake
from vera_shared.inbox.finance_source import FinanceSource, enabled

from dashboard.console.finance import scope
from dashboard.loops import pause

log = logging.getLogger(__name__)
EVERY = 60


async def tick() -> int:
    return await finance_intake.run_once(FinanceSource(scope.confirmed_refs)) if enabled() else 0


async def loop() -> None:
    while True:
        try:
            await tick()
        except Exception as exc:  # noqa: BLE001 — воркер не должен падать; текст ошибки может нести суммы
            log.warning("finance inbox: %s", type(exc).__name__)
        await pause(EVERY)
