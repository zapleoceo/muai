"""Vera Studio inside the owner console: E9 agents, Broker views and Vera runtime controls."""
from __future__ import annotations

from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Path
from pydantic import BaseModel, ConfigDict, Field
from vera_shared import control
from vera_shared.office.agents import builder
from vera_shared.office.agents.draft import InvalidDraft, agent_draft_from
from vera_shared.text_limits import MAX_TEXT_CHARS

from dashboard.console import session, studio_broker
from dashboard.console.actions import require_same_origin
from dashboard.console.studio_team import engine

api = APIRouter(prefix="/console/api/studio", dependencies=[Depends(session.require_console)])
WRITE = [Depends(require_same_origin)]
AgentId = Annotated[str, Path(pattern=r"^[a-z][a-z0-9_-]{1,63}$")]
JobId = Annotated[int, Path(ge=1, le=2**63 - 1)]


class Form(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class AgentForm(Form):
    expected_version: int = Field(ge=0)
    name: str = Field(min_length=1, max_length=128)
    model: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,63}$")
    zone: str | None = Field(default=None, min_length=1, max_length=100, pattern=r"^[^\r\n]+$")
    persona: str = Field(min_length=1, max_length=MAX_TEXT_CHARS)
    active: bool = False


class RunForm(Form):
    policy_rev: int = Field(default=0, ge=0)
    version: int = Field(ge=1)
    prompt: str = Field(min_length=1, max_length=MAX_TEXT_CHARS)
    priority: Literal["batch", "interactive"]
    request_id: str = Field(pattern=r"^[a-f0-9-]{36}$")


async def _current(agent_id: str, version: int) -> dict[str, Any]:
    try:
        row = await builder.get_agent_view(agent_id)
    except builder.AgentNotFound as exc:
        raise HTTPException(404, "Агент не найден") from exc
    if row["app"] != "vera":
        raise HTTPException(404, "Агент Веры не найден")
    if version != row["version"]:
        raise HTTPException(409, "Версия изменилась. Откройте агента заново")
    return row


@api.get("/agents")
async def studio_agents() -> list[dict[str, Any]]:
    return await builder.list_agent_defs("vera")


@api.get("/agents/{agent_id}/history")
async def studio_history(agent_id: AgentId) -> list[dict[str, Any]]:
    return [a for a in await builder.agent_history(agent_id) if a["app"] == "vera"]


@api.post("/agents/{agent_id}", dependencies=WRITE)
async def studio_save(agent_id: AgentId, body: AgentForm) -> dict[str, Any]:
    """Keep existing declarations intact. Version 0 is strictly insert-only."""
    connectors = []
    if body.expected_version:
        connectors = (await _current(agent_id, body.expected_version))["connectors"]
    if (body.zone is not None and not body.zone.strip()) or not body.persona.strip() or not body.name.strip():
        raise HTTPException(422, "Проверьте имя и промпт агента")
    # Older clients submit the first line separately. New clients edit the stored text as-is.
    persona = body.persona.strip()
    if body.zone:
        persona = f"Зона ответственности: {body.zone.strip()}\n{persona}"
    if len(persona) > MAX_TEXT_CHARS:
        raise HTTPException(422, f"Промпт превышает технический предел {MAX_TEXT_CHARS} символов")
    try:
        draft = agent_draft_from(agent_id, {"app": "vera", "model": body.model,
                                            "name": body.name.strip(), "persona": persona,
                                            "connectors": connectors, "active": body.active})
        catalog = await studio_broker.catalog() if body.active else None
        return await builder.save_agent_def(draft, expected_version=body.expected_version,
                                            changed_by="owner", catalog=catalog)
    except builder.AgentVersionConflict as exc:
        raise HTTPException(409, "Такой ID уже занят или версия изменилась") from exc
    except InvalidDraft as exc:
        raise HTTPException(422, "Проверьте поля и доступность модели по подписке") from exc


@api.post("/agents/{agent_id}/run", dependencies=WRITE)
async def studio_run(agent_id: AgentId, body: RunForm) -> dict[str, Any]:
    agent = await _current(agent_id, body.version)
    if not agent["active"] or not body.prompt.strip():
        raise HTTPException(422, "Нужны активный агент и текст задания")
    try:
        request_id = str(UUID(body.request_id))
    except ValueError as exc:
        raise HTTPException(422, "Неверный номер запроса") from exc
    return await engine.send(agent, body.prompt.strip(), body.priority, request_id,
                             revision=body.policy_rev)


@api.get("/jobs/{job_id}")
async def studio_result(job_id: JobId) -> dict[str, Any]:
    result = await studio_broker.job_detail(job_id)
    return {key: value for key, value in result.items() if key != "runtime"}


@api.post("/jobs/{job_id}/cancel", dependencies=WRITE)
async def studio_cancel(job_id: JobId) -> dict[str, Any]:
    return await studio_broker.job_detail(job_id, cancel=True)


api.add_api_route("/models", studio_broker.models, methods=["GET"])
api.add_api_route("/usage", studio_broker.console_usage, methods=["GET"])
api.add_api_route("/jobs", studio_broker.jobs, methods=["GET"])
api.add_api_route("/pool", studio_broker.pool, methods=["GET"])

# Only runtime controls relevant to Vera and its traffic to the Broker.
EDITABLE = {control.MONITOR_THROTTLE_MIN, control.MONITOR_FAIL_STREAK,
            control.MONITOR_OK_STREAK, control.MONITOR_TG_SILENCE_H,
            control.MONITOR_BACKLOG_ENABLED, control.BACKFILL_MAX_PER_HOUR,
            control.NO_PROVIDER_COOLDOWN_MIN, control.BUDGET_CAP_COOLDOWN_MIN,
            control.OFFICE_WAITING_SIGNAL}
OPTIONS = {s.key: s for s in control.SETTINGS if s.key in EDITABLE}


class SettingForm(Form):
    value: int = Field(ge=0, le=1_000_000)


@api.get("/settings")
async def studio_settings() -> list[dict[str, str]]:
    values = await control.get_settings_values()
    return [{"key": s.key, "label": s.label, "value": values[s.key], "unit": s.unit,
             "kind": s.kind, "default": s.default} for s in OPTIONS.values()]


@api.post("/settings/{key}", dependencies=WRITE)
async def studio_setting(key: str, body: SettingForm) -> dict[str, bool]:
    option = OPTIONS.get(key)
    if not option or (option.kind == "bool" and body.value not in (0, 1)):
        raise HTTPException(422, "Недопустимая настройка или значение")
    await control.set_control(key, str(body.value))
    return {"ok": True}
