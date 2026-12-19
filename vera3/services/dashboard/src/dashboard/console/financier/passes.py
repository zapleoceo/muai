"""Дневной разбор и ночной пересчёт (T1 §17.3). Каждый прогон оставляет запись итога в financier_runs."""
from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any

from vera_shared.timeutil import utc_naive_now

from dashboard.console.financier import agent, deps_io, deps_ledger, deps_plan, runs
from dashboard.console.financier.deps import Unavailable
from dashboard.console.financier.forecast import compute as forecast
from dashboard.console.financier.review import review_tx
from dashboard.console.financier.tools import Ctx

log = logging.getLogger(__name__)

DAILY_LIMIT = 50
NIGHTLY_LIMIT = 200
FRESH = timedelta(days=2)
Pass = Callable[[Ctx, "agent.Ask | None"], Awaitable[dict[str, Any]]]


def _tally(results: list[dict[str, Any]], missing: set[str]) -> dict[str, Any]:
    models = [r["model"] for r in results if r.get("model")]
    for r in results:
        missing.update(r["missing"])
    return {"reviewed": len(results), "paid": sum(1 for r in results if r["paid_item"]),
            "linked": sum(r["linked"] for r in results) + sum(1 for r in results if r["paid_item"]),
            "unknown": sum(1 for r in results if not r["explained"]),
            "model": Counter(models).most_common(1)[0][0] if models else None}


def _note(r: dict[str, Any]) -> str:
    parts = [f"платёж плана #{r['paid_item']} закрыт" if r["paid_item"] else "платёж плана не найден",
             f"событие #{r['event_id']}" if r["event_id"] else "основание в переписке не найдено",
             "объяснена" if r["explained"] else "операция пока неизвестна"]
    return "Финансист: " + "; ".join(parts)


async def _finish(kind: str, started: datetime, summary: dict[str, Any], missing: set[str]) -> dict[str, Any]:
    summary["missing"] = sorted(missing)
    status = "partial" if missing else "ok"
    await runs.record(kind, started, utc_naive_now(), status, summary, model=summary.pop("model", None))
    return {**summary, "status": status}


async def _rules(ctx: Ctx, missing: set[str]) -> int:
    done = await deps_plan.run_rules(ctx.refs)
    if isinstance(done, Unavailable):
        missing.add(done.dep)
        return 0
    return done


async def daily_pass(ctx: Ctx, ask: agent.Ask | None = None) -> dict[str, Any]:
    """Новые операции после курсора и финансовые входящие от диспетчера (reaction=to_finance)."""
    started, missing = utc_naive_now(), set[str]()
    rules = await _rules(ctx, missing)
    cursor = await runs.daily_cursor()
    found = await deps_ledger.transactions(ctx.refs, after_id=cursor, since=None if cursor else started - FRESH,
                                           limit=DAILY_LIMIT)
    txs = [] if isinstance(found, Unavailable) else found
    if isinstance(found, Unavailable):
        missing.add(found.dep)
    results = {tx["id"]: await review_tx(tx, ctx, ask) for tx in txs}
    closed = 0
    for item in await deps_io.finance_inbox():
        if item.get("tx_id") is None:
            continue
        if item["tx_id"] not in results:
            one = await deps_ledger.transactions(ctx.refs, tx_id=item["tx_id"], limit=1)
            if isinstance(one, Unavailable) or not one:
                continue
            results[item["tx_id"]] = await review_tx(one[0], ctx, ask)
        r = results[item["tx_id"]]
        closed += await deps_io.inbox_close(item["id"], _note(r), close=bool(r["explained"] or r["paid_item"]))
    summary = {"rules": rules, **_tally(list(results.values()), missing), "inbox_closed": closed,
               "cursor": max([cursor, *(tx["id"] for tx in txs)])}
    return await _finish("daily", started, summary, missing)


async def nightly_pass(ctx: Ctx, ask: agent.Ask | None = None) -> dict[str, Any]:
    """Сверка суток с планом, пересборка плана, просрочка, прогноз в USD, короткая сводка."""
    started, missing = utc_naive_now(), set[str]()
    rules = await _rules(ctx, missing)
    found = await deps_ledger.transactions(ctx.refs, since=started - timedelta(days=1), limit=NIGHTLY_LIMIT)
    if isinstance(found, Unavailable):
        missing.add(found.dep)
        found = []
    results = [await review_tx(tx, ctx, ask) for tx in found]
    created = rebuilt = 0
    obligations = await deps_plan.obligations(ctx.refs)
    if isinstance(obligations, Unavailable):
        missing.add(obligations.dep)
        obligations = []
    for ob in obligations:
        change = await deps_plan.rebuild_plan(ob["id"], ctx.today)
        if isinstance(change, dict):
            created += change.get("inserted", 0)
            rebuilt += 1
    overdue = await deps_plan.mark_overdue(ctx.today)
    outlook = await forecast(ctx.refs, ctx.today, 30)
    summary = {"rules": rules, **_tally(results, missing), "created": created, "rebuilt": rebuilt,
               "overdue": 0 if isinstance(overdue, Unavailable) else overdue,
               "net_usd_30d": None if isinstance(outlook, Unavailable) or outlook["net_usd"] is None
               else str(outlook["net_usd"])}
    summary["text"] = (f"Сутки: операций {summary['reviewed']}, привязано {summary['linked']}, "
                       f"заведено платежей {created}, просрочено {summary['overdue']}, "
                       f"неизвестных {summary['unknown']}.")
    return await _finish("nightly", started, summary, missing)
