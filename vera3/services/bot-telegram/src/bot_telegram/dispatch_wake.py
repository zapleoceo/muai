"""Wake hints for the existing voice dispatcher. Polling survives a lost connection."""
from __future__ import annotations

import asyncio
import logging

import asyncpg
from vera_shared.db.engine import database_url
from vera_shared.voice_help.policy import help_room

log = logging.getLogger(__name__)
ready = asyncio.Event()


async def listen() -> None:
    while True:
        conn = None
        try:
            conn = await asyncpg.connect(database_url().replace("+asyncpg", "", 1), timeout=4)
            gone = asyncio.Event()
            conn.add_termination_listener(lambda _, event=gone: event.set())
            await conn.add_listener("voice_dispatch_ack", _on_ack)
            ready.set()
            await gone.wait()
        except Exception as exc:
            log.warning("voice dispatch listener unavailable: %s", type(exc).__name__)
        finally:
            if conn is not None:
                conn.terminate()
        await asyncio.sleep(2)


def _on_ack(_conn: asyncpg.Connection, _pid: int, _channel: str, room: str) -> None:
    if room == help_room():
        ready.set()
