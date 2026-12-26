"""Только агрегаты и метаданные Офиса; ни одного тела, заголовка или текста вопроса."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from dashboard.console.office_telemetry_current import _current, _tasks
from dashboard.console.office_telemetry_flow import _flow
from dashboard.console.office_telemetry_leases import _leases
from dashboard.console.office_telemetry_samples import (
    SAMPLE_SECONDS,
    _history,
    _period_metrics,
)
from dashboard.console.office_telemetry_timing import at_iso
from dashboard.console.office_telemetry_work_repo import work_data


async def office_telemetry_data(
    db: AsyncSession, room: str, start: datetime, now: datetime, hours: int
) -> dict[str, Any]:
    tasks = await _tasks(db, room, start)
    by_id = {t.task_id: t for t in tasks}
    current = await _current(db, room, now, tasks)
    history = await _history(db, room, start, now)
    inbox, task_flow, flow_limited = await _flow(
        db, room, start, now, by_id, hours
    )
    return {
        "start": at_iso(start),
        "now": at_iso(now),
        "sample_seconds": SAMPLE_SECONDS,
        "current": current,
        "observations": history,
        "period_metrics": _period_metrics(history, inbox, task_flow, start, now, flow_limited),
        "inbox_flow": inbox,
        "task_flow": task_flow,
        "flow_truncated": flow_limited,
        "leases": await _leases(db, room, start, now, by_id),
        "work": await work_data(db, room, start, now, by_id),
    }
