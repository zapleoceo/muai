"""Точка подмены адаптеров: тесты и этапы E1/E7 переопределяют эти зависимости."""
from __future__ import annotations

from dashboard.console.ports import (
    ExecutorRegistry,
    GuardStore,
    PendingExecutorRegistry,
    PendingGuardStore,
)
from dashboard.console.sites import SiteAnalytics, get_analytics


def executor_registry() -> ExecutorRegistry:
    return PendingExecutorRegistry()


def guard_store() -> GuardStore:
    return PendingGuardStore()


def site_analytics() -> SiteAnalytics:
    return get_analytics()
