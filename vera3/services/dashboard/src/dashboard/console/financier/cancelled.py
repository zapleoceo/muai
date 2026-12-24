"""Отменённая покупка: исходная операция называется, только если подходит ровно одна. Только чтение."""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import Any

from dashboard.console.financier import deps_ledger
from dashboard.console.financier.bank_texts import cancelled_merchant, plain_text
from dashboard.console.financier.deps import Unavailable

WINDOW = timedelta(days=60)
PAGE = 200
Row = dict[str, Any]


def _bought(tx: Row, merchant: str) -> bool:
    return merchant in (plain_text(tx["counterparty_raw"]), plain_text(tx["description"]))


async def purchase_of(refs: set[str], tx_id: int) -> Row | None | Unavailable:
    """Покупка на том же счёте, в том же магазине, той же суммы и валюты, не позже отмены и не старше 60 дней.

    Вторая такая покупка или вторая такая отмена делает связь неоднозначной: тогда None.
    """
    found = await deps_ledger.transactions(refs, tx_id=tx_id, limit=1)
    if isinstance(found, Unavailable):
        return found
    merchant = cancelled_merchant(found[0]) if found else None
    if not merchant or not found[0].get("currency"):
        return None
    back, amount = found[0], Decimal(str(found[0]["amount"]))
    alike = await deps_ledger.transactions(refs, amount=abs(amount), currency=back["currency"], limit=PAGE)
    if isinstance(alike, Unavailable):
        return alike
    if len(alike) == PAGE:  # страница неполная: единственность не доказана
        return None
    near = [tx for tx in alike if tx["account_id"] == back["account_id"] and abs(tx["at"] - back["at"]) <= WINDOW]
    bought = [tx for tx in near if Decimal(str(tx["amount"])) == -amount and tx["at"] <= back["at"] and _bought(tx, merchant)]
    rivals = [tx for tx in near if tx["id"] != tx_id and cancelled_merchant(tx) == merchant]
    return bought[0] if len(bought) == 1 and not rivals else None


async def evidence(refs: set[str], tx_id: int) -> Row | Unavailable:
    """Поля предложения об отмене: ссылка на покупку или честная оговорка, что она не определена."""
    bought = await purchase_of(refs, tx_id)
    if isinstance(bought, Unavailable):
        return bought
    if bought is None:
        return {"note": "Исходная покупка не определена однозначно"}
    return {"evidence": {"purchase_tx_id": bought["id"], "purchase_day": bought["day"]}}
