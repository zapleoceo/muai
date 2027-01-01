"""Hourly Bybit reads. Persist scheduling across dashboard replicas and restarts."""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import timedelta

from vera_shared import flags

from dashboard.console.finance import (
    bybit,
    bybit_guard,
    bybit_ledger,
    bybit_setup,
    bybit_sync,
    ledger,
)
from dashboard.console.studio_team import state as st
from dashboard.loops import pause

log = logging.getLogger(__name__)
STORE = "finance_bybit_schedule"
HOUR = 3600
RETRY = 300
LEDGER_EVERY = 900
LEDGER_BUDGET = 240
LEDGER_DELAY = 60
LEDGER_FLAG = "FINANCE_BYBIT_LEDGER"
FUNDING_FLAG = "FINANCE_BYBIT_FUNDING_PAY"
FUNDING_PAY = "funding_pay"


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
    if bybit_sync.UNREAD.intersection(result["errors"]):
        return RETRY  # the month goes on from the page where it stopped, while its pages are still good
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
                delay = min(delay, await _run(scope, previous.strftime("%Y-%m"), 24 * HOUR))
            except Exception as exc:
                log.warning("Bybit rollover: %s", type(exc).__name__)
                delay = min(delay, RETRY)
        return delay


def all_sources() -> bool:
    """The full history: by the ledger flag, or always in vera3-finance (FINANCE_SYNC=service)."""
    return flags.on(LEDGER_FLAG) or flags.mode("FINANCE_SYNC") == "service"


async def ledger_tick() -> None:
    async with bybit_setup.active(), asyncio.timeout(LEDGER_BUDGET):
        try:
            await bybit_ledger.sync(None if all_sources() else frozenset({FUNDING_PAY}))
        except bybit_guard.Busy:
            log.warning("Bybit ledger: the key or the position is busy, the next pass continues")


def ledger_enabled() -> bool:
    """One history task in the console: the full ledger, or Bybit Pay alone (on by default, explicit off stops it)."""
    return flags.on(LEDGER_FLAG) or flags.on(FUNDING_FLAG)


async def ledger_loop() -> None:
    """History reads of the console in their own task: a long backfill must not delay the card or Mono loops."""
    await pause(LEDGER_DELAY)  # the card read goes first: Bybit limits the rate per key
    while True:
        try:
            await ledger_tick()
        except Exception as exc:
            log.warning("Bybit ledger: %s", type(exc).__name__)
        await pause(LEDGER_EVERY)


async def loop(wake: asyncio.Event, ledger: bool = False) -> None:
    """ledger=True only in vera3-finance; the console runs `ledger_loop` beside this loop."""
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
        await pause(delay, wake)
