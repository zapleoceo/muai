"""Provider keys and subscription sign-ins for the owner console."""
from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Path

from dashboard.console import broker_api, session
from dashboard.console.actions import require_same_origin

router = APIRouter(prefix="/console/api/studio/broker", dependencies=[Depends(session.require_console)])
_WRITE = [Depends(require_same_origin)]
_Id = Annotated[int, Path(gt=0, le=2**63 - 1)]
_Account = Annotated[str, Path(pattern=r"^[A-Za-z0-9_-]{1,64}$")]
_Provider = Literal["codex-sub", "claude-sub", "opencode-sub"]
_UNAVAILABLE = "Управление Брокером временно недоступно."


async def _relay(name: str, method: str, path: str, body: dict[str, Any] | None = None,
                 *, empty_ok: bool = False, timeout: float = broker_api.TIMEOUT) -> dict[str, Any]:
    """`empty_ok`: a sign-in step may answer `null`; the console shows it as `{}`."""
    data = await broker_api.call("resources." + name, method, path, body, unavailable=_UNAVAILABLE,
                                 timeout=timeout, shape=(dict, type(None)) if empty_ok else dict)
    return {} if data is None else data


@router.get("/providers")
async def providers() -> dict[str, Any]:
    return await _relay("providers", "GET", "/providers")


@router.post("/provider-keys", dependencies=_WRITE)
async def add_provider_key(body: dict[str, Any]) -> dict[str, Any]:
    return await _relay("key_add", "POST", "/providers/keys", body)


@router.post("/provider-keys/{key_id}/edit", dependencies=_WRITE)
async def edit_provider_key(key_id: _Id, body: dict[str, Any]) -> dict[str, Any]:
    return await _relay("key_edit", "PATCH", f"/providers/keys/{key_id}", body)


@router.post("/provider-keys/{key_id}/test", dependencies=_WRITE)
async def test_provider_key(key_id: _Id) -> dict[str, Any]:
    return await _relay("key_test", "POST", f"/providers/keys/{key_id}/test")


@router.post("/provider-keys/{key_id}/delete", dependencies=_WRITE)
async def delete_provider_key(key_id: _Id) -> dict[str, Any]:
    return await _relay("key_delete", "DELETE", f"/providers/keys/{key_id}")


@router.get("/subscriptions")
async def subscriptions() -> dict[str, Any]:
    return await _relay("subscriptions", "GET", "/subscriptions")


@router.get("/subscriptions/{provider}/{account_id}/login")
async def subscription_login(provider: _Provider, account_id: _Account) -> dict[str, Any]:
    return await _relay("login_state", "GET", f"/subscriptions/{provider}/{account_id}/login",
                        empty_ok=True)


@router.post("/subscriptions/{provider}/{account_id}/login", dependencies=_WRITE)
async def start_subscription_login(provider: _Provider, account_id: _Account) -> dict[str, Any]:
    return await _relay("login_start", "POST", f"/subscriptions/{provider}/{account_id}/login",
                        empty_ok=True)


@router.post("/subscriptions/opencode-sub/{account_id}/logout", dependencies=_WRITE)
async def subscription_sign_out(account_id: _Account) -> dict[str, Any]:
    return await _relay("sign_out", "POST", f"/subscriptions/opencode-sub/{account_id}/logout",
                        timeout=60)  # the CLI revokes the token


@router.post("/subscription-logins/{login_id}/code", dependencies=_WRITE)
async def submit_subscription_code(login_id: _Id, body: dict[str, Any]) -> dict[str, Any]:
    return await _relay("login_code", "POST", f"/subscriptions/login/{login_id}/code", body,
                        empty_ok=True)


@router.post("/subscription-logins/{login_id}/cancel", dependencies=_WRITE)
async def cancel_subscription_login(login_id: _Id) -> dict[str, Any]:
    return await _relay("login_cancel", "POST", f"/subscriptions/login/{login_id}/cancel",
                        empty_ok=True)
