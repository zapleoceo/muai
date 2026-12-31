"""Облачные исполнители: только вход владельца и страница пульта, через pult_call недоступны."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request

from dashboard.console import cloud_launchers_setup as setup
from dashboard.console import session
from dashboard.console.actions import require_same_origin
from dashboard.console.cf_routes import require_console_origin
from dashboard.console.cloud_launchers_setup import LaunchersView
from dashboard.console.duet_wake_routes import json_fields, require_owner_session
from dashboard.console.duet_wake_setup import WakeRefused

router = APIRouter(prefix="/console/api/cloud-pickup", dependencies=[
    Depends(session.require_console), Depends(require_same_origin), Depends(require_owner_session)])
_WRITE = [Depends(require_console_origin)]


@router.get("", response_model=LaunchersView)
async def launchers() -> LaunchersView:
    return await setup.view()


@router.post("", response_model=LaunchersView, dependencies=_WRITE)
async def launcher_save(request: Request) -> LaunchersView:
    fields = await json_fields(request)
    try:
        return await setup.save(*(fields.get(key) for key in ("name", "kind", "address", "token")))
    except WakeRefused as refused:
        raise HTTPException(refused.status, refused.message) from None


@router.post("/remove", response_model=LaunchersView, dependencies=_WRITE)
async def launcher_remove(request: Request) -> LaunchersView:
    try:
        return await setup.remove((await json_fields(request)).get("name"))
    except WakeRefused as refused:
        raise HTTPException(refused.status, refused.message) from None


@router.post("/check", dependencies=_WRITE)
async def launcher_check(request: Request) -> dict[str, bool]:
    try:
        await setup.check((await json_fields(request)).get("name"))
    except WakeRefused as refused:
        raise HTTPException(refused.status, refused.message) from None
    return {"ok": True}
