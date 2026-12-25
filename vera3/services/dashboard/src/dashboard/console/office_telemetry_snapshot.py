"""The last computed answer of the telemetry, kept in the only process of the dashboard."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Hashable
from time import monotonic
from typing import Any


class Snapshots:
    """An answer is computed on request, at most once per `keep_s` for a key. A failure is not kept.

    Every key has its own lock: requests for one key share one calculation, a slow key
    (30 days) does not hold up another (24 hours). Keys are few (room, hidden projects,
    period), so locks are kept for the life of the process."""

    def __init__(self, keep_s: float) -> None:
        self._keep_s = keep_s
        self.clear()

    def clear(self) -> None:
        self._locks: dict[Hashable, asyncio.Lock] = {}
        self._taken: dict[Hashable, tuple[float, Any]] = {}

    async def get(self, key: Hashable, build: Callable[[], Awaitable[Any]]) -> Any:
        async with self._locks.setdefault(key, asyncio.Lock()):   # same key: one calculation
            at = monotonic()
            self._taken = {k: v for k, v in self._taken.items() if at - v[0] < self._keep_s}
            if key not in self._taken:
                self._taken[key] = (at, await build())
            return self._taken[key][1]
