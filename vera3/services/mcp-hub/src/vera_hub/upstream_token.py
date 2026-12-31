"""Токен апстрима с входом OAuth: обновление заранее и один раз после 401."""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

import httpx
from cryptography.fernet import InvalidToken
from sqlalchemy.exc import SQLAlchemyError
from vera_shared.hub.repo_oauth import LoginRequired, renew_grant
from vera_shared.hub.upstream_oauth import (
    OAuthError,
    is_meta_ads,
    is_meta_ads_target,
    meta_read_scope,
)

from vera_hub.errors import UpstreamError

log = logging.getLogger(__name__)

RETRY_S = 30
# Только что выданный токен сервер отверг: новый не поможет, повтор раз в минуту был бы бесконечным.
FRESH_S = 300


class OAuthToken:
    def __init__(self, upstream_id: int, grant: dict[str, Any], http: httpx.AsyncClient, *,
                 expected_url: str | None = None, url: str = "") -> None:
        self._id, self._grant, self._http = upstream_id, grant, http
        self._expected_url = expected_url
        self._meta_ads = is_meta_ads_target(url)
        self._task: asyncio.Task[str] | None = None
        self._retry_at = 0.0

    def _access(self) -> str:
        if self._meta_ads and (not is_meta_ads(self._grant.get("resource", ""))
                               or not meta_read_scope(self._grant.get("scope"))):
            raise UpstreamError("down", "sign-in required")
        return self._grant["access"]

    async def get(self) -> str:
        """Действующий токен; если обновить заранее не вышло, служит прежний."""
        self._access()
        now, renew_at = time.time(), self._grant["renew_at"]
        if renew_at and now >= max(renew_at, self._retry_at) and await self._renew() == "login":
            raise UpstreamError("down", "sign-in required")
        return self._access()

    async def replace(self, rejected: str) -> str:
        """Токен вместо отвергнутого сервером (401)."""
        if self._access() == rejected:
            if time.time() - self._grant["issued_at"] < FRESH_S:
                raise UpstreamError("down", "upstream refused credentials (401)")
            outcome = "later" if time.time() < self._retry_at else await self._renew()
            if outcome == "login":
                raise UpstreamError("down", "sign-in required")
            if outcome == "later":
                raise UpstreamError("down", "sign-in could not be renewed, retry later")
        return self._access()

    async def _renew(self) -> str:
        # Обмен идёт отдельной задачей: таймаут вызова не должен оборвать его между сменой
        # refresh-токена на сервере и записью нового в БД.
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run())
        return await asyncio.shield(self._task)

    async def _run(self) -> str:
        try:
            options = {"expected_url": self._expected_url} if self._expected_url is not None else {}
            self._grant = await renew_grant(self._id, self._grant["access"], self._http, **options)
        except LoginRequired:
            log.warning("hub: upstream %s needs a new sign-in", self._id)
            return "login"
        except (OAuthError, SQLAlchemyError, OSError, InvalidToken, ValueError) as exc:
            log.warning("hub: token renewal for upstream %s failed: %s", self._id,
                        exc.reason if isinstance(exc, OAuthError) else type(exc).__name__)
            self._retry_at = time.time() + RETRY_S
            return "later"
        return "ok"

    async def close(self) -> None:
        if self._task is not None:
            await self._task
