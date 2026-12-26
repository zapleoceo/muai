"""Read-only owner dashboard; a bounded periodic sampler stores only totals."""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.exc import SQLAlchemyError
from vera_shared.db.engine import get_session
from vera_shared.office.intake_common import office_room
from vera_shared.room.stall_scope import excluded_projects
from vera_shared.timeutil import utc_naive_now

from dashboard.console import session
from dashboard.console.card_accounting import card_accounting
from dashboard.console.card_tokens import STAGES
from dashboard.console.office_accounting import office_accounting
from dashboard.console.office_telemetry_repo import office_telemetry_data
from dashboard.console.office_telemetry_samples import (
    SAMPLE_SECONDS,
    record_queue_sample,
)
from dashboard.console.office_telemetry_snapshot import Snapshots
from dashboard.console.office_telemetry_timing import WINDOWS
from dashboard.loops import pause

router = APIRouter(
    prefix="/console/api/office", dependencies=[Depends(session.require_console)]
)
log = logging.getLogger(__name__)
snapshots = Snapshots(SAMPLE_SECONDS)
Name = Annotated[str | None, Query(max_length=128)]


@router.get("/telemetry")
async def office_telemetry(period: Literal["24h", "7d", "30d"] = "24h") -> dict:
    """`now` in the answer is the moment of the snapshot."""
    days, hours = WINDOWS[period]
    room = office_room()

    async def build() -> dict:
        now = utc_naive_now()
        async with get_session() as db:
            return await office_telemetry_data(db, room, now - timedelta(days=days), now, hours)

    # Everything that decides whose cards are inside: the room and the projects kept off the board.
    return await snapshots.get((room, excluded_projects(), period), build)


@router.get("/accounting")
async def office_accounting_report(period: Literal["24h", "7d", "30d"] = "7d", agent: Name = None,
                                   stage: Literal[STAGES] | None = None, project: Name = None) -> dict:
    now = utc_naive_now()
    async with get_session() as db:
        return await office_accounting(db, office_room(), now - timedelta(days=WINDOWS[period][0]), now,
                                       agent=agent, stage=stage, project=project)


@router.get("/accounting/card")
async def office_card_accounting(room: Annotated[str, Query(max_length=64)],
                                 task_id: Annotated[str, Query(max_length=128)]) -> dict:
    async with get_session() as db:
        found = await card_accounting(db, room, task_id, utc_naive_now())
    if found is None:
        raise HTTPException(404, "Карточка не найдена")
    return found


async def office_telemetry_loop() -> None:
    """One exact count sample per five-minute bucket; gaps stay gaps after restart."""
    while True:
        try:
            async with get_session() as db:
                await record_queue_sample(db, office_room(), utc_naive_now())
        except (SQLAlchemyError, OSError) as error:
            log.warning("Office telemetry sample skipped: %s", type(error).__name__)
        await pause(SAMPLE_SECONDS)
