"""Отчёт по сайту с серверным кэшем: Cloudflare не дёргается на каждое обновление окна."""
from __future__ import annotations

import asyncio
import hashlib
import time
from datetime import timedelta
from typing import Protocol

from vera_shared.timeutil import utc_naive_now

from dashboard.console import cf_connect
from dashboard.console import cloudflare_rum as rum
from dashboard.console.sites_contracts import SitesView

DEFAULT_HOST = "zapleo.com"
CACHE_TTL_S = 600
CACHE_LIMIT = 200
NOT_CONNECTED = ("Не подключено. Вставь ниже токен Cloudflare с правом "
                 "Account Analytics: Read — пульт проверит его и сохранит на сервере.")


class SiteAnalytics(Protocol):
    async def report(self, host: str, days: int) -> SitesView: ...


class NotConnectedAnalytics:
    async def report(self, host: str, days: int) -> SitesView:
        return SitesView(available=False, hint=NOT_CONNECTED, host=host, days=days)


class CachedRumAnalytics:
    def __init__(self, client: rum.CloudflareRum, account: str) -> None:
        self._client = client
        self._account = account
        self._cache: dict[tuple[str, int], tuple[float, SitesView]] = {}
        self._lock = asyncio.Lock()

    async def report(self, host: str, days: int) -> SitesView:
        async with self._lock:
            cached = self._cache.get((host, days))
            if cached and time.monotonic() - cached[0] < CACHE_TTL_S:
                return cached[1]
            view = await self._fetch(host, days)
            if len(self._cache) >= CACHE_LIMIT:
                self._cache.clear()
            self._cache[(host, days)] = (time.monotonic(), view)
            return view

    async def _fetch(self, host: str, days: int) -> SitesView:
        until = utc_naive_now()
        since = until - timedelta(days=days)
        traffic = rum.parse_traffic(await self._client.account(
            rum.traffic_query(self._account, since, until, host)))
        view = SitesView(available=True, host=host, days=days, fetched_at=until, **traffic)
        # отдельный запрос: отказ по Web Vitals не должен прятать посещаемость
        try:
            view.vitals = rum.parse_vitals(await self._client.account(
                rum.vitals_query(self._account, since, until, host)))
        except rum.AnalyticsError as error:
            view.vitals_error = str(error)
        return view


# (отпечаток токена, адаптер): смена токена в пульте сразу даёт новый адаптер со своим кэшем
_analytics: tuple[str, SiteAnalytics] | None = None


async def get_analytics() -> SiteAnalytics:
    global _analytics
    token = await cf_connect.current_token()
    if not token:
        return NotConnectedAnalytics()
    mark = hashlib.sha256(token.encode()).hexdigest()
    if _analytics is None or _analytics[0] != mark:
        _analytics = (mark, CachedRumAnalytics(rum.CloudflareRum(token), cf_connect.account()))
    return _analytics[1]
