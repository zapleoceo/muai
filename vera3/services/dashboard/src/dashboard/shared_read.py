"""Readers that arrive while the same read is running wait for it instead of starting their own.

The key includes the journal revision. A newer event starts a new read immediately;
time-sensitive projections also include their time window in the key."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Hashable
from time import monotonic


class SharedRead[T]:
    """Share a running read and optionally keep its result briefly for the same revision."""

    def __init__(self, ttl: float = 0) -> None:
        self._running: tuple[Hashable, asyncio.Task[T]] | None = None
        self._ttl = ttl
        self._until = 0.0

    async def get(self, revision: Hashable, build: Callable[[], Awaitable[T]]) -> T:
        running = self._running
        if (running and running[0] == revision and running[1].get_loop() is asyncio.get_running_loop()
                and (not running[1].done() or monotonic() < self._until)):
            return await asyncio.shield(running[1])
        task = asyncio.ensure_future(build())
        self._running = (revision, task)
        task.add_done_callback(self._ended)
        # One reader that gave up (timeout, closed tab) must not cancel the read of the others.
        return await asyncio.shield(task)

    def _ended(self, task: asyncio.Task[T]) -> None:
        error = task.cancelled() or task.exception()
        if self._running and self._running[1] is task:
            if error or not self._ttl:
                self._running = None
            else:
                self._until = monotonic() + self._ttl
