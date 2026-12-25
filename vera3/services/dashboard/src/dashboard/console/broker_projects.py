"""Owner console to the Broker's scoped project management API."""
from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path

from dashboard.console import broker_api, session
from dashboard.console.actions import require_same_origin

router = APIRouter(prefix="/console/api/studio/broker", dependencies=[Depends(session.require_console)])
_WRITE = [Depends(require_same_origin)]
_ProjectId = Annotated[int, Path(gt=0, le=2**63 - 1)]
_MAX_REPLY_BYTES = 128_000
_UNAVAILABLE = "Управление проектами недоступно."
_WORDS = {
    403: "Управление проектами ещё не подключено.",
    404: "Проект не найден. Обновите список.",
    409: "Состояние проекта изменилось. Обновите карточку.",
    422: "Проверьте поля проекта и выбранные права.",
}


async def _call(name: str, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    return await broker_api.call("projects." + name, method, path, body, words=_WORDS,
                                 unavailable=_UNAVAILABLE, limit=_MAX_REPLY_BYTES)


@router.get("/project-options")
async def project_options() -> dict[str, Any]:
    return await _call("options", "GET", "/project-options")


@router.get("/projects/{project_id}/detail")
async def project_detail(project_id: _ProjectId) -> dict[str, Any]:
    return await _call("detail", "GET", f"/projects/{project_id}")


@router.post("/projects/create", dependencies=_WRITE)
async def project_create(body: dict[str, Any]) -> dict[str, Any]:
    return await _call("create", "POST", "/projects", body)


@router.post("/projects/{project_id}/edit", dependencies=_WRITE)
async def project_edit(project_id: _ProjectId, body: dict[str, Any]) -> dict[str, Any]:
    return await _call("edit", "PATCH", f"/projects/{project_id}", body)


@router.post("/projects/{project_id}/agent", dependencies=_WRITE)
async def project_agent(project_id: _ProjectId, body: dict[str, Any]) -> dict[str, Any]:
    return await _call("agent", "PUT", f"/projects/{project_id}/agent", body)


@router.post("/projects/{project_id}/rotate", dependencies=_WRITE)
async def project_rotate(project_id: _ProjectId) -> dict[str, Any]:
    return await _call("rotate", "POST", f"/projects/{project_id}/rotate-token")


@router.post("/projects/{project_id}/delete", dependencies=_WRITE)
async def project_delete(project_id: _ProjectId) -> dict[str, Any]:
    return await _call("delete", "DELETE", f"/projects/{project_id}")
