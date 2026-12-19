"""Разбор одной операции (T1 §17.3, «днём»): платёж плана → основание в переписке → объяснение → модель.

Сначала то, что решается без модели и однозначно; модель — только для оставшихся неизвестными
и только при FINANCIER=on. Повтор ничего не дублирует: каждая запись в зависимостях идемпотентна.
"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import Any

from dashboard.console.financier import agent, deps, deps_ledger, deps_plan
from dashboard.console.financier.deps import Unavailable
from dashboard.console.financier.matching import plan_item_for
from dashboard.console.financier.tools import Ctx, plain

PLAN_HORIZON = timedelta(days=45)
LINK_CONFIDENCE = 0.6


async def _pay_plan(tx: dict[str, Any], ctx: Ctx, out: dict[str, Any]) -> None:
    feed = await deps_plan.open_plan(ctx.refs, ctx.today - PLAN_HORIZON, ctx.today + PLAN_HORIZON)
    if isinstance(feed, Unavailable):
        out["missing"].append(feed.dep)
        return
    item = plan_item_for(tx, feed)
    if item is not None and await deps_plan.mark_paid(item["id"], tx["id"], abs(Decimal(str(tx["amount"])))) is True:
        out["paid_item"], out["paid_title"] = item["id"], item.get("title")


async def _link_event(tx: dict[str, Any], out: dict[str, Any]) -> None:
    events = await deps.money_near(Decimal(str(tx["amount"])), tx.get("currency"), tx["at"])
    if isinstance(events, Unavailable):
        out["missing"].append(events.dep)
        return
    if len(events) == 1:
        done = await deps_ledger.link_event(tx["id"], events[0]["event_id"], "money", LINK_CONFIDENCE)
        out["linked"] = 1 if done is True else 0
        out["event_id"] = events[0]["event_id"]


async def _explained(tx: dict[str, Any], out: dict[str, Any]) -> bool:
    known = await deps_plan.explanation_of(tx["id"])
    if isinstance(known, Unavailable):
        out["missing"].append(known.dep)
        return False
    if known:
        return True
    if out["paid_item"] is None:
        return False
    saved = await deps_plan.save_explanation(tx["id"], "explained", f"Платёж по плану: {out['paid_title']}",
                                             0.8, rule="plan_match")
    return not isinstance(saved, Unavailable)  # False от вставки — объяснение уже есть, первое остаётся


async def review_tx(tx: dict[str, Any], ctx: Ctx, ask: agent.Ask | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"tx_id": tx["id"], "paid_item": None, "paid_title": None, "linked": 0,
                           "event_id": None, "explained": False, "agent": None, "model": None, "missing": []}
    await _pay_plan(tx, ctx, out)
    await _link_event(tx, out)
    out["explained"] = await _explained(tx, out)
    if not out["explained"] and ask is not None:
        event = {"task": "explain_transaction", "transaction": plain(tx), "candidate_event_id": out["event_id"]}
        result = await agent.run(event, ctx, ask)
        out["agent"], out["model"] = result.outcome, result.model
        out["explained"] = result.outcome == "done" and "tx.explain" in result.calls
    return out
