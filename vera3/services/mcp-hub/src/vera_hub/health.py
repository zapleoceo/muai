"""Фоновая проверка здоровья апстримов: initialize + tools/list, итог — в БД для админки.
Пишется смена итога и редкое подтверждение; «Проверить сейчас» пишет всегда."""
from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import Awaitable, Callable
from datetime import timedelta

from vera_shared.hub.repo_upstreams import set_health
from vera_shared.timeutil import utc_naive_now

from vera_hub.catalog import Catalog
from vera_hub.errors import UpstreamError
from vera_hub.upstreams import Registry, Upstream

log = logging.getLogger(__name__)

#: тот же итог пишется в базу не чаще: время проверки на экране отстаёт не больше чем на этот срок
CONFIRM_EVERY = timedelta(minutes=10)
HealthWriter = Callable[[int, str, str, int | None, int | None], Awaitable[None]]


def interval_s() -> float:
    return max(15.0, float(os.environ.get("HUB_HEALTH_INTERVAL_S", "60")))


def stored_error(exc: UpstreamError) -> str:
    # Текст rpc-ошибки пишет апстрим: в базу и в админку он не попадает. Остальные тексты — хаба.
    detail = "upstream returned an error" if exc.kind == "rpc" else str(exc)
    return f"{exc.kind}: {detail}"


def _due(up: Upstream, health: str, error: str, tools: int | None) -> bool:
    """Есть что записать: итог не тот, что в базе, или прошлой записи уже CONFIRM_EVERY."""
    return (up.health_at is None or utc_naive_now() - up.health_at >= CONFIRM_EVERY
            or (health, error[:200]) != (up.health, up.health_error)
            or (tools is not None and tools != up.tool_count))


def _on_change(up: Upstream, write: HealthWriter) -> HealthWriter:
    async def changed(uid: int, health: str, error: str, tools: int | None, latency: int | None) -> None:
        if _due(up, health, error, tools):
            await write(uid, health, error, tools, latency)
    return changed


async def _check(up: Upstream, catalog: Catalog, write: HealthWriter) -> None:
    if (reason := up.blocker()) is not None:
        await write(up.id, reason, "", None, None)
        return
    started = time.monotonic()
    try:
        tools = await catalog.refresh(up)
    except UpstreamError as exc:
        await write(up.id, "down", stored_error(exc), None, None)
        return
    await write(up.id, "ok", "", len(tools), int((time.monotonic() - started) * 1000))


async def check_one(registry: Registry, catalog: Catalog, uid: int) -> bool:
    for up in await registry.upstreams(fresh=True):
        if up.id == uid and not up.blocker():
            await _check(up, catalog, set_health)
            return True
    return False


async def check_all(registry: Registry, catalog: Catalog,
                    write: HealthWriter = set_health) -> None:
    ups = await registry.upstreams(fresh=True)
    results = await asyncio.gather(*(_check(u, catalog, _on_change(u, write)) for u in ups),
                                   return_exceptions=True)
    for up, res in zip(ups, results, strict=True):
        if isinstance(res, Exception):
            log.warning("hub: health check of %s/%s failed: %s", up.project, up.slug,
                        type(res).__name__)


async def health_loop(registry: Registry, catalog: Catalog) -> None:
    # Периодическая проверка по расписанию, а не ожидание условия: интервал — это и есть цель.
    while True:
        try:
            await check_all(registry, catalog)
        except Exception:
            log.exception("hub: health pass crashed")
        await asyncio.sleep(interval_s())
