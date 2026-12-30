"""Предложения кодом по итогу проверок одной операции (`review_assess.Assessment`), без модели.

Платёж плана, объяснение по нему, единственный чек рядом, запись по правилу из ответа владельца и пара перевода.
Операцию, с которой владелец снял запись по правилу, спрашивает очередь владельца (`owner_queue`).
"""
from __future__ import annotations

from typing import Any

from vera_shared.finance import auto_journal

from dashboard.console.financier import (
    deps_plan,
    own_transfer,
    review_assess,
    suggestions,
)

PLAN_CONFIDENCE = 0.6
RECEIPT_CONFIDENCE = 0.5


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


async def propose(tx: dict[str, Any], found: review_assess.Assessment) -> int:
    """Предложения по коду: платёж плана, объяснение по нему, единственный чек рядом с операцией и пара перевода.
    Правило из ответа владельца записывается само (`deps_plan.apply_rule`), предложения о нём нет."""
    near = found.events if found.vera.get("window") == "operation" else []
    made = await _suggest(tx, found.item, near, found.out["explained"])
    rule = found.rule
    if found.pair and rule and rule.get("explained_by") == auto_journal.BY_RULE:
        await auto_journal.release(tx["id"])  # вторая половина перевода загрузилась позже: запись правила снимается
    # Половину пары, похожей на перевод себе, правило само не записывает.
    if rule and rule.get("source_ref") and not found.pair and await deps_plan.apply_rule(tx["id"], found.refs):
        found.out["auto"] = rule["rule_id"]
    if found.code and await found.code.write(found.refs):
        found.out.update(auto=found.code.rule, bank_rule=None, explained=True)
        if found.transfer:
            await own_transfer.applied(found.transfer)
        return made
    if found.transfer:
        return made + await own_transfer.propose(found.transfer)
    if found.code and not found.out["bank_rule"]:
        raise RuntimeError("the operation changed during the review")  # разбор повторится
    if found.pair:
        await own_transfer.retract(tx["id"], found.pair)
    return made
