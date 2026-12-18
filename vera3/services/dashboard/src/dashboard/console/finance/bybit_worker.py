"""Hourly Bybit reads. Persist scheduling across dashboard replicas and restarts."""
from __future__ import annotations

import asyncio
import logging
import time
from contextlib import suppress
from datetime import timedelta

from dashboard.console.finance import (
    bybit,
    bybit_ledger,
    bybit_setup,
    bybit_sync,
    ledger,
)
from dashboard.console.studio_team import state as st

log = logging.getLogger(__name__)
STORE = "finance_bybit_schedule"
HOUR = 3600
RETRY = 300
LEDGER_EVERY = 900
LEDGER_BUDGET = 240


async def _run(scope: str, month: str, interval: int) -> int:
    key = f"{scope}/{month}"
    async with st.atomic():
        now = int(time.time())
        record = await st.find(STORE, key)
        if record and record["due"] > now:
            return record["due"] - now
        # A crash releases the reservation automatically at the retry deadline.
        await st.put(STORE, key, {"due": now + RETRY})
    async with asyncio.timeout(RETRY - 30):
        result = await bybit_sync.sync(month, rollover=interval > HOUR)
    if not result["configured"] or result["scope"] is None:
        return RETRY
    async with st.atomic():
        await st.put(STORE, key, {"due": int(time.time()) + interval})
    return interval


async def tick() -> int:
    async with bybit_setup.active():
        scope = bybit.account_scope()
        if not scope:
            return RETRY
        today = ledger.today()
        delay = await _run(scope, today.strftime("%Y-%m"), HOUR)
        if today.day <= 2:
            # Recheck late settlements once per day; always leave the current
            # month's report visible even if the rollover request failed.
            previous = today.replace(day=1) - timedelta(days=1)
            try:
                await _run(scope, previous.strftime("%Y-%m"), 24 * HOUR)
            except Exception as exc:
                log.warning("Bybit rollover: %s", type(exc).__name__)
        return delay


async def ledger_tick() -> None:
    async with bybit_setup.active(), asyncio.timeout(LEDGER_BUDGET):
        await bybit_ledger.sync()


async def loop(wake: asyncio.Event, ledger: bool = False) -> None:
    """ledger=True only in vera3-finance: the new history reads start with the service, not with the console."""
    ledger_at = -float(LEDGER_EVERY)
    while True:
        wake.clear()
        try:
            delay = await tick()
        except Exception as exc:
            log.warning("Bybit refresh: %s", type(exc).__name__)
            delay = RETRY
        if ledger and time.monotonic() - ledger_at >= LEDGER_EVERY:
            ledger_at = time.monotonic()
            try:
                await ledger_tick()
            except Exception as exc:
                log.warning("Bybit ledger: %s", type(exc).__name__)
            delay = min(delay, LEDGER_EVERY)
        with suppress(TimeoutError):
            await asyncio.wait_for(wake.wait(), timeout=delay)
