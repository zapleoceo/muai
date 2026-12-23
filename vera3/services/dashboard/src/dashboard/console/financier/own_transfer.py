"""Перевод между своими счетами: код находит вторую половину и предлагает пару владельцу, модель не нужна.

Пара — догадка по сумме, валюте, знаку, счетам и времени (`explain_rules.transfer_pairs`), поэтому это предложение,
а не объяснение. Отклонённая владельцем пара больше не учитывается, и операция разбирается как обычно.
"""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

from vera_shared.finance import explain_rules

from dashboard.console.financier import deps_ledger, suggestions
from dashboard.console.financier.deps import Unavailable
from dashboard.console.financier.deps_plan import as_tx

TEXT = "Перевод между своими счетами"
CONFIDENCE = 0.8
PAGE = 200


def _key(one: int, other: int) -> str:
    return f"transfer:{min(one, other)}:{max(one, other)}"


def _mark(tx_id: int, partner: int) -> str:
    return f"transfer:{tx_id}:{partner}"


async def _pairs(refs: set[str], **filters: Any) -> dict[int, int]:
    found: list[Any] = []
    after = 0
    while True:
        page = await deps_ledger.transactions(refs, after_id=after, limit=PAGE, **filters)
        if isinstance(page, Unavailable):
            return {}
        found += [as_tx(explain_rules, tx) for tx in page]
        if len(page) < PAGE:
            return explain_rules.transfer_pairs(found)
        after = page[-1]["id"]


async def partner_of(tx: dict[str, Any], refs: set[str]) -> int | None:
    """Вторая половина перевода, если она одна и владелец эту пару не отклонил."""
    currency = tx.get("currency")
    if not currency:
        return None
    partner = (await _pairs(refs, amount=abs(Decimal(str(tx["amount"]))), currency=currency)).get(tx["id"])
    return partner if partner and not await suggestions.rejections([_key(tx["id"], partner)]) else None


async def unreviewed(refs: set[str]) -> list[int]:
    """Операции, которые пора разобрать снова: пара нашлась после разбора или владелец её отклонил."""
    pairs = await _pairs(refs)
    rejected = await suggestions.rejections([_key(*pair) for pair in pairs.items()])
    seen = await suggestions.seen_at([name for one, other in pairs.items() for name in (f"tx:{one}", _mark(one, other))])

    def waits(one: int, other: int) -> bool:
        decided: datetime | None = rejected.get(_key(one, other))
        if decided is None:
            return _mark(one, other) not in seen
        return f"tx:{one}" in seen and seen[f"tx:{one}"] < decided
    return [one for one, other in pairs.items() if waits(one, other)]


async def propose(tx_id: int, partner: int) -> int:
    """Одно предложение на обе операции. Вопросы о каждой из них, заданные до находки, снимаются."""
    made = await suggestions.suggest("explanation", _key(tx_id, partner), {
        "explanation": TEXT, "source": "own_transfer", "tx_ids": sorted((tx_id, partner))},
        tx_id=min(tx_id, partner), confidence=CONFIDENCE)
    if made is True:
        await suggestions.withdraw((tx_id, partner), keep=_key(tx_id, partner))
    return int(made is True)


async def remember(tx_id: int, partner: int | None, print_: str) -> None:
    """Пара учтена при разборе: повторно операция из-за неё в очередь не встаёт."""
    if partner:
        await suggestions.remember(_mark(tx_id, partner), print_, "done")
