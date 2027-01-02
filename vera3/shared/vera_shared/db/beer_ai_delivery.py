"""Durable daily channel reservation at the last send gate; no new access or table."""
from __future__ import annotations

from datetime import date, datetime, timedelta

from vera_shared import beer_ai
from vera_shared.db import studio_state


async def occupied(edition: str, moment: datetime) -> bool:
    """A different edition attempted today, or yesterday's send still has no receipt.

    The latter is conservative across midnight; no second edition is published
    while an earlier network attempt may have crossed the civil-day boundary.
    """
    day = beer_ai.publication_day(moment)
    row = await studio_state.find(beer_ai.DAY_SEND_KIND, day)
    if row is not None and row.get("edition") != edition:
        return True
    previous = (date.fromisoformat(day) - timedelta(days=1)).isoformat()
    prior = await studio_state.find(beer_ai.DAY_SEND_KIND, previous)
    return prior is not None and prior.get("edition") != edition and not prior.get("confirmed_at")


async def reserve(edition: str, pending_id: str, moment: datetime) -> bool:
    """One persistent reservation, even if Telegram's outcome is unknown or the process restarts."""
    day = beer_ai.publication_day(moment)
    async with studio_state.atomic():
        row = await studio_state.find(beer_ai.DAY_SEND_KIND, day)
        if row is not None:
            return row.get("edition") == edition and row.get("pending") == pending_id
        if await occupied(edition, moment):
            return False
        await studio_state.put(beer_ai.DAY_SEND_KIND, day, {
            "edition": edition, "pending": pending_id, "date": day, "at": moment.isoformat(),
        })
        return True


async def confirm(pending_id: str, moment: datetime) -> None:
    """Keep the confirmed completion day too, even when the send crossed midnight."""
    day = beer_ai.publication_day(moment)
    previous = (date.fromisoformat(day) - timedelta(days=1)).isoformat()
    async with studio_state.atomic():
        for attempt_day in (day, previous):
            row = await studio_state.find(beer_ai.DAY_SEND_KIND, attempt_day)
            if row and row.get("pending") == pending_id:
                confirmed = {**row, "confirmed_at": moment.isoformat()}
                await studio_state.put(beer_ai.DAY_SEND_KIND, attempt_day, confirmed)
                if attempt_day != day and not await studio_state.find(beer_ai.DAY_SEND_KIND, day):
                    await studio_state.put(beer_ai.DAY_SEND_KIND, day, {**confirmed, "date": day})
                return
