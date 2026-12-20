"""Owner console to the Broker's scoped project management API."""
from __future__ import annotations

from typing import Annotated, Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Path

from dashboard.console import broker_management, session
from dashboard.console.actions import require_same_origin

router = APIRouter(prefix="/console/api/studio/broker", dependencies=[Depends(session.require_console)])
_WRITE = [Depends(require_same_origin)]
_ProjectId = Annotated[int, Path(gt=0, le=2**63 - 1)]
_MAX_REPLY_BYTES = 128_000
_ERRORS = {
    403: "Управление проектами ещё не подключено.",
    404: "Проект не найден. Обновите список.",
    409: "Состояние проекта изменилось. Обновите карточку.",
    422: "Проверьте поля проекта и выбранные права.",
}


async def _call(method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    try:
        async with broker_management._client() as client:
            reply = await client.request(method, "/management" + path, json=body)
    except httpx.HTTPError:
        raise HTTPException(503, "Управление проектами недоступно.") from None
    if reply.status_code in _ERRORS:
        raise HTTPException(reply.status_code, _ERRORS[reply.status_code])
    if reply.status_code == 204:
        return {"ok": True}
    if reply.status_code not in (200, 201) or len(reply.content) > _MAX_REPLY_BYTES:
        raise HTTPException(503, "Управление проектами недоступно.")
    try:
        data = reply.json()
    except ValueError:
        raise HTTPException(503, "Брокер вернул неверный формат.") from None
    if not isinstance(data, dict):
        raise HTTPException(503, "Брокер вернул неверный формат.")
    return data


@router.get("/project-options")
async def project_options() -> dict[str, Any]:
    return await _call("GET", "/project-options")


@router.get("/projects/{project_id}/detail")
async def project_detail(project_id: _ProjectId) -> dict[str, Any]:
    return await _call("GET", f"/projects/{project_id}")


@router.post("/projects/create", dependencies=_WRITE)
async def project_create(body: dict[str, Any]) -> dict[str, Any]:
    return await _call("POST", "/projects", body)


@router.post("/projects/{project_id}/edit", dependencies=_WRITE)
async def project_edit(project_id: _ProjectId, body: dict[str, Any]) -> dict[str, Any]:
    return await _call("PATCH", f"/projects/{project_id}", body)


@router.post("/projects/{project_id}/agent", dependencies=_WRITE)
async def project_agent(project_id: _ProjectId, body: dict[str, Any]) -> dict[str, Any]:
    return await _call("PUT", f"/projects/{project_id}/agent", body)


@router.post("/projects/{project_id}/rotate", dependencies=_WRITE)
async def project_rotate(project_id: _ProjectId) -> dict[str, Any]:
    return await _call("POST", f"/projects/{project_id}/rotate-token")


@router.post("/projects/{project_id}/delete", dependencies=_WRITE)
async def project_delete(project_id: _ProjectId) -> dict[str, Any]:
    return await _call("DELETE", f"/projects/{project_id}")
