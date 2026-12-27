"""Deliveries of Office cards next to the intake: a slow card must not delay a new input."""
from __future__ import annotations

import asyncio
import logging

from server_dispatcher.runtime import DeliverOne

log = logging.getLogger(__name__)
# One at a time: two passes would both see the same executor as free and give it both cards.
DELIVERY_PARALLEL = 1
IDLE_S = 2


async def _deliver(allowed: asyncio.Event, deliver_one: DeliverOne) -> None:
    while True:
        await allowed.wait()
        worked = False
        try:
            worked = await deliver_one()
        except Exception as exc:
            log.warning("delivery pass failed: %s", type(exc).__name__)
        if not worked:
            await asyncio.sleep(IDLE_S)


def start_deliveries(allowed: asyncio.Event, deliver_one: DeliverOne) -> list[asyncio.Task[None]]:
    """The caller clears `allowed` for a pause and cancels the tasks at the end.

    A cancelled delivery rolls back, its ticket is taken again when the lease runs out."""
    return [asyncio.create_task(_deliver(allowed, deliver_one)) for _ in range(DELIVERY_PARALLEL)]
