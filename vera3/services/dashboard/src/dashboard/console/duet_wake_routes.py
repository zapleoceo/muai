"""Будильник Duet: только вход владельца и страница пульта, через pult_call недоступен."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from vera_shared.office.cloud_pickup_repo import CLOUD
from vera_shared.office.cloud_pickup_repo import SECRET as CLOUD_SECRET
from vera_shared.pult_bridge import VIA_MCP

from dashboard.console import duet_wake_setup, session
from dashboard.console.actions import require_same_origin
from dashboard.console.cf_routes import require_console_origin
from dashboard.console.duet_wake_setup import WakeStatus
from dashboard.dot_subscription import current_deadline

PATH = "/duet-wake"


def require_owner_session() -> None:
    if VIA_MCP.get():
        raise HTTPException(403, "owner session required")


router = APIRouter(prefix="/console/api", dependencies=[
    Depends(session.require_console), Depends(require_same_origin), Depends(require_owner_session)])


async def _fields(request: Request) -> dict[str, Any]:
    # тело читается вручную: ошибка валидации FastAPI вернула бы введённый ключ в ответе
    try:
        body = await request.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


@router.get("/dot-subscription")
async def dot_subscription() -> dict[str, datetime | None]:
    return {"expires_at": await current_deadline()}


@router.get(PATH, response_model=WakeStatus)
async def duet_wake_status() -> WakeStatus:
    return await duet_wake_setup.status()


@router.post(PATH, response_model=WakeStatus, dependencies=[Depends(require_console_origin)])
async def duet_wake_save(request: Request) -> WakeStatus:
    fields = await _fields(request)
    try:
        return await duet_wake_setup.save(fields.get("address"), fields.get("token"))
    except duet_wake_setup.WakeRefused as refused:
        raise HTTPException(refused.status, refused.message) from None


@router.post(PATH + "/check", dependencies=[Depends(require_console_origin)])
async def duet_wake_check() -> dict[str, bool]:
    try:
        await duet_wake_setup.check()
    except duet_wake_setup.WakeRefused as refused:
        raise HTTPException(refused.status, refused.message) from None
    return {"ok": True}


@router.get("/cloud-pickup", response_model=WakeStatus)
async def cloud_pickup_status() -> WakeStatus:
    return await duet_wake_setup.status(secret=CLOUD_SECRET)


@router.post("/cloud-pickup", response_model=WakeStatus,
             dependencies=[Depends(require_console_origin)])
async def cloud_pickup_save(request: Request) -> WakeStatus:
    fields = await _fields(request)
    try:
        return await duet_wake_setup.save(fields.get("address"), fields.get("token"),
                                          secret=CLOUD_SECRET, agent=CLOUD)
    except duet_wake_setup.WakeRefused as refused:
        raise HTTPException(refused.status, refused.message) from None


@router.post("/cloud-pickup/check", dependencies=[Depends(require_console_origin)])
async def cloud_pickup_check() -> dict[str, bool]:
    try:
        await duet_wake_setup.check(secret=CLOUD_SECRET)
    except duet_wake_setup.WakeRefused as refused:
        raise HTTPException(refused.status, refused.message) from None
    return {"ok": True}
