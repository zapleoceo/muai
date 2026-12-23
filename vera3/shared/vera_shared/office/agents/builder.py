"""Конструктор агентов: сохранить версию определения, задание; прочитать для запуска и пульта."""
from __future__ import annotations

from typing import Any

from sqlalchemy.exc import IntegrityError

from vera_shared.db.engine import get_session
from vera_shared.db.models_agents import AgentAssignmentRow, AgentDefRow
from vera_shared.office.agents import repository as repo
from vera_shared.office.agents.activation import Catalog, check_activation
from vera_shared.office.agents.draft import (
    AgentDraft,
    AssignmentDraft,
    InvalidDraft,
    check_agent,
    check_assignment,
    check_id,
)
from vera_shared.office.agents.output import InvalidSchema, check_output_schema
from vera_shared.office.ports.agent_runner import AgentDef, Assignment


class AgentNotFound(LookupError):
    pass


class AgentVersionConflict(Exception):
    def __init__(self, agent_def_id: str, current: int) -> None:
        super().__init__(f"{agent_def_id}: version is {current}, reload and retry")
        self.current = current


def _view(row: AgentDefRow, connectors: list[dict[str, Any]]) -> dict[str, Any]:
    return {"agent_def_id": row.agent_def_id, "version": row.version, "name": row.name,
            "model": row.model, "persona": row.persona, "app": row.app, "active": row.active,
            "connectors": connectors, "changed_by": row.changed_by,
            "created_at": row.created_at.isoformat()}


def _assignment_view(row: AgentAssignmentRow) -> dict[str, Any]:
    return {"assignment_id": row.assignment_id, "agent_def_id": row.agent_def_id,
            "version": row.version, "prompt": row.prompt, "output_schema": row.output_schema,
            "priority": row.priority, "deadline_s": row.deadline_s, "schedule": row.schedule}


async def save_agent_def(draft: AgentDraft, *, expected_version: int, changed_by: str,
                         catalog: Catalog | None) -> dict[str, Any]:
    """Новая версия = expected_version + 1 (0 — новый агент). Активная — только после проверки
    модели по каталогу брокера."""
    clean = check_agent(draft)
    if not changed_by.strip() or len(changed_by) > 64:
        raise InvalidDraft("changed_by is required (≤64 chars)")
    if clean.active:
        check_activation(clean.model, (), catalog)
    try:
        async with get_session() as s:
            current = await repo.latest_version(s, clean.agent_def_id)
            if current != expected_version:
                raise AgentVersionConflict(clean.agent_def_id, current)
            row = await repo.insert_version(s, clean, current + 1, changed_by)
            await s.refresh(row)
            return _view(row, await repo.connectors_of(s, row.agent_def_id, row.version))
    except IntegrityError as e:
        raise AgentVersionConflict(clean.agent_def_id, expected_version + 1) from e


async def get_agent_view(agent_def_id: str, version: int | None = None) -> dict[str, Any]:
    async with get_session() as s:
        row = await repo.def_row(s, check_id(agent_def_id, "agent_def_id"), version)
        if row is None:
            raise AgentNotFound(agent_def_id)
        view = _view(row, await repo.connectors_of(s, row.agent_def_id, row.version))
        view["assignments"] = [_assignment_view(a) for a in
                               await repo.assignments_of(s, row.agent_def_id, row.version)]
        return view


async def list_agent_defs(app: str | None = None) -> list[dict[str, Any]]:
    async with get_session() as s:
        rows = await repo.latest_defs(s, app)
        return [_view(r, await repo.connectors_of(s, r.agent_def_id, r.version)) for r in rows]


async def agent_history(agent_def_id: str) -> list[dict[str, Any]]:
    async with get_session() as s:
        rows = await repo.history(s, check_id(agent_def_id, "agent_def_id"))
        return [_view(r, await repo.connectors_of(s, r.agent_def_id, r.version)) for r in rows]


async def add_assignment(draft: AssignmentDraft, *, catalog: Catalog | None) -> dict[str, Any]:
    """Задание привязано к последней версии агента; у активной полоса проверяется по каталогу."""
    check_assignment(draft)
    try:
        check_output_schema(draft.output_schema)
    except InvalidSchema as e:
        raise InvalidDraft(str(e)) from e
    try:
        async with get_session() as s:
            row = await repo.def_row(s, draft.agent_def_id, None)
            if row is None:
                raise AgentNotFound(draft.agent_def_id)
            if row.active:
                check_activation(row.model, (draft.priority,), catalog)
            return _assignment_view(await repo.insert_assignment(s, draft, row.version))
    except IntegrityError as e:
        raise InvalidDraft(f"assignment {draft.assignment_id} already exists") from e


async def load_for_run(assignment_id: str, app: str) -> tuple[AgentDef, Assignment]:
    """Запуск — по ТОЧНОЙ версии задания и только в своём приложении (Dot #8688).

    Коннекторы в запуск не передаются: пока нет привязки агента к правам хаба и их
    пересечения, объявленные коннекторы выключены (AgentDef.connectors = ())."""
    async with get_session() as s:
        job = await repo.assignment_row(s, check_id(assignment_id, "assignment_id"))
        if job is None:
            raise AgentNotFound(assignment_id)
        row = await repo.def_row(s, job.agent_def_id, job.version)
    if row is None or row.app != app or not row.active:
        raise AgentNotFound(f"{assignment_id}: no active {app} agent at its version")
    return (AgentDef(agent_def_id=row.agent_def_id, version=row.version, model=row.model,
                     connectors=(), persona=row.persona),
            Assignment(assignment_id=job.assignment_id, agent_def_id=job.agent_def_id,
                       prompt=job.prompt, output_schema=job.output_schema,
                       priority=job.priority,  # type: ignore[arg-type]
                       deadline_s=job.deadline_s))
