"""Подключение Cloudflare из пульта: владелец, тот же сайт; токен — только внутрь."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request

from dashboard.console import cf_connect, session
from dashboard.console.actions import require_same_origin
from dashboard.console.sites_contracts import CfConnection

PATH = "/sites/cloudflare"
router = APIRouter(prefix="/console/api", dependencies=[
    Depends(session.require_console), Depends(require_same_origin)])


async def _token_field(request: Request) -> Any:
    # тело читается вручную: ошибка валидации FastAPI вернула бы введённое значение в ответе
    try:
        body = await request.json()
    except ValueError:
        return None
    return body.get("token") if isinstance(body, dict) else None


@router.get(PATH, response_model=CfConnection)
async def cloudflare_status() -> CfConnection:
    return await cf_connect.status()


@router.post(PATH, response_model=CfConnection)
async def cloudflare_connect(request: Request) -> CfConnection:
    try:
        return await cf_connect.connect(await _token_field(request))
    except cf_connect.ConnectRefused as refused:
        raise HTTPException(refused.status, refused.message) from None


@router.delete(PATH, response_model=CfConnection)
async def cloudflare_disconnect() -> CfConnection:
    return await cf_connect.disconnect()
