"""Durable jobs produced by migration 087. NOTIFY is only a wake-up hint."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

from sqlalchemy import literal_column, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.timeutil import utc_naive_now

from dashboard.console.inbox.policy import Row
from dashboard.console.studio_team import repo as store
from dashboard.console.studio_team import state as st

INPUT = "inbox_job"
DELIVERY = "inbox_delivery"
DUE = literal_column("body->>'due'")
DUE_NOW = literal_column(
    """to_char(statement_timestamp() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US')"""
)
LEASE = timedelta(seconds=12)


def stamp(at: datetime) -> str:
    return at.isoformat(timespec="microseconds")


def elapsed(start: datetime, now: datetime) -> int:
    return max(0, int((now - start).total_seconds() * 1000))


async def activate() -> bool:
    """Cut over only after both trigger installations. No archive or cursor reset."""
    async with get_session() as db:
        if db.get_bind().dialect.name != "postgresql":
            return False
        ready = await db.scalar(
            text("""
            SELECT count(*) = 2 FROM pg_trigger
            WHERE (tgrelid, tgname) IN (('events'::regclass, 'inbox_dispatch_event'),
                                         ('room_task_events'::regclass, 'inbox_dispatch_task'))
              AND tgenabled IN ('O','A')
        """)
        )
    if not ready:
        return False
    async with st.atomic():
        cfg = await st.find("inbox", "config")
        if cfg and cfg.get("enabled") and not cfg.get("fast_paused"):
            if not cfg.get("fast_dispatch"):
                await st.put(
                    "inbox",
                    "config",
                    {**cfg, "fast_dispatch": True, "fast_since": stamp(utc_naive_now())},
                )
            return True
    return False


async def reserve(kind: str) -> Row | None:
    """Never hold a row lock or a database connection while waiting for a model."""
    now = utc_naive_now()
    async with get_session() as db:
        job = await db.scalar(
            select(Item)
            .where(Item.kind == kind, DUE <= DUE_NOW)
            .order_by(DUE, Item.id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if job is None:
            return None
        job.body = {**job.body, "fence": uuid4().hex, "due": stamp(now + LEASE)}
        return dict(job.body)


async def held(db: AsyncSession, kind: str, ticket: Row) -> Item | None:
    cfg = await store.get_body(db, "inbox", "config", lock=False)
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


def finish(item: Item, state: str, *, due: datetime | None = None, **facts: object) -> None:
    body = {**item.body, **facts, "state": state}
    body.pop("fence", None)
    body.pop("due", None)
    if due:
        body["due"] = stamp(due)
    item.body = body


async def retry(kind: str, ticket: Row, error: Exception) -> None:
    async with get_session() as db:
        item = await held(db, kind, ticket)
        if not item:
            return
        now = utc_naive_now()
        failures = item.body.get("failures", 0) + 1
        finish(
            item,
            item.body["state"],
            due=now + timedelta(seconds=min(failures, 5)),
            failures=failures,
            error=type(error).__name__,
            overdue=elapsed(datetime.fromisoformat(item.body["at"]), now) > 15000,
        )


def receipt_time(received: datetime, now: datetime, target_ms: int = 15000) -> Row:
    delay = elapsed(received, now)
    return {
        "at": now.replace(tzinfo=UTC).isoformat(timespec="microseconds"),
        "decision_ms": delay,
        "late": delay > target_ms,
    }
