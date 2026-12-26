"""Дневной разбор и ночной пересчёт (T1 §17.3). Каждый прогон оставляет запись итога в financier_runs."""
from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

from vera_shared.timeutil import utc_naive_now

from dashboard.console.financier import (
    agent,
    backlog_groups,
    bank_offers,
    deps_io,
    deps_ledger,
    deps_plan,
    event_review,
    resume,
    review_memory,
    runs,
    suggestions,
)
from dashboard.console.financier.forecast import compute as forecast
from dashboard.console.financier.handoff import Handoff
from dashboard.console.financier.review import review_tx
from dashboard.console.financier.review_assess import tx_print
from dashboard.console.financier.tools import Ctx, plain

log = logging.getLogger(__name__)

DAILY_LIMIT = 50
NIGHTLY_LIMIT = 200
INBOX_LIMIT = 20
RECEIPT_LIMIT = 12
RECEIPT_LOOKBACK = timedelta(days=90)
FRESH = timedelta(days=2)
Pass = Callable[[Ctx, "agent.Ask | None"], Awaitable[dict[str, Any]]]


async def _review(tx: dict[str, Any], ctx: Ctx, ask: agent.Ask | None) -> dict[str, Any] | None:
    """None — сбой; попытка записана. Голову очереди сбойная операция держит не дольше MAX_ATTEMPTS."""
    try:
        context = suggestions.fingerprint(sorted(ctx.refs), tx_print(tx))
        async with resume.checkpoint(ask, f"tx:{tx['id']}", context) as bound:
            return await review_tx(tx, ctx, bound)
    except resume.Deferred:
        return {"pending": True}
    except Exception as exc:  # noqa: BLE001 — одна операция не должна ронять прогон; тип ошибки — в журнал
        log.warning("financier: tx %s: %s", tx["id"], type(exc).__name__)
        await review_memory.remember(await review_memory.failure_subject(tx["id"]), tx_print(tx), "error")
        return None


async def _gave_up(tx_id: int) -> bool:
    memory = await review_memory.seen(await review_memory.failure_subject(tx_id))
    return memory is None or memory["attempts"] >= review_memory.MAX_ATTEMPTS


def _tally(results: list[dict[str, Any]], failed: int) -> dict[str, Any]:
    models = [r["model"] for r in results if r.get("model")]
    return {"reviewed": len(results), "failed": failed, "skipped": sum(1 for r in results if r["skipped"]),
            "suggested": sum(r["suggested"] for r in results),
            "unknown": sum(1 for r in results if not r["explained"] and not r["skipped"]),
            "model": Counter(models).most_common(1)[0][0] if models else None}


async def _finish(kind: str, started: Any, summary: dict[str, Any]) -> dict[str, Any]:
    summary["open_suggestions"] = await suggestions.count()
    status = "partial" if summary["failed"] or summary.get("pending") else "ok"
    await runs.record(kind, started, utc_naive_now(), status, summary, model=summary.pop("model", None))
    return {**summary, "status": status}


async def _inbox(ctx: Ctx, ask: agent.Ask | None, done: dict[int, Any]) -> tuple[int, int]:
    """Подтвердить обработанные входящие в журнале Финансиста, включая восстановленные до курсора."""
    cursor = await runs.last_value("daily", "inbox_cursor")
    handled = 0
    for item in await deps_io.finance_inbox(cursor, INBOX_LIMIT, refs=ctx.refs):
        cursor = max(cursor, item["id"])
        tx_id = item["tx_id"]
        subject, print_ = f"inbox:{item['id']}", suggestions.fingerprint(tx_id, item.get("summary"))
        if tx_id is None or review_memory.settled(await review_memory.seen(subject), print_):
            continue
        if tx_id not in done:
            one = await deps_ledger.transactions(ctx.refs, tx_id=tx_id, limit=1)
            if not one:
                continue
            done[tx_id] = await _review(one[0], ctx, ask)
        if done[tx_id] and done[tx_id].get("pending"):
            continue
        if done[tx_id] is None:
            await review_memory.remember(subject, print_, "error")
            continue
        await review_memory.remember(subject, print_, "done")
        handled += 1
    return handled, cursor


