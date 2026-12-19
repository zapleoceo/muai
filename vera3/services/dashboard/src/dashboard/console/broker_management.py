"""Owner-only facade for the two approved Broker operations. No project or admin credentials."""
from __future__ import annotations

import os
import re
from datetime import date
from typing import Annotated, Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Path, Query, Response
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from dashboard.console import session
from dashboard.console.actions import require_same_origin

router = APIRouter(prefix="/console/api/studio/broker", dependencies=[Depends(session.require_console)])
_ORIGIN = "https://aib.zapleo.com"
_PATH = "/management/projects"
_USAGE_PATH = "/management/usage"
_USAGE_MAX_BYTES = 2_000_000
_UNAVAILABLE = "Управление лимитами пока недоступно. Попробуйте позже."
_VERSION = r"^[0-9a-f]{64}$"


class _Project(BaseModel):
    model_config = ConfigDict(strict=True, allow_inf_nan=False)
    id: int = Field(gt=0)
    name: str
    is_active: bool
    daily_cost_cap_usd: float | None
    monthly_cost_cap_usd: float | None
    total_request_cap: int | None
    total_requests_used: int
    version: str = Field(pattern=_VERSION)


class _Change(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)
    version: str = Field(pattern=_VERSION)
    daily_cost_cap_usd: float | None = Field(default=None, ge=0)
    monthly_cost_cap_usd: float | None = Field(default=None, ge=0)
    total_request_cap: int | None = Field(default=None, ge=0, le=2147483647)
    confirm_clear: bool = False


def _client() -> httpx.AsyncClient:
    key = os.getenv("BROKER_MANAGEMENT_KEY", "")
    if (not re.fullmatch("[a-f0-9]{64}", key) or key == os.getenv("BROKER_PROJECT_KEY")
            or os.getenv("BROKER_URL", "").rstrip("/") != _ORIGIN):
        raise HTTPException(503, "Подключение управления лимитами в работе. Прежняя форма доступна в меню раздела.")
    return httpx.AsyncClient(base_url=_ORIGIN, headers={"X-Console-Key": key},
                             timeout=httpx.Timeout(10, connect=3), follow_redirects=False, trust_env=False)


@router.get("/projects")
async def broker_projects() -> list[_Project]:
    try:
        async with _client() as client:
            reply = await client.get(_PATH)
            if reply.status_code in (401, 403, 503):
                raise HTTPException(503, _UNAVAILABLE)
            reply.raise_for_status()
            return TypeAdapter(list[_Project]).validate_json(reply.content)
    except (ValidationError, httpx.HTTPError):
        raise HTTPException(503, _UNAVAILABLE) from None


@router.get("/usage")
async def broker_usage(response: Response, from_: Annotated[date | None, Query(alias="from")] = None,
                       to: date | None = None) -> dict[str, Any]:
    """Расход всех проектов: пульт сам идёт в Брокер ключом управления.

    Сессия владельца на aib.zapleo.com держится на виджете Telegram того же бота: после смены
    домена бота браузер её не получит. Отчёт не хранится; ключ остаётся на сервере."""
    response.headers["Cache-Control"] = "private, no-store"
    params = {k: v.isoformat() for k, v in (("from", from_), ("to", to)) if v}
    try:
        async with _client() as client:
            reply = await client.get(_USAGE_PATH, params=params)
            if reply.status_code == 422:
                raise HTTPException(422, "Неверный период.")
            if reply.status_code != 200 or len(reply.content) > _USAGE_MAX_BYTES:
                raise HTTPException(503, _UNAVAILABLE)
            report = reply.json()
    except (ValueError, httpx.HTTPError):
        raise HTTPException(503, _UNAVAILABLE) from None
    if not isinstance(report, dict) or report.get("scope") != "owner":
        raise HTTPException(503, _UNAVAILABLE)
    return report


@router.post("/projects/{project_id}/limits", dependencies=[Depends(require_same_origin)])
async def broker_project_limits(project_id: Annotated[int, Path(gt=0, le=2**63-1)],
                                body: _Change) -> _Project:
    changes = body.model_dump(exclude_unset=True)
    fields = changes.keys() - {"version", "confirm_clear"}
    if not fields or (any(changes[k] is None for k in fields) and not body.confirm_clear):
        raise HTTPException(422, "Измените лимит и подтвердите снятие ограничения.")
    try:
        async with _client() as client:
            reply = await client.patch(f"{_PATH}/{project_id}/limits", json=changes)
            errors = {
                403: "Доступно только чтение. Изменения не сохранены.",
                404: "Проект не найден. Обновите список.",
                409: "Лимиты уже изменены. Обновите значения перед сохранением.",
                422: "Проверьте лимиты и подтвердите их снятие.",
            }
            if reply.status_code in errors:
                raise HTTPException(reply.status_code, errors[reply.status_code])
            reply.raise_for_status()
            project = _Project.model_validate_json(reply.content)
            if project.id == project_id:
                return project
    except (ValidationError, httpx.HTTPError):
        pass
    raise HTTPException(503, "Не удалось подтвердить результат. Обновите значения.")
