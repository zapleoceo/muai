"""Owner console to Broker route queues (T1 §5.3, part B2): list, draft, check, activate, roll back.

Same facade rules as broker_management: the owner session only, the management key stays on the
server, the Broker's own validation is authoritative (its problem list is shown to the owner as text).
"""
from __future__ import annotations

import re
from typing import Annotated, Any, Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException, Path, Query
from pydantic import BaseModel, ConfigDict, Field

from dashboard.console import broker_management, session
from dashboard.console.actions import require_same_origin

router = APIRouter(prefix="/console/api/studio/broker", dependencies=[Depends(session.require_console)])
_NAME_PATTERN = r"^[a-z0-9][a-z0-9._-]{0,63}$"
_NAME = Path(pattern=_NAME_PATTERN)
_UNAVAILABLE = "Цепочки пока недоступны. Попробуйте позже."
_READ_PENDING = "Просмотр и проверка цепочек ещё не подключены."
_EDIT_PENDING = "Редактирование цепочек включится после выпуска."
_ERRORS = {404: "Цепочка или версия не найдены. Обновите список.",
           409: ("Действие недоступно: цепочка системная или выключена, "
                 "либо отсутствует версия для отката.")}


class _Step(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    provider: str = Field(min_length=1, max_length=50)
    model: str | None = Field(default=None, max_length=120)
    tier: Literal["free", "paid"] | None = None
    timeout_ms: int = Field(gt=0, le=3_600_000)
    follow_latest: bool | None = None


class _Draft(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    kind: Literal["request_type", "agent", "system"] | None = None
    capability: str = Field(min_length=1, max_length=30)
    steps: list[_Step] = Field(min_length=1, max_length=20)
    deadline_ms: int = Field(gt=0, le=3_600_000)
    max_concurrency: int | None = Field(default=None, gt=0, le=1000)
    budget_usd_day: float | None = Field(default=None, ge=0)
    data_policy: Literal["personal_ok", "no_personal"] = "personal_ok"
    json_required: bool = False
    note: str | None = Field(default=None, max_length=2000)


class _Activate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    op: str = Field(min_length=8, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")


class _Rollback(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    expected_current: int = Field(ge=0, le=2**31 - 1)
    to: int = Field(ge=0, le=2**31 - 1)
    op: str = Field(min_length=8, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")


async def _call(method: str, path: str, json: Any = None, params: dict | None = None,
                *, write: bool = False) -> Any:
    try:
        async with broker_management._client() as client:
            reply = await client.request(method, "/management" + path, json=json, params=params,
                                         timeout=httpx.Timeout(15, connect=3))
    except httpx.HTTPError:
        raise HTTPException(503, _UNAVAILABLE) from None
    if reply.status_code == 422:
        found = _problems(reply)
        raise HTTPException(422, "Цепочка не прошла проверку: " + "; ".join(found) if found
                            else "Проверьте поля цепочки.")
    if reply.status_code == 403:
        raise HTTPException(403, _EDIT_PENDING if write else _READ_PENDING)
    if reply.status_code in _ERRORS:
        raise HTTPException(reply.status_code, _ERRORS[reply.status_code])
    if reply.status_code != 200:
        raise HTTPException(503, _UNAVAILABLE)
    try:
        return reply.json()
    except ValueError:
        raise HTTPException(503, _UNAVAILABLE) from None


def _problems(reply: httpx.Response) -> list[str]:
    try:
        detail = reply.json().get("detail")
        return [str(p) for p in detail["problems"]] if isinstance(detail, dict) else []
    except (ValueError, AttributeError, KeyError, TypeError):
        return []


async def queue_detail(name: str) -> Any:
    """Read one queue through the scoped Broker client."""
    if not re.fullmatch(_NAME_PATTERN, name):
        raise HTTPException(404, _ERRORS[404])
    return await _call("GET", f"/queues/{name}")


@router.get("/queues")
async def queues() -> Any:
    return await _call("GET", "/queues")


@router.get("/queues/{name}/stats")
async def queue_stats(name: Annotated[str, _NAME], hours: Annotated[int, Query(ge=1, le=168)] = 24) -> Any:
    return await _call("GET", f"/queues/{name}/stats", params={"hours": hours})


@router.post("/queues/{name}/versions", dependencies=[Depends(require_same_origin)])
async def queue_draft(name: Annotated[str, _NAME], body: _Draft) -> Any:
    draft = body.model_dump()
    for step in draft["steps"]:
        if step["follow_latest"] is None:
            del step["follow_latest"]
    return await _call("POST", f"/queues/{name}/versions", json=draft, write=True)


@router.post("/queues/{name}/versions/{version}/check", dependencies=[Depends(require_same_origin)])
async def queue_check(name: Annotated[str, _NAME], version: Annotated[int, Path(gt=0, le=2**31 - 1)]) -> Any:
    return await _call("POST", f"/queues/{name}/versions/{version}/check")


@router.post("/queues/{name}/versions/{version}/activate", dependencies=[Depends(require_same_origin)])
async def queue_activate(name: Annotated[str, _NAME], version: Annotated[int, Path(gt=0, le=2**31 - 1)],
                         body: _Activate | None = None) -> Any:
    return await _call("POST", f"/queues/{name}/versions/{version}/activate",
                       json=body.model_dump() if body else None, write=True)


@router.post("/queues/{name}/rollback", dependencies=[Depends(require_same_origin)])
async def queue_rollback(name: Annotated[str, _NAME], body: _Rollback) -> Any:
    return await _call("POST", f"/queues/{name}/rollback", json=body.model_dump(exclude_none=True), write=True)
