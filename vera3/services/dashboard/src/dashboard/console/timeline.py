"""One hour of discrete Room actions. An event never implies a duration of work."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import and_, func, select, tuple_
from sqlalchemy.orm import load_only
from vera_shared.db.engine import get_session
from vera_shared.db.models import UsageLogRow as Call
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.llm.agent_registry import CATALOG
from vera_shared.llm.employee_roles import ROLES, role_for_tool
from vera_shared.office.intake_common import office_room
from vera_shared.redact_view import redact_view

from dashboard.console.activity import LABELS
from dashboard.console.agent_usage import public_label
from dashboard.console.areas import PERSONAL, area_of, load_rules
from dashboard.console.overview_contracts import RoleActivity, TimelinePoint


async def populate_timeline(registered, sessions, now: datetime) -> None:
    """Attach recent actions only to unambiguous, currently connected sessions."""
    live = {r.reference: r for r in registered if r.alive}
    owners = {key: live[ref] for key, (ref, _) in sessions.items() if isinstance(key, tuple) and ref in live}
    if not owners:
        return
    rank = func.row_number().over(partition_by=(Event.agent, Event.session),
                                  order_by=(Event.at.desc(), Event.id.desc()))
    points = select(Event.agent, Event.session, Event.room, Event.task_id, Event.at,
                    Event.kind, rank.label("pos")).where(
        Event.room == office_room(), Event.at.between(now - timedelta(hours=1), now),
        Event.kind.in_(LABELS), tuple_(Event.agent, Event.session).in_(list(owners))).subquery()
    c = points.c
    query = (select(c.agent, c.session, c.at, c.kind, Task)
             .join(Task, and_(Task.room == c.room, Task.task_id == c.task_id))
             .options(load_only(Task.title, Task.project, Task.refs, Task.paths))
             .where(c.pos <= 40).order_by(c.pos.desc()))
    rules = load_rules()
    async with get_session() as db:
        for agent, session, at, kind, task in await db.execute(query):
            if at < sessions[agent, session][1]:
                continue
            show = area_of(task, rules) == PERSONAL and redact_view(task.task_id) == task.task_id
            owners[agent, session].activity.append(TimelinePoint(
                at=at.replace(tzinfo=UTC), kind=kind, label=LABELS[kind],
                room=task.room if show else None, task_id=task.task_id if show else None,
                title=redact_view(task.title or task.task_id)[:120] if show else "Рабочая задача"))


async def role_activity(db, now: datetime) -> list[RoleActivity]:
    """Read bounded, recent broker receipts, separate from connected developers."""
    query = (select(Call.created_at, Call.meter["agent"].as_string(), Call.success,
                    Call.meter["served"].as_string())
             .order_by(Call.id.desc()).limit(512))
    groups = {}
    since = now - timedelta(hours=1)
    # Ограниченная выборка по ID; квитанции могут записаться не в порядке времени ответа.
    for at, tool, success, served in sorted(await db.execute(query), key=lambda r: r[0], reverse=True):
        if not since <= at <= now or tool not in CATALOG:
            continue
        role = role_for_tool(tool)
        if role not in ROLES:
            continue
        if role not in groups:
            groups[role] = RoleActivity(role=role, label=ROLES[role][0], model=public_label(served) or None)
        points = groups[role].activity
        if len(points) < 40:
            points.append(TimelinePoint(
                at=at.replace(tzinfo=UTC), kind="done" if success else "error",
                label="Ответ получен" if success else "Ошибка запроса",
                title=CATALOG[tool][0], room=None, task_id=None))
    for group in groups.values():
        group.activity.reverse()
    return list(groups.values())
