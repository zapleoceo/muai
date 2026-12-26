"""Адаптеры к F1 (094): проводки личного контура, остатки, курс. Только чтение."""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import DateTime, Numeric, bindparam, text
from vera_shared.db.engine import get_session
from vera_shared.events.visibility import not_hidden_sql
from vera_shared.inbox.finance_source import POSTINGS
from vera_shared.projects.source_identity import veranda_mail_pattern

from dashboard.console.financier.deps import (
    Unavailable,
    has_table,
    module,
    personal_event_sql,
    rows,
)
from dashboard.console.financier.suggestions import MAX_ATTEMPTS

# --- F1: операции, остатки, связи (094 на master) ---------------------------------------------

_TX = ("SELECT t.id, t.account_id, t.at, t.day, t.amount, t.currency, t.counterparty_raw, t.description, t.op_type,"
       " a.provider_ref FROM fin_transactions t JOIN fin_accounts a ON a.id = t.account_id"
       " WHERE a.provider_ref IN :refs AND t.op_type IN :kinds")


async def transactions(refs: set[str], *, after_id: int = 0, since: datetime | None = None,
                       tx_id: int | None = None, amount: Decimal | None = None, currency: str | None = None,
                       counterparty: str | None = None, ids: list[int] | None = None,
                       limit: int = 50) -> list[dict[str, Any]] | Unavailable:
    """Проводки личного контура по фильтрам; новые — по возрастанию id (курсор дневного разбора)."""
    if not await has_table("fin_transactions"):
        return Unavailable("F1")
    if not refs:
        return []
    if since is not None and since.tzinfo is None:
        since = since.replace(tzinfo=UTC)  # at — timestamptz: asyncpg не сравнивает его с наивным временем
    sql, params = _TX, {"refs": sorted(refs), "kinds": list(POSTINGS), "limit": max(1, min(limit, 200))}
    filters = {"t.id > :after_id": after_id or None, "t.at >= :since": since, "t.id = :tx_id": tx_id, "t.id IN :ids": ids,
               "abs(t.amount) = :amount": amount, "upper(t.currency) = :currency": currency and currency.upper(),
               "lower(coalesce(t.counterparty_raw, '') || ' ' || coalesce(t.description, '')) LIKE :like":
               counterparty and f"%{counterparty.lower()}%"}
    for clause, value in filters.items():
        if value is not None:
            sql += f" AND {clause}"
            params[clause.rsplit(":", 1)[1]] = value
    binds = [bindparam("refs", expanding=True), bindparam("kinds", expanding=True)]
    if ids is not None:
        binds.append(bindparam("ids", expanding=True))
    if amount is not None:
        binds.append(bindparam("amount", type_=Numeric(38, 8)))
    stmt = text(sql + " ORDER BY t.id LIMIT :limit").columns(at=DateTime(timezone=True)).bindparams(*binds)
    async with get_session() as s:
        return rows(await s.execute(stmt, params))


async def opposite(refs: set[str], ids: list[int], window: timedelta) -> list[dict[str, Any]] | Unavailable:
    """Для каждой операции `for_id` не больше двух встречных: та же сумма с обратным знаком и валюта, другой счёт, время рядом.

    Двух достаточно, чтобы пара стала неоднозначной, поэтому число строк ограничено при любой истории.
    Решает `explain_rules.transfer_pairs`, здесь только отбор по тем же признакам.
    """
    if not await has_table("fin_transactions"):
        return Unavailable("F1")
    if not refs or not ids:
        return []
    seconds = int(window.total_seconds())
    async with get_session() as s:
        near = (f"t.at BETWEEN p.at - interval '{seconds} seconds' AND p.at + interval '{seconds} seconds'"
                if s.bind.dialect.name == "postgresql"
                else f"abs(julianday(t.at) - julianday(p.at)) * 86400 <= {seconds}.01")
        stmt = text(
            "SELECT for_id, id, account_id, at, day, amount, currency, counterparty_raw, description, op_type FROM ("
            "SELECT p.id AS for_id, t.id, t.account_id, t.at, t.day, t.amount, t.currency, t.counterparty_raw,"
            " t.description, t.op_type, row_number() OVER (PARTITION BY p.id ORDER BY t.id) AS n"
            " FROM fin_transactions p JOIN fin_accounts pa ON pa.id = p.account_id"
            " JOIN fin_transactions t ON t.amount = -p.amount AND t.account_id <> p.account_id"
            f" AND coalesce(t.currency, '') = coalesce(p.currency, '') AND {near}"
            " JOIN fin_accounts a ON a.id = t.account_id"
            " WHERE p.id IN :ids AND p.amount <> 0 AND pa.provider_ref IN :refs AND p.op_type IN :kinds"
            " AND a.provider_ref IN :refs AND t.op_type IN :kinds) q WHERE n <= 2 ORDER BY for_id, id"
        ).columns(at=DateTime(timezone=True)).bindparams(
            *(bindparam(name, expanding=True) for name in ("ids", "refs", "kinds")))
        return rows(await s.execute(stmt, {"ids": ids, "refs": sorted(refs), "kinds": list(POSTINGS)}))


