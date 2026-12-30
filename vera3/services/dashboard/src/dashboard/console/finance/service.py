"""vera3-finance: Mono and Bybit sync outside the console process (T1 §8.4). Run: python -m dashboard.console.finance.service"""
from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path

from vera_shared import flags
from vera_shared.db.engine import close_engine, init_engine

from dashboard.console.finance import (
    bybit_worker,
    explain_worker,
    fx_worker,
    letter_post,
    mono_sync,
    poster_sync,
)

HEARTBEAT = Path(os.getenv("FINANCE_HEARTBEAT", "/tmp/finance-alive"))
HEARTBEAT_EVERY = 60


def runs_in_console() -> bool:
    """FINANCE_SYNC=inproc (default) keeps the loops in the console; service moves them here."""
    return flags.mode("FINANCE_SYNC") != "service"


async def _heartbeat() -> None:
    while True:
        await asyncio.to_thread(HEARTBEAT.touch)
        await asyncio.sleep(HEARTBEAT_EVERY)


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    await init_engine()
    try:
        # Connect in the console cannot wake this process; the Bybit loop rechecks at least every 15 minutes.
        await asyncio.gather(
            _heartbeat(), bybit_worker.loop(asyncio.Event(), ledger=True), mono_sync.loop(), fx_worker.loop(),
            explain_worker.loop(), poster_sync.loop(), letter_post.loop(),
        )
    finally:
        await close_engine()


if __name__ == "__main__":
    asyncio.run(main())
