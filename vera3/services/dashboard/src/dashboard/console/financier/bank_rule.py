"""Операция, которую банк назвал сам (`bank_texts`), разбирается кодом: без модели и без вопроса владельцу.

Сильнее текста банка: объяснение F5 и правило владельца, платёж плана, принятое владельцем объяснение. Отклонённое
владельцем предложение не повторяется, и его операции идут прежним путём.
"""
from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from sqlalchemy import Numeric, bindparam, select, text
from vera_shared.inbox.finance_source import POSTINGS

from dashboard.console.financier import suggestions
from dashboard.console.financier.bank_texts import recognise
from dashboard.console.financier.deps import has_table, rows
from dashboard.console.financier.matching import group_of
from dashboard.console.financier.tables import suggestions_table
from dashboard.console.studio_team import state as st

REASON = "bank_rule"
PREFIX = "bank:"
VERSION = "v1"  # новая версия один раз возвращает в очередь только операции, которые узнаёт этот слой
OFFER, OTHER = "offer", "other"  # операция входит в предложение либо решена иначе


def key_of(tx: dict[str, Any]) -> str | None:
    """Ключ общего предложения: вид платежа и группа похожих. Без контрагента группу заменяет валюта."""
    said = recognise(tx)
    return said and f"{PREFIX}{said.kind}:{group_of(tx) or (tx.get('currency') or '').upper()}"


async def accepted() -> set[int]:
    """Операции, о которых владелец уже решил иначе: принял объяснение или платёж плана."""
    t, found, plan = suggestions_table.c, set[int](), await has_table("fin_plan_items")
    async with st._use() as s:
        for tx_id, payload in await s.execute(select(t.tx_id, t.payload).where(
                t.status == "accepted", t.kind.in_(("explanation", "plan_paid")), ~t.key.startswith(PREFIX))):
            found.update((payload.get("similar") or {}).get("tx_ids", []))
            if tx_id is not None:
                found.add(tx_id)
        if plan:
            found.update((await s.execute(text("SELECT tx_id FROM fin_plan_items WHERE tx_id IS NOT NULL"))).scalars())
    return found


async def find(tx: dict[str, Any]) -> str | None:
    """Чем операция объясняется по тексту банка (часть отпечатка разбора), либо None: прежний путь."""
    key = key_of(tx)
    if key is None or not await has_table("financier_suggestions"):
        return None
    if await suggestions.rejections([key]) or tx["id"] in await accepted():
        return None
    return f"{VERSION}:{key}"


async def remember(tx: dict[str, Any], found: str | None) -> None:
    if key_of(tx):
        await suggestions.remember(f"{PREFIX}{tx['id']}", f"{VERSION}:{OFFER if found else OTHER}", "done")


async def recognised(refs: set[str]) -> list[dict[str, Any]]:
    """Операции личного контура, которые банк назвал сам, с ключом предложения и отметкой разбора."""
    if not refs or not all([await has_table(name) for name in ("fin_transactions", "financier_seen")]):
        return []
    stmt = text(
        "SELECT t.id, t.day, t.amount, t.currency, t.counterparty_raw, t.description, s.outcome, b.fingerprint AS mark"
        " FROM fin_transactions t JOIN fin_accounts a ON a.id = t.account_id"
        " LEFT JOIN financier_seen s ON s.subject = 'tx:' || CAST(t.id AS TEXT)"
        " LEFT JOIN financier_seen b ON b.subject = 'bank:' || CAST(t.id AS TEXT)"
        " WHERE a.provider_ref IN :refs AND t.op_type IN :kinds AND t.amount < 0 ORDER BY t.id"
    ).columns(amount=Numeric(38, 8)).bindparams(bindparam("refs", expanding=True), bindparam("kinds", expanding=True))
    async with st._use() as s:
        found = rows(await s.execute(stmt, {"refs": sorted(refs), "kinds": list(POSTINGS)}))
    return [{**tx, "key": key} for tx in found if (key := key_of(tx))]


async def unreviewed(refs: set[str]) -> list[int]:
    """Разобранные операции, которым нужен один новый проход: слой их ещё не видел или владелец отклонил предложение."""
    found = [tx for tx in await recognised(refs) if tx["outcome"] == "done"]
    refused = await suggestions.rejections(list({tx["key"] for tx in found}))
    return [tx["id"] for tx in found if not (tx["mark"] or "").startswith(f"{VERSION}:")
            or tx["mark"].endswith(OFFER) and tx["key"] in refused]


async def without_recognised(found: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Операции, о которых ещё есть смысл спрашивать: названные банком в вопрос о группе не входят."""
    found = list(found)
    keys = {tx["id"]: key_of(tx) for tx in found}
    refused = await suggestions.rejections(list({key for key in keys.values() if key}))
    return [tx for tx in found if keys[tx["id"]] is None or keys[tx["id"]] in refused]
