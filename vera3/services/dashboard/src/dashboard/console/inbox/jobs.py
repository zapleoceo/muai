"""Studio coordination of the durable inbox and its receipts."""
from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import text
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.inbox import limits
from vera_shared.inbox.contracts import RECEIPT, Row
from vera_shared.inbox.job_lease import QUICK_FAILURES as QUICK_FAILURES
from vera_shared.inbox.job_lease import elapsed as elapsed
from vera_shared.inbox.job_lease import give_back as give_back
from vera_shared.inbox.job_lease import held as held
from vera_shared.inbox.job_lease import renew as renew
from vera_shared.inbox.job_lease import reserve as reserve
from vera_shared.inbox.job_lease import retry as retry
from vera_shared.inbox.limits import DELIVERY as DELIVERY
from vera_shared.inbox.limits import INPUT as INPUT
from vera_shared.inbox.limits import finish as finish
from vera_shared.inbox.limits import stamp as stamp
from vera_shared.inbox.sla import DECISION_SLA_MS
from vera_shared.inbox.wake import COUNTERS
from vera_shared.timeutil import utc_naive_now

from dashboard.console.studio_team import state as st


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
