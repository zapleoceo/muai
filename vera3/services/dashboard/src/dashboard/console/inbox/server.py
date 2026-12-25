"""Bounded inbox workers. The durable queue also runs without a listener."""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress

import asyncpg
from vera_shared.db.engine import get_engine
from vera_shared.inbox import live_dispatcher
from vera_shared.inbox.sla import DECISION_SLA_MS

from dashboard.console.inbox import catchup, delivery, jobs, rapid
from dashboard.console.studio_team import state as st
from dashboard.loops import pause

log = logging.getLogger(__name__)


async def _listen(wake: asyncio.Event) -> None:
    url = get_engine().url
    while True:
        listener = None
        try:
            listener = await asyncpg.connect(
                url.set(drivername="postgresql").render_as_string(hide_password=False), timeout=4
            )
            gone = asyncio.Event()
            listener.add_termination_listener(lambda _, event=gone: event.set())
            await listener.add_listener("inbox_dispatch", lambda *_: wake.set())
            wake.set()
            await gone.wait()
        except Exception as exc:
            log.warning("inbox listener unavailable: %s", type(exc).__name__)
        finally:
            if listener is not None:
                listener.terminate()
        await asyncio.sleep(2)


async def run_one(kind: str, *, server_dispatcher: bool = False) -> bool:
    ticket = await jobs.reserve(kind)
    if not ticket:
        return False
    try:
        async with asyncio.timeout(10):
            if kind == jobs.INPUT:
                if live_dispatcher.configured_live():
                    await rapid.process_event(ticket, target_s=DECISION_SLA_MS / 1000)
                else:
                    await rapid.process_event(ticket)
            else:
                await delivery.deliver(ticket, server_dispatcher=server_dispatcher)
    except asyncio.CancelledError:
        if kind == jobs.INPUT:
            with suppress(Exception):
                await jobs.give_back(ticket)
        raise
    except Exception as exc:
        await jobs.retry(kind, ticket, exc)
        log.warning("inbox job retry: %s", type(exc).__name__)
    return True


async def _worker(kind: str, wake: asyncio.Event) -> None:
    while True:
        try:
            wake.clear()
            cfg = await st.find("inbox", "config")
            if cfg and cfg.get("enabled") and cfg.get("fast_dispatch"):
                owned = (await live_dispatcher.active() if kind == jobs.INPUT
                         else await live_dispatcher.owns_delivery())
            else:
                owned = True
            if not owned:
                for _ in range(8):
                    if not await run_one(kind):
                        break
                else:
                    await pause(0)
                    continue
        except Exception as exc:
            log.warning("inbox worker unavailable: %s", type(exc).__name__)
        await pause(1.5, wake)


async def serve() -> None:
    while True:
        try:
            if await jobs.activate():
                break
        except Exception as exc:
            log.warning("inbox migration check: %s", type(exc).__name__)
        await asyncio.sleep(10)
    wake = asyncio.Event()
    async with asyncio.TaskGroup() as group:
        group.create_task(_listen(wake))
        group.create_task(catchup.loop())
        group.create_task(_worker(jobs.DELIVERY, wake))
        for _ in range(2):
            group.create_task(_worker(jobs.INPUT, wake))
