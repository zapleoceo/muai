"""FinanceSource: новые операции Bybit и Mono во Входящих (T1 §4.2, часть F4).

Только чтение финансовых таблиц и только личные счета: счета матери (owner=mother) не попадают.
Берутся проводки (fin_postings) — деньги, ушедшие со счёта или пришедшие на него; журналы биржи
повторяют те же деньги и во Входящие не идут. Курсор — id операции, окно — последние сутки-двое:
«новая» операция, а не дозаполнение истории.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import DateTime, text

from vera_shared.db.engine import get_session
from vera_shared.inbox.contracts import InboxCandidate
from vera_shared.timeutil import utc_naive_now

WINDOW = timedelta(days=2)
POSTINGS = ("statement", "card", "deposit", "withdrawal")
SOURCE_LABELS = {"mono": "Mono", "bybit": "Bybit"}


def enabled() -> bool:
    value = os.getenv("FINANCE_INBOX", "off").strip().lower() or "off"
    if value not in ("off", "on"):
        raise ValueError(f"FINANCE_INBOX={value!r}: ожидается off или on")
    return value == "on"


def summary(source: str, amount: Decimal, currency: str | None, description: str | None) -> str:
    sign = "+" if amount > 0 else "−"
    head = f"{SOURCE_LABELS.get(source, source)} · {sign}{abs(amount).normalize():f} {currency or ''}".rstrip()
    return (f"{head} · {description}" if description else head)[:300]


class FinanceSource:
    name = "finance"

    async def pull(self, after_cursor: int, limit: int = 100) -> list[InboxCandidate]:
        since = utc_naive_now() - WINDOW
        kinds = ", ".join(f"'{k}'" for k in POSTINGS)
        stmt = text(
            "SELECT t.id, t.at, t.amount, t.currency, t.description, a.source, a.name"
            " FROM fin_transactions t JOIN fin_accounts a ON a.id = t.account_id"
            f" WHERE t.id > :after AND t.op_type IN ({kinds}) AND a.source IN ('mono', 'bybit')"
            " AND coalesce(a.owner, 'self') <> 'mother' AND t.at >= :since ORDER BY t.id LIMIT :limit"
        ).columns(at=DateTime(timezone=True))
        async with get_session() as s:
            # at — timestamptz: PostgreSQL ждёт время с поясом, SQLite хранит без него.
            bound = since.replace(tzinfo=UTC) if s.bind.dialect.name == "postgresql" else since
            rows = (await s.execute(stmt, {"after": after_cursor, "since": bound, "limit": limit})).all()
        return [
            InboxCandidate(
                source_kind="transaction",
                source_ref=str(r.id),
                cursor=r.id,
                source=r.source,
                account=r.name,
                received_at=utc_naive_now(),
                occurred_at=_naive(r.at),
                kind="transaction",
                summary=summary(r.source, Decimal(str(r.amount)), r.currency, r.description),
                tx_id=r.id,
            )
            for r in rows
        ]


def _naive(at: datetime) -> datetime:
    return at.astimezone(UTC).replace(tzinfo=None) if at.tzinfo else at
