"""Event-driven lab worker. Started explicitly by the isolated test launcher only."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress

import asyncpg
from sqlalchemy.exc import DBAPIError

from vera_shared.db.engine import get_engine
from vera_shared.room.messages import NOTIFY_CHANNEL
from vera_shared.timeutil import utc_naive_now

from .engine import drain
from .schema import CHANNEL, ROOM, install_fixture, require_fixture


async def serve(
    ready: asyncio.Event | None = None,
    *,
    connect: Callable[..., Awaitable[asyncpg.Connection]] = asyncpg.connect,
) -> None:
    """Listen first, then replay. A dropped socket invalidates the subscription."""
    require_fixture()
    await install_fixture()
    url = get_engine().url
    wake = asyncio.Event()

    def notify(_connection: object, _pid: int, _channel: str, payload: str) -> None:
        if payload == ROOM:
            wake.set()

    while True:
        listener = None
        try:
            listener = await connect(
                host=url.host,
                port=url.port,
                user=url.username,
                password=url.password,
                database=url.database,
            )
            listener.add_termination_listener(lambda _: wake.set())
            await listener.add_listener(CHANNEL, notify)
            await listener.add_listener(NOTIFY_CHANNEL, notify)
            while not listener.is_closed():
                wake.clear()
                due = await drain()
                if ready:
                    ready.set()
                timeout = max(0.0, (due - utc_naive_now()).total_seconds()) if due else None
                with suppress(TimeoutError):
                    await asyncio.wait_for(wake.wait(), timeout)
        except (OSError, asyncpg.PostgresConnectionError, asyncpg.InterfaceError):
            await asyncio.sleep(0.25)
        except DBAPIError as exc:
            if not exc.connection_invalidated:
                raise
            await asyncio.sleep(0.25)
        finally:
            if listener is not None:
                await listener.close()
