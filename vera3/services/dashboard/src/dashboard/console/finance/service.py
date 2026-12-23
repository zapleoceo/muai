"""vera3-finance: Mono and Bybit sync outside the console process (T1 §8.4). Run: python -m dashboard.console.finance.service"""
from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path

from vera_shared.db.engine import close_engine, init_engine

from dashboard.console.finance import bybit_worker, explain_worker, fx_worker, mono_sync
from dashboard.console.financier import flag as financier_flag
from dashboard.console.financier import service as financier

log = logging.getLogger(__name__)
HEARTBEAT = Path(os.getenv("FINANCE_HEARTBEAT", "/tmp/finance-alive"))
HEARTBEAT_EVERY = 60


def runs_in_console() -> bool:
    """FINANCE_SYNC=inproc (default) keeps the loops in the console; service moves them here."""
    return os.getenv("FINANCE_SYNC", "inproc") != "service"


async def _heartbeat() -> None:
    while True:
        await asyncio.to_thread(HEARTBEAT.touch)
        await asyncio.sleep(HEARTBEAT_EVERY)


async def _refuse() -> None:
    """Stay idle and unhealthy: leaving the process would only make Docker restart it in a loop."""
    await asyncio.to_thread(HEARTBEAT.unlink, missing_ok=True)
    log.error("vera3-finance starts no loops: FINANCE_SYNC is not 'service', so the console runs them. "
              "Set FINANCE_SYNC=service and recreate dashboard first, then finance.")
    await asyncio.Event().wait()


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if runs_in_console():
        await _refuse()
        return
    await init_engine()
    try:
        # Connect in the console cannot wake this process; the Bybit loop rechecks at least every 15 minutes.
        review = [financier.loop()] if financier_flag.enabled() else []
        await asyncio.gather(
            _heartbeat(), bybit_worker.loop(asyncio.Event(), ledger=True), mono_sync.loop(), fx_worker.loop(),
            explain_worker.loop(),
            *review,
        )
    finally:
        await close_engine()


if __name__ == "__main__":
    asyncio.run(main())
