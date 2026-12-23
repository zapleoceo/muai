"""Операция, которую банк назвал сам (`bank_texts`), разбирается кодом: без модели и без вопроса владельцу.

Сильнее текста банка: объяснение F5 и правило владельца, платёж плана, принятое владельцем объяснение. Отклонённое
владельцем предложение не повторяется: его операции и новые операции той же группы идут прежним путём.
Учтена только операция, которая сама входит в открытое или принятое предложение, а не вся её группа.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from sqlalchemy import Numeric, bindparam, select, text
from vera_shared.inbox.finance_source import POSTINGS

from dashboard.console.financier import bank_texts, suggestions
from dashboard.console.financier.bank_texts import recognise
from dashboard.console.financier.deps import has_table, rows
from dashboard.console.financier.matching import group_of
from dashboard.console.financier.tables import suggestions_table
from dashboard.console.studio_team import state as st

REASON = "bank_rule"
PREFIX = "bank:"
OFFER, OTHER = "offer", "other"  # операция входит в предложение либо решена иначе


def version_of(source: str) -> str:
    return "v" + suggestions.fingerprint(source)[:8]


# Правка `bank_texts` сама меняет версию. Новая версия один раз возвращает в очередь операции, которые узнаёт этот слой.
VERSION = version_of(Path(bank_texts.__file__).read_text(encoding="utf-8"))


def key_of(tx: dict[str, Any]) -> str | None:
    """Ключ общего предложения: вид платежа и группа похожих. Без контрагента группу заменяет валюта."""
    said = recognise(tx)
    return said and f"{PREFIX}{said.kind}:{group_of(tx) or (tx.get('currency') or '').upper()}"


def group_key(key: str) -> str:
    """Ключ группы по ключу предложения: после принятого следующее получает номер, `bank:<вид>:<группа>#2`."""
    return key.partition("#")[0]


async def proposals() -> list[dict[str, Any]]:
    """Все предложения этого слоя, включая решённые владельцем."""
    if not await has_table("financier_suggestions"):
        return []
    t = suggestions_table.c
    async with st._use() as s:
        found = await s.execute(select(t.key, t.status, t.payload).where(
            t.kind == "explanation", t.key.startswith(PREFIX)).order_by(t.id))
        return [dict(row) for row in found.mappings()]


def refused(found: list[dict[str, Any]]) -> set[str]:
    return {group_key(row["key"]) for row in found if row["status"] == "rejected"}


def covered(found: list[dict[str, Any]], *statuses: str) -> set[int]:
    """Операции, которые названы в самих предложениях с такими решениями."""
    return {ident for row in found if row["status"] in statuses for ident in row["payload"]["similar"]["tx_ids"]}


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
    made = await proposals()
    if tx["id"] in await accepted() or key in refused(made) and tx["id"] not in covered(made, "accepted"):
        return None
    return f"{VERSION}:{key}"


async def remember(tx: dict[str, Any], found: str | None) -> None:
    # Без журнала предложений решения нет: отметка появится, когда он снова доступен.
    if key_of(tx) and await has_table("financier_suggestions"):
        await suggestions.remember(f"{PREFIX}{tx['id']}", f"{VERSION}:{OFFER if found else OTHER}", "done")


async def recognised(refs: set[str]) -> list[dict[str, Any]] | None:
    """Операции личного контура, которые банк назвал сам, с ключом группы и отметкой. None: прочитать их сейчас нельзя."""
    if not refs or not all([await has_table(name) for name in ("fin_transactions", "financier_seen")]):
        return None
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
    found = [tx for tx in await recognised(refs) or [] if tx["outcome"] == "done"]
    made = await proposals()
    no, yes = refused(made), covered(made, "accepted")
    return [tx["id"] for tx in found if not (tx["mark"] or "").startswith(f"{VERSION}:")
            or tx["mark"].endswith(OFFER) and tx["key"] in no and tx["id"] not in yes]


async def offered() -> set[int]:
    """Операции, о которых спрашивать незачем: они уже входят в открытое или принятое предложение."""
    return covered(await proposals(), "open", "accepted")
