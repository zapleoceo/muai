"""Advisory-замок построителя связей: общий для цикла brain-triage и ручных пересчётов."""
from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from vera_shared.db.advisory import try_advisory_lock

__all__ = ["LINKS_LOCK_KEY", "LinksBusyError", "links_lock", "require_links_lock"]

LINKS_LOCK_KEY = 7_340_042


class LinksBusyError(RuntimeError):
    """Замок построителя связей занят: идёт проход цикла или другой пересчёт."""


@asynccontextmanager
async def links_lock() -> AsyncIterator[bool]:
    async with try_advisory_lock(LINKS_LOCK_KEY) as got:
        yield got


@asynccontextmanager
async def require_links_lock() -> AsyncIterator[None]:
    """Как `links_lock`, но занятый замок — `LinksBusyError`: пересчёт не должен гоняться с циклом
    за одни и те же строки `event_entities`; повторить можно через минуту."""
    async with links_lock() as got:
        if not got:
            raise LinksBusyError("построитель связей занят (проход цикла или другой пересчёт) — "
                                 "повторите позже")
        yield
