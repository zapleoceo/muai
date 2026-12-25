"""Две стороны перевода между своими картами в истории: одна строка «перевод», а не расход и доход."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from vera_shared.finance import repo
from vera_shared.finance.explain_rules import Tx, named_own, own_transfer_pairs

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
    """Сворачивает пары в переводы: их назвал банк или подтвердил владелец. Остальные и отклонённые остаются двумя
    операциями, иначе покупка и чужое поступление той же суммы пропали бы из расхода и дохода."""
    found = _pairs(legs)
    if doubtful := [leg.key for out, into, named in found if not named for leg in (out, into)]:
        said = await repo.owner_explanations(await scope.confirmed_refs(), doubtful)
        found = [(out, into, named or all(said.get(leg.key, "").casefold().startswith(own_transfer.TEXT.casefold())
                                          for leg in (out, into))) for out, into, named in found]
    pairs = [(out, into) for out, into, sure in found if sure]
    if not pairs:
        return operations
    refused = await own_transfer.refused([(out.key, into.key) for out, into in pairs])
    folded = set()
    for out, into in pairs:
        if (out.key, into.key) in refused:
            continue
        out.row.update(kind="transfer", title=own_transfer.TEXT, status=STATUS, target=into.row["account"],
                       target_id=into.row["account_id"], target_currency=into.row["currency"],
                       target_amount=into.row["amount"], keys=[out.key, into.key])
        folded.add(into.row["id"])
    return [row for row in operations if row["id"] not in folded]
