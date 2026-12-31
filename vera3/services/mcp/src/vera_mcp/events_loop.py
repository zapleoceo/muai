"""Фоновый цикл доставки MCP Events внутри lifespan сервиса: один дешёвый SELECT за виток."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncIterator

from vera_shared import flags
from vera_shared.db.engine import get_session
from vera_shared.office.file_repository import prune_expired
from vera_shared.room.event_outbox import prune_outbox
from vera_shared.room.passport_poll import queue_due

from vera_mcp import duet_wake, room_wake
from vera_mcp.events_deliver import deliver_due

log = logging.getLogger(__name__)

POLL_S = 5.0
PRUNE_EVERY_S = 6 * 3600.0


def delivery_enabled() -> bool:
    return flags.on("MCP_EVENTS_DELIVERY")


async def _prune() -> None:
    async with get_session() as s:
        removed = await prune_outbox(s)
        files = await prune_expired(s)
    if removed:
        log.info("mcp events: pruned %s outbox rows", removed)
    if files:
        log.info("office: pruned %s expired temporary files", files)


async def run_delivery_loop(*, poll_s: float = POLL_S) -> None:
    next_passport = 0.0
    last_prune = float("-inf")
    while True:
        try:
            await deliver_due()
            if time.monotonic() - last_prune >= PRUNE_EVERY_S:
                last_prune = time.monotonic()
                await _prune()
        except asyncio.CancelledError:
            raise
        except Exception:
            # сбой БД не должен ронять сервис: следующий виток повторит
            log.exception("mcp events: delivery loop iteration failed")
        try:
            await duet_wake.wake_for_voice()
        except Exception as exc:  # noqa: BLE001 — the hourly round still finds the request
            log.warning("duet wake: voice requests unavailable: %s", type(exc).__name__)
        try:
            await duet_wake.wake_for_question()
        except Exception as exc:  # noqa: BLE001 — the owner gets the question by its deadline anyway
            log.warning("duet wake: question requests unavailable: %s", type(exc).__name__)
        if time.monotonic() >= next_passport:
            next_passport = time.monotonic() + 30
            try:
                if await queue_due():
                    await room_wake.bump()
            except Exception:  # noqa: BLE001 — independent retry, no client details in logs
                log.warning("room passport scheduler unavailable")
        await asyncio.sleep(poll_s)


@contextlib.asynccontextmanager
async def delivery_running() -> AsyncIterator[None]:
    if not delivery_enabled():
        log.info("mcp events: delivery disabled (MCP_EVENTS_DELIVERY=0)")
        yield
        return
    task = asyncio.create_task(run_delivery_loop(), name="mcp-events-delivery")
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
