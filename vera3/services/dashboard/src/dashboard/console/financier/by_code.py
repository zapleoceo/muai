"""Что код решает сам, без вопроса и предложения (FIN-14, решение владельца 25.12): «решил код», с журналом и отменой.

Перевод между своими счетами, если так его назвал сам банк и пара одна за сутки вокруг. Плата банку и проценты, которые назвал сам банк.
Покупка по карте Bybit у названного магазина. Правило и ответ владельца, платёж плана и чек сильнее.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from typing import Any

from vera_shared.finance import explain_repo
from vera_shared.finance.explain_rules import identifies, named_own
from vera_shared.finance.recipient_name import seller_name

from dashboard.console.financier import bank_rule, deps_ledger, deps_plan, own_transfer
from dashboard.console.financier.bank_texts import recognise
from dashboard.console.financier.deps import Unavailable

DAY = timedelta(days=1)
CHARGES = frozenset({"late_loan", "breach", "late_fee", "interest", "over_limit"})  # виды `bank_texts`
PURCHASE = "purchase:bybit"


@dataclass(frozen=True)
class Decision:
    rule: str
    explanation: str
    tx_ids: list[int]
    refusal: str | None = None  # ключ предложения: отклонил владелец — код сам не пишет

    async def write(self, refs: frozenset[str]) -> bool:
        return await explain_repo.write_code(self.tx_ids, self.explanation, self.rule, set(refs), self.refusal)


async def _alone(pair: own_transfer.Pair, refs: set[str]) -> bool:
    """У каждой половины за сутки до и после ровно одна встречная операция. Та же сумма ещё раз — уже два кандидата."""
    near = await deps_ledger.opposite(refs, pair.ids, DAY)
    return not isinstance(near, Unavailable) and Counter(tx["for_id"] for tx in near) == dict.fromkeys(pair.ids, 1)


def _purchase(tx: dict[str, Any]) -> bool:
    return (tx.get("op_type") == explain_repo.SHOP and str(tx.get("provider_ref") or "").startswith("bybit:")
            and Decimal(str(tx["amount"])) < 0 and identifies(tx.get("counterparty_raw")))


async def decide(tx: dict[str, Any], refs: set[str], *, pair: own_transfer.Pair | None, bank: bool,
                 free: bool) -> Decision | None:
    """`pair` — неоспоренный перевод, `bank` — платёж назвал банк, `free` — других оснований у операции нет."""
    found = None
    if pair:
        found = Decision(pair.key, own_transfer.TEXT, pair.ids, pair.key) if named_own(pair.out, pair.into) and await _alone(pair, refs) else None
    elif bank:
        said = recognise(tx)
        if said and said.kind in CHARGES:
            found = Decision(f"{bank_rule.PREFIX}{said.kind}", said.explanation, [tx["id"]], bank_rule.key_of(tx))
    elif free and _purchase(tx):
        found = Decision(PURCHASE, f"Покупка: {seller_name(tx['counterparty_raw'])}", [tx["id"]])
    return found if found and await deps_plan.code_ready(found.tx_ids, found.refusal) else None
