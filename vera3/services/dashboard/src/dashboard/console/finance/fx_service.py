"""Сбор текущих курсов в fx_rates. Сбой одного источника не мешает остальным."""
from __future__ import annotations

import logging

from dashboard.console.finance import fx_repo, ledger
from dashboard.console.finance import fx_sources as src

log = logging.getLogger(__name__)


async def collect() -> dict:
    report: dict = {}
    for name, job in (("monobank", src.monobank), ("currency-api", src.usd_vnd), ("bybit", src.bybit)):
        try:
            report[name] = await fx_repo.upsert(ledger.today(), await job())
        except src.FAILURES as exc:
            log.warning("fx %s: %s", name, type(exc).__name__)
            report[name] = f"ошибка: {type(exc).__name__}"
    return report
