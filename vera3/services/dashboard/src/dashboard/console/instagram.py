"""Owner-only login: passwords and verification codes are never persisted."""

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
    username: SecretStr
    password: SecretStr
    code: SecretStr = SecretStr("")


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
        raise HTTPException(400, "Проверьте поля входа Instagram") from None
    if not body.username.get_secret_value() or not body.password.get_secret_value():
        raise HTTPException(400, "Введите логин и пароль Instagram")
    return await operation(
        "login", response, {key: value.get_secret_value() for key, value in body}
    )


@router.post("/disconnect", dependencies=[Depends(require_console_origin)])
async def disconnect(response: Response) -> dict:
    return await operation("disconnect", response)
