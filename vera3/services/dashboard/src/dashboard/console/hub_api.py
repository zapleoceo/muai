"""Хаб MCP в пульте: состояние коннекторов по категориям и правка каталога (T1 §18.2 п.5).

Экран «Хаб» и плитка «коннекторы N из M» читают один ответ — `GET /console/api/hub/status`.
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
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
