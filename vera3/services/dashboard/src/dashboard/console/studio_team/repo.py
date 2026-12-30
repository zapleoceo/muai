"""SQL of Studio: console_studio_items (084) and the read-only hub summary."""
from __future__ import annotations

from typing import Any

from sqlalchemy import ColumnElement, delete, exists, func, literal_column, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_department import DepartmentRunRow as Run
from vera_shared.db.models_hub import HubAgentRow, HubCallRow, HubUpstreamRow
from vera_shared.db.models_room import RoomTaskEventRow as TaskEvent
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.db.studio_items import get_body as get_body
from vera_shared.db.studio_items import upsert as upsert
from vera_shared.db.studio_state import LOCK_KEY as LOCK_KEY
from vera_shared.db.studio_state import LOCK_WAIT_S as LOCK_WAIT_S
from vera_shared.db.studio_state import lock_all as lock_all

FIELDS = frozenset({"at", "agent", "state", "plan"})


def field(name: str) -> ColumnElement[Any]:
    # A literal key, not a bound parameter: Postgres matches it to the (body->>'at') index.
    # SQLite ≥ 3.38 reads the same operator in tests.
    if name not in FIELDS:
        raise ValueError(f"unknown Studio field {name}")
    return literal_column(f"console_studio_items.body ->> '{name}'")


async def delete_before(s: AsyncSession, kind: str, at: str) -> None:
    await s.execute(delete(Item).where(Item.kind == kind, field("at") < at))


async def list_bodies(s: AsyncSession, kind: str, limit: int | None = None,
                      states: tuple[str, ...] = ()) -> list[dict[str, Any]]:
    query = select(Item.body).where(Item.kind == kind)
    if states:
        query = query.where(field("state").in_(states))
    query = query.order_by(field("at").desc(), Item.id.desc())
    if limit is not None:
        query = query.limit(limit)
    return list((await s.execute(query)).scalars())


async def department_runs(s: AsyncSession, duties: list[str]) -> list[Any]:
    if not duties:
        return []
    ranked = select(Run.duty, Run.id, Run.state, Run.started_at, func.row_number().over(
        partition_by=Run.duty, order_by=(Run.created_at.desc(), Run.id.desc())).label("rank"),
    ).where(Run.source == "schedule", Run.started_at.is_not(None), Run.duty.in_(duties)).subquery()
    return list((await s.execute(select(ranked).where(ranked.c.rank == 1))).all())


async def studio_usage(s: AsyncSession) -> tuple[set[str], set[str]]:
    # Include older activity outside the bounded UI history. Never fetch prompts or results.
    async def keys(kind: str, name: str) -> set[str]:
        query = select(field(name)).select_from(Item).where(Item.kind == kind).distinct()
        return {key for key in (await s.execute(query)).scalars() if key}

    return await keys("attempt", "agent"), await keys("run", "plan")


async def plan_busy(s: AsyncSession, plan: str, states: tuple[str, ...]) -> bool:
    busy = select(Item.id).where(
        Item.kind == "run", field("plan") == plan, field("state").in_(states)
    ).exists()
    return bool(await s.scalar(select(busy)))


async def count_plan_runs(s: AsyncSession, plan: str) -> int:
    query = select(func.count()).select_from(Item).where(Item.kind == "run", field("plan") == plan)
    return (await s.execute(query)).scalar_one()


async def scheduled_run(s: AsyncSession, plan: str, slots: tuple[str, str]) -> dict[str, Any] | None:
    query = select(Item.body).where(
        Item.kind == "run", field("plan") == plan, Item.body["trigger"].as_string() == "schedule",
        Item.body["scheduled_at"].as_string().in_(slots),
    ).order_by(field("at").desc()).limit(1)
    return await s.scalar(query)


async def count_attempts(s: AsyncSession, agent_id: str, since: str) -> int:
    query = select(func.count()).select_from(Item).where(
        Item.kind == "attempt", field("at") >= since, field("agent") == agent_id)
    return (await s.execute(query)).scalar_one()


async def documented_help_decisions(s: AsyncSession, room: str, task_ids: list[str]) -> set[str]:
    decision = (select(TaskEvent.id).where(
        TaskEvent.room == Task.room, TaskEvent.task_id == Task.task_id,
        TaskEvent.kind.in_(("done", "cancelled", "released", "recovered")))
        .order_by(TaskEvent.id.desc()).limit(1).correlate(Task).scalar_subquery())
    has_reason = or_(func.trim(TaskEvent.text, " \t\r\n") != "",
                     func.trim(TaskEvent.data["owner_result"].as_string(), " \t\r\n") != "")
    query = select(Task.task_id).where(
        Task.room == room, Task.task_id.in_(task_ids), Task.status.in_(("done", "cancelled")),
        exists().where(TaskEvent.id == decision, TaskEvent.kind == Task.status, has_reason))
    return set(await s.scalars(query))


async def hub_rows(s: AsyncSession) -> dict[str, list[dict[str, Any]]]:
    up, ag, ca = HubUpstreamRow, HubAgentRow, HubCallRow
    endpoints = await s.execute(select(
        up.project, up.slug, up.title, up.enabled, up.health, up.health_at, up.tool_count,
        up.transport).order_by(up.project, up.slug))
    members = await s.execute(select(ag.name, ag.enabled, ag.allow, ag.last_seen_at))
    events = await s.execute(select(
        ca.agent, ca.method, ca.tool, ca.project, ca.upstream, ca.status, ca.duration_ms,
        ca.created_at).order_by(ca.id.desc()).limit(150))
    return {"endpoints": [dict(r) for r in endpoints.mappings()],
            "members": [dict(r) for r in members.mappings()],
            "events": [dict(r) for r in events.mappings()]}
