"""Списания с депозита (Poster) в fin_transactions. Строка не удаляется: правка и отмена чека остаются в raw.changes.

`deposit_charge` не входит в fin_postings: пока источник пополнений неизвестен, списание — не расход.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import text

from vera_shared.db.engine import get_session
from vera_shared.timeutil import utc_naive_now

OP_TYPE = "deposit_charge"
CHARGED = "charged"
_FACTS = ("state", "amount", "at", "check_sum")


@dataclass(frozen=True)
class Check:
    """Чек, как его отдал источник. state: charged | open | removed | paid_otherwise; у последних трёх at и amount пусты."""

    number: str
    state: str
    at: datetime | None = None
    day: date | None = None
    amount: Decimal | None = None
    check_sum: Decimal | None = None

    def facts(self) -> dict[str, Any]:
        return {"state": self.state, "amount": None if self.amount is None else format(self.amount, "f"),
                "at": self.at.astimezone(UTC).isoformat() if self.at else None,
                "check_sum": None if self.check_sum is None else format(self.check_sum, "f")}


def transition(old: dict[str, Any] | None, check: Check, seen_at: str, source: str) -> dict[str, Any] | None:
    """Новый raw строки или None, если менять нечего. Чек, который ни разу не списывал депозит, строки не получает."""
    new = check.facts()
    if old is None:
        return {"number": check.number, **new, "changes": []} if check.state == CHARGED else None
    before = {k: old.get(k) for k in _FACTS}
    if before == new:
        return None
    change = {"seen_at": seen_at, "source": source, "old": before, "new": new}
    return {**old, **new, "changes": [*old.get("changes", []), change]}


async def account(ref: str, name: str, currency: str) -> int:
    async with get_session() as s:
        return await s.scalar(
            text("SELECT fin_account_upsert('poster', :name, :currency, 'self', 'deposit', :ref)"),
            {"name": name, "currency": currency, "ref": ref},
        )


async def save_checks(account_id: int, checks: Iterable[Check], *, currency: str, source: str) -> int:
    """Все чеки одного чтения — одной транзакцией. У отменённого чека сумма и дата строки остаются прежними."""
    seen_at, written = utc_naive_now().replace(tzinfo=UTC).isoformat(timespec="seconds"), 0
    async with get_session() as s:
        await s.execute(text("SELECT id FROM fin_accounts WHERE id = :id FOR UPDATE"), {"id": account_id})
        for check in checks:
            key = f"poster:{account_id}:{check.number}"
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
                "account": account_id, "key": key, "type": OP_TYPE, "currency": currency,
                "at": check.at if charged else row.at, "day": check.day if charged else row.day,
                "amount": -check.amount if charged else row.amount,
                "description": f"Veranda, чек № {check.number}", "raw": json.dumps(raw, ensure_ascii=False)})
            written += 1
    return written


async def charges(ref: str) -> list[dict[str, Any]]:
    """Списания одного счёта по точному provider_ref, вместе с отменёнными."""
    async with get_session() as s:
        rows = await s.execute(text(
            "SELECT t.id, t.day, t.amount, t.currency, t.description, t.raw->>'state' AS state FROM fin_transactions t"
            " JOIN fin_accounts a ON a.id = t.account_id WHERE a.provider_ref = :ref AND t.op_type = :type"
            " ORDER BY t.at DESC, t.id DESC"), {"ref": ref, "type": OP_TYPE})
        return [dict(r) for r in rows.mappings()]
