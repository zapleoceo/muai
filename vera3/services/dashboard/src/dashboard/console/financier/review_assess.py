"""Проверки одной операции кодом до модели (T1 §17.3): ничего не пишут и модель не зовут.

Объяснение по коду F5, пара перевода между своими счетами, кандидат платежа плана (сумма и окно — лишь кандидат),
кандидат чека (видимое событие, не занятое D3 и не отклонённое владельцем), платёж, который назвал сам банк, и
отпечаток входа разбора. Перенесено из `review` без изменений (пульт, этап 8).
"""
from __future__ import annotations

from calendar import monthrange
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from vera_shared.inbox.policy import Policy, load_policy

from dashboard.console.financier import (
    bank_rule,
    by_code,
    deps,
    deps_ledger,
    deps_plan,
    own_transfer,
    suggestions,
)
from dashboard.console.financier.matching import plan_item_for
from dashboard.console.financier.tools import Ctx

PLAN_HORIZON = timedelta(days=45)


def tx_print(tx: dict[str, Any]) -> str:
    return suggestions.fingerprint(tx["id"], tx["amount"], tx.get("currency"), tx.get("counterparty_raw"),
                                   tx.get("description"))


def tx_day(tx: dict[str, Any]) -> date:
    day = tx.get("day") or tx["at"].date()
    return date.fromisoformat(day) if isinstance(day, str) else day


async def _plan_candidate(tx: dict[str, Any], ctx: Ctx) -> Any:
    # Окно считается от даты операции: старая операция сверяется со своим платежом, ответ со временем не меняется.
    day = tx_day(tx)
    return plan_item_for(tx, await deps_plan.open_plan(ctx.refs, day - PLAN_HORIZON, day + PLAN_HORIZON))


async def _vera_check(tx: dict[str, Any]) -> tuple[list[dict], list[dict], dict]:
    linked = await deps.linked_receipts(tx["id"])
    if linked:
        return linked, [], {"status": "confirmed", "confirmed": len({e["event_id"] for e in linked})}
    amount, currency, at = Decimal(str(tx["amount"])), tx.get("currency"), tx["at"]
    if not currency or not amount:
        return [], [], {"status": "missing_transaction_fields", "confirmed": 0}
    events = await deps.money_near(amount, currency, at, tx_id=tx["id"])
    check = {"status": "candidate" if len(events) == 1 else "ambiguous" if events else "not_found",
             "window": "operation", "days_each_side": 3, "matches": len(events), "confirmed": 0}
    if events:
        return [], events, check
    day = tx_day(tx)
    start = day.replace(day=1)
    end = start + timedelta(days=monthrange(day.year, day.month)[1])
    context = await deps.money_near(amount, currency, at, tx_id=tx["id"], period=(start, end))
    if context is None:
        check["month_available"] = False
        return [], [], check
    check = {"status": "candidate" if len(context) == 1 else "ambiguous" if context else "not_found",
             "window": "calendar_month", "from": start, "through": end - timedelta(days=1),
             "matches": len(context), "confirmed": 0}
    # Broad matches may inform a question. They never create a receipt-link proposal.
    return [], context, check


@dataclass
class Assessment:
    """Итог проверок кодом. Ничего не записано, модель не вызвана."""

    out: dict[str, Any]
    policy: Policy
    item: Any
    linked: list[dict[str, Any]]
    events: list[dict[str, Any]]
    vera: dict[str, Any]
    print: str
    rule: dict[str, Any] | None = None  # объяснение кодом F5, если есть
    pair: own_transfer.Pair | None = None  # перевод между своими счетами, половиной которого может быть операция
    contested: bool = False  # у одной из половин есть объяснение, платёж плана, чек или платёж назвал сам банк
    refs: frozenset[str] = frozenset()  # контур разбора: по нему правило владельца записывается само
    code: by_code.Decision | None = None  # что код запишет сам, без вопроса и предложения

    @property
    def transfer(self) -> own_transfer.Pair | None:
        """Пара объясняет операцию вместо модели, если ни у одной из половин нет ничего сильнее догадки."""
        return None if self.contested else self.pair

    @property
    def evidence(self) -> bool:
        return bool(self.item or self.linked or self.events)

    @property
    def undone(self) -> bool:
        """Владелец отменил запись по правилу, другого основания у операции нет: спрашивает код, а не модель."""
        return bool(self.out.get("undone")) and not (self.evidence or self.out["bank_rule"] or self.transfer)

    @property
    def searched(self) -> bool:
        return self.vera.get("month_available", True)


async def finance_policy() -> Policy:
    policy = await load_policy("personal", "finance")
    if not policy.allowed:
        raise RuntimeError("finance policy unavailable")
    return policy


async def _claimed(tx_id: int, ctx: Ctx) -> bool:
    """Есть ли у второй половины пары что-то сильнее догадки."""
    found = await deps_ledger.transactions(ctx.refs, tx_id=tx_id, limit=1)
    return not found or bool(await _plan_candidate(found[0], ctx) or await deps_plan.rule_explanation(found[0])
                             or await deps.linked_receipts(tx_id) or await bank_rule.find(found[0]))


async def assess(tx: dict[str, Any], ctx: Ctx) -> Assessment:
    out: dict[str, Any] = {"tx_id": tx["id"], "explained": False, "suggested": 0, "skipped": False,
                           "agent": None, "model": None, "reason": None}
    policy = await finance_policy()
    rule = await deps_plan.rule_explanation(tx)
    out["explained"] = rule is not None
    item = await _plan_candidate(tx, ctx)
    linked, events, vera = await _vera_check(tx)
    out["bank_rule"] = None if out["explained"] or item else await bank_rule.find(tx)
    full = suggestions.fingerprint(tx_print(tx), policy.receipt, item and item["id"], vera,
                                   sorted(e["event_id"] for e in events),
                                   sorted((e["event_id"], str(e.get("occurred_at")), str(e.get("amount")),
                                           str(e.get("currency")), str(e.get("origin"))) for e in linked))
    if ctx.texts and linked:  # the model reads these words, so a corrected receipt opens the operation again
        full = suggestions.fingerprint(full, sorted((e["event_id"], str(e.get("excerpt"))) for e in linked))
    if out["bank_rule"]:
        full = suggestions.fingerprint(full, out["bank_rule"])
    if out["explained"]:
        full = suggestions.fingerprint(full, rule.get("rule"), rule.get("explanation"))
    elif undone := await deps_plan.undone_rules([tx["id"]]):
        out["undone"] = True
        full = suggestions.fingerprint(full, sorted(undone))
    pair = await own_transfer.pair_of(tx, ctx.refs)
    contested = bool(out["explained"] or item or linked or out["bank_rule"])
    if pair and not contested:
        contested = await _claimed(pair.other(tx["id"]), ctx)
    if pair:
        full = suggestions.fingerprint(full, pair.key, contested)
    found = Assessment(out, policy, item, linked, events, vera, full, rule, pair, contested, frozenset(ctx.refs))
    if not out["explained"]:
        found.code = await by_code.decide(tx, ctx.refs, pair=found.transfer, bank=bool(out["bank_rule"]),
                                          free=not (found.evidence or found.undone or pair))
    if found.code:
        found.print = suggestions.fingerprint(found.print, found.code.rule)
    return found
