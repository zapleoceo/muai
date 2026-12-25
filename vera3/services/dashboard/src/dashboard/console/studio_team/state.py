"""Studio documents in Postgres. Never hold `atomic` across network awaits.

`atomic` is one transaction under one lock (Postgres advisory key plus an in-process lock), so
limit reservations, schedule triggers and run transitions never interleave, per agent, plan or run.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta, timezone
from typing import Any
from weakref import WeakKeyDictionary

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.engine import get_session

from dashboard.console.studio_team import repo

TZ = timezone(timedelta(hours=7))
Row = dict[str, Any]
ACTIVE = ("queued", "running", "sending")
RECENT_RUNS = 80
_tx: ContextVar[AsyncSession | None] = ContextVar("studio_tx", default=None)
_locks: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = WeakKeyDictionary()


def clock() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _local_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    if (lock := _locks.get(loop)) is None:
        lock = _locks[loop] = asyncio.Lock()
    return lock


@asynccontextmanager
async def atomic() -> AsyncIterator[None]:
    """One transaction under the Studio lock; nested calls join the outer one."""
    if _tx.get() is not None:
        yield
        return
    async with _local_lock(), get_session() as session:
        await repo.lock_all(session)
        token = _tx.set(session)
        try:
            yield
        finally:
            _tx.reset(token)


@asynccontextmanager
async def _use() -> AsyncIterator[AsyncSession]:
    current = _tx.get()
    if current is not None:
        yield current
        return
    async with get_session() as session:
        yield session


async def find(kind: str, key: str) -> Row | None:
    async with _use() as s:
        body = await repo.get_body(s, kind, key, lock=_tx.get() is not None)
    return dict(body) if body else None


async def require(kind: str, key: str) -> Row:
    data = await find(kind, key)
    if not data:
        raise HTTPException(404, "Запись не найдена")
    return data


async def rows(kind: str, limit: int | None = None, *, pending: bool = False, states: tuple[str, ...] = ()) -> list[Row]:
    async with _use() as s:
        return await repo.list_bodies(s, kind, limit, ACTIVE if pending else states)


async def recent_runs() -> list[Row]:
    async with _use() as s:
        latest = await repo.list_bodies(s, "run", RECENT_RUNS)
        open_ = await repo.list_bodies(s, "run", None, (*ACTIVE, "review"))
    merged = {r["id"]: r for r in (*open_, *latest)}
    return sorted(merged.values(), key=lambda r: (r.get("at") or "", r["id"]), reverse=True)


async def scheduled_duty_runs(duties: list[str]) -> dict[str, Row]:
    """The latest run of each duty that reached the Broker."""
    async with _use() as s:
        found = await repo.department_runs(s, duties)
    return {row.duty: {"id": row.id, "state": row.state,
                       "started_at": row.started_at and row.started_at.replace(tzinfo=UTC).isoformat()}
            for row in found}


async def put(kind: str, key: str, body: Row) -> Row:
    data = {**body, "id": key}
    async with _use() as s:
        await repo.upsert(s, kind, key, data)
    return data


async def drop_older(kind: str, before: str) -> None:
    async with _use() as s:
        await repo.delete_before(s, kind, before)


async def edit(kind: str, key: str, expected: int, data: Row) -> Row:
    old = await find(kind, key)
    if (old["rev"] if old else 0) != expected:
        raise HTTPException(409, "Запись изменилась. Обновите страницу")
    return await put(kind, key, {**data, "rev": expected + 1, "at": clock()})


def day_start(now: datetime | None = None) -> str:
    local = (now or datetime.now(UTC)).astimezone(TZ)
    start = local.replace(hour=0, minute=0, second=0, microsecond=0)
    return start.astimezone(UTC).isoformat()


async def studio_usage() -> tuple[set[str], set[str]]:
    async with _use() as s:
        return await repo.studio_usage(s)


async def used_today(agent_id: str) -> int:
    async with _use() as s:
        return await repo.count_attempts(s, agent_id, day_start())


async def policy(agent_id: str) -> Row:
    return await find("policy", agent_id) or {
        "id": agent_id,
        "rev": 0,
        "role": "Специалист",
        "lead": None,
        "sources": [],
        "peers": [],
        "limit": None,
        "rules": "",
        "department": "Общий отдел",
    }
