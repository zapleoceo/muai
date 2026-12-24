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
    bank_offers,
    deps_io,
    deps_ledger,
    deps_plan,
    event_review,
    owner_rules,
    resume,
    runs,
    suggestions,
)
from dashboard.console.financier.deps import Unavailable
from dashboard.console.financier.forecast import compute as forecast
from dashboard.console.financier.handoff import Handoff
from dashboard.console.financier.review import review_tx, tx_print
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
        await suggestions.remember(await suggestions.failure_subject(tx["id"]), tx_print(tx), "error")
        return None


async def _gave_up(tx_id: int) -> bool:
    memory = await suggestions.seen(await suggestions.failure_subject(tx_id))
    return memory is None or memory["attempts"] >= suggestions.MAX_ATTEMPTS


def _tally(results: list[dict[str, Any]], missing: set[str], failed: int) -> dict[str, Any]:
    models = [r["model"] for r in results if r.get("model")]
    for r in results:
        missing.update(r["missing"])
    return {"reviewed": len(results), "failed": failed, "skipped": sum(1 for r in results if r["skipped"]),
            "suggested": sum(r["suggested"] for r in results),
            "unknown": sum(1 for r in results if not r["explained"] and not r["skipped"]),
            "model": Counter(models).most_common(1)[0][0] if models else None}


async def _finish(kind: str, started: Any, summary: dict[str, Any], missing: set[str]) -> dict[str, Any]:
    summary["missing"] = sorted(missing)
    summary["open_suggestions"] = await suggestions.count()
    status = "partial" if missing or summary["failed"] or summary.get("pending") else "ok"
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
        if tx_id is None or suggestions.settled(await suggestions.seen(subject), print_):
            continue
        if tx_id not in done:
            one = await deps_ledger.transactions(ctx.refs, tx_id=tx_id, limit=1)
            if isinstance(one, Unavailable) or not one:
                continue
            done[tx_id] = await _review(one[0], ctx, ask)
        if done[tx_id] and done[tx_id].get("pending"):
            continue
        if done[tx_id] is None:
            await suggestions.remember(subject, print_, "error")
            continue
        await suggestions.remember(subject, print_, "done")
        handled += 1
    return handled, cursor


async def daily_pass(ctx: Ctx, ask: agent.Ask | None = None) -> dict[str, Any]:
    """Новые операции после курсора и финансовые входящие от диспетчера (reaction=to_finance)."""
    started, missing = utc_naive_now(), set[str]()
    await owner_rules.learn_quietly(ctx.refs)  # ответ владельца — правило уже для операций этого прохода
    cursor = await runs.last_value("daily", "cursor")
    found = await deps_ledger.transactions(ctx.refs, after_id=cursor, since=started - FRESH,
                                           limit=DAILY_LIMIT)
    if isinstance(found, Unavailable):
        missing.add(found.dep)
        found = []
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
                if not isinstance(row, Unavailable) and row:
                    done[tx_id] = await _review(row[0], ctx, ask)
    waiting = set()
    events, errors = await event_review.review_events(ctx, ask, INBOX_LIMIT, waiting) if ask else (0, 0)
    handled, inbox_cursor = await _inbox(ctx, ask, done)
    for tx_id in await deps_ledger.transactions_with_new_receipts(ctx.refs, ctx.today - RECEIPT_LOOKBACK,
                                                                 RECEIPT_LIMIT):
        if tx_id not in done:
            row = await deps_ledger.transactions(ctx.refs, tx_id=tx_id, limit=1)
            if not isinstance(row, Unavailable) and row:
                done[tx_id] = await _review(row[0], ctx, ask)
    results = [r for r in done.values() if r is not None and not r.get("pending")]
    failed = sum(r is None for r in done.values()) + errors
    pending = sum(1 for r in done.values() if r and r.get("pending")) + len(waiting)
    summary = {**_tally(results, missing, failed), "inbox": handled + events, "events": events,
                "pending": pending, "cursor": cursor, "inbox_cursor": inbox_cursor}
    summary["suggested"] += await bank_offers.refresh(ctx.refs)
    return await _finish("daily", started, summary, missing)


async def nightly_pass(ctx: Ctx, ask: agent.Ask | None = None) -> dict[str, Any]:
    """Сверка суток с планом (предложения), пересборка плана по F7, прогноз в USD, короткая сводка."""
    started, missing = utc_naive_now(), set[str]()
    found = await deps_ledger.transactions(ctx.refs, since=started - timedelta(days=1), limit=NIGHTLY_LIMIT)
    if isinstance(found, Unavailable):
        missing.add(found.dep)
        found = []
    reviewed = [await _review(tx, ctx, ask) for tx in found]
    created = rebuilt = 0
    obligations = await deps_plan.obligations(ctx.refs)
    if isinstance(obligations, Unavailable):
        missing.add(obligations.dep)
        obligations = []
    for ob in obligations:
        change = await deps_plan.rebuild_plan(ob["id"], ctx.today)  # просрочку отмечает сам F7
        if isinstance(change, dict):
            created += change.get("inserted", 0)
            rebuilt += 1
    outlook = await forecast(ctx.refs, ctx.today, 30)
    if isinstance(outlook, Unavailable):
        missing.add(outlook.dep)
    results = [r for r in reviewed if r is not None and not r.get("pending")]
    failed = sum(r is None for r in reviewed)
    summary = {**_tally(results, missing, failed), "pending": len(reviewed) - len(results) - failed, "created": created, "rebuilt": rebuilt,
               "forecast_30d": None if isinstance(outlook, Unavailable) else plain(outlook),
               "net_usd_30d": None if isinstance(outlook, Unavailable) or outlook["net_usd"] is None
               else str(outlook["net_usd"])}
    summary["text"] = (f"Сутки: операций {summary['reviewed']}, предложено {summary['suggested']}, "
                       f"новых платежей плана {created}, неизвестных {summary['unknown']}.")
    return await _finish("nightly", started, summary, missing)
