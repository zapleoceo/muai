"""Точка подмены адаптеров: тесты переопределяют эти зависимости."""
from __future__ import annotations

from dashboard.console.guards import PolicyGuardStore
from dashboard.console.ports import GuardStore
from dashboard.console.sites import SiteAnalytics, get_analytics


def guard_store() -> GuardStore:
    return PolicyGuardStore()


async def site_analytics() -> SiteAnalytics:
    return await get_analytics()
