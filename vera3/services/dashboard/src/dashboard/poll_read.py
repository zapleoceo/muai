"""Short-lived owner-console snapshots, invalidated by task journal events."""
from __future__ import annotations

from collections.abc import Awaitable, Callable, Hashable

from vera_shared.db.engine import get_session
from vera_shared.timeutil import utc_naive_now

from dashboard.console import live_repo
from dashboard.shared_read import SharedRead


class PollRead[T]:
    def __init__(self, *, ttl: float = 2.5) -> None:
        self._read = SharedRead[T](ttl=ttl)

    async def get(self, build: Callable[[], Awaitable[T]], *, key: Hashable = None) -> T:
        async with get_session() as session:
            revision = await live_repo.last_event_id(session)
        window = int(utc_naive_now().timestamp() / 2.5)
        return await self._read.get((revision, window, key), build)
