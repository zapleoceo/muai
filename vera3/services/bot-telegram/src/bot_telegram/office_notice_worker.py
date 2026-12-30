"""A closure report that the owner asked for: released by the coordinator, sent as an answer, at once."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime

from vera_shared import flags
from vera_shared.room.office_notice import claim_notice, settle_notice
from vera_shared.telegram_send import classify_send_error

from bot_telegram.office_links import numbered_message

log = logging.getLogger(__name__)


def notice_cutover() -> datetime | None:
    stamp = flags.text("OFFICE_NOTICE_CUTOVER_UTC").strip()
    if not stamp:
        return None
    value = datetime.fromisoformat(stamp)
    if value.tzinfo is None:
        raise ValueError("OFFICE_NOTICE_CUTOVER_UTC requires explicit timezone")
    return value


async def send_next_notice(send: Callable[[str, str], Awaitable[int]], since: datetime) -> bool:
    row = await claim_notice(since)
    if row is None:
        return False
    event_id, body, deadline, task_id, original, number = row
    if deadline is None or deadline <= datetime.now(UTC):
        await settle_notice(event_id, "rejected")
        return True
    try:
        html, plain, _ = numbered_message(body, "main", task_id, number, original, authored=True)
        receipt = await send(html, plain)
    except Exception as exc:
        # Only an explicit definite rejection may be permitted again by the coordinator.
        state = "rejected" if classify_send_error(exc) == "error" else "unknown"
        await settle_notice(event_id, state)
    else:
        if type(receipt) is int and receipt > 0:
            await settle_notice(event_id, "sent", receipt)
        else:
            await settle_notice(event_id, "unknown")
    return True


async def notice_loop(send: Callable[[str, str], Awaitable[int]], since: datetime) -> None:
    while True:
        try:
            await send_next_notice(send, since)
        except Exception as exc:
            log.warning("Office notice pass failed: %s", type(exc).__name__)
        await asyncio.sleep(10)
