"""Owner console: Broker projects (create, settings, one-time key, removal) and instance settings.

A project key exists once: in the Broker reply to create or rotate, relayed to the browser
in that one response and never stored, logged or read back. Upstream text is never relayed.
"""
from __future__ import annotations

from typing import Annotated, Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Path
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from dashboard.console import broker_management as management
from dashboard.console import session
from dashboard.console.actions import require_same_origin

router = APIRouter(prefix="/console/api/studio/broker", dependencies=[Depends(session.require_console)])
_VERSION = management._VERSION
_ID = Annotated[int, Path(gt=0, le=2**63 - 1)]
_PROJECTS = "/management/projects"
_SCOPE_HELP = ("Управление недоступно. В AIbroker нужны разрешения {scopes} для ключа пульта "
               "и выкат версии, которая их знает.")
_ERRORS = {
    403: "Ключу пульта не выдано право на это действие.",
    404: "Не найдено. Обновите список.",
    409: "Данные уже изменены или имя занято. Обновите список.",
    422: "Проверьте поля формы.",
}


async def broker_call(method: str, path: str, adapter: TypeAdapter | None, *, scopes: str,
                      json: dict | None = None, params: dict | None = None,
                      errors: dict[int, str] | None = None) -> Any:
    """One management API call, no retry. `scopes` names the rights a GET needs, for the hint."""
    try:
        async with management._client() as client:
            reply = await client.request(method, path, json=json, params=params)
    except httpx.HTTPError:
        raise HTTPException(503, "Брокер не ответил. Обновите данные перед повтором.") from None
    if reply.status_code == 401 or (reply.status_code in (403, 503) and method == "GET"):
        raise HTTPException(503, _SCOPE_HELP.format(scopes=scopes))
    known = {**_ERRORS, **(errors or {})}
    if reply.status_code in known:
        raise HTTPException(reply.status_code, known[reply.status_code])
    if not reply.is_success:
        raise HTTPException(503, "Не удалось подтвердить результат. Обновите данные.")
    if adapter is None:
        return None
    try:
        return adapter.validate_json(reply.content)
    except ValidationError:
        raise HTTPException(503, "Брокер вернул неожиданные данные.") from None


class _Project(management._Project):
    owner_email: str | None
    allowed_scopes: list[str]
    self_signup: bool
    created_at: str | None


class _Issued(BaseModel):
    """The project and its key, shown once."""
    project: _Project
    key: str = Field(pattern=r"^aib_prj_[A-Za-z0-9_-]{20,100}$")


_Email = Annotated[str | None, Field(max_length=255, pattern=r"^[^@\s]+@[^@\s]+$")]
_Scopes = Annotated[list[Annotated[str, Field(pattern=r"^llm:[a-z:_-]{1,40}$")]],
                    Field(min_length=1, max_length=30)]


class _NewProject(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)
    name: str = Field(min_length=1, max_length=100)
    owner_email: _Email = None
    allowed_scopes: _Scopes
    daily_cost_cap_usd: float = Field(ge=0)
    monthly_cost_cap_usd: float | None = Field(default=None, ge=0)
    total_request_cap: int | None = Field(default=None, ge=0, le=2147483647)


class _ProjectChange(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    version: str = Field(pattern=_VERSION)
    name: str = Field(default="", min_length=1, max_length=100)
    owner_email: _Email = None
    allowed_scopes: _Scopes = Field(default_factory=lambda: ["llm:chat"])


class _Version(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    version: str = Field(pattern=_VERSION)


class _Settings(BaseModel):
    version: str
    public_host: str
    global_daily_cap_usd: float
    usage_retention_days: int
    project_scopes: list[str]


_READ, _WRITE = "projects:read", "projects:read и projects:write"


@router.get("/settings")
async def broker_settings() -> _Settings:
    return await broker_call("GET", "/management/settings", TypeAdapter(_Settings), scopes=_READ)


@router.get("/projects/{project_id}")
async def broker_project(project_id: _ID) -> _Project:
    return await broker_call("GET", f"{_PROJECTS}/{project_id}", TypeAdapter(_Project), scopes=_READ)


@router.post("/projects", dependencies=[Depends(require_same_origin)])
async def broker_project_create(body: _NewProject) -> _Issued:
    return await broker_call("POST", _PROJECTS, TypeAdapter(_Issued), scopes=_WRITE,
                             json=body.model_dump(exclude_unset=True))


@router.post("/projects/{project_id}/settings", dependencies=[Depends(require_same_origin)])
async def broker_project_update(project_id: _ID, body: _ProjectChange) -> _Project:
    if not body.model_fields_set - {"version"}:
        raise HTTPException(422, "Нет изменений.")
    return await broker_call("PATCH", f"{_PROJECTS}/{project_id}", TypeAdapter(_Project), scopes=_WRITE,
                             json=body.model_dump(exclude_unset=True))


@router.post("/projects/{project_id}/rotate-key", dependencies=[Depends(require_same_origin)])
async def broker_project_rotate(project_id: _ID, body: _Version) -> _Issued:
    return await broker_call("POST", f"{_PROJECTS}/{project_id}/rotate-key", TypeAdapter(_Issued),
                             scopes=_WRITE, params={"version": body.version})


@router.post("/projects/{project_id}/delete", dependencies=[Depends(require_same_origin)])
async def broker_project_delete(project_id: _ID, body: _Version) -> dict:
    await broker_call("DELETE", f"{_PROJECTS}/{project_id}", None, scopes=_WRITE,
                      params={"version": body.version})
    return {"deleted": project_id}
