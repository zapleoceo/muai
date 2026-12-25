"""vera3-pult-worker: фоновые циклы Пульта отдельно от экранов. Запуск: python -m dashboard.pult_worker

PULT_LOOPS=inproc (умолчание) — служба простаивает: ни базы, ни кода Пульта не загружает."""
from __future__ import annotations

import asyncio
import logging
import os
import signal
from contextlib import suppress
from pathlib import Path

from vera_shared import flags

log = logging.getLogger(__name__)
HEARTBEAT = Path(os.getenv("PULT_WORKER_HEARTBEAT", "/tmp/pult-worker-alive"))
HEARTBEAT_EVERY = 20.0
GRACE_S = 45.0  # на текущий шаг; меньше stop_grace_period в docker-compose.yml


async def _idle(stop: asyncio.Event) -> None:
    while not stop.is_set():
        HEARTBEAT.touch()
        with suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), HEARTBEAT_EVERY)


async def _work(stop: asyncio.Event) -> None:
    from vera_shared.db.engine import close_engine, init_engine

    from dashboard import background
    from dashboard.console.studio_team import finance_read_stats
    from dashboard.loops_owner import Owner

    await init_engine()
    # Подключение ключа в Пульте не будит эту службу: цикл Bybit сам проверяет расписание.
    owner = Owner(lambda: background.specs(asyncio.Event()))
    try:
        while not stop.is_set():
            if stale := owner.stale():
                log.error("no mark in time: %s", ", ".join(stale))
            else:
                HEARTBEAT.touch()
            with suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), HEARTBEAT_EVERY)
    finally:
        await owner.stop(GRACE_S)
        await finance_read_stats.stop()
        await close_engine()


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    stop = asyncio.Event()
    for sign in (signal.SIGTERM, signal.SIGINT):
        with suppress(NotImplementedError):  # Windows
            asyncio.get_running_loop().add_signal_handler(sign, stop.set)
    await (_work if flags.mode("PULT_LOOPS") == "service" else _idle)(stop)


if __name__ == "__main__":
    asyncio.run(main())
