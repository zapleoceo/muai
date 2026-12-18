"""POST /context/transaction: кандидаты-события к операции банка, без модели.

Пока нет `event_money` (часть V2), сумма ищется по тексту событий в окне дат.
Объяснять операцию по кандидатам будет очередь Брокера (часть F5).
"""
from __future__ import annotations

from datetime import UTC, timedelta

from vera_shared.db.engine import get_session

from brain_search.context import tx_repo
from brain_search.context.deadline import Deadline
from brain_search.context.models import TransactionContext, TransactionQuery
from brain_search.context.tx_match import counterparty_tokens, score_row


async def transaction_context(q: TransactionQuery) -> TransactionContext:
    dl = Deadline(q.budget_ms)
    at = q.at.astimezone(UTC).replace(tzinfo=None) if q.at.tzinfo else q.at
    window = timedelta(days=q.window_days, hours=12)

    async def fetch() -> list[tx_repo.Row]:
        async with get_session() as s:
            await dl.limit(s)
            return await tx_repo.rows_with_amount(s, q.amount, at - window, at + window)

    rows = await dl.run("rows", fetch, [])
    tokens = counterparty_tokens(q.counterparty_raw)
    found = [c for c in (score_row(r, q, at, tokens) for r in rows) if c is not None]
    found.sort(key=lambda c: (-c.score, c.at))
    return TransactionContext(candidates=found[:q.limit], degraded=dl.degraded)
