"""SQL конструктора агентов: версии определений, коннекторы, задания."""
from __future__ import annotations

from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_agents import AgentAssignmentRow, AgentConnectorRow, AgentDefRow
from vera_shared.office.agents.draft import AgentDraft, AssignmentDraft


async def latest_version(s: AsyncSession, agent_def_id: str) -> int:
    return (await s.execute(select(func.max(AgentDefRow.version)).where(
        AgentDefRow.agent_def_id == agent_def_id))).scalar() or 0


async def insert_version(s: AsyncSession, draft: AgentDraft, version: int,
                         changed_by: str) -> AgentDefRow:
    row = AgentDefRow(agent_def_id=draft.agent_def_id, version=version, name=draft.name,
                      model=draft.model, persona=draft.persona, app=draft.app,
                      active=draft.active, changed_by=changed_by)
    s.add(row)
    await s.flush()
    for connector in draft.connectors:
        s.add(AgentConnectorRow(agent_def_id=draft.agent_def_id, version=version,
                                connector=connector.grant, scope={"tools": list(connector.tools)}))
    await s.flush()
    return row


async def def_row(s: AsyncSession, agent_def_id: str, version: int | None) -> AgentDefRow | None:
    query = select(AgentDefRow).where(AgentDefRow.agent_def_id == agent_def_id)
    if version is None:
        query = query.order_by(AgentDefRow.version.desc()).limit(1)
    else:
        query = query.where(AgentDefRow.version == version)
    return (await s.execute(query)).scalar_one_or_none()


async def connectors_of(s: AsyncSession, agent_def_id: str,
                        version: int) -> list[dict[str, Any]]:
    rows = (await s.execute(select(AgentConnectorRow).where(
        AgentConnectorRow.agent_def_id == agent_def_id,
        AgentConnectorRow.version == version).order_by(AgentConnectorRow.connector))).scalars()
    return [{"grant": r.connector, "tools": list(r.scope.get("tools", []))} for r in rows]


async def latest_defs(s: AsyncSession, app: str | None) -> list[AgentDefRow]:
    newest = select(AgentDefRow.agent_def_id, func.max(AgentDefRow.version).label("v")) \
        .group_by(AgentDefRow.agent_def_id).subquery()
    query = select(AgentDefRow).join(newest, (AgentDefRow.agent_def_id == newest.c.agent_def_id)
                                     & (AgentDefRow.version == newest.c.v))
    if app is not None:
        query = query.where(AgentDefRow.app == app)
    return list((await s.execute(query.order_by(AgentDefRow.agent_def_id))).scalars())


async def history(s: AsyncSession, agent_def_id: str) -> list[AgentDefRow]:
    return list((await s.execute(select(AgentDefRow).where(
        AgentDefRow.agent_def_id == agent_def_id).order_by(
            AgentDefRow.version.desc()))).scalars())


async def insert_assignment(s: AsyncSession, draft: AssignmentDraft,
                            version: int) -> AgentAssignmentRow:
    row = AgentAssignmentRow(assignment_id=draft.assignment_id,
                             agent_def_id=draft.agent_def_id, version=version,
                             prompt=draft.prompt, output_schema=draft.output_schema,
                             priority=draft.priority, deadline_s=draft.deadline_s,
                             schedule=draft.schedule)
    s.add(row)
    await s.flush()
    return row


async def assignment_row(s: AsyncSession, assignment_id: str) -> AgentAssignmentRow | None:
    return await s.get(AgentAssignmentRow, assignment_id)


async def assignments_of(s: AsyncSession, agent_def_id: str,
                         version: int | None = None) -> list[AgentAssignmentRow]:
    query = select(AgentAssignmentRow).where(AgentAssignmentRow.agent_def_id == agent_def_id)
    if version is not None:
        query = query.where(AgentAssignmentRow.version == version)
    return list((await s.execute(query.order_by(AgentAssignmentRow.assignment_id))).scalars())
