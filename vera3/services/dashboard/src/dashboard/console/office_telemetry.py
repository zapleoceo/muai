"""Read-only owner dashboard; a bounded periodic sampler stores only totals."""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from typing import Literal

from fastapi import APIRouter, Depends
from sqlalchemy.exc import SQLAlchemyError
from vera_shared.db.engine import get_session
from vera_shared.office.intake_common import office_room
from vera_shared.timeutil import utc_naive_now

from dashboard.console import session
from dashboard.console.office_telemetry_repo import (
    SAMPLE_SECONDS,
    office_telemetry_data,
    record_queue_sample,
)
from dashboard.console.office_telemetry_timing import WINDOWS

router = APIRouter(
    prefix="/console/api/office", dependencies=[Depends(session.require_console)]
)
log = logging.getLogger(__name__)


@router.get("/telemetry")
async def office_telemetry(period: Literal["24h", "7d", "30d"] = "24h") -> dict:
    days, hours = WINDOWS[period]
    now = utc_naive_now()
    async with get_session() as db:
        return await office_telemetry_data(
            db, office_room(), now - timedelta(days=days), now, hours
        )


async def office_telemetry_loop() -> None:
    """One exact count sample per five-minute bucket; gaps stay gaps after restart."""
    while True:
        try:
            async with get_session() as db:
                await record_queue_sample(db, office_room(), utc_naive_now())
        except (SQLAlchemyError, OSError) as error:
            log.warning("Office telemetry sample skipped: %s", type(error).__name__)
        await asyncio.sleep(SAMPLE_SECONDS)
