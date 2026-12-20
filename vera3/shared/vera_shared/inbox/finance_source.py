"""FinanceSource: новые операции Bybit и Mono во Входящих (T1 §4.2, часть F4).

Только чтение финансовых таблиц и только личные счета: счета матери (owner=mother) не попадают.
Берутся проводки (fin_postings) — деньги, ушедшие со счёта или пришедшие на него; журналы биржи
повторяют те же деньги и во Входящие не идут. Принимаются ещё не записанные операции за последние двое суток.
"""

from __future__ import annotations

import os
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import DateTime, bindparam, text

from vera_shared.db.engine import get_session
from vera_shared.finance.scope import POSTING_KINDS
from vera_shared.inbox.contracts import InboxCandidate
from vera_shared.timeutil import utc_naive_now

WINDOW = timedelta(days=2)
POSTINGS = POSTING_KINDS
SOURCE_LABELS = {"mono": "Mono", "bybit": "Bybit"}
# Личный контур — vera_shared.finance.scope.confirmed_refs (тот же, что в обзоре Финансов): провайдер_ref в списке.
PERSONAL = "a.provider_ref IN :refs"
KINDS = ", ".join(f"'{k}'" for k in POSTINGS)


def enabled() -> bool:
    value = os.getenv("FINANCE_INBOX", "off").strip().lower() or "off"
    if value not in ("off", "on"):
        raise ValueError(f"FINANCE_INBOX={value!r}: ожидается off или on")
    return value == "on"


def shown() -> bool:
    """Для показа: неверное значение флага — как off, ленту не ломаем."""
    try:
        return enabled()
    except ValueError:
        return False


def summary(source: str, amount: Decimal, currency: str | None, description: str | None) -> str:
    sign = "+" if amount > 0 else "−"
    head = f"{SOURCE_LABELS.get(source, source)} · {sign}{abs(amount).normalize():f} {currency or ''}".rstrip()
    return (f"{head} · {description}" if description else head)[:300]


RefsProvider = Callable[[], Awaitable[set[str]]]


class FinanceSource:
    name = "finance"

    def __init__(self, refs: RefsProvider) -> None:
        self._refs = refs

    async def pull(self, after_cursor: int, limit: int = 100) -> list[InboxCandidate]:
        refs = sorted(await self._refs())
        if not refs:
            return []
        since = utc_naive_now() - WINDOW
        stmt = text(
            "SELECT t.id, t.at, a.source FROM fin_transactions t JOIN fin_accounts a ON a.id = t.account_id"
            f" WHERE t.id > :after AND t.op_type IN ({KINDS}) AND {PERSONAL}"
            " AND t.at >= :since AND NOT EXISTS ("
            "SELECT 1 FROM inbox_items i WHERE i.source_kind = 'transaction' AND i.source_ref = CAST(t.id AS TEXT))"
            " ORDER BY t.id LIMIT :limit"
        ).columns(at=DateTime(timezone=True)).bindparams(bindparam("refs", expanding=True))
        async with get_session() as s:
            # at — timestamptz: PostgreSQL ждёт время с поясом, SQLite хранит без него.
            bound = since.replace(tzinfo=UTC) if s.bind.dialect.name == "postgresql" else since
            rows = (await s.execute(stmt, {"after": after_cursor, "since": bound, "limit": limit, "refs": refs})).all()
        now = utc_naive_now()
        return [_candidate(r.id, r.source, r.at, now) for r in rows]

    async def pending(self, limit: int) -> list[InboxCandidate]:
        """Восстановить прежние входящие только по всё ещё подтверждённым счетам."""
        refs = sorted(await self._refs())
        if not refs:
            return []
        stmt = text(
            "SELECT t.id, t.at, a.source, i.received_at FROM inbox_items i"
            " JOIN fin_transactions t ON t.id = i.tx_id AND i.source_ref = CAST(t.id AS TEXT)"
            " JOIN fin_accounts a ON a.id = t.account_id"
            " WHERE i.source_kind = 'transaction' AND i.status = 'new' AND i.reaction IS NULL"
            " AND i.decided_at IS NULL AND i.owner_action_id IS NULL"
            f" AND t.op_type IN ({KINDS}) AND {PERSONAL} ORDER BY i.id LIMIT :limit"
        ).columns(at=DateTime(timezone=True), received_at=DateTime()).bindparams(bindparam("refs", expanding=True))
        async with get_session() as s:
            rows = (await s.execute(stmt, {"refs": refs, "limit": limit})).all()
        return [_candidate(r.id, r.source, r.at, r.received_at) for r in rows]


def _candidate(tx_id: int, source: str, at: datetime, received: datetime | None) -> InboxCandidate:
    return InboxCandidate(
        source_kind="transaction",
        source_ref=str(tx_id),
        cursor=tx_id,
        source=source,
        received_at=received,
        occurred_at=_naive(at),
        kind="transaction",
        tx_id=tx_id,
    )


def _naive(at: datetime) -> datetime:
    return at.astimezone(UTC).replace(tzinfo=None) if at.tzinfo else at


async def visible(tx_ids: list[int], refs: set[str]) -> dict[int, dict]:
    """Операции, которые и сейчас в личном контуре. Сумма, описание и счёт читаются из Финансов при показе:
    во Входящих хранится только ссылка, поэтому смена владельца счёта или отзыв доступа убирает строку."""
    if not tx_ids or not refs:
        return {}
    stmt = text(
        "SELECT t.id, t.amount, t.currency, t.description, a.source, a.name FROM fin_transactions t"
        f" JOIN fin_accounts a ON a.id = t.account_id WHERE t.id IN :ids AND t.op_type IN ({KINDS}) AND {PERSONAL}"
    ).bindparams(bindparam("ids", expanding=True), bindparam("refs", expanding=True))
    async with get_session() as s:
        rows = (await s.execute(stmt, {"ids": tx_ids, "refs": sorted(refs)})).all()
    return {r.id: {"account": r.name, "text": summary(r.source, Decimal(str(r.amount)), r.currency, r.description)}
            for r in rows}
