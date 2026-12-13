"""Проверка токена Cloudflare до сохранения: действует ли он и читает ли аналитику аккаунта."""
from __future__ import annotations

import logging
from datetime import timedelta

import httpx
from vera_shared.timeutil import utc_naive_now

from dashboard.console import cloudflare_rum as rum

API = "https://api.cloudflare.com/client/v4"
TIMEOUT_S = 20
_log = logging.getLogger(__name__)


class TokenRejected(ValueError):
    """Токен не прошёл проверку; code — одна из фиксированных причин, без текста Cloudflare."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


async def _active(client: httpx.AsyncClient, path: str, token: str) -> bool:
    # токены пользователя и токены аккаунта проверяются разными адресами
    response = await client.get(f"{API}{path}", headers={"Authorization": f"Bearer {token}"})
    try:
        body = response.json()
    except ValueError:
        body = None
    result = body.get("result") if isinstance(body, dict) else None
    active = (response.status_code == 200 and isinstance(body, dict) and body.get("success") is True
              and isinstance(result, dict) and result.get("status") == "active")
    if not active:
        _log.warning("cloudflare token verify %s: HTTP %s", path.split("/")[1], response.status_code)
    return active


async def verify(token: str, account: str,
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT_S, transport=transport) as client:
            active = (await _active(client, "/user/tokens/verify", token)
                      or await _active(client, f"/accounts/{account}/tokens/verify", token))
    except httpx.HTTPError as error:
        _log.warning("cloudflare token verify unavailable: %s", type(error).__name__)
        raise TokenRejected("unavailable") from error
    if not active:
        raise TokenRejected("invalid")
    until = utc_naive_now()
    probe = rum.CloudflareRum(token, transport=transport)
    try:
        await probe.account(rum.traffic_query(account, until - timedelta(days=1), until, "zapleo.com"))
    except rum.AnalyticsError as error:
        raise TokenRejected("unavailable" if str(error) == rum.UNAVAILABLE else "no_analytics") from error
