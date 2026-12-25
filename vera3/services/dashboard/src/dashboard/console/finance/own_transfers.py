"""Две стороны перевода между своими картами в истории: одна строка «перевод», а не расход и доход."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from vera_shared.finance import repo
from vera_shared.finance.explain_rules import (
    Tx,
    named_own,
    own_transfer_pairs,
    says_own,
)

from dashboard.console.finance import scope
from dashboard.console.financier import own_transfer

STATUS = "own_transfer"


@dataclass(frozen=True)
class Leg:
    row: dict[str, Any]  # строка истории
    key: str  # external_hash операции в fin_transactions
    tx: dict[str, Any]  # операция выписки


def _pairs(legs: list[Leg]) -> list[tuple[Leg, Leg, bool]]:
    """Списание и зачисление по тем же правилам, что у Финансиста, и назвал ли сам банк пару переводом себе."""
    accounts = {name: n for n, name in enumerate({leg.row["account_id"] for leg in legs})}
    txs = [Tx(n, accounts[leg.row["account_id"]], datetime.fromtimestamp(leg.tx["at"], UTC), Decimal(leg.tx["amount"]),
           leg.row["currency"], leg.tx.get("counterparty"), leg.tx.get("description")) for n, leg in enumerate(legs)]
    found = own_transfer_pairs(txs)
    return [(legs[one], legs[other], named_own(txs[one], txs[other])) for one, other in found.items() if legs[one].tx["amount"].startswith("-")]


async def fold(operations: list[dict[str, Any]], legs: list[Leg]) -> list[dict[str, Any]]:
    """Сворачивает пары в переводы, если их назвал банк или подтвердил владелец. Решает последнее слово владельца: ответ
    хотя бы об одной половине, если вторая не объяснена иначе, либо отказ или отмена. Остальные остаются расходом и
    доходом, иначе покупка и чужое поступление той же суммы пропали бы. Пока владелец молчит, такая догадка в прогноз не
    идёт (`maybe_transfer`); назвал другое, отказал или отменил — это обычные расход и доход."""
    pairs = _pairs(legs)
    if not pairs:
        return operations
    said = await repo.owner_answers(await scope.confirmed_refs(), [leg.key for out, into, _ in pairs for leg in (out, into)])
    refused = await own_transfer.refused([(out.key, into.key) for out, into, _ in pairs])
    folded = set()
    for out, into, named in pairs:
        answers = [said[leg.key] for leg in (out, into) if leg.key in said]
        no = refused.get((out.key, into.key))
        confirmed = bool(answers) and all(says_own(words) for words, _ in answers)
        sure = named or confirmed if no is None else confirmed and max(at for _, at in answers) > no
        if not sure:
            for leg in (out, into) if no is None and not answers else ():
                leg.row["maybe_transfer"] = True
            continue
        out.row.update(kind="transfer", title=own_transfer.TEXT, status=STATUS, target=into.row["account"],
                       target_id=into.row["account_id"], target_currency=into.row["currency"],
                       target_amount=into.row["amount"], keys=[out.key, into.key])
        folded.add(into.row["id"])
    return [row for row in operations if row["id"] not in folded]
