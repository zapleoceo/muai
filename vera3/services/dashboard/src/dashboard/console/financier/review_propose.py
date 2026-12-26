"""Предложения кодом по итогу проверок одной операции (`review_assess.Assessment`), без модели.

Платёж плана, объяснение по нему, единственный чек рядом, объяснение по правилу из ответа владельца, пара перевода
и вопрос после отмены записи по правилу. Денежных фактов не пишет. Перенесено из `review` без изменений
(пульт, этап 8).
"""
from __future__ import annotations

from decimal import Decimal
from typing import Any

from vera_shared.finance import auto_journal
from vera_shared.timeutil import utc_naive_now

from dashboard.console.financier import (
    deps_plan,
    own_transfer,
    pair_questions,
    review_assess,
    suggestions,
)
from dashboard.console.financier.gate import UNDONE
from dashboard.console.financier.question_text import Operation, question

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
    """Предложения по коду: платёж плана, объяснение по нему, единственный чек рядом с операцией, объяснение
    по правилу из ответа владельца (`suggestions.rule_offer`, сама операция не меняется) и пара перевода."""
    near = found.events if found.vera.get("window") == "operation" else []
    made = await _suggest(tx, found.item, near, found.out["explained"])
    rule = found.rule
    if found.pair and rule and rule.get("explained_by") == auto_journal.BY_RULE and await auto_journal.release(tx["id"]):
        # Вторая половина перевода загрузилась позже: записанный текст правила снимается и только предлагается.
        rule = await deps_plan.rule_explanation(tx)
        if rule is None:
            made = made + await _ask_undone(tx)
    # Половину пары, похожей на перевод себе, правило само не объясняет: оно только предлагается, решает владелец.
    if rule and rule.get("source_ref") and not found.pair and await deps_plan.apply_rule(tx["id"], found.refs):
        rule, found.out["auto"] = None, rule["rule_id"]  # записано кодом: прежнее открытое предложение снимается
    made += await suggestions.rule_offer(tx["id"], rule)
    if found.undone:
        made += await _ask_undone(tx)
    if found.code and await found.code.write(found.refs):
        found.out.update(auto=found.code.rule, bank_rule=None, explained=True)
        if found.transfer:
            await own_transfer.applied(found.transfer)
        else:
            await pair_questions.close_single([tx["id"]], utc_naive_now())
        return made
    if found.transfer:
        return made + await own_transfer.propose(found.transfer)
    if found.code and not found.out["bank_rule"]:
        raise RuntimeError("the operation changed during the review")  # разбор повторится
    if found.pair:
        await own_transfer.retract(tx["id"], found.pair)
    return made


async def _ask_undone(tx: dict[str, Any]) -> int:
    """Владелец отменил запись по своему правилу: операция снова видна ему вопросом, модель для этого не нужна."""
    about = question([Operation(tx.get("counterparty_raw"), tx.get("description"), Decimal(str(tx["amount"])),
                                tx.get("currency"), review_assess.tx_day(tx))])
    return int(await suggestions.ask_owner(tx["id"], {
        "question": f"Прежнее объяснение снято. {about}", "source": UNDONE}) is True)
