"""Проверка OA и удаление доступа только из пульта владельца."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request

from dashboard.console.cf_routes import require_console_origin
from dashboard.console.zalo_service import change_oa
from dashboard.console.zalo_service import zalo_summary as zalo_summary

router = APIRouter(prefix="/zalo", dependencies=[Depends(require_console_origin)])


@router.post("/{action}")
async def zalo_action(action: str, request: Request) -> dict:
    if action not in {"connect", "check", "revoke"}:
        raise HTTPException(404, "Неизвестное действие")
    # Ошибка валидации FastAPI не должна вернуть введённое значение.
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise HTTPException(400, "Неверный формат")
    return {"result": await change_oa(action, body)}
