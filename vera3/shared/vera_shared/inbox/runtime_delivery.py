"""Take one durable delivery ticket without loading either service."""

from __future__ import annotations

import asyncio
import logging

from vera_shared.inbox import jobs
from vera_shared.inbox.delivery import delivery
from vera_shared.inbox.limits import DELIVERY

log = logging.getLogger(__name__)


async def run_one(*, server_dispatcher: bool = False) -> bool:
    ticket = await jobs.reserve(DELIVERY)
    if not ticket:
        return False
    try:
        async with asyncio.timeout(10):
            await delivery.deliver(ticket, server_dispatcher=server_dispatcher)
    except Exception as exc:
        await jobs.retry(DELIVERY, ticket, exc)
        log.warning("inbox job retry: %s", type(exc).__name__)
    return True
