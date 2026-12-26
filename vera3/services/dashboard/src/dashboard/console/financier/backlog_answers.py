"""Ответы владельца по группам похожих операций и остаток группы, о котором ещё можно спросить. Только чтение.

Сами группы и одно чтение журнала за проход даёт `backlog_groups`.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from typing import Any

from vera_shared.finance.explain_questions import SHOP
from vera_shared.finance.explain_rules import identifies
from vera_shared.finance.recipient_name import numbered

from dashboard.console.financier import backlog_groups, bank_rule, deps_plan
from dashboard.console.financier.journal import (
    declined,
    explained_alone,
    in_pairs,
    refused_in,
)
from dashboard.console.financier.suggestion_groups import (
    GroupAnswer,
    answer_key,
    rejections,
)


async def answers(refs: set[str]) -> dict[str, GroupAnswer]:
    """Группы, где владелец объяснил хотя бы одну операцию, с последним ответом и его отказом, если он был. Только чтение."""
    result, gone = {}, await deps_plan.revoked_rules()
    undone = {tx_id for tx_id, _ in await deps_plan.undone_rules()}  # о них отдельный вопрос, общий ответ не для них
    for group, found in (await backlog_groups.groups(refs)).items():
        given = [r for r in found if r["explanation"]]
        if given:
            last = max(given, key=lambda r: (r["explained_at"] or datetime.min, r["id"]))
            result[group] = GroupAnswer(last["id"], last["explanation"], [r["id"] for r in found],
                                        summary([r for r in found if not r["known"] and r["id"] not in undone]), _revoked_at(last, gone),
                                        _one_purpose(last) and not _differ(given))
    # Отказы, данные до разделения групп по счетам и видам операций, записаны с прежним ключом и остаются в силе.
    keys = {group: [answer_key(g, a.explanation) for g in (group, group.partition("#")[0], group.partition("@")[0])] for group, a in result.items()}
    rejected = await rejections([key for pair in keys.values() for key in pair])
    return {group: replace(a, rejected_at=next((rejected[k] for k in keys[group] if k in rejected), a.rejected_at))
            for group, a in result.items()}


def _one_purpose(tx: dict[str, Any]) -> bool:
    """Ответ об одной покупке подходит остальным у того же магазина. Переводы одного человека бывают за разное."""
    return tx["op_type"] == SHOP and identifies(tx["counterparty_raw"])


def _differ(given: list[dict[str, Any]]) -> bool:
    """Об операциях с номером заказа владелец отвечал по-разному: общего ответа у продавца нет."""
    return any(numbered(r["counterparty_raw"]) for r in given) and len({" ".join(r["explanation"].split()).casefold() for r in given}) > 1


def _revoked_at(answer: dict[str, Any], gone: list[Any]) -> datetime | None:
    """Когда владелец отозвал правило с этим же текстом для этого получателя и счёта. Отзыв относится ко всем таким
    ответам, данным до него, из какого бы из них ни было взято правило: на группу они не распространяются."""
    words, given = " ".join(answer["explanation"].split()), answer["explained_at"] or datetime.min
    return max((r.revoked_at for r in gone if r.exact and r.explanation == words and given <= r.revoked_at
                and deps_plan.by_rules(answer, [r])), default=None)


def settled_alone(tx: dict[str, Any]) -> bool:
    """Объяснена сама по себе: перевод, получатель не назван, вместо него номер карты или рядом номер заказа. Остальных операций группы ответ не касается."""
    return bool(tx["known"]) and (numbered(tx["counterparty_raw"]) or not _one_purpose(tx))


async def remainder(refs: set[str], tx: dict[str, Any]) -> tuple[dict[str, Any] | None, bool]:
    """Операции группы, о которых ещё можно спрашивать, и был ли по другим её операциям отказ отвечать."""
    found = await backlog_groups.group_rows(refs, tx)
    ids = [r["id"] for r in found]
    refused = await refused_in(ids)
    gone = refused | await in_pairs(ids) | {r["id"] for r in found if settled_alone(r)}
    if not identifies(tx["counterparty_raw"]):
        gone |= await explained_alone(ids)  # объяснение одной операции других не касается, о них спрашивают дальше
    if numbered(tx["counterparty_raw"]):
        gone |= await declined(ids)
    return summary([r for r in await bank_rule.askable(found) if r["id"] not in gone]), bool(refused)


async def similar(refs: set[str], tx: dict[str, Any], offered: set[int] | None = None) -> dict[str, Any] | None:
    """Операции той же группы: ответ на одну относится ко всем. Уже вошедшие в предложения `bank_rule`, в пары
    переводов и те, о которых владелец отвечать отказался, не считаются."""
    if offered is None:
        return (await remainder(refs, tx))[0]
    found = await backlog_groups.group_rows(refs, tx)
    ids = [r["id"] for r in found]
    gone = offered | await refused_in(ids) | await in_pairs(ids) | {r["id"] for r in found if settled_alone(r)}
    return summary([r for r in found if r["id"] not in gone])


def summary(found: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not found:
        return None
    amounts, days = [abs(r["amount"]) for r in found], [r["day"] for r in found]
    return {"count": len(found), "amount_min": min(amounts), "amount_max": max(amounts),
            "first_day": min(days), "last_day": max(days), "tx_ids": [r["id"] for r in found]}
