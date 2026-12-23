"""Точка подмены адаптеров: тесты и этап E1 переопределяют эти зависимости."""
from __future__ import annotations

from dashboard.console.guards import PolicyGuardStore
from dashboard.console.ports import (
    ExecutorRegistry,
    GuardStore,
    PendingExecutorRegistry,
)
from dashboard.console.sites import SiteAnalytics, get_analytics


def executor_registry() -> ExecutorRegistry:
    return PendingExecutorRegistry()


def guard_store() -> GuardStore:
    return PolicyGuardStore()


async def site_analytics() -> SiteAnalytics:
    return await get_analytics()
