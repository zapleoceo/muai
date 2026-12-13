"""Отчёт по сайту с серверным кэшем: Cloudflare не дёргается на каждое обновление окна."""
from __future__ import annotations

import asyncio
import os
import time
from datetime import timedelta
from typing import Protocol

from vera_shared.timeutil import utc_naive_now

from dashboard.console import cloudflare_rum as rum
from dashboard.console.sites_contracts import SitesView

DEFAULT_HOST = "zapleo.com"
CACHE_TTL_S = 600
CACHE_LIMIT = 200
DEFAULT_ACCOUNT = "865824c3e1d2ced02b16adb355616363"
NOT_CONNECTED = ("Не подключено. Нужен токен Cloudflare с правом Account Analytics: Read "
                 "в CF_ANALYTICS_TOKEN на сервере (vera3/infra/.env), затем деплой дашборда.")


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


_analytics: SiteAnalytics | None = None


def get_analytics() -> SiteAnalytics:
    global _analytics
    if _analytics is None:
        token = os.environ.get("CF_ANALYTICS_TOKEN", "").strip()
        account = os.environ.get("CF_ANALYTICS_ACCOUNT", "").strip() or DEFAULT_ACCOUNT
        _analytics = (CachedRumAnalytics(rum.CloudflareRum(token), account)
                      if token else NotConnectedAnalytics())
    return _analytics
