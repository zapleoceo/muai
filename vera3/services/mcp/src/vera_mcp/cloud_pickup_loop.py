"""Cloud pickup runs independently of client event delivery."""
from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator

from vera_shared.office.cloud_pickup import pickup_pass

log = logging.getLogger(__name__)
POLL_S = 5.0


async def run_forever() -> None:
    while True:
        try:
            await pickup_pass()
        except Exception:
            log.exception("office cloud pickup: pass failed")
        await asyncio.sleep(POLL_S)


@contextlib.asynccontextmanager
async def cloud_pickup_running() -> AsyncIterator[None]:
    task = asyncio.create_task(run_forever(), name="office-cloud-pickup")
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
