"""Broker operations data in the owner console."""
from __future__ import annotations

from typing import Annotated, Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Path, Request, Response

from dashboard.console import broker_management, session

router = APIRouter(prefix="/console/api/studio/broker", dependencies=[Depends(session.require_console)])
_REQUEST_FILTERS = frozenset({
    "range", "from", "to", "project", "workflow", "capability", "provider", "model",
    "status", "type", "q", "label", "sort", "dir", "page", "tz",
})
_AUDIT_FILTERS = frozenset({"before", "actor", "action"})
_UNAVAILABLE = "Не удалось получить данные Брокера. Попробуйте позже."
_NOT_CONNECTED = "Этот раздел ещё не подключён к Брокеру."
_JSON_LIMIT = 2_000_000
_CSV_LIMIT = 10_000_000


async def _fetch(path: str, request: Request, allowed: frozenset[str] = frozenset(),
                 *, limit: int = _JSON_LIMIT) -> httpx.Response:
    params = {key: value for key, value in request.query_params.items() if key in allowed}
    if any(len(value) > 300 for value in params.values()):
        raise HTTPException(422, "Проверьте длину значения фильтра.")
    try:
        async with broker_management._client() as client:
            reply = await client.get("/management" + path, params=params)
    except httpx.HTTPError:
        raise HTTPException(503, _UNAVAILABLE) from None
    if reply.status_code == 403:
        raise HTTPException(403, _NOT_CONNECTED)
    if reply.status_code == 404:
        raise HTTPException(404, "Запись не найдена или её срок хранения истёк.")
    if reply.status_code == 422:
        raise HTTPException(422, "Проверьте фильтры Брокера.")
    if reply.status_code != 200 or len(reply.content) > limit:
        raise HTTPException(503, _UNAVAILABLE)
    return reply


async def _read(path: str, request: Request, allowed: frozenset[str] = frozenset()) -> dict[str, Any]:
    reply = await _fetch(path, request, allowed)
    try:
        payload = reply.json()
    except ValueError:
        raise HTTPException(503, _UNAVAILABLE) from None
    if not isinstance(payload, dict):
        raise HTTPException(503, _UNAVAILABLE)
    return payload


@router.get("/requests")
async def request_list(request: Request) -> dict[str, Any]:
    return await _read("/requests", request, _REQUEST_FILTERS)


@router.get("/requests.csv")
async def request_csv(request: Request) -> Response:
    reply = await _fetch("/requests.csv", request, _REQUEST_FILTERS, limit=_CSV_LIMIT)
    if reply.headers.get("content-type", "").partition(";")[0].strip().lower() != "text/csv":
        raise HTTPException(503, _UNAVAILABLE)
    return Response(reply.content, media_type="text/csv", headers={
        "Content-Disposition": 'attachment; filename="aibroker-requests.csv"',
        "Cache-Control": "private, no-store",
    })


@router.get("/requests/queue")
async def request_queue(request: Request) -> dict[str, Any]:
    return await _read("/requests/queue", request)


@router.get("/requests/{ref}")
async def request_detail(ref: Annotated[str, Path(pattern=r"^(?:job-)?[1-9][0-9]{0,18}$")],
                         request: Request) -> dict[str, Any]:
    return await _read(f"/requests/{ref}", request)


@router.get("/audit")
async def audit_list(request: Request) -> dict[str, Any]:
    return await _read("/audit", request, _AUDIT_FILTERS)


@router.get("/holds")
async def holds_list(request: Request) -> dict[str, Any]:
    return await _read("/holds", request, frozenset({"page", "project", "kind", "aged"}))


@router.get("/settings")
async def broker_settings(request: Request) -> dict[str, Any]:
    return await _read("/settings", request, frozenset({"tz"}))
