"""Перевод между своими счетами: код находит вторую половину и предлагает пару владельцу, модель не нужна.

Пара — догадка по счетам, сумме, валюте, знаку и времени (`explain_rules.transfer_pairs`), поэтому это предложение
с доказательствами, а не объяснение. Отклонённая владельцем пара не учитывается, операция разбирается как обычно.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from vera_shared.finance import explain_rules

from dashboard.console.financier import deps_ledger, suggestions
from dashboard.console.financier.deps import Unavailable
from dashboard.console.financier.deps_plan import as_tx
from dashboard.console.studio_team import state as st

TEXT = "Перевод между своими счетами"
CONFIDENCE = 0.8
PAGE = 200
CLOSE = timedelta(minutes=5)  # банк проводит обе стороны сразу; единственность проверяется шире, за два часа


@dataclass(frozen=True)
class Pair:
    out: explain_rules.Tx
    into: explain_rules.Tx

    @property
    def ids(self) -> list[int]:
        return sorted((self.out.id, self.into.id))

    @property
    def key(self) -> str:
        return "transfer:{}:{}".format(*self.ids)

    def other(self, tx_id: int) -> int:
        return next(one for one in self.ids if one != tx_id)

    def mark(self, tx_id: int) -> str:
        """Отметка о том, что пара учтена при разборе этой операции."""
        return f"{self.key}:{tx_id}"

    def evidence(self) -> dict[str, Any]:
        return {"amount": self.into.amount, "currency": self.into.currency,
                "from_account_id": self.out.account_id, "to_account_id": self.into.account_id,
                "seconds_apart": int(abs(self.into.at - self.out.at).total_seconds())}


async def _pairs(refs: set[str], **filters: Any) -> dict[int, Pair] | Unavailable:
    found: dict[int, explain_rules.Tx] = {}
    after = 0
    while True:
        page = await deps_ledger.transactions(refs, after_id=after, limit=PAGE, **filters)
        if isinstance(page, Unavailable):
            return page
        found |= {tx["id"]: as_tx(explain_rules, tx) for tx in page}
        if len(page) < PAGE:
            break
        after = page[-1]["id"]
    return {one: Pair(*sorted((found[one], found[other]), key=lambda tx: tx.amount))
            for one, other in explain_rules.transfer_pairs(found.values()).items()
            if abs(found[one].at - found[other].at) <= CLOSE
            and not any(explain_rules.names_other_purpose(found[side]) for side in (one, other))}


async def pair_of(tx: dict[str, Any], refs: set[str]) -> Pair | None | Unavailable:
    """Перевод, половиной которого может быть операция, если владелец эту пару не отклонил."""
    if not tx.get("currency"):
        return None
    pairs = await _pairs(refs, amount=abs(Decimal(str(tx["amount"]))), currency=tx["currency"])
    if isinstance(pairs, Unavailable):
        return pairs
    pair = pairs.get(tx["id"])
    return pair if pair and not await suggestions.rejections([pair.key]) else None


async def unreviewed(refs: set[str]) -> list[int]:
    """Операции, которые пора разобрать снова: пара нашлась после разбора или владелец её отклонил."""
    pairs = await _pairs(refs)
    if isinstance(pairs, Unavailable):
        return []
    rejected = await suggestions.rejections([pair.key for pair in pairs.values()])
    seen = await suggestions.seen_at([name for one, pair in pairs.items() for name in (f"tx:{one}", pair.mark(one))])

    def waits(one: int, pair: Pair) -> bool:
        decided: datetime | None = rejected.get(pair.key)
        if decided is None:
            return pair.mark(one) not in seen
        return f"tx:{one}" in seen and seen[f"tx:{one}"] < decided
    return [one for one, pair in pairs.items() if waits(one, pair)]


async def propose(pair: Pair) -> int:
    """Одно предложение на обе операции. Вопросы о каждой из них снимаются, готовые объяснения остаются."""
    made = await suggestions.suggest("explanation", pair.key, {
        "explanation": TEXT, "source": "own_transfer", "tx_ids": pair.ids, "evidence": pair.evidence()},
        tx_id=pair.ids[0], confidence=CONFIDENCE)
    if made is True:
        await suggestions.withdraw_questions(pair.ids)
    return int(made is True)


async def opened() -> list[tuple[str, list[int]]]:
    """Открытые предложения пар: ключ и номера операций."""
    return [(r["key"], r["payload"]["tx_ids"]) for r in await suggestions.open_with("explanation", "transfer:")]


async def expire(key: str, tx_ids: list[int]) -> None:
    """Пары больше нет: предложение снимается, половины, разобранные как пара, один раз возвращаются в очередь."""
    async with st.atomic():
        if await suggestions.withdraw("explanation", key):
            again = await suggestions.reviewed_by_code([f"tx:{ident}" for ident in tx_ids])
            await suggestions.forget([*again, *(f"{key}:{ident}" for ident in tx_ids)])


async def retract(tx_id: int, pair: Pair) -> None:
    """У одной из половин появилось сильное объяснение: предложение снимается, вторая половина разбирается снова."""
    if await suggestions.withdraw("explanation", pair.key):
        await suggestions.forget([pair.mark(pair.other(tx_id))])


async def remember(tx_id: int, pair: Pair | None, print_: str) -> None:
    """Пара учтена при разборе: повторно операция из-за неё в очередь не встаёт."""
    if pair:
        await suggestions.remember(pair.mark(tx_id), print_, "done")
