"""One reader of a Bybit key at a time, in every process: the exchange limits the rate per key.

The lock belongs to a database transaction, so a crash, a restart or a lost connection releases it.
"""
from __future__ import annotations

import hashlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from vera_shared.db.engine import allow_longer, get_session

LOCK_TIMEOUT = "55P03"
HOLD_IDLE_S = 300  # the read (bybit_sync.CARD_BUDGET) and then the wait for the Studio lock


class Busy(RuntimeError):
    """Another reader holds this key."""


def lock_key(scope: str) -> int:
    return int.from_bytes(hashlib.sha256(f"bybit-read:{scope}".encode()).digest()[:8], signed=True)


@asynccontextmanager
async def hold(scope: str, *, wait_s: float = 0) -> AsyncIterator[None]:
    """wait_s=0 gives up at once. A waiting reader is queued by Postgres and goes before any later attempt."""
    async with get_session() as s:
        if s.bind.dialect.name == "postgresql":  # unit tests run on SQLite in one process
            key = {"key": lock_key(scope)}
            if wait_s:
                await allow_longer(s, lock_s=wait_s)
                try:
                    await s.execute(text("SELECT pg_advisory_xact_lock(:key)"), key)
                except DBAPIError as exc:
                    if getattr(exc.orig, "sqlstate", None) != LOCK_TIMEOUT:
                        raise
                    raise Busy from None
            elif not await s.scalar(text("SELECT pg_try_advisory_xact_lock(:key)"), key):
                raise Busy
            # The reader works in other sessions meanwhile, so this transaction stands idle with the key.
            await allow_longer(s, idle_s=HOLD_IDLE_S)
        yield
