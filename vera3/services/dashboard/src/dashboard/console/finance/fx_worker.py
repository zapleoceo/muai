"""Раз в сутки: курс Монобанка на сегодня и дозаполнение пропусков истории."""
from __future__ import annotations

import asyncio
import logging

from dashboard.console.finance import fx_service, fx_sources

log = logging.getLogger(__name__)
DAY = 24 * 3600
RETRY = 1800


async def tick() -> int:
    try:
        await fx_service.collect_today()
        report = await fx_service.backfill()
    except fx_sources.FAILURES as exc:
        log.warning("fx refresh: %s", type(exc).__name__)
        return RETRY
    failed = [k for k, v in report.items() if isinstance(v, str)]
    return RETRY if failed else DAY


async def loop() -> None:
    while True:
        try:
            delay = await tick()
        except Exception as exc:  # noqa: BLE001 — воркер не должен падать
            log.warning("fx worker: %s", type(exc).__name__)
            delay = RETRY
        await asyncio.sleep(delay)
