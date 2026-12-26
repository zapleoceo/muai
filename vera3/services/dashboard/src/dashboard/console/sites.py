"""Отчёт по сайту с серверным кэшем: Cloudflare не дёргается на каждое обновление окна."""
from __future__ import annotations

import asyncio
import hashlib
import time
from datetime import timedelta
from functools import partial
from typing import Protocol

from vera_shared.timeutil import utc_naive_now

from dashboard.console import cf_connect
from dashboard.console import cloudflare_rum as rum
from dashboard.console.sites_contracts import SitesView

DEFAULT_HOST = "zapleo.com"
CACHE_TTL_S = 600
CACHE_LIMIT = 200
NOT_CONNECTED = "Cloudflare не подключён."


class SiteAnalytics(Protocol):
    async def report(self, host: str, days: int) -> SitesView: ...


class NotConnectedAnalytics:
    async def report(self, host: str, days: int) -> SitesView:
        return SitesView(available=False, hint=NOT_CONNECTED, host=host, days=days)


class CachedRumAnalytics:
    """Кэш и общий поход в Cloudflare на пару «сайт, период».

    Одинаковые одновременные запросы ждут одну задачу, разные пары друг друга не ждут.
    Задача живёт в `_inflight` только до своего конца, поэтому записей не больше, чем
    походов в полёте. Ошибка уходит всем ждущим этой задачи и в кэш не попадает.
    Отмена одного ждущего не отменяет поход: остальные получат ответ (`asyncio.shield`).
    """

    def __init__(self, client: rum.CloudflareRum, account: str) -> None:
        self._client = client
        self._account = account
        self._cache: dict[tuple[str, int], tuple[float, SitesView]] = {}
        self._inflight: dict[tuple[str, int], asyncio.Task[SitesView]] = {}

    async def report(self, host: str, days: int) -> SitesView:
        key = (host, days)
        cached = self._cache.get(key)
        if cached and time.monotonic() - cached[0] < CACHE_TTL_S:
            return cached[1]
        task = self._inflight.get(key)
        if task is None:
            task = asyncio.create_task(self._fetch_and_store(key))
            self._inflight[key] = task
            task.add_done_callback(partial(self._finished, key))
        return await asyncio.shield(task)

    async def _fetch_and_store(self, key: tuple[str, int]) -> SitesView:
        view = await self._fetch(*key)
        if len(self._cache) >= CACHE_LIMIT:
            self._cache.clear()
        self._cache[key] = (time.monotonic(), view)
        return view

    def _finished(self, key: tuple[str, int], task: asyncio.Task[SitesView]) -> None:
        if self._inflight.get(key) is task:
            del self._inflight[key]
        # Забираем исключение, если ждущих не осталось: иначе asyncio выведет в журнал
        # трассировку с цепочкой исключений httpx, а в ней бывает адрес запроса.
        if not task.cancelled():
            task.exception()

    async def _fetch(self, host: str, days: int) -> SitesView:
        until = utc_naive_now()
        since = until - timedelta(days=days)
        traffic = rum.parsed(rum.parse_traffic, await self._client.account(
            rum.traffic_query(self._account, since, until, host)))
        view = SitesView(available=True, host=host, days=days, fetched_at=until, **traffic)
        # отдельный запрос: отказ по Web Vitals не должен прятать посещаемость
        try:
            view.vitals = rum.parsed(rum.parse_vitals, await self._client.account(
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