async def with_amounts(refs: set[str], amounts: set[Decimal]) -> list[dict[str, Any]] | Unavailable:
    """Every posting of these accounts with one of the sums, whatever its sign and date."""
    if not await has_table("fin_transactions"):
        return Unavailable("F1")
    if not refs or not amounts:
        return []
    stmt = text(_TX + " AND abs(t.amount) IN :amounts ORDER BY t.id").columns(at=DateTime(timezone=True)).bindparams(
        bindparam("refs", expanding=True), bindparam("kinds", expanding=True),
        bindparam("amounts", expanding=True, type_=Numeric(38, 8)))
    async with get_session() as s:
        return rows(await s.execute(stmt, {"refs": sorted(refs), "kinds": list(POSTINGS), "amounts": sorted(amounts)}))


async def since(refs: set[str], day: date) -> list[dict[str, Any]] | Unavailable:
    """Every posting of these accounts from this day on."""
    if not await has_table("fin_transactions"):
        return Unavailable("F1")
    if not refs:
        return []
    stmt = text(_TX + " AND t.day >= :day ORDER BY t.id").columns(at=DateTime(timezone=True)).bindparams(
        bindparam("refs", expanding=True), bindparam("kinds", expanding=True))
    async with get_session() as s:
        return rows(await s.execute(stmt, {"refs": sorted(refs), "kinds": list(POSTINGS), "day": day}))


async def ids_by_hash(hashes: set[str]) -> dict[str, int]:
    """Номера операций по ключу провайдера; без таблицы ответ пуст."""
    if not hashes or not await has_table("fin_transactions"):
        return {}
    stmt = text("SELECT external_hash, id FROM fin_transactions WHERE external_hash IN :hashes").bindparams(
        bindparam("hashes", expanding=True))
    async with get_session() as s:
        return dict((await s.execute(stmt, {"hashes": sorted(hashes)})).tuples().all())


async def account_names(refs: set[str]) -> list[str] | Unavailable:
    """Names of these accounts. A bank account is named by the last digits of its cards."""
    if not await has_table("fin_accounts"):
        return Unavailable("F1")
    stmt = text("SELECT name FROM fin_accounts WHERE provider_ref IN :refs").bindparams(bindparam("refs", expanding=True))
    async with get_session() as s:
        return [str(name) for name in await s.scalars(stmt, {"refs": sorted(refs)})]


async def transactions_with_new_receipts(refs: set[str], since: date, limit: int) -> list[int]:
    """Find reviewed postings with confirmed Vera receipts that have yet to be reviewed."""
    if not refs or not all([await has_table(name) for name in (
        "fin_transactions", "financier_seen", "fin_tx_links", "events", "event_money",
    )]):
        return []
    async with get_session() as s:
        stmt = text(
            "SELECT DISTINCT t.id FROM fin_transactions t JOIN fin_accounts a ON a.id = t.account_id"
            " JOIN fin_tx_links l ON l.tx_id = t.id AND l.kind = 'receipt'"
            " JOIN events e ON e.id = l.event_id"
            " JOIN financier_seen reviewed ON reviewed.subject = 'tx:' || CAST(t.id AS TEXT)"
            " WHERE a.provider_ref IN :refs AND t.op_type IN :kinds AND t.day >= :since"
            " AND reviewed.outcome = 'done'"
            f" AND {not_hidden_sql('e')} AND {personal_event_sql(s)}"
            " AND NOT EXISTS (SELECT 1 FROM financier_seen known WHERE"
            " known.subject = 'receipt:' || CAST(t.id AS TEXT) || ':' || CAST(l.event_id AS TEXT))"
            " AND NOT EXISTS (SELECT 1 FROM financier_seen retry WHERE"
            " retry.subject = 'retry:tx:' || CAST(t.id AS TEXT) AND retry.attempts >= :attempts)"
            " ORDER BY t.id LIMIT :limit"
        ).bindparams(bindparam("refs", expanding=True), bindparam("kinds", expanding=True))
        return list((await s.execute(stmt, {
            "refs": sorted(refs), "kinds": list(POSTINGS), "since": since, "limit": limit,
            "attempts": MAX_ATTEMPTS, "veranda_mail_pattern": veranda_mail_pattern(),
        })).scalars())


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


async def fx_rate(base: str, quote: str) -> dict[str, Any] | Unavailable:
    fx = module("dashboard.console.finance.fx_repo")
    if fx is None or not await has_table("fx_rates"):
        return Unavailable("F1")
    return await fx.lookup(base, quote)
