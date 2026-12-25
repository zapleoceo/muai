"""Deliveries of Office cards next to the intake: a slow card must not delay a new input."""
from __future__ import annotations

import asyncio
import logging

from dashboard.console.inbox import jobs, server

log = logging.getLogger(__name__)
# The service has four database connections for everything, so the intake keeps the larger part.
DELIVERY_PARALLEL = 2
IDLE_S = 2


async def _deliver(allowed: asyncio.Event) -> None:
    while True:
        await allowed.wait()
        worked = False
        try:
            worked = await server.run_one(jobs.DELIVERY, server_dispatcher=True)
        except Exception as exc:
            log.warning("delivery pass failed: %s", type(exc).__name__)
        if not worked:
            await asyncio.sleep(IDLE_S)


def start_deliveries(allowed: asyncio.Event) -> list[asyncio.Task[None]]:
    """The caller clears `allowed` for a pause and cancels the tasks at the end.

    A cancelled delivery rolls back, its ticket is taken again when the lease runs out."""
    return [asyncio.create_task(_deliver(allowed)) for _ in range(DELIVERY_PARALLEL)]
