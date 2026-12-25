"""vera3-dispatcher: python -m server_dispatcher.service. Режим — DISPATCHER_MODE (по умолчанию off)."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
from datetime import timedelta
from pathlib import Path

import httpx
from vera_shared import flags
from vera_shared.db.engine import close_engine, init_engine
from vera_shared.inbox.project_rules import load_project_rules

from server_dispatcher import shadow, shadow_store
from server_dispatcher.context_client import ContextClient
from server_dispatcher.decide import Ports
from server_dispatcher.mode import ENV, dispatcher_mode
from server_dispatcher.owner_rules import load_owner_rules
from server_dispatcher.queue_client import DEFAULT_QUEUE, QueueClient, broker_http

log = logging.getLogger("server_dispatcher")

HEARTBEAT = Path(os.getenv("DISPATCHER_HEARTBEAT", "/tmp/dispatcher-alive"))
HEARTBEAT_EVERY_S = 60
# Опрос по первичному ключу раз в секунду вместо отдельного LISTEN-соединения: до 1 с задержки
# честно входит в замер SLA, он считается от received_at.
POLL_S = 1.0
REPORT_EVERY = timedelta(minutes=10)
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
    if dispatcher_mode() != "live" or name == "off":
        return None
    return QueueClient(broker, os.environ["BROKER_URL"], name, cancel_pending=True)


def build_ports(search: httpx.AsyncClient, broker: httpx.AsyncClient) -> Ports:
    """`broker` — клиент из `broker_http` (ключ в заголовке); `search` — без ключа Брокера."""
    return Ports(
        context=ContextClient(search, os.environ["SEARCH_URL"], os.environ["INTERNAL_SECRET"]),
        queue=QueueClient(broker, os.environ["BROKER_URL"],
                          flags.text("DISPATCHER_QUEUE") or DEFAULT_QUEUE,
                          cancel_pending=dispatcher_mode() == "live"),
        owner_rules=load_owner_rules,
        project_rules=load_project_rules,
        second=_second(broker),
    )


async def _heartbeat() -> None:
    while True:
        await asyncio.to_thread(HEARTBEAT.touch)
        await asyncio.sleep(HEARTBEAT_EVERY_S)


async def _report(ports: Ports) -> None:
    s = await shadow_store.sla_summary(ports.clock() - timedelta(hours=1))
    log.info("shadow sla 1h: decided=%d in_time=%.1f%% p95_ms=%d fallback=%.1f%%",
             s.total, s.in_time_share * 100, s.p95_ms, s.fallback_share * 100)


async def run_shadow(ports: Ports, stop: asyncio.Event) -> None:
    """Пульс отмечается только после удачного прохода: зависшая или падающая тень видна по healthcheck."""
    cursor, reported = 0, ports.clock()
    while not stop.is_set():
        try:
            cursor = await shadow.pass_once(ports, cursor)
            await asyncio.to_thread(HEARTBEAT.touch)
            if ports.clock() - reported >= REPORT_EVERY:
                reported = ports.clock()
                await _report(ports)
        except Exception as e:  # noqa: BLE001 — проход повторится; текст ошибки БД несёт параметры строки
            log.error("shadow pass failed: %s", type(e).__name__)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), POLL_S)


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    mode = dispatcher_mode()
    if mode == "off" or (missing := missing_config()):
        if mode != "off":
            log.error("%s=%s, but not configured: %s — staying idle", ENV, mode, ", ".join(missing))
        else:
            log.info("%s=off — idle", ENV)
        await _heartbeat()
        return
    await init_engine()
    try:
        async with httpx.AsyncClient() as search, broker_http(os.environ["BROKER_PROJECT_KEY"]) as broker:
            ports = build_ports(search, broker)
            stop = asyncio.Event()
            if mode == "live":
                from server_dispatcher.live import run_live

                loop = asyncio.get_running_loop()
                with contextlib.suppress(NotImplementedError):
                    loop.add_signal_handler(signal.SIGTERM, stop.set)
                try:
                    await run_live(ports, stop, HEARTBEAT)
                finally:
                    with contextlib.suppress(NotImplementedError):
                        loop.remove_signal_handler(signal.SIGTERM)
            else:
                log.info("%s=shadow — decisions go to dispatcher_shadow only", ENV)
                await run_shadow(ports, stop)
    finally:
        await close_engine()


if __name__ == "__main__":
    asyncio.run(main())
