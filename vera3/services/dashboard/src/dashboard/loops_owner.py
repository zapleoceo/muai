"""Циклы Пульта идут ровно в одном процессе: у кого замок в базе, тот их и ведёт.

Замок сессионный (`pg_try_advisory_lock`) на отдельном прямом соединении с Postgres. Через pgbouncer в режиме
transaction такой замок не работает; сейчас между службами и базой его нет."""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

import asyncpg
from vera_shared.db.engine import get_engine

from dashboard.loops import Loops, Spec, report

log = logging.getLogger(__name__)
LOCK_KEY = 7_203_126
APPLICATION = "vera3 pult-loops-lock"
RETRY_S = 2.0  # как часто ждущий процесс пробует замок
PING_S = 3.0
PING_TIMEOUT_S = 2.0
#: Прежний владелец замечает обрыв не позже PING_S + PING_TIMEOUT_S. Новый начинает после этого срока.
HANDOVER_S = 6.0
WAIT_LIMIT_S = 300.0  # столько без замка — ещё не поломка: выкладка, перезапуск базы


async def _watch(conn: asyncpg.Connection, lost: asyncio.Event) -> None:
    try:
        while not lost.is_set():
            await asyncio.wait_for(conn.fetchval("SELECT 1"), PING_TIMEOUT_S)
            await asyncio.sleep(PING_S)
    except (OSError, TimeoutError, asyncpg.PostgresError, asyncpg.InterfaceError):
        lost.set()


@asynccontextmanager
async def ownership() -> AsyncIterator[asyncio.Event]:
    """Ждёт замок и держит его. Событие — соединение потеряно, замок мог уйти другому."""
    lost = asyncio.Event()
    url = get_engine().url
    if url.get_backend_name() != "postgresql":  # SQLite тестов: процесс один
        yield lost
        return
    conn = await asyncpg.connect(
        url.set(drivername="postgresql").render_as_string(hide_password=False), timeout=5,
        # Без keepalive сервер часами держал бы замок за пропавшим по сети владельцем.
        server_settings={"application_name": APPLICATION, "tcp_keepalives_idle": "30",
                         "tcp_keepalives_interval": "10", "tcp_keepalives_count": "3"})
    watcher = None
    try:
        conn.add_termination_listener(lambda _: lost.set())
        while not await conn.fetchval("SELECT pg_try_advisory_lock($1)", LOCK_KEY, timeout=5):
            await asyncio.sleep(RETRY_S)
        watcher = asyncio.create_task(_watch(conn, lost), name="pult-loops-lock")
        await asyncio.sleep(HANDOVER_S)
        yield lost
    finally:
        if watcher:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
        conn.terminate()  # вместе с соединением уходит и замок


class Owner:
    """Ведёт циклы, пока замок наш. Потерял соединение — останавливает их и снова ждёт замок."""

    def __init__(self, specs: Callable[[], list[Spec]]) -> None:
        self._specs = specs
        self._loops: Loops | None = None
        self._waiting = time.monotonic()
        self._task = asyncio.create_task(self._run(), name="pult-loops")
        self._task.add_done_callback(report)

    async def _run(self) -> None:
        while True:
            try:
                async with ownership() as lost:
                    if not lost.is_set():
                        await self._hold(lost)
            except (OSError, TimeoutError, asyncpg.PostgresError, asyncpg.InterfaceError) as error:
                log.warning("pult loops wait for the lock: %s", type(error).__name__)
            await asyncio.sleep(RETRY_S)

    async def _hold(self, lost: asyncio.Event) -> None:
        self._loops = Loops(self._specs())
        log.info("pult loops started")
        try:
            await lost.wait()
            log.error("pult loops lost the lock and stop")
        finally:
            await self._loops.cancel()
            self._loops, self._waiting = None, time.monotonic()

    def stale(self) -> list[str]:
        if self._loops:
            return self._loops.stale()
        late = self._task.done() or time.monotonic() - self._waiting > WAIT_LIMIT_S
        return ["lock"] if late else []

    async def stop(self, grace_s: float = 0) -> None:
        if self._loops:
            await self._loops.finish(grace_s)
        self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)
