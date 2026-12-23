"""SQL of Studio: console_studio_items (084) and the read-only hub summary."""
from __future__ import annotations

import json
from typing import Any

from sqlalchemy import ColumnElement, func, literal_column, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_department import DepartmentRunRow as Run
from vera_shared.db.models_hub import HubAgentRow, HubCallRow, HubUpstreamRow

# BEGIN IMMEDIATE of the old SQLite file serialised every Studio transaction; one advisory key
# does the same across connections and processes.
LOCK_KEY = 0x5653_5455_4449_4F
FIELDS = frozenset({"at", "agent", "state", "plan"})


def field(name: str) -> ColumnElement[Any]:
    # A literal key, not a bound parameter: Postgres matches it to the (body->>'at') index.
    # SQLite ≥ 3.38 reads the same operator in tests.
    if name not in FIELDS:
        raise ValueError(f"unknown Studio field {name}")
    return literal_column(f"console_studio_items.body ->> '{name}'")


async def lock_all(s: AsyncSession) -> None:
    if s.bind.dialect.name == "postgresql":
        await s.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": LOCK_KEY})


async def get_body(s: AsyncSession, kind: str, key: str, *, lock: bool) -> dict[str, Any] | None:
    query = select(Item.body).where(Item.kind == kind, Item.id == key)
    if lock:
        query = query.with_for_update()
    return (await s.execute(query)).scalar_one_or_none()


async def upsert(s: AsyncSession, kind: str, key: str, body: dict[str, Any]) -> None:
    insert = pg_insert if s.bind.dialect.name == "postgresql" else sqlite_insert
    statement = insert(Item).values(kind=kind, id=key, body=body)
    await s.execute(statement.on_conflict_do_update(
        index_elements=["kind", "id"], set_={"body": statement.excluded.body}))


async def add_counts(s: AsyncSession, kind: str, key: str, first: dict[str, Any], changed: dict[str, Any],
                     added: dict[str, int]) -> None:
    """Create the document or add to its numbers in one statement, without the Studio lock."""
    if not all(name.isidentifier() for name in added):
        raise ValueError("a counter name must be an identifier")
    if s.bind.dialect.name == "postgresql":
        sums = ", ".join(f"'{n}', COALESCE(CAST(c.body->>'{n}' AS int), 0) + CAST(:{n} AS int)" for n in added)
        value = "CAST(:first AS jsonb)"
        body = f"c.body || CAST(:changed AS jsonb) || jsonb_build_object({sums})"
    else:
        sums = ", ".join(f"'$.{n}', COALESCE(json_extract(c.body, '$.{n}'), 0) + :{n}" for n in added)
        value, body = ":first", f"json_set(json_patch(c.body, :changed), {sums})"
    await s.execute(text(
        f"INSERT INTO console_studio_items AS c (kind, id, body) VALUES (:kind, :key, {value})"
        f" ON CONFLICT (kind, id) DO UPDATE SET body = {body}"),
        {"kind": kind, "key": key, "first": json.dumps(first), "changed": json.dumps(changed), **added})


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


async def count_attempts(s: AsyncSession, agent_id: str, since: str) -> int:
    query = select(func.count()).select_from(Item).where(
        Item.kind == "attempt", field("at") >= since, field("agent") == agent_id)
    return (await s.execute(query)).scalar_one()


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
