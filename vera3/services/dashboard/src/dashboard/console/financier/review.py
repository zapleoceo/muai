"""Разбор одной операции (T1 §17.3, «днём»). Финансист только предлагает, денежных фактов не пишет.

Порядок: объяснение по коду F5 (правило владельца первым) → кандидат платежа плана (сумма и окно —
это лишь кандидат) → кандидат чека (видимое событие, не занятое D3 и не отклонённое владельцем) →
модель, если операция осталась неизвестной (видит только минимальные поля текущей операции и уже
связанных с ней чеков; кандидаты по сумме идут владельцу предложением, а модели не отдаются). Всё найденное — предложения в `financier_suggestions`.
Тот же вход разбирается один раз: модель снова зовётся, только если появился новый кандидат.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from typing import Any

from vera_shared.inbox.policy import load_policy

from dashboard.console.financier import agent, deps, deps_plan, resume, suggestions
from dashboard.console.financier.deps import Unavailable
from dashboard.console.financier.matching import plan_item_for
from dashboard.console.financier.minimal import plan_fields, tx_fields
from dashboard.console.financier.tools import Ctx, plain

PLAN_HORIZON = timedelta(days=45)
PLAN_CONFIDENCE = 0.6
RECEIPT_CONFIDENCE = 0.5


def tx_print(tx: dict[str, Any]) -> str:
    return suggestions.fingerprint(tx["id"], tx["amount"], tx.get("currency"), tx.get("counterparty_raw"),
                                   tx.get("description"))


async def _candidates(tx: dict[str, Any], ctx: Ctx, out: dict[str, Any]) -> tuple[Any, list[dict[str, Any]]]:
    feed = await deps_plan.open_plan(ctx.refs, ctx.today - PLAN_HORIZON, ctx.today + PLAN_HORIZON)
    events = await deps.money_near(Decimal(str(tx["amount"])), tx.get("currency"), tx["at"], tx_id=tx["id"])
    for found in (feed, events):
        if isinstance(found, Unavailable):
            out["missing"].append(found.dep)
    item = None if isinstance(feed, Unavailable) else plan_item_for(tx, feed)
    return item, [] if isinstance(events, Unavailable) else events


async def _suggest(tx: dict[str, Any], item: Any, events: list[dict[str, Any]], explained: bool) -> int:
    made = []
    if item is not None:
        made.append(await suggestions.suggest(
            "plan_paid", f"{tx['id']}:{item['id']}", {"title": item.get("title"), "amount": item.get("amount"),
                                                      "due_on": item.get("due_on")},
            tx_id=tx["id"], target_id=item["id"], confidence=PLAN_CONFIDENCE))
        if not explained:
            made.append(await suggestions.suggest(
                "explanation", str(tx["id"]), {"explanation": f"Платёж по плану: {item.get('title')}",
                                               "source": "plan_candidate"},
                tx_id=tx["id"], confidence=PLAN_CONFIDENCE))
    if len(events) == 1:
        event = events[0]
        made.append(await suggestions.suggest(
            "event_link", f"{tx['id']}:{event['event_id']}", {"origin": event.get("origin"),
                                                              "excerpt": (event.get("excerpt") or "")[:300]},
            tx_id=tx["id"], target_id=event["event_id"], confidence=RECEIPT_CONFIDENCE))
    return sum(1 for m in made if m is True)


async def review_tx(tx: dict[str, Any], ctx: Ctx, ask: agent.Ask | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"tx_id": tx["id"], "explained": False, "suggested": 0, "skipped": False,
                           "agent": None, "model": None, "missing": []}
    policy = await load_policy("personal", "finance")
    if not policy.allowed:
        raise RuntimeError("finance policy unavailable")
    rule = await deps_plan.rule_explanation(tx)
    if isinstance(rule, Unavailable):
        out["missing"].append(rule.dep)
    out["explained"] = isinstance(rule, dict)
    item, events = await _candidates(tx, ctx, out)
    full = suggestions.fingerprint(tx_print(tx), policy.receipt, item and item["id"], sorted(e["event_id"] for e in events))
    subject = f"tx:{tx['id']}"
    previous = await suggestions.seen(subject)
    if suggestions.settled(previous, full):
        out["skipped"] = True
        return out
    out["suggested"] = await _suggest(tx, item, events, out["explained"])
    if not out["explained"] and ask is not None:
        linked = await deps.linked_receipts(tx["id"])
        has_receipt = not isinstance(linked, Unavailable) and bool(linked)
        event = {"task": "explain_transaction", "transaction": tx_fields(tx, receipt=has_receipt),
                 "candidate_plan_item": plan_fields(item)}
        if isinstance(ask, resume.Broker):
            ask.context = suggestions.fingerprint(ask.context, full, linked)
        result = await agent.run(plain(event), replace(ctx, tx_id=tx["id"]), ask, rules=policy.prompt)
        if result.outcome != "done" or not result.summary.strip():
            raise RuntimeError("financier model review did not produce a result")
        out["agent"], out["model"] = result.outcome, result.model
        out["suggested"] += sum(1 for c in result.calls if c.startswith("suggest.") or c == "owner.ask")
    await suggestions.remember(subject, full, "done")
    if previous and previous["outcome"] == "done":
        await suggestions.remember(f"retry:{subject}", tx_print(tx), "done")
    return out
