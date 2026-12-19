"""Адаптеры к F1 (094): проводки личного контура, остатки, связи с событиями, курс."""
from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import DateTime, Numeric, bindparam, text
from vera_shared.db.engine import get_session
from vera_shared.inbox.finance_source import POSTINGS

from dashboard.console.financier.deps import (
    PRINCIPAL,
    Unavailable,
    has_table,
    module,
    rows,
)

# --- F1: операции, остатки, связи (094 на master) ---------------------------------------------

_TX = ("SELECT t.id, t.account_id, t.at, t.day, t.amount, t.currency, t.counterparty_raw, t.description"
       " FROM fin_transactions t JOIN fin_accounts a ON a.id = t.account_id"
       " WHERE a.provider_ref IN :refs AND t.op_type IN :kinds")


async def transactions(refs: set[str], *, after_id: int = 0, since: datetime | None = None,
                       tx_id: int | None = None, amount: Decimal | None = None, currency: str | None = None,
                       counterparty: str | None = None, limit: int = 50) -> list[dict[str, Any]] | Unavailable:
    """Проводки личного контура по фильтрам; новые — по возрастанию id (курсор дневного разбора)."""
    if not await has_table("fin_transactions"):
        return Unavailable("F1")
    if not refs:
        return []
    if since is not None and since.tzinfo is None:
        since = since.replace(tzinfo=UTC)  # at — timestamptz: asyncpg не сравнивает его с наивным временем
    sql, params = _TX, {"refs": sorted(refs), "kinds": list(POSTINGS), "limit": max(1, min(limit, 200))}
    filters = {"t.id > :after_id": after_id or None, "t.at >= :since": since, "t.id = :tx_id": tx_id,
               "abs(t.amount) = :amount": amount, "upper(t.currency) = :currency": currency and currency.upper(),
               "lower(coalesce(t.counterparty_raw, '') || ' ' || coalesce(t.description, '')) LIKE :like":
               counterparty and f"%{counterparty.lower()}%"}
    for clause, value in filters.items():
        if value is not None:
            sql += f" AND {clause}"
            params[clause.rsplit(":", 1)[1]] = value
    binds = [bindparam("refs", expanding=True), bindparam("kinds", expanding=True)]
    if amount is not None:
        binds.append(bindparam("amount", type_=Numeric(38, 8)))
    stmt = text(sql + " ORDER BY t.id LIMIT :limit").columns(at=DateTime(timezone=True)).bindparams(*binds)
    async with get_session() as s:
        return rows(await s.execute(stmt, params))


async def balances(refs: set[str]) -> list[dict[str, Any]] | Unavailable:
    if not await has_table("fin_balances"):
        return Unavailable("F1")
    if not refs:
        return []
    stmt = text(
        "SELECT a.id AS account_id, a.name, a.currency, b.day, b.amount, b.estimated FROM fin_balances b"
        " JOIN fin_accounts a ON a.id = b.account_id WHERE a.provider_ref IN :refs"
        " AND b.day = (SELECT max(x.day) FROM fin_balances x WHERE x.account_id = b.account_id) ORDER BY a.id"
    ).bindparams(bindparam("refs", expanding=True))
    async with get_session() as s:
        return rows(await s.execute(stmt, {"refs": sorted(refs)}))


async def link_event(tx_id: int, event_id: int, kind: str, confidence: float) -> bool | Unavailable:
    """Связь операции с событием (fin_tx_links). Повтор ничего не меняет."""
    if not await has_table("fin_tx_links"):
        return Unavailable("F1")
    async with get_session() as s:
        result = await s.execute(text(
            "INSERT INTO fin_tx_links (tx_id, event_id, kind, confidence, decided_by)"
            " VALUES (:tx, :event, :kind, :confidence, :by) ON CONFLICT DO NOTHING"),
            {"tx": tx_id, "event": event_id, "kind": kind[:24], "confidence": confidence, "by": PRINCIPAL})
    return bool(result.rowcount)


async def fx_rate(base: str, quote: str) -> dict[str, Any] | Unavailable:
    fx = module("dashboard.console.finance.fx_repo")
    if fx is None or not await has_table("fx_rates"):
        return Unavailable("F1")
    return await fx.lookup(base, quote)
