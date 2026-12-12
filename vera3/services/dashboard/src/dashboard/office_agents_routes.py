"""Конструктор агентов для пульта: JSON, только владелец, правки — с той же страницы."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from vera_shared.office.agents.activation import current_catalog
from vera_shared.office.agents.builder import (
    AgentNotFound,
    AgentVersionConflict,
    add_assignment,
    agent_history,
    get_agent_view,
    list_agent_defs,
    save_agent_def,
)
from vera_shared.office.agents.draft import (
    InvalidDraft,
    agent_draft_from,
    assignment_draft_from,
)

from dashboard.csrf import owner_gate, owner_post_gate

router = APIRouter()

OWNER_ACTOR = "owner"
_HEADERS = {"Cache-Control": "private, no-store", "Vary": "Cookie"}


def _json(body: Any, status: int = 200) -> JSONResponse:
    return JSONResponse(body, status_code=status, headers=_HEADERS)


async def _body(request: Request) -> dict[str, Any]:
    try:
        body = await request.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


async def _answer(call: Any, key: str) -> JSONResponse:
    try:
        return _json({"schema": 1, key: await call})
    except AgentNotFound:
        return _json({"error": "agent_not_found"}, 404)
    except AgentVersionConflict as e:
        return _json({"error": "version_conflict", "current_version": e.current}, 409)
    except InvalidDraft as e:
        return _json({"error": "invalid_draft", "detail": str(e)}, 422)


@router.get("/office/agents", response_model=None)
async def office_agents(request: Request, app: str | None = None) -> JSONResponse:
    if (denied := owner_gate(request)) is not None:
        return denied
    return _json({"schema": 1, "agents": await list_agent_defs(app)})


@router.get("/office/agents/{agent_def_id}", response_model=None)
async def office_agent(request: Request, agent_def_id: str,
                       version: int | None = None) -> JSONResponse:
    if (denied := owner_gate(request)) is not None:
        return denied
    return await _answer(get_agent_view(agent_def_id, version), "agent")


@router.get("/office/agents/{agent_def_id}/history", response_model=None)
async def office_agent_history(request: Request, agent_def_id: str) -> JSONResponse:
    if (denied := owner_gate(request)) is not None:
        return denied
    return await _answer(agent_history(agent_def_id), "history")


@router.post("/office/agents/{agent_def_id}", response_model=None)
async def office_agent_save(request: Request, agent_def_id: str) -> JSONResponse:
    """Тело: {expected_version (0 — новый), name, model, app, persona, connectors, active};
    неизвестные поля — 422 (та же закрытая схема, что docs/agent-def.schema.json)."""
    if (denied := owner_post_gate(request)) is not None:
        return denied
    body = await _body(request)
    version = body.pop("expected_version", None)
    if not isinstance(version, int) or isinstance(version, bool):
        return _json({"error": "expected_version_required"}, 422)
    try:
        draft = agent_draft_from(agent_def_id, body)
    except InvalidDraft as e:
        return _json({"error": "invalid_draft", "detail": str(e)}, 422)
    return await _answer(save_agent_def(draft, expected_version=version, changed_by=OWNER_ACTOR,
                                        catalog=await current_catalog()), "agent")


@router.post("/office/agents/{agent_def_id}/assignments", response_model=None)
async def office_agent_assignment(request: Request, agent_def_id: str) -> JSONResponse:
    """Тело: {assignment_id, prompt, output_schema, priority, deadline_s, schedule}."""
    if (denied := owner_post_gate(request)) is not None:
        return denied
    try:
        draft = assignment_draft_from(agent_def_id, await _body(request))
    except InvalidDraft as e:
        return _json({"error": "invalid_draft", "detail": str(e)}, 422)
    return await _answer(add_assignment(draft, catalog=await current_catalog()), "assignment")
