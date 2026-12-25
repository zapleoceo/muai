"""Один опрос базы на процесс для всех живых потоков пульта (docs/console-live-store.md).

Тик идёт, только пока его ждёт хотя бы один поток. Хранится лишь последний снимок: медленный
клиент пропускает промежуточные и никого не задерживает. Что читать на тике, решает `read`:
полный опрос — раз в `full_s` (страховка), между ними — только темы, о которых пришёл NOTIFY.
Вход каждый поток проверяет сам, но через общую очередь `Ticker.check`.
"""
from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from dashboard.console import live_hub

# пачка NOTIFY (много событий подряд) не должна превращаться в пачку проб
MIN_TICK_S = 0.2
# страховочный полный опрос всех тем при живом LISTEN (сигнал мог не прийти: продление аренды
# с правкой полей, попытка разбора без правки входящего, присутствие по времени)
FULL_S = 15.0


@dataclass(frozen=True)
class Snapshot:
    """Чтение, одинаковое для всех потоков: журнал выше `floor`, курсоры тем и счётчики NOTIFY."""
    seq: int
    floor: int
    rows: list[tuple[int, str]]
    truncated: bool
    late_at: int
    topics: dict[str, str]
    versions: dict[str, int]

    def covers(self, floor: int) -> bool:
        return self.floor <= floor and not self.truncated


# read(seq, full): full — пора страховочного полного опроса
Read = Callable[[int, bool], Awaitable[Snapshot]]


class Ticker:
    def __init__(self, read: Read, poll_s: float, full_s: float = FULL_S) -> None:
        self.loop = asyncio.get_running_loop()
        self.users = 0
        self.started = 0
        self.error: Exception | None = None
        self._latest: Snapshot | None = None
        self._demand = asyncio.Event()
        self._changed = asyncio.Event()
        self._gate = asyncio.Lock()
        self.task = self.loop.create_task(self._run(read, poll_s, full_s))

    async def after(self, seen: int) -> Snapshot:
        """Снимок новее `seen`; сбой опроса получает каждый поток, молча не ждёт никто."""
        while True:
            if self.error is not None:
                raise self.error
            if self._latest is not None and self._latest.seq > seen:
                return self._latest
            self._demand.set()
            await self._changed.wait()

    async def check(self, allowed: Callable[[], Awaitable[bool]]) -> bool:
        """Проверки входа всех потоков по очереди: потоки просыпаются на одном снимке разом, и без
        очереди каждая вкладка одного входа пошла бы в базу сама. С очередью в базу идёт первая,
        остальные берут её ответ из памяти `closed_sessions`."""
        async with self._gate:
            return await allowed()

    def _publish(self, snapshot: Snapshot) -> None:
        self._latest = snapshot
        self._demand.clear()
        changed, self._changed = self._changed, asyncio.Event()
        changed.set()

    async def _run(self, read: Read, poll_s: float, full_s: float) -> None:
        full_at: float | None = None
        try:
            while True:
                await self._demand.wait()
                woke = live_hub.version()
                self.started += 1
                now = time.monotonic()
                full = full_at is None or now - full_at >= full_s
                if full:
                    full_at = now
                self._publish(await read(self.started, full))
                done = time.monotonic()
                await live_hub.wait_since(woke, poll_s)
                rest = MIN_TICK_S - (time.monotonic() - done)
                if rest > 0 and poll_s > MIN_TICK_S:
                    await asyncio.sleep(rest)
        except Exception as error:
            self.error = error
        finally:
            self.error = self.error or RuntimeError("live ticker stopped")
            self._changed.set()


_ticker: Ticker | None = None


def attach(read: Callable[[], Read], poll_s: float, full_s: float = FULL_S) -> Ticker:
    """Общий тикер процесса; после сбоя или на новом цикле asyncio — новый."""
    global _ticker
    if _ticker is None or _ticker.error is not None or _ticker.loop is not asyncio.get_running_loop():
        _ticker = Ticker(read(), poll_s, full_s)
    _ticker.users += 1
    return _ticker


def detach(ticker: Ticker) -> None:
    global _ticker
    ticker.users -= 1
    if ticker.users:
        return
    ticker.task.cancel()
    if _ticker is ticker:
        _ticker = None
