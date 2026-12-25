"""Provider keys and subscription sign-ins for the owner console."""
from __future__ import annotations

from typing import Annotated, Any, Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException, Path

from dashboard.console import broker_management, session
from dashboard.console.actions import require_same_origin

router = APIRouter(prefix="/console/api/studio/broker", dependencies=[Depends(session.require_console)])
_WRITE = [Depends(require_same_origin)]
_Id = Annotated[int, Path(gt=0, le=2**63 - 1)]
_Account = Annotated[str, Path(pattern=r"^[A-Za-z0-9_-]{1,64}$")]
_Provider = Literal["codex-sub", "claude-sub", "opencode-sub"]
_ERRORS = {
    403: "Управление ещё не подключено.",
    404: "Запись не найдена. Обновите список.",
    409: "Состояние изменилось. Обновите карточку.",
    422: "Проверьте значения полей.",
    429: "Брокер занят. Повторите через несколько секунд.",
}
_UNAVAILABLE = "Управление Брокером временно недоступно."


async def _relay(method: str, path: str, body: dict[str, Any] | None = None,
                 timeout: float = 10) -> dict[str, Any]:
    try:
        async with broker_management._client() as client:
            reply = await client.request(method, "/management" + path, json=body, timeout=timeout)
        if reply.status_code in _ERRORS:
            raise HTTPException(reply.status_code, _ERRORS[reply.status_code])
        if reply.status_code == 204:
            return {"ok": True}
        if reply.status_code in (200, 201) and len(reply.content) <= 2_000_000:
            payload = reply.json()
            if isinstance(payload, dict):
                return payload
            if payload is None and path.startswith("/subscriptions/"):
                return {}
    except (ValueError, httpx.HTTPError):
        pass
    raise HTTPException(503, _UNAVAILABLE)


@router.get("/providers")
async def providers() -> dict[str, Any]:
    return await _relay("GET", "/providers")


@router.post("/provider-keys", dependencies=_WRITE)
async def add_provider_key(body: dict[str, Any]) -> dict[str, Any]:
    return await _relay("POST", "/providers/keys", body)


@router.post("/provider-keys/{key_id}/edit", dependencies=_WRITE)
async def edit_provider_key(key_id: _Id, body: dict[str, Any]) -> dict[str, Any]:
    return await _relay("PATCH", f"/providers/keys/{key_id}", body)


@router.post("/provider-keys/{key_id}/test", dependencies=_WRITE)
async def test_provider_key(key_id: _Id) -> dict[str, Any]:
    return await _relay("POST", f"/providers/keys/{key_id}/test")


@router.post("/provider-keys/{key_id}/delete", dependencies=_WRITE)
async def delete_provider_key(key_id: _Id) -> dict[str, Any]:
    return await _relay("DELETE", f"/providers/keys/{key_id}")


@router.get("/subscriptions")
async def subscriptions() -> dict[str, Any]:
    return await _relay("GET", "/subscriptions")


@router.get("/subscriptions/{provider}/{account_id}/login")
async def subscription_login(provider: _Provider, account_id: _Account) -> dict[str, Any]:
    return await _relay("GET", f"/subscriptions/{provider}/{account_id}/login")


@router.post("/subscriptions/{provider}/{account_id}/login", dependencies=_WRITE)
async def start_subscription_login(provider: _Provider, account_id: _Account) -> dict[str, Any]:
    return await _relay("POST", f"/subscriptions/{provider}/{account_id}/login")


@router.post("/subscriptions/opencode-sub/{account_id}/logout", dependencies=_WRITE)
async def subscription_sign_out(account_id: _Account) -> dict[str, Any]:
    return await _relay("POST", f"/subscriptions/opencode-sub/{account_id}/logout", timeout=60)     # the CLI revokes the token


@router.post("/subscription-logins/{login_id}/code", dependencies=_WRITE)
async def submit_subscription_code(login_id: _Id, body: dict[str, Any]) -> dict[str, Any]:
    return await _relay("POST", f"/subscriptions/login/{login_id}/code", body)


@router.post("/subscription-logins/{login_id}/cancel", dependencies=_WRITE)
async def cancel_subscription_login(login_id: _Id) -> dict[str, Any]:
    return await _relay("POST", f"/subscriptions/login/{login_id}/cancel")
