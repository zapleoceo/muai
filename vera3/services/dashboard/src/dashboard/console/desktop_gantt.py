"""Recent Room task intervals for the desktop, based on the Room journal."""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta
from typing import Literal

from pydantic import BaseModel
from sqlalchemy import or_, select
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.intake_common import office_room
from vera_shared.redact_view import redact_view
from vera_shared.timeutil import utc_naive_now

from dashboard import tasks_repo
from dashboard.console.areas import PERSONAL, area_of, load_rules
from dashboard.tasks_gantt import KIND_LABELS
from dashboard.tasks_service import plan_of, segments_of

Period = Literal["day", "week"]
WINDOW = {"day": timedelta(days=1), "week": timedelta(days=7)}
ROW_LIMIT = 24


class Bar(BaseModel):
    start: datetime
    end: datetime
    kind: str
    label: str
    actor: str = ""


class TaskLane(BaseModel):
    room: str
    task_id: str
    title: str
    status: str
    bars: list[Bar]


class DesktopGantt(BaseModel):
    start: datetime
    end: datetime
    now: datetime
    items: list[TaskLane]


async def desktop_gantt(period: Period = "day") -> DesktopGantt:
    now = utc_naive_now()
    start, end = now - WINDOW[period], now + WINDOW[period] / 6
    rules = load_rules()
    task = RoomTaskRow
    query = select(task).where(
        task.room == office_room(),
        or_(task.updated_at >= start, task.lease_until > now,
            (task.plan_start < end) & (task.plan_end > start)),
    ).order_by(task.updated_at.desc(), task.task_id)
    async with get_session() as db:
        recent = [row for row in await db.scalars(query)
                  if area_of(row, rules) == PERSONAL and redact_view(row.task_id) == row.task_id][:ROW_LIMIT * 2]
        events = await tasks_repo.events_of_tasks(db, [(row.room, row.task_id) for row in recent])
    by_task = defaultdict(list)
    for event in events:
        by_task[event.room, event.task_id].append(event)

    lanes = []
    for row in recent:
        bars = [Bar(start=s.start, end=s.end, kind=s.kind, label=KIND_LABELS[s.kind],
                    actor=redact_view(s.session or s.agent))
                for s in segments_of(row, by_task[row.room, row.task_id], now)
                if s.end > start and s.start < end]
        if (plan := plan_of(row)) and plan[1] > start and plan[0] < end:
            bars.append(Bar(start=plan[0], end=plan[1], kind="plan", label="план"))
        if bars:
            lanes.append(TaskLane(room=row.room, task_id=row.task_id,
                                  title=redact_view(row.title or row.task_id), status=row.status, bars=bars))
    lanes = lanes[:ROW_LIMIT]
    if not any(bar.end > now for lane in lanes for bar in lane.bars):
        end = now
    return DesktopGantt(start=start, end=end, now=now, items=lanes)
