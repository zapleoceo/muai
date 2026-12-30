"""Readers that arrive while the same read is running wait for it instead of starting their own.

The desktop asks for the attention summary and the owner questions on one live event, and both
build the whole board. The key is the journal revision the read started from: a reader that has
seen a newer event starts a new read, so nobody gets an answer older than its own request."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Hashable


class SharedRead[T]:
    """Nothing is kept after the read ends: the next reader always computes anew."""

    def __init__(self) -> None:
        self._running: tuple[Hashable, asyncio.Task[T]] | None = None

    async def get(self, revision: Hashable, build: Callable[[], Awaitable[T]]) -> T:
        running = self._running
        if running and running[0] == revision and running[1].get_loop() is asyncio.get_running_loop():
            return await asyncio.shield(running[1])
        task = asyncio.ensure_future(build())
        self._running = (revision, task)
        task.add_done_callback(self._ended)
        # One reader that gave up (timeout, closed tab) must not cancel the read of the others.
        return await asyncio.shield(task)

    def _ended(self, task: asyncio.Task[T]) -> None:
        if self._running and self._running[1] is task:
            self._running = None
        if not task.cancelled():
            task.exception()  # every waiter may have left: the error is theirs, not an unhandled one
