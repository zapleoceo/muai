"""Start the Dispatcher service in DISPATCHER_MODE (off by default)."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
from collections.abc import Callable
from pathlib import Path

import httpx
from vera_shared import flags
from vera_shared.db.engine import close_engine, init_engine
from vera_shared.inbox.dispatch_core.context_client import ContextClient
from vera_shared.inbox.dispatch_core.decide import Ports
from vera_shared.inbox.dispatch_core.owner_rules import load_owner_rules
from vera_shared.inbox.project_rules import load_project_rules

from server_dispatcher.mode import ENV, dispatcher_mode
from server_dispatcher.queue_client import DEFAULT_QUEUE, QueueClient, broker_http
from server_dispatcher.runtime import InboxRuntime

log = logging.getLogger("server_dispatcher")

HEARTBEAT = Path(os.getenv("DISPATCHER_HEARTBEAT", "/tmp/dispatcher-alive"))
HEARTBEAT_EVERY_S = 60
# Решение владельца #13630: ключ проекта Веры и общий лимит Веры, отдельного проекта Брокера нет.
REQUIRED = ("BROKER_URL", "BROKER_PROJECT_KEY", "SEARCH_URL", "INTERNAL_SECRET")
# The strongest chain that Vera already has in the Broker.
SECOND_QUEUE = "agent.office.qa"


def missing_config() -> list[str]:
    """Имена незаданных переменных (значения не читаются в журнал)."""
    return [name for name in REQUIRED if not os.environ.get(name)]


def _second(broker: httpx.AsyncClient) -> QueueClient | None:
    """The second look. Its queue is a setting until the role "агент Веры" gets a chain of its own."""
    name = flags.text("DISPATCHER_SECOND_QUEUE").strip() or SECOND_QUEUE
    if name == "off":
        return None
    return QueueClient(broker, os.environ["BROKER_URL"], name, cancel_pending=True)


def build_ports(search: httpx.AsyncClient, broker: httpx.AsyncClient) -> Ports:
    """`broker` — клиент из `broker_http` (ключ в заголовке); `search` — без ключа Брокера."""
    return Ports(
        context=ContextClient(search, os.environ["SEARCH_URL"], os.environ["INTERNAL_SECRET"]),
        queue=QueueClient(broker, os.environ["BROKER_URL"],
                          flags.text("DISPATCHER_QUEUE") or DEFAULT_QUEUE,
                          cancel_pending=True),
        owner_rules=load_owner_rules,
        project_rules=load_project_rules,
        second=_second(broker),
    )


async def _heartbeat() -> None:
    while True:
        await asyncio.to_thread(HEARTBEAT.touch)
        await asyncio.sleep(HEARTBEAT_EVERY_S)


async def main(build_runtime: Callable[[], InboxRuntime] | None = None) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    mode = dispatcher_mode()
    if mode == "off" or (missing := missing_config()):
        if mode != "off":
            log.error("%s=%s, but not configured: %s — staying idle", ENV, mode, ", ".join(missing))
        else:
            log.info("%s=off — idle", ENV)
        await _heartbeat()
        return
    if build_runtime is None:
        raise RuntimeError("Dispatcher live mode requires the container bootstrap")
    await init_engine()
    try:
        async with httpx.AsyncClient() as search, broker_http(os.environ["BROKER_PROJECT_KEY"]) as broker:
            ports = build_ports(search, broker)
            from server_dispatcher.live import run_live

            stop = asyncio.Event()
            loop = asyncio.get_running_loop()
            with contextlib.suppress(NotImplementedError):
                loop.add_signal_handler(signal.SIGTERM, stop.set)
            try:
                await run_live(ports, stop, HEARTBEAT, runtime=build_runtime())
            finally:
                with contextlib.suppress(NotImplementedError):
                    loop.remove_signal_handler(signal.SIGTERM)
    finally:
        await close_engine()


if __name__ == "__main__":
    asyncio.run(main())
