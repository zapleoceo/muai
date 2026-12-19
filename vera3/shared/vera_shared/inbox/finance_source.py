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

from sqlalchemy import DateTime, bindparam, text

from vera_shared.db.engine import get_session
from vera_shared.inbox.contracts import InboxCandidate
from vera_shared.timeutil import utc_naive_now

WINDOW = timedelta(days=2)
POSTINGS = ("statement", "card", "deposit", "withdrawal")
SOURCE_LABELS = {"mono": "Mono", "bybit": "Bybit"}
# Личный контур — как в Финансах (overview: owner == "self" учитывается, остальное нет). Явный список, не «всё кроме»:
# Mono — только счета с owner=self; Bybit — единственный ключ владельца, у его счёта владелец не хранится (NULL), но
# допустим и self. Любой другой или неизвестный владелец Mono, а также ручные счета не проходят.
PERSONAL = (
    "((a.source = 'mono' AND a.owner = 'self')"
    " OR (a.source = 'bybit' AND a.kind = 'exchange' AND (a.owner IS NULL OR a.owner = 'self')))"
)
KINDS = ", ".join(f"'{k}'" for k in POSTINGS)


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
        stmt = text(
            "SELECT t.id, t.at, a.source FROM fin_transactions t JOIN fin_accounts a ON a.id = t.account_id"
            f" WHERE t.id > :after AND t.op_type IN ({KINDS}) AND {PERSONAL}"
            " AND t.at >= :since ORDER BY t.id LIMIT :limit"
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
                received_at=utc_naive_now(),
                occurred_at=_naive(r.at),
                kind="transaction",
                tx_id=r.id,
            )
            for r in rows
        ]


def _naive(at: datetime) -> datetime:
    return at.astimezone(UTC).replace(tzinfo=None) if at.tzinfo else at


async def visible(tx_ids: list[int]) -> dict[int, dict]:
    """Операции, которые и сейчас в личном контуре. Сумма, описание и счёт читаются из Финансов при показе:
    во Входящих хранится только ссылка, поэтому смена владельца счёта или отзыв доступа убирает строку."""
    if not tx_ids:
        return {}
    stmt = text(
        "SELECT t.id, t.amount, t.currency, t.description, a.source, a.name FROM fin_transactions t"
        f" JOIN fin_accounts a ON a.id = t.account_id WHERE t.id IN :ids AND t.op_type IN ({KINDS}) AND {PERSONAL}"
    ).bindparams(bindparam("ids", expanding=True))
    async with get_session() as s:
        rows = (await s.execute(stmt, {"ids": tx_ids})).all()
    return {r.id: {"account": r.name, "text": summary(r.source, Decimal(str(r.amount)), r.currency, r.description)}
            for r in rows}
