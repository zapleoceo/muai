"""Broker operations data in the owner console."""
from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Path, Request, Response

from dashboard.console import broker_api, session

router = APIRouter(prefix="/console/api/studio/broker", dependencies=[Depends(session.require_console)])
_REQUEST_FILTERS = frozenset({
    "range", "from", "to", "project", "workflow", "capability", "provider", "model",
    "status", "type", "q", "label", "sort", "dir", "page", "tz",
    "request_id", "request_kind", "project_name", "provider_name", "model_name",
    "latency_min", "latency_max", "tokens_min", "tokens_max", "cost_min", "cost_max",
})
_UNAVAILABLE = "Не удалось получить данные Брокера. Попробуйте позже."
_WORDS = {
    403: "Этот раздел ещё не подключён к Брокеру.",
    404: "Запись не найдена или её срок хранения истёк.",
    422: "Проверьте фильтры Брокера.",
}
_JSON_LIMIT = 2_000_000
_CSV_LIMIT = 10_000_000


def _filters(request: Request, allowed: frozenset[str]) -> dict[str, str]:
    params = {key: value for key, value in request.query_params.items() if key in allowed}
    if any(len(value) > 300 for value in params.values()):
        raise HTTPException(422, "Проверьте длину значения фильтра.")
    return params


async def _read(name: str, path: str, request: Request,
                allowed: frozenset[str] = frozenset()) -> dict[str, Any]:
    return await broker_api.call("observability." + name, "GET", path,
                                 params=_filters(request, allowed), words=_WORDS,
                                 unavailable=_UNAVAILABLE, limit=_JSON_LIMIT)


@router.get("/overview")
async def broker_overview(request: Request, response: Response) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    return await _read("overview", "/overview", request, frozenset({"period"}))


@router.get("/requests")
async def request_list(request: Request) -> dict[str, Any]:
    return await _read("requests", "/requests", request, _REQUEST_FILTERS)


@router.get("/requests.csv")
async def request_csv(request: Request) -> Response:
    name = "observability.requests_csv"
    reply = await broker_api.fetch(name, "GET", "/requests.csv",
                                   params=_filters(request, _REQUEST_FILTERS),
                                   unavailable=_UNAVAILABLE, limit=_CSV_LIMIT)
    if reply.status != 200:
        raise broker_api.refusal(reply, _WORDS, _UNAVAILABLE)
    if reply.content_type.partition(";")[0].strip().lower() != "text/csv":
        broker_api.note(name, "bad_reply", reply.status)
        raise HTTPException(503, _UNAVAILABLE)
    return Response(reply.content, media_type="text/csv", headers={
        "Content-Disposition": 'attachment; filename="aibroker-requests.csv"',
        "Cache-Control": "private, no-store",
    })


@router.get("/requests/queue")
async def request_queue(request: Request) -> dict[str, Any]:
    return await _read("queue", "/requests/queue", request)


@router.get("/requests/{ref}")
async def request_detail(ref: Annotated[str, Path(pattern=r"^(?:job-)?[1-9][0-9]{0,18}$")],
                         request: Request) -> dict[str, Any]:
    return await _read("request", f"/requests/{ref}", request)