async def daily_pass(ctx: Ctx, ask: agent.Ask | None = None) -> dict[str, Any]:
    """Новые операции после курсора и финансовые входящие от диспетчера (reaction=to_finance)."""
    with backlog_groups.one_reading():
        return await _daily(ctx, ask)


async def _daily(ctx: Ctx, ask: agent.Ask | None) -> dict[str, Any]:
    started = utc_naive_now()
    cursor = await runs.last_value("daily", "cursor")
    found = await deps_ledger.transactions(ctx.refs, after_id=cursor, since=started - FRESH,
                                           limit=DAILY_LIMIT)
    done: dict[int, Any] = {}
    blocked = False
    for tx in found:
        done[tx["id"]] = await _review(tx, ctx, ask)
        if done[tx["id"]] is None:
            blocked = blocked or not await _gave_up(tx["id"])
        elif done[tx["id"]].get("pending"):
            blocked = True
        if not blocked:
            cursor = tx["id"]
    if isinstance(ask, (resume.Broker, Handoff)):
        # Outstanding submissions survive the 48-hour cutoff and the nightly pass.
        for tx_id in await resume.pending_transactions():
            if tx_id not in done:
                row = await deps_ledger.transactions(ctx.refs, tx_id=tx_id, limit=1)
                if row:
                    done[tx_id] = await _review(row[0], ctx, ask)
    waiting = set()
    events, errors = await event_review.review_events(ctx, ask, INBOX_LIMIT, waiting) if ask else (0, 0)
    handled, inbox_cursor = await _inbox(ctx, ask, done)
    for tx_id in await deps_ledger.transactions_with_new_receipts(ctx.refs, ctx.today - RECEIPT_LOOKBACK,
                                                                 RECEIPT_LIMIT):
        if tx_id not in done:
            row = await deps_ledger.transactions(ctx.refs, tx_id=tx_id, limit=1)
            if row:
                done[tx_id] = await _review(row[0], ctx, ask)
    results = [r for r in done.values() if r is not None and not r.get("pending")]
    failed = sum(r is None for r in done.values()) + errors
    pending = sum(1 for r in done.values() if r and r.get("pending")) + len(waiting)
    summary = {**_tally(results, failed), "inbox": handled + events, "events": events,
                "pending": pending, "cursor": cursor, "inbox_cursor": inbox_cursor}
    summary["suggested"] += await bank_offers.refresh(ctx.refs)
    return await _finish("daily", started, summary)


async def nightly_pass(ctx: Ctx, ask: agent.Ask | None = None) -> dict[str, Any]:
    """Сверка суток с планом (предложения), пересборка плана по F7, прогноз в USD, короткая сводка."""
    with backlog_groups.one_reading():
        return await _nightly(ctx, ask)


async def _nightly(ctx: Ctx, ask: agent.Ask | None) -> dict[str, Any]:
    started = utc_naive_now()
    found = await deps_ledger.transactions(ctx.refs, since=started - timedelta(days=1), limit=NIGHTLY_LIMIT)
    reviewed = [await _review(tx, ctx, ask) for tx in found]
    created = rebuilt = 0
    for ob in await deps_plan.obligations(ctx.refs):
        change = await deps_plan.rebuild_plan(ob["id"], ctx.today)  # просрочку отмечает сам F7
        created += change.get("inserted", 0)
        rebuilt += 1
    outlook = await forecast(ctx.refs, ctx.today, 30)
    results = [r for r in reviewed if r is not None and not r.get("pending")]
    failed = sum(r is None for r in reviewed)
    summary = {**_tally(results, failed), "pending": len(reviewed) - len(results) - failed, "created": created, "rebuilt": rebuilt,
               "forecast_30d": plain(outlook),
               "net_usd_30d": None if outlook["net_usd"] is None else str(outlook["net_usd"])}
    summary["text"] = (f"Сутки: операций {summary['reviewed']}, предложено {summary['suggested']}, "
                       f"новых платежей плана {created}, неизвестных {summary['unknown']}.")
    return await _finish("nightly", started, summary)
