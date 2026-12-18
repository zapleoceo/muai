"""Owner console: requests of every Broker project (list, filters, one card, CSV export).

Only whitelisted query parameters go to AIbroker; only listed fields come back. The rows
carry no prompt, payload, result or secret (AIbroker keeps none of them in usage_log).
"""
from __future__ import annotations

from typing import Annotated, Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Path, Request
from fastapi.responses import Response
from pydantic import BaseModel, TypeAdapter

from dashboard.console import broker_management as management
from dashboard.console import session
from dashboard.console.broker_projects import broker_call

router = APIRouter(prefix="/console/api/studio/broker", dependencies=[Depends(session.require_console)])
_SCOPE = "runs:read"
_PARAMS = {"range": 8, "from": 10, "to": 10, "tz": 64, "project": 19, "workflow": 120,
           "capability": 60, "provider": 60, "model": 120, "status": 10, "type": 10,
           "label": 140, "q": 64, "sort": 10, "dir": 4, "page": 5}


def run_params(request: Request) -> dict[str, str]:
    """The filters AIbroker understands, each cut to its length; anything else is dropped."""
    return {k: v[:n] for k, n in _PARAMS.items() if (v := request.query_params.get(k, "").strip())}


class _Run(BaseModel):
    ref: str
    request_id: str | None
    created_at: str | None
    is_job: bool
    is_agent: bool
    state: str | None
    tries: int | None
    project_id: int | None
    project: str | None
    workflow: str | None
    capability: str | None
    provider: str | None
    model: str | None
    model_served: str | None
    key_label: str | None
    tokens_in: int | None
    tokens_out: int | None
    cache_read_tokens: int | None
    cache_write_tokens: int | None
    cost_usd: float | None
    billing: str | None
    wait_ms: int | None
    latency_ms: int | None
    job_retries: int | None
    job_error: str | None
    labels: dict[str, str]
    http_status: int | None
    error_kind: str | None
    error_label: str | None


class _Page(BaseModel):
    runs: list[_Run]
    page: int
    page_size: int
    has_more: bool


class _Attempt(BaseModel):
    id: int
    created_at: str | None
    provider: str | None
    model: str | None
    model_served: str | None
    key_label: str | None
    capability: str | None
    workflow: str | None
    status: str | None
    http_status: int | None
    error_kind: str | None
    error_label: str | None
    tokens_in: int | None
    tokens_out: int | None
    cache_read_tokens: int | None
    cache_write_tokens: int | None
    cost_usd: float | None
    latency_ms: int | None


class _Job(BaseModel):
    id: int
    capability: str | None
    status: str | None
    retry_count: int | None
    created_at: str | None
    started_at: str | None
    completed_at: str | None
    error_message: str | None


class _Card(BaseModel):
    summary: _Run
    job: _Job | None
    attempts: list[_Attempt]


class _Named(BaseModel):
    id: int
    name: str


class _Filters(BaseModel):
    projects: list[_Named]
    providers: list[str]
    capabilities: list[str]
    workflows: list[str]
    statuses: list[str]
    kinds: list[str]
    queue: dict[str, Any]


@router.get("/runs")
async def broker_runs(request: Request) -> _Page:
    return await broker_call("GET", "/management/runs", TypeAdapter(_Page), scopes=_SCOPE,
                             params=run_params(request))


@router.get("/runs/filters")
async def broker_run_filters() -> _Filters:
    return await broker_call("GET", "/management/runs/filters", TypeAdapter(_Filters), scopes=_SCOPE)


@router.get("/runs.csv")
async def broker_runs_csv(request: Request) -> Response:
    """The CSV as AIbroker built it (formula-safe cells), downloaded by the owner's browser."""
    try:
        async with management._client() as client:
            reply = await client.get("/management/runs.csv", params=run_params(request))
    except httpx.HTTPError:
        raise HTTPException(503, "Брокер не ответил. Попробуйте ещё раз.") from None
    if not reply.is_success or not reply.headers.get("content-type", "").startswith("text/csv"):
        raise HTTPException(503, "Выгрузка недоступна. Нужно разрешение runs:read для ключа пульта.")
    return Response(reply.content, media_type="text/csv; charset=utf-8", headers={
        "Content-Disposition": 'attachment; filename="aibroker-requests.csv"', "Cache-Control": "no-store"})


@router.get("/runs/{ref}")
async def broker_run(ref: Annotated[str, Path(pattern=r"^(job-)?[0-9]{1,19}$")]) -> _Card:
    return await broker_call("GET", f"/management/runs/{ref}", TypeAdapter(_Card), scopes=_SCOPE,
                             errors={404: "Запрос не найден: история могла быть очищена."})
