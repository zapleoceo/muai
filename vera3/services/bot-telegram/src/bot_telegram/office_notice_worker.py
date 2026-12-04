"""Single owner sender for verified Office closure reports."""
from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from html import escape

from vera_shared.room.office_notice import claim_notice, settle_notice
from vera_shared.room.office_room_permit import import_room_permits
from vera_shared.voice_help.delivery_claim import classify_send_error

log = logging.getLogger(__name__)


def notice_cutover() -> datetime | None:
    stamp = os.getenv("OFFICE_NOTICE_CUTOVER_UTC", "").strip()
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
    event_id, body, deadline = row
    if deadline <= datetime.now(UTC):
        await settle_notice(event_id, "rejected")
        return True
    try:
        receipt = await send(escape(body, quote=False), body)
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


def room_permits_enabled() -> bool:
    return os.getenv("OFFICE_NOTICE_ROOM_PERMITS", "").strip() == "1"


async def notice_once(send: Callable[[str, str], Awaitable[int]], since: datetime) -> bool:
    if room_permits_enabled():
        await import_room_permits(since)
    return await send_next_notice(send, since)


async def notice_loop(send: Callable[[str, str], Awaitable[int]], since: datetime) -> None:
    while True:
        try:
            await notice_once(send, since)
        except Exception as exc:
            log.warning("Office notice pass failed: %s", type(exc).__name__)
        await asyncio.sleep(10)
