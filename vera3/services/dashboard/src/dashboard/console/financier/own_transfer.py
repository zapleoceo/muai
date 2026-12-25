"""Перевод между своими счетами: код находит вторую половину и предлагает пару владельцу, модель не нужна.

Пара — догадка по счетам, сумме, валюте, знаку и времени (`explain_rules.transfer_pairs`), поэтому это предложение
с доказательствами, а не объяснение. Отклонённая владельцем пара не учитывается, операция разбирается как обычно.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from vera_shared.db.engine import get_session
from vera_shared.finance import auto_journal, explain_rules
from vera_shared.timeutil import utc_naive_now

from dashboard.console.financier import deps_ledger, pair_questions, suggestions
from dashboard.console.financier.deps import Unavailable
from dashboard.console.financier.deps_plan import as_tx
from dashboard.console.studio_team import state as st

TEXT = "Перевод между своими счетами"
CONFIDENCE = 0.8
PAGE = 200
Row = dict[str, Any]


def pair_key(one: int, other: int) -> str:
    return "transfer:{}:{}".format(*sorted((one, other)))


@dataclass(frozen=True)
class Pair:
    out: explain_rules.Tx
    into: explain_rules.Tx

    @property
    def ids(self) -> list[int]:
        return sorted((self.out.id, self.into.id))

    @property
    def key(self) -> str:
        return pair_key(*self.ids)

    def other(self, tx_id: int) -> int:
        return next(one for one in self.ids if one != tx_id)

    def mark(self, tx_id: int) -> str:
        """Отметка о том, что пара учтена при разборе этой операции."""
        return f"{self.key}:{tx_id}"

    def evidence(self) -> dict[str, Any]:
        return {"amount": self.into.amount, "currency": self.into.currency,
                "from_account_id": self.out.account_id, "to_account_id": self.into.account_id,
                "seconds_apart": int(abs(self.into.at - self.out.at).total_seconds())}


async def pairs_of(operations: list[Row], refs: set[str]) -> dict[int, Pair] | Unavailable:
    """Пары перечисленных операций, такие же, как при сверке всего журнала.

    Читаются не больше двух встречных операций на каждую и не больше двух на её единственную вторую половину.
    """
    asked = {tx["id"] for tx in operations if tx.get("currency")}
    near = await deps_ledger.opposite(refs, sorted(asked), explain_rules.OWN_TRANSFER_WINDOW)
    if isinstance(near, Unavailable):
        return near
    alike = Counter(tx["for_id"] for tx in near)
    halves = {tx["id"] for tx in near if alike[tx["for_id"]] == 1}
    back = await deps_ledger.opposite(refs, sorted(halves), explain_rules.OWN_TRANSFER_WINDOW)
    if isinstance(back, Unavailable):
        return back
    found = {tx["id"]: as_tx(explain_rules, tx) for tx in (*operations, *near, *back)}
    return {one: Pair(*sorted((found[one], found[other]), key=lambda tx: tx.amount))
            for one, other in explain_rules.own_transfer_pairs(found.values()).items() if one in asked}


async def pair_of(tx: dict[str, Any], refs: set[str]) -> Pair | None | Unavailable:
    """Перевод, половиной которого может быть операция, если владелец эту пару не отклонил."""
    if not tx.get("currency"):
        return None
    current = await deps_ledger.transactions(refs, ids=[tx["id"]], limit=1)
    pairs = current if isinstance(current, Unavailable) else await pairs_of(current, refs)
    if isinstance(pairs, Unavailable):
        return pairs
    pair = pairs.get(tx["id"])
    return pair if pair and not await suggestions.rejections([pair.key]) else None


async def refused(pairs: list[tuple[str, str]]) -> dict[tuple[str, str], datetime]:
    """Какие из пар, названных ключами операций (`external_hash`), владелец отклонил или отменил и когда последний раз."""
    ids = await deps_ledger.ids_by_hash({key for pair in pairs for key in pair})
    keys = {pair_key(ids[one], ids[other]): (one, other) for one, other in pairs if one in ids and other in ids}
    async with get_session() as s:
        undone = await auto_journal.undone_at(s, list(keys))
    rejected = await suggestions.rejections(list(keys))
    return {keys[key]: max(found[key] for found in (undone, rejected) if key in found) for key in {*undone, *rejected}}


async def waiting(operations: list[Row], refs: set[str]) -> list[int] | Unavailable:
    """Какие из операций пора разобрать снова: пара нашлась после разбора или владелец её отклонил."""
    pairs = await pairs_of(operations, refs)
    if isinstance(pairs, Unavailable):
        return pairs
    rejected = await suggestions.rejections([pair.key for pair in pairs.values()])
    seen = await suggestions.seen_at([name for one, pair in pairs.items() for name in (f"tx:{one}", pair.mark(one))])

    def waits(one: int, pair: Pair) -> bool:
        decided: datetime | None = rejected.get(pair.key)
        if decided is None:
            return pair.mark(one) not in seen
        return f"tx:{one}" in seen and seen[f"tx:{one}"] < decided
    return [one for one, pair in pairs.items() if waits(one, pair)]


async def unreviewed(refs: set[str]) -> list[int] | Unavailable:
    """То же по всему журналу. Только для отчёта `dry_run`: проход читает журнал частями (`transfer_scan`)."""
    found: list[int] = []
    after = 0
    while True:
        page = await deps_ledger.transactions(refs, after_id=after, limit=PAGE)
        if isinstance(page, Unavailable):
            return page
        part = await waiting(page, refs)
        if isinstance(part, Unavailable):
            return part
        found += part
        if len(page) < PAGE:
            return found
        after = page[-1]["id"]


async def propose(pair: Pair) -> int:
    """Одно предложение на обе операции. Вопросы о каждой из них закрываются, готовые объяснения остаются."""
    made = await suggestions.suggest("explanation", pair.key, {
        "explanation": TEXT, "source": "own_transfer", "tx_ids": pair.ids, "evidence": pair.evidence()},
        tx_id=pair.ids[0], confidence=CONFIDENCE)
    if made is True:
        await pair_questions.close_single(pair.ids, utc_naive_now())
    return int(made is True)


async def applied(pair: Pair) -> None:
    """Код записал пару сам: прежнее предложение и вопросы о половинах больше не нужны."""
    await suggestions.withdraw("explanation", pair.key)
    await pair_questions.close_single(pair.ids, utc_naive_now())


async def opened(after: int = 0, limit: int = PAGE) -> list[tuple[int, str, list[int]]]:
    """Открытые предложения пар после `after`: номер, ключ и операции."""
    found = await suggestions.open_with("explanation", "transfer:", after=after, limit=limit)
    return [(r["id"], r["key"], r["payload"]["tx_ids"]) for r in found]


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
