"""Recent Room task intervals and events for the desktop, based on the Room journal."""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta
from typing import Literal

from pydantic import BaseModel
from sqlalchemy import case, or_, select
from sqlalchemy.orm import load_only
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.office.intake_common import office_room
from vera_shared.redact_view import redact_view
from vera_shared.room.intervals import (
    BLOCKED,
    HELD,
    PAUSED,
    RESERVED,
    REVIEW,
    RUNNING,
    UNKNOWN,
    WAITING,
    WORK,
)
from vera_shared.room.work_start import start_marks
from vera_shared.timeutil import utc_naive_now

from dashboard.console.areas import PERSONAL, area_of, load_rules
from dashboard.console.gantt_marks import Mark, loose_marks, marks_of
from dashboard.tasks_service import plan_of, segments_of

Period = Literal["hour", "day", "week", "month", "quarter", "year"]
WINDOW = {
    "hour": timedelta(hours=1), "day": timedelta(days=1), "week": timedelta(days=7),
    "month": timedelta(days=30), "quarter": timedelta(days=90), "year": timedelta(days=365),
}
ROW_LIMIT = 24
#: что делал исполнитель: сейчас и раньше
PHRASES = {
    WORK: ("делал", "делал"), RUNNING: ("делает", "делал"), PAUSED: ("перерыв", "перерыв"),
    HELD: ("держит задачу, о работе не отметился", "держал задачу, о работе не отметился"),
    RESERVED: ("получил задачу, ещё не начал", "получил задачу, но не начал"),
    REVIEW: ("ждёт проверки", "ждал проверки"), BLOCKED: ("ждёт ответа или помощи", "ждал ответа или помощи"),
    WAITING: ("ждёт срока или события", "ждал срока или события"), UNKNOWN: ("нет сведений", "нет сведений"),
}
UNFINISHED = "начал работу, конец не отметил"
CONFLICT = "делал, хотя отметил перерыв"


class Bar(BaseModel):
    start: datetime
    end: datetime
    kind: str
    label: str
    agent: str = ""
    session: str | None = None


class TaskLane(BaseModel):
    room: str
    task_id: str
    title: str
    status: str
    bars: list[Bar]
    marks: list[Mark] = []


class DesktopGantt(BaseModel):
    start: datetime
    end: datetime
    now: datetime
    items: list[TaskLane]
    loose: list[Mark] = []
    next_offset: int | None = None


def _lane(row: RoomTaskRow, events: list, start: datetime, end: datetime, now: datetime) -> TaskLane | None:
    bars = [Bar(start=s.start, end=s.end, kind=s.kind,
                label=CONFLICT if s.conflict else UNFINISHED if s.unfinished and s.kind == UNKNOWN
                else PHRASES[s.kind][s.end < now],
                agent=redact_view(s.agent), session=redact_view(s.session) if s.session else None)
            for s in segments_of(row, events, now)
            if s.end > start and s.start < end]
    if (plan := plan_of(row)) and plan[1] > start and plan[0] < end:
        bars.append(Bar(start=plan[0], end=plan[1], kind="plan", label="план"))
    marks = marks_of(events, start, now)
    if not bars and not marks:
        return None
    return TaskLane(room=row.room, task_id=row.task_id, title=redact_view(row.title or row.task_id),
                    status=row.status, bars=bars, marks=marks)


async def desktop_gantt(period: Period = "day", offset: int = 0) -> DesktopGantt:
    now = utc_naive_now()
    start, end = now - WINDOW[period], now + min(WINDOW[period] / 6, timedelta(days=1))
    rules = load_rules()
    task, event = RoomTaskRow, RoomTaskEventRow
    room = office_room()
    query = select(task).options(load_only(
        task.room, task.task_id, task.project, task.refs, task.paths, task.status, task.title,
        task.plan_start, task.plan_end, task.lease_until,
    )).where(
        task.room == room,
        or_(task.updated_at >= start, task.lease_until > now,
            (task.plan_start < end) & (task.plan_end > start)),
    ).order_by(task.updated_at.desc(), task.task_id)
    lanes: list[TaskLane] = []
    next_offset, first_page = None, not offset
    async with get_session() as db:
        # Offset counts candidates, including rows without visible intervals.
        # Read one extra visible lane to avoid an empty last page.
        while next_offset is None:
            batch = list(await db.scalars(query.offset(offset).limit(ROW_LIMIT * 2)))
            visible = [(i, row) for i, row in enumerate(batch, offset)
                       if area_of(row, rules) == PERSONAL and redact_view(row.task_id) == row.task_id]
            by_task = defaultdict(list)
            if visible:
                # Only waits and starts need event metadata. Keep the entire transition history of each lane.
                history = select(
                    event.task_id, event.kind, event.at, event.session, event.agent,
                    case((event.kind == "waiting", event.data)).label("data"), *start_marks(event),
                ).where(event.room == room, event.task_id.in_([r.task_id for _, r in visible])).order_by(event.id)
                for entry in await db.execute(history):
                    by_task[entry.task_id].append(entry)
            for i, row in visible:
                lane = _lane(row, by_task[row.task_id], start, end, now)
                if lane:
                    if len(lanes) == ROW_LIMIT:
                        next_offset = i
                        break
                    lanes.append(lane)
            if len(batch) < ROW_LIMIT * 2:
                break
            offset += len(batch)
        loose = await loose_marks(db, room, rules, start, now) if first_page else []
    if not any(bar.end > now for lane in lanes for bar in lane.bars):
        end = now
    return DesktopGantt(start=start, end=end, now=now, items=lanes, loose=loose, next_offset=next_offset)
