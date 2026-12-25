"""Durable jobs produced by migration 087. NOTIFY is only a wake-up hint."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

from sqlalchemy import literal_column, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.backoff import exp_backoff
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.inbox.sla import DECISION_SLA_MS
from vera_shared.inbox.wake import COUNTERS
from vera_shared.timeutil import utc_naive_now

from dashboard.console.inbox import history_scope, limits
from dashboard.console.inbox.limits import DELIVERY, INPUT, finish, stamp
from dashboard.console.inbox.policy import Row
from dashboard.console.inbox.store import RECEIPT
from dashboard.console.studio_team import repo as store
from dashboard.console.studio_team import state as st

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
        await ensure_cutover()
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


async def ensure_cutover() -> None:
    """Caller owns the Studio lock. Persist one boundary across processes and upgrades."""
    async with st._use() as db:
        if db.get_bind().dialect.name == "postgresql" and not await st.find("inbox", "recovery"):
            await st.put("inbox", "recovery", {"since": stamp(utc_naive_now())})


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


def resume_pending(receipt: Row, ticket: Row) -> bool:
    return bool(receipt.get("decision") == "pending" and not receipt.get("task_id")
                and (ticket.get("rechecks") or ticket.get("manual_retry") or ticket.get("tail")
                     or ticket.get("clarification") and receipt.get("clarification")))


async def already_done(ticket: Row, row: Row) -> bool:
    receipt = row.get("receipt")
    boundary = (await st.find("inbox", "recovery") or {}).get("since")
    if (boundary and (ticket.get("at") or stamp(row["received_at"])) < boundary
            and not ticket.get("manual_retry") and not ticket.get("tail") and not ticket.get("clarification") and not receipt):
        async with st.atomic(), st._use() as db:
            if item := await held(db, INPUT, ticket):
                finish(item, "manual")
        return True
    if not receipt or resume_pending(receipt, ticket):
        return False
    async with st.atomic(), st._use() as db:
        item = await held(db, INPUT, ticket)
        if item:
            finish_input(item, "specialist" if receipt["decision"] == "pending" else "existing")
    return True


def finish_input(item: Item, state: str, **facts: object) -> None:
    """Without a decision the input is repeated within `limits`. A decision clears the traces of the errors."""
    if state in {"specialist", "fallback"}:
        if "failures" not in facts:
            # The pass itself went through, only the decision is missing.
            item.body = {k: v for k, v in item.body.items() if k not in ("failures", "error")}
        limits.recheck(item, state, utc_naive_now(), **facts)
        return
    item.body = {k: v for k, v in item.body.items() if k not in COUNTERS or k == "rechecks"}
    finish(item, state, **facts)


async def settle(ident: int, outcome: tuple[str, str]) -> None:
    """A skipped input must not keep a provisional receipt. Caller holds the Studio lock."""
    receipt = await st.find(RECEIPT, str(ident))
    if receipt and receipt.get("decision") == "pending" and not receipt.get("task_id"):
        await st.put(RECEIPT, str(ident), {**receipt, "decision": outcome[0], "reason": outcome[1]})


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


def first_clock(ticket: Row, previous: Row | None) -> Row:
    """An owner's answer or a second look comes after the decision, so the first clock stands."""
    if not previous or not (ticket.get("clarification") or ticket.get("second_pass")):
        return {}
    return {key: previous[key] for key in ("decision_ms", "late") if key in previous}


def receipt_time(received: datetime, now: datetime, target_ms: int = DECISION_SLA_MS) -> Row:
    delay = elapsed(received, now)
    return {
        "at": now.replace(tzinfo=UTC).isoformat(timespec="microseconds"),
        "decision_ms": delay,
        "late": delay > target_ms,
    }
