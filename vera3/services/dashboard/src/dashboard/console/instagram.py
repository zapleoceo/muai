"""Вход владельца по cookies браузера: пароль и код Вера не спрашивает, вставленное не возвращает."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, SecretStr, ValidationError
from vera_shared.instagram import service

from dashboard.console import session
from dashboard.console.cf_routes import require_console_origin

router = APIRouter(
    prefix="/console/api/connectors/instagram",
    dependencies=[Depends(session.require_console)],
)


class Login(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    cookies: SecretStr


async def operation(action: str, response: Response, args: dict | None = None) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    try:
        if action == "login":
            return await service.login(args or {})
        return await service.run(action, args)
    except Exception as exc:
        # The connector list also runs on hosts without the optional worker.
        if action == "status" and isinstance(exc, FileNotFoundError):
            return {"state": "unavailable", "linked": None, "hint": "Статус Instagram недоступен."}
        raise HTTPException(503, "Подключение Instagram недоступно") from None


@router.get("")
async def status(response: Response) -> dict:
    return await operation("status", response)


@router.post("/login", dependencies=[Depends(require_console_origin)])
async def login(request: Request, response: Response) -> dict:
    try:
        body = Login.model_validate(await request.json())
    except (ValidationError, ValueError):
        raise HTTPException(400, "Вставьте cookies Instagram") from None
    sessionid = service.session_id(body.cookies.get_secret_value())
    if not sessionid:
        raise HTTPException(400, "Не вижу sessionid. Скопируйте значение этой строки целиком.")
    return await operation("login", response, {"sessionid": sessionid})


@router.post("/disconnect", dependencies=[Depends(require_console_origin)])
async def disconnect(response: Response) -> dict:
    return await operation("disconnect", response)
