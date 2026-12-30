"""Studio documents in Postgres. Never hold `atomic` across network awaits.

`atomic` is one transaction under one lock (Postgres advisory key plus an in-process lock), so
ticket reservations, schedule triggers and run transitions never interleave, per agent, plan or run.
"""

from __future__ import annotations

from contextlib import AbstractAsyncContextManager
from datetime import UTC, datetime

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db import studio_state
from vera_shared.db.engine import get_session
from vera_shared.db.studio_state import TZ as TZ
from vera_shared.db.studio_state import Row as Row
from vera_shared.db.studio_state import _local_lock as _local_lock
from vera_shared.db.studio_state import _tx as _tx
from vera_shared.db.studio_state import clock as clock

from dashboard.console.studio_team import repo

ACTIVE = ("queued", "running", "sending")
RECENT_RUNS = 80


def atomic() -> AbstractAsyncContextManager[None]:
    return studio_state.atomic(session_factory=get_session, local_lock=_local_lock)


def _use() -> AbstractAsyncContextManager[AsyncSession]:
    return studio_state._use(session_factory=get_session)


async def find(kind: str, key: str) -> Row | None:
    return await studio_state.find(kind, key, session_factory=get_session)


async def require(kind: str, key: str) -> Row:
    data = await find(kind, key)
    if not data:
        raise HTTPException(404, "Запись не найдена")
    return data


async def rows(kind: str, limit: int | None = None, *, pending: bool = False, states: tuple[str, ...] = ()) -> list[Row]:
    async with _use() as s:
        return await repo.list_bodies(s, kind, limit, ACTIVE if pending else states)


async def plan_busy(plan: str) -> bool:
    async with _use() as session:
        states = ACTIVE if plan == "architect-review" else (*ACTIVE, "review")
        return await repo.plan_busy(session, plan, states)


async def scheduled_run(plan: str, slot: datetime) -> Row | None:
    slots = (slot.astimezone(UTC).isoformat(timespec="seconds"), slot.isoformat(timespec="seconds"))
    async with _use() as session:
        return await repo.scheduled_run(session, plan, slots)


async def count_plan_runs(plan: str) -> int:
    async with _use() as session:
        return await repo.count_plan_runs(session, plan)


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
    return await studio_state.put(kind, key, body, session_factory=get_session)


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
    saved = await find("policy", agent_id)
    if saved:
        return {key: value for key, value in saved.items() if key != "limit"}
    return {
        "id": agent_id,
        "rev": 0,
        "role": "Специалист",
        "lead": None,
        "sources": [],
        "peers": [],
        "rules": "",
        "department": "Общий отдел",
    }
