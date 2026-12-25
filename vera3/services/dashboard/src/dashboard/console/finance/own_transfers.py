"""Две стороны перевода между своими картами в истории: одна строка «перевод», а не расход и доход."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from vera_shared.finance.explain_rules import Tx, own_transfer_pairs

from dashboard.console.finance import scope
from dashboard.console.financier import deps_ledger, own_transfer

STATUS = "own_transfer"


@dataclass(frozen=True)
class Leg:
    row: dict[str, Any]  # строка истории
    key: str  # external_hash операции в fin_transactions
    tx: dict[str, Any]  # операция выписки


def _pairs(legs: list[Leg]) -> list[tuple[Leg, Leg]]:
    """Списание и зачисление по тем же правилам, что у Финансиста."""
    accounts = {name: n for n, name in enumerate({leg.row["account_id"] for leg in legs})}
    found = own_transfer_pairs(
        Tx(n, accounts[leg.row["account_id"]], datetime.fromtimestamp(leg.tx["at"], UTC), Decimal(leg.tx["amount"]),
           leg.row["currency"], leg.tx.get("counterparty"), leg.tx.get("description")) for n, leg in enumerate(legs))
    return [(legs[one], legs[other]) for one, other in found.items() if legs[one].tx["amount"].startswith("-")]


async def _parted(pairs: list[tuple[Leg, Leg]]) -> set[tuple[str, str]]:
    """Пары, о которых владелец прямо сказал, что это не перевод."""
    ids = await deps_ledger.ids_by_hash({leg.key for pair in pairs for leg in pair})
    known = {own_transfer.pair_key(ids[out.key], ids[into.key]): (out, into) for out, into in pairs
             if out.key in ids and into.key in ids}
    parted = await own_transfer.refused({key: [ids[leg.key] for leg in pair] for key, pair in known.items()},
                                       await scope.confirmed_refs())
    return {(known[key][0].key, known[key][1].key) for key in parted}


async def fold(operations: list[dict[str, Any]], legs: list[Leg]) -> list[dict[str, Any]]:
    """Сворачивает пары в переводы. Двумя операциями остаётся только пара, о которой владелец прямо сказал «не перевод»
    (`own_transfer.refused`): неясный ответ и половина без ответа расходом или доходом сами не становятся."""
    pairs = _pairs(legs)
    if not pairs:
        return operations
    parted = await _parted(pairs)
    folded = set()
    for out, into in pairs:
        if (out.key, into.key) in parted:
            continue
        out.row.update(kind="transfer", title=own_transfer.TEXT, status=STATUS, target=into.row["account"],
                       target_id=into.row["account_id"], target_currency=into.row["currency"],
                       target_amount=into.row["amount"], keys=[out.key, into.key])
        folded.add(into.row["id"])
    return [row for row in operations if row["id"] not in folded]
