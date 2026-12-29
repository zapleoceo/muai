"""Личная история Poster в fin_transactions. Строка не удаляется: правка и отмена остаются в raw.changes.

Ни один тип отсюда не входит в fin_postings: сами деньги проходят по банку и наличным, здесь — сторона кафе.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.timeutil import utc_naive_now

OP_TYPE = "deposit_charge"
TOPUP = "deposit_topup"
ORDER = "cafe_order"
DIVIDEND = "dividend"
CHARGED = "charged"
MISSING = "missing"  # источник перестал показывать операцию, но об удалении не сказал
CAFE = ":cafe"  # заказы и дивиденды лежат на отдельном счёте: депозит они не меняют
_FACTS = ("state", "amount", "at", "check_sum", "method", "proof", "category", "comment")
# тип → приставка ключа, знак суммы, описание
_OPS = {OP_TYPE: ("", -1, "Veranda, чек № {}"), ORDER: ("order:", -1, "Veranda, заказ № {}"),
        TOPUP: ("topup:", 1, "Пополнение депозита, операция № {}"),
        DIVIDEND: ("dividend:", 1, "Дивиденды Veranda, операция № {}")}


@dataclass(frozen=True)
class Check:
    """Чек или операция источника. Действует только state=charged; у прочих состояний at и amount пусты.

    method — чем оплачено; proof — чем операция кафе похожа на операцию владельца; category — её категория; comment — хеш
    комментария, по нему операция узнаётся после смены имени в карточке клиента.
    """

    number: str
    state: str
    at: datetime | None = None
    day: date | None = None
    amount: Decimal | None = None
    check_sum: Decimal | None = None
    op: str = OP_TYPE
    method: str | None = None
    proof: str | None = None
    category: str | None = None
    comment: str | None = None

    def facts(self) -> dict[str, Any]:
        return {"state": self.state, "amount": None if self.amount is None else format(self.amount, "f"),
                "at": self.at.astimezone(UTC).isoformat() if self.at else None,
                "check_sum": None if self.check_sum is None else format(self.check_sum, "f"),
                "method": self.method, "proof": self.proof, "category": self.category, "comment": self.comment}


def transition(old: dict[str, Any] | None, check: Check, seen_at: str, source: str) -> dict[str, Any] | None:
    """Новый raw строки или None, если менять нечего. То, что ни разу не действовало, строки не получает."""
    new = check.facts()
    if old is None:
        return {"number": check.number, **new, "changes": []} if check.state == CHARGED else None
    before = {k: old.get(k) for k in _FACTS}
    if before == new:
        return None
    change = {"seen_at": seen_at, "source": source, "old": before, "new": new}
    return {**old, **new, "changes": [*old.get("changes", []), change]}


async def account(ref: str, name: str, currency: str, kind: str = "deposit") -> int:
    async with get_session() as s:
        return await s.scalar(
            text("SELECT fin_account_upsert('poster', :name, :currency, 'self', :kind, :ref)"),
            {"name": name, "currency": currency, "kind": kind, "ref": ref},
        )


async def save_checks(account_id: int, checks: Iterable[Check], *, currency: str, source: str) -> int:
    """Все чеки одного чтения — одной транзакцией. У отменённого чека сумма и дата строки остаются прежними."""
    seen_at, written = utc_naive_now().replace(tzinfo=UTC).isoformat(timespec="seconds"), 0
    async with get_session() as s:
        await s.execute(text("SELECT id FROM fin_accounts WHERE id = :id FOR UPDATE"), {"id": account_id})
        for check in checks:
            prefix, sign, title = _OPS[check.op]
            key = f"poster:{account_id}:{prefix}{check.number}"
            row = (await s.execute(text(
                "SELECT at, day, amount, description, raw FROM fin_transactions WHERE external_hash = :key"),
                {"key": key})).first()
            old = (json.loads(row.raw) if isinstance(row.raw, str) else row.raw) if row else None
            raw = transition(old, check, seen_at, source)
            if raw is None:
                continue
            charged = check.state == CHARGED
            await s.execute(text(
                "SELECT fin_tx_upsert(:account, :key, :type, :at, :day, :amount, :currency, NULL, :description,"
                " CAST(:raw AS jsonb), NULL)"), {
                "account": account_id, "key": key, "type": check.op, "currency": currency,
                "at": check.at if charged else row.at, "day": check.day if charged else row.day,
                "amount": sign * check.amount if charged else row.amount,
                "description": title.format(check.number), "raw": json.dumps(raw, ensure_ascii=False)})
            written += 1
    return written


async def active(ref: str, op: str) -> dict[str, dict[str, Any]]:
    """Неотменённые операции счёта: номер → день, состояние, способ, основание, категория и хеш комментария."""
    async with get_session() as s:
        rows = await s.execute(text(
            "SELECT t.raw->>'number' AS number, t.day, t.raw->>'proof' AS proof, t.raw->>'category' AS category,"
            " t.raw->>'comment' AS comment, t.raw->>'method' AS method, t.raw->>'state' AS state FROM fin_transactions t"
            " JOIN fin_accounts a ON a.id = t.account_id WHERE a.provider_ref = :ref AND t.op_type = :type"
            " AND t.raw->>'state' IN (:charged, :missing)"),
            {"ref": ref, "type": op, "charged": CHARGED, "missing": MISSING})
        return {r["number"]: dict(r) for r in rows.mappings()}


_ENTRY = (
    "SELECT t.id, t.op_type AS op, t.at, t.day, t.amount, t.currency, t.description, t.raw->>'state' AS state,"
    " t.raw->>'method' AS method, t.raw->>'number' AS number, t.raw->>'proof' AS proof,"
    " t.raw->>'category' AS category, t.raw->>'comment' AS comment, t.raw->>'check_sum' AS check_sum"
    " FROM fin_transactions t")


async def locked(session: AsyncSession, ident: int) -> dict[str, Any]:
    """Строка в транзакции вызывающего: до её конца `save_checks` эту операцию не изменит."""
    rows = await session.execute(text(_ENTRY + " WHERE t.id = :id FOR UPDATE"), {"id": ident})
    return dict(rows.mappings().one())


async def entries(ref: str) -> list[dict[str, Any]]:
    """Вся история одного подключения по точному provider_ref, вместе с отменёнными."""
    async with get_session() as s:
        rows = await s.execute(text(
            _ENTRY + " JOIN fin_accounts a ON a.id = t.account_id WHERE a.provider_ref IN (:ref, :cafe)"
            " ORDER BY t.at DESC, t.id DESC"), {"ref": ref, "cafe": ref + CAFE})
        return [dict(r) for r in rows.mappings()]
