"""Owner controls and the three registered Meta callback addresses."""
from __future__ import annotations

import secrets
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import PlainTextResponse, RedirectResponse
from pydantic import BaseModel, Field, SecretStr
from vera_shared.threads import repo, service
from vera_shared.threads.api import ThreadsAPI, ThreadsError
from vera_shared.threads.meta import signed_user

from dashboard.console import actions, session
from dashboard.console.department.threads_tools import enable_editor

router = APIRouter(prefix="/console/threads")
# Meta sends signed requests without a console session. OAuth return stays owner-only.
callbacks = APIRouter(prefix=router.prefix)
OWNER = [Depends(session.require_console)]
WRITE = [*OWNER, Depends(actions.require_same_origin)]
COOKIE = "vera_threads_oauth"


async def threads_api() -> AsyncIterator[ThreadsAPI]:
    async with httpx.AsyncClient(trust_env=False) as http:
        yield ThreadsAPI(http)


class AppSecret(BaseModel):
    secret: SecretStr = Field(min_length=1, max_length=1024)


@router.get("/status", dependencies=OWNER)
async def status() -> dict[str, Any]:
    _, app = await repo.snapshot(repo.APP)
    _, grant = await repo.snapshot(repo.GRANT)
    return {"configured": bool(app), "connected": bool(grant and grant["expires_at"] > time.time()),
            "expires_at": grant["expires_at"] if grant else None}


@router.post("/secret", dependencies=WRITE)
async def save_secret(body: AppSecret) -> dict[str, bool]:
    if not body.secret.get_secret_value().strip():
        raise HTTPException(422, "Введите секретный ключ Threads")
    generation, _ = await repo.snapshot(repo.APP)
    if not await repo.swap(repo.APP, generation, {"secret": body.secret.get_secret_value().strip()}):
        raise HTTPException(409, "Ключ уже изменён, обновите страницу")
    return {"saved": True}


@router.post("/connect", dependencies=WRITE)
async def connect(response: Response) -> dict[str, str]:
    browser = secrets.token_urlsafe(32)
    try:
        url = await service.start(browser)
    except ThreadsError as exc:
        raise HTTPException(409, str(exc)) from None
    response.set_cookie(COOKIE, browser, max_age=600, secure=True, httponly=True,
                        samesite="lax", path="/console/threads")
    return {"url": url}


@router.get("/callback", dependencies=OWNER)
async def callback(request: Request, api: ThreadsAPI = Depends(threads_api)) -> RedirectResponse:
    state, code = request.query_params.get("state", ""), request.query_params.get("code", "")
    if not state or not code or not request.cookies.get(COOKIE) or request.query_params.get("error"):
        raise HTTPException(400, "Вход Threads отменён; начните подключение заново")
    try:
        await service.complete(state, request.cookies[COOKIE], code, api)
        await enable_editor()
    except ThreadsError as exc:
        raise HTTPException(400, str(exc)) from None
    response = RedirectResponse(session.console_base_url() + "/#connectors", status_code=303)
    response.delete_cookie(COOKIE, path="/console/threads")
    return response


@router.post("/probe", dependencies=WRITE)
async def probe(api: ThreadsAPI = Depends(threads_api)) -> dict[str, Any]:
    try:
        return await service.probe(api)
    except ThreadsError as exc:
        raise HTTPException(502, str(exc)) from None


async def meta_user(request: Request) -> str:
    _, app = await repo.snapshot(repo.APP)
    if not app:
        raise HTTPException(503, "Threads app is not configured")
    form = await request.form()
    try:
        return signed_user(str(form.get("signed_request", "")), app["secret"])
    except ThreadsError as exc:
        raise HTTPException(403, str(exc)) from None


@callbacks.post("/deauthorize")
async def deauthorize(request: Request) -> dict[str, bool]:
    await service.revoke(await meta_user(request))
    return {"success": True}


@callbacks.post("/delete")
async def delete(request: Request) -> dict[str, str]:
    await service.revoke(await meta_user(request))
    code = secrets.token_urlsafe(24)
    await repo.swap("threads_delete:" + code, 0, {"deleted": True})
    return {"url": "https://my.zapleo.com/console/threads/delete?confirmation=" + code,
            "confirmation_code": code}


@callbacks.get("/delete", response_class=PlainTextResponse)
async def deletion_status(confirmation: str = "") -> str:
    if len(confirmation) != 32:
        raise HTTPException(404)
    _, receipt = await repo.snapshot("threads_delete:" + confirmation)
    if not receipt:
        raise HTTPException(404)
    return "Данные подключения Threads удалены."
