"""Transaction and document access shared by Studio and Dispatcher."""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta, timezone
from typing import Any
from weakref import WeakKeyDictionary

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db import studio_items
from vera_shared.db.engine import allow_longer, get_session

Row = dict[str, Any]
SessionFactory = Callable[[], AbstractAsyncContextManager[AsyncSession]]
TZ = timezone(timedelta(hours=7))

# The pre-PostgreSQL Studio used BEGIN IMMEDIATE to serialize these transactions.
LOCK_KEY = 0x5653_5455_4449_4F
LOCK_WAIT_S = 60
_tx: ContextVar[AsyncSession | None] = ContextVar("studio_tx", default=None)
_locks: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = WeakKeyDictionary()


def clock() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _local_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    if (lock := _locks.get(loop)) is None:
        lock = _locks[loop] = asyncio.Lock()
    return lock


async def lock_all(session: AsyncSession) -> None:
    """Allow the serialized Studio queue to wait longer than the ordinary lock timeout."""
    if session.bind.dialect.name == "postgresql":
        await allow_longer(session, lock_s=LOCK_WAIT_S)
        await session.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": LOCK_KEY})


@asynccontextmanager
async def atomic(
    *,
    session_factory: SessionFactory | None = None,
    local_lock: Callable[[], asyncio.Lock] | None = None,
) -> AsyncIterator[None]:
    """One transaction under the Studio lock. Nested callers join it."""
    if _tx.get() is not None:
        yield
        return
    async with (local_lock or _local_lock)(), (session_factory or get_session)() as session:
        await lock_all(session)
        token = _tx.set(session)
        try:
            yield
        finally:
            _tx.reset(token)


@asynccontextmanager
async def _use(*, session_factory: SessionFactory | None = None) -> AsyncIterator[AsyncSession]:
    current = _tx.get()
    if current is not None:
        yield current
        return
    async with (session_factory or get_session)() as session:
        yield session


async def find(kind: str, key: str, *, session_factory: SessionFactory | None = None) -> Row | None:
    async with _use(session_factory=session_factory) as session:
        return await studio_items.find(kind, key, session=session, lock=_tx.get() is not None)


async def put(
    kind: str, key: str, body: Row, *, session_factory: SessionFactory | None = None
) -> Row:
    async with _use(session_factory=session_factory) as session:
        return await studio_items.put(kind, key, body, session=session)
