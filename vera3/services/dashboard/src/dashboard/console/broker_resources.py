"""Provider keys and subscription sign-ins for the owner console."""
from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Path
from vera_shared.db.engine import get_session
from vera_shared.office.executors.broker_account_report import account_limits
from vera_shared.office.executors.broker_account_store import (
    StoredAccount,
    read_broker_accounts,
)
from vera_shared.office.executors.broker_quota import (
    CLOCK_SKEW,
    QUOTA_REQUIRED,
    QUOTA_STALE,
    quota_key,
)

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


def _windows(login: tuple[str, str], rows: list[StoredAccount], now: datetime) -> list[dict[str, Any]]:
    """Only a fresh, identified capacity reply for this exact login can supply readings."""
    matches = [row for row in rows if row.login == login and row.last_account is not None]
    keys = {quota_key(row, now) for row in matches}
    if len(keys) != 1 or None in keys:
        return []
    latest = max(matches, key=lambda row: row.capacity_at or now)
    account = latest.last_account
    if account is None or not latest.capacity_at or latest.capacity_at > now + CLOCK_SKEW:
        return []
    absent = {item.window for item in account.absent_windows}
    readings = account_limits(account) or []
    result = []
    for key in QUOTA_REQUIRED:
        items = [item for item in readings if item["window"] == key]
        if len(items) != 1 or key in absent:
            continue
        item = items[0]
        used = item["percent_used"]
        try:
            measured = datetime.fromisoformat(item["measured_at"])
            reset = datetime.fromisoformat(item["resets_at"])
            if (type(used) in (int, float) and 0 <= used <= 100
                    and -CLOCK_SKEW <= now - measured <= QUOTA_STALE and reset > max(now, measured)):
                result.append(item)
        except (TypeError, ValueError, OverflowError):
            continue
    return result


@router.get("/subscriptions")
async def subscriptions() -> dict[str, Any]:
    data = await _relay("subscriptions", "GET", "/subscriptions")
    accounts = data.get("accounts")
    if not isinstance(accounts, list):
        return data
    # Claude/Codex get local Office quota enrichment. Go exposes its own authoritative
    # three-window provider reading; the developer capacity cache must not overwrite it.
    logins = [a for a in accounts if isinstance(a, dict)
              and a.get("provider") in {"claude-sub", "codex-sub"}]
    if not logins:
        return data
    for login in logins:
        login["quota_windows"] = []
    try:
        # Local cache only. A quota outage must not lock the owner out of sign-in.
        async with asyncio.timeout(2), get_session() as db:
            now = datetime.now(UTC)
            rows = list((await read_broker_accounts(db, now)).values())
        for login in logins:
            name = login.get("account_id")
            if isinstance(name, str) and name and login.get("state") == "ok":
                key = (login["provider"].removesuffix("-sub"), name)
                login["quota_windows"] = _windows(key, rows, now)
    except Exception as exc:
        logging.getLogger(__name__).warning("Subscription quota unavailable (%s)", type(exc).__name__)
    return data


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
