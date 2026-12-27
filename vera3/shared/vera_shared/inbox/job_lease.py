"""Durable inbox leases, with PostgreSQL queue ordering and caller-owned fences."""
from __future__ import annotations

from datetime import datetime, timedelta
from uuid import uuid4

from sqlalchemy import literal_column, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.backoff import exp_backoff
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.db.studio_items import get_body
from vera_shared.inbox import history_scope, limits
from vera_shared.inbox.contracts import Row
from vera_shared.inbox.limits import DELIVERY, INPUT, finish, stamp
from vera_shared.inbox.sla import DECISION_SLA_MS
from vera_shared.timeutil import utc_naive_now

DUE = literal_column("body->>'due'")
DUE_NOW = literal_column(
    """to_char(statement_timestamp() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US')"""
)
# 0 is a new input, 1 a quick recheck, 2 a slow one or a replay of history.
RANK = literal_column("""CASE
    WHEN CAST(body->>'manual_review' AS text) IN ('true', '1') OR CAST(body->>'tail' AS text) IN ('true', '1')
         OR body->>'revisit' IS NOT NULL THEN 2
    WHEN coalesce(body->>'rechecks', body->>'failures', body->>'second_pass') IS NOT NULL THEN 1
    ELSE 0 END""")
OLDEST_EVERY = 4  # each fourth input is the longest overdue one, so repeats never wait forever
_by_rank = 0
LEASE = timedelta(seconds=12)
# Errors in a row that are repeated within seconds. After them the pauses are those of `limits.RECHECKS`.
QUICK_FAILURES = 5


def elapsed(start: datetime, now: datetime) -> int:
    return max(0, int((now - start).total_seconds() * 1000))


async def _responsible(db: AsyncSession, job: Item) -> str | None:
    """Another executor of the card is a reason to deliver it again."""
    return await db.scalar(select(Task.responsible).where(
        Task.room == job.body.get("room"), Task.task_id == job.body.get("task")))


async def reserve(kind: str) -> Row | None:
    """Never hold a row lock or a database connection while waiting for a model.

    New inputs go before repeats: after a long outage the repeats alone could fill every place."""
    global _by_rank
    now = utc_naive_now()
    ranked = kind == INPUT and _by_rank < OLDEST_EVERY - 1
    async with get_session() as db:
        job = await db.scalar(
            select(Item)
            .where(Item.kind == kind, DUE <= DUE_NOW)
            .order_by(*([RANK] if ranked else []), DUE, Item.id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if job is None:
            return None
        if kind == INPUT and job.body.get("tail") and await history_scope.excluded(db, [int(job.id)]):
            finish(job, "manual", manual_review=True)
            return None
        if job.body.get("fence"):
            # The lease ran out, so the process died during the attempt. The lease itself was the short pause.
            failures = job.body.get("failures", 0) + 1
            if failures >= QUICK_FAILURES:
                if kind == DELIVERY:
                    limits.fault(job, now, "LeaseExpired", failed_for=await _responsible(db, job))
                else:
                    limits.recheck(job, "fallback", now, failures=failures, error="LeaseExpired")
                return None
            job.body = {**job.body, "failures": failures, "error": "LeaseExpired"}
        job.body = {**job.body, "fence": uuid4().hex, "due": stamp(now + LEASE)}
        if kind == INPUT and job.body.get("state") in {"specialist", "fallback"}:
            job.body = {**job.body, "state": "rechecking"}
        if kind == INPUT:
            _by_rank = _by_rank + 1 if ranked else 0
        return dict(job.body)


async def give_back(ticket: Row, *, due: datetime | None = None, **facts: object) -> None:
    """A planned stop of an attempt is not a failure: the input is due again, at once by default, its counters stay."""
    async with get_session() as db:
        item = await db.get(Item, (INPUT, ticket["id"]), with_for_update=True)
        if item and item.body.get("fence") == ticket["fence"]:
            finish(item, item.body["state"], due=due or utc_naive_now(), **facts)


async def held(db: AsyncSession, kind: str, ticket: Row) -> Item | None:
    cfg = await get_body(db, "inbox", "config", lock=False)
    if not cfg or not cfg.get("enabled") or not cfg.get("fast_dispatch"):
        return None
    item = await db.get(Item, (kind, ticket["id"]), with_for_update=True)
    return item if item and item.body.get("fence") == ticket["fence"] else None


async def renew(kind: str, ticket: Row) -> bool:
    """Extend only the current, still-valid lease for a job being processed."""
    async with get_session() as db:
        item = await held(db, kind, ticket)
        now = utc_naive_now()
        due = item.body.get("due") if item else None
        if item is None or not isinstance(due, str) or due <= stamp(now):
            return False
        item.body = {**item.body, "due": stamp(now + LEASE)}
        return True


async def retry(kind: str, ticket: Row, error: Exception) -> None:
    async with get_session() as db:
        item = await held(db, kind, ticket)
        if not item:
            return
        now, name = utc_naive_now(), type(error).__name__
        overdue = elapsed(datetime.fromisoformat(item.body["at"]), now) > DECISION_SLA_MS
        if kind == DELIVERY:
            limits.fault(item, now, name, overdue=overdue, failed_for=await _responsible(db, item))
            return
        failures = item.body.get("failures", 0) + 1
        if failures >= QUICK_FAILURES:
            limits.recheck(item, "fallback", now, failures=failures, error=name)
            return
        finish(item, item.body["state"], due=now + timedelta(seconds=exp_backoff(failures, 1)),
               failures=failures, error=name, overdue=overdue)
