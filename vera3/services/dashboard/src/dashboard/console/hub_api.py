"""Хаб MCP в пульте: состояние коннекторов по категориям и правка каталога (T1 §18.2 п.5).

Экран «Хаб» и плитка «коннекторы N из M» читают один ответ — `GET /console/api/hub/status`.
"""
from __future__ import annotations

import time
from typing import Any

import httpx

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from vera_shared.hub.check_request import check_signature
from vera_shared.hub.repo_upstreams import list_upstreams
from vera_shared.hub.secrets import HubKeyMissing
from vera_shared.hub.names import HubNameError
from vera_shared.hub.repo_categories import save_category
from vera_shared.hub.status import hub_status

from dashboard.console import actions, session
from dashboard.console.vera.hub_catalog import visible_in_personal_hub

router = APIRouter(prefix="/console/api/hub", dependencies=[Depends(session.require_console)])
WRITE = [Depends(actions.require_same_origin)]


class Category(BaseModel):
    id: str = Field(min_length=2, max_length=16)
    title: str = Field(min_length=1, max_length=64)
    sort: int = Field(default=100, ge=0, le=10000)


class Connector(BaseModel):
    project: str = Field(min_length=1, max_length=16)
    slug: str = Field(min_length=1, max_length=16)


@router.post("/check", dependencies=WRITE)
async def check_connector(body: Connector) -> dict[str, bool]:
    row = next((u for u in await list_upstreams()
                if (u.project, u.slug) == (body.project, body.slug) and u.enabled
                and visible_in_personal_hub(u.project, u.slug)), None)
    if row is None:
        raise HTTPException(404, "Нет включённого коннектора")
    at = int(time.time())
    try:
        async with httpx.AsyncClient(timeout=20, trust_env=False) as client:
            response = await client.post(f"http://mcp-hub:8000/internal/check/{row.id}/{at}",
                                         headers={"X-Hub-Check": check_signature(row.id, at)})
            response.raise_for_status()
    except (HubKeyMissing, httpx.HTTPError) as exc:
        raise HTTPException(503, "Хаб не смог проверить коннектор") from exc
    return {"checked": True}


@router.get("/status")
async def status() -> dict[str, Any]:
    return await hub_status(visible=visible_in_personal_hub)


@router.post("/categories", dependencies=WRITE)
async def put_category(body: Category) -> dict[str, Any]:
    try:
        await save_category(body.id, body.title, body.sort)
    except HubNameError as exc:
        raise HTTPException(422, str(exc)) from exc
    return await status()
