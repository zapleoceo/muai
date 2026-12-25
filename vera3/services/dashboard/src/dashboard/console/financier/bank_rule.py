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
from dashboard.console.financier.deps import Unavailable, has_table, rows
from dashboard.console.financier.deps_plan import undone_rules
from dashboard.console.financier.matching import group_of
from dashboard.console.financier.tables import (
    decision,
    refused_by_owner,
    suggestions_table,
)
from dashboard.console.studio_team import state as st

REASON = "bank_rule"
PREFIX = "bank:"
OFFER, OTHER = "offer", "other"  # операция входит в предложение либо решена иначе


def version_of(source: str) -> str:
    return "v" + suggestions.fingerprint(source)[:8]


# Правка `bank_texts` сама меняет версию. Новая версия один раз возвращает в очередь операции, которые узнаёт этот слой.
VERSION = version_of(Path(bank_texts.__file__).read_text(encoding="utf-8"))


def key_of(tx: dict[str, Any]) -> str | None:
    """Ключ общего предложения: вид платежа и группа похожих. Без контрагента группу заменяет валюта.

    У каждой отмены своя покупка, поэтому её предложение отдельное.
    """
    said = recognise(tx)
    if said and said.kind == bank_texts.CANCELLED:
        return f"{PREFIX}{said.kind}:{tx['id']}"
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
        found = await s.execute(select(t.key, decision().label("status"), t.payload).where(
            t.kind == "explanation", t.key.startswith(PREFIX)).order_by(t.id))
        return [dict(row) for row in found.mappings()]


def refused(found: list[dict[str, Any]]) -> set[str]:
    return {group_key(row["key"]) for row in found if row["status"] == "rejected"}


def covered(found: list[dict[str, Any]], *statuses: str) -> set[int]:
    """Операции, которые названы в самих предложениях с такими решениями."""
    return {ident for row in found if row["status"] in statuses for ident in row["payload"]["similar"]["tx_ids"]}


async def refused_keys() -> set[str]:
    """Группы, в которых владелец отклонил предложение. Содержание предложений не читается."""
    t = suggestions_table.c
    async with st._use() as s:
        found = await s.scalars(select(t.key).where(t.kind == "explanation", refused_by_owner(), t.key.startswith(PREFIX)))
        return {group_key(key) for key in found}


async def planned(ids: list[int]) -> set[int]:
    """Какие из операций уже оплачивают платёж плана."""
    if not ids or not await has_table("fin_plan_items"):
        return set()
    stmt = text("SELECT tx_id FROM fin_plan_items WHERE tx_id IN :ids").bindparams(bindparam("ids", expanding=True))
    async with st._use() as s:
        return set((await s.execute(stmt, {"ids": ids})).scalars())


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
    if any(rule.startswith(PREFIX) for _, rule in await undone_rules([tx["id"]])):
        return None  # владелец отменил запись кода по этому тексту
    made = await proposals()
    if tx["id"] in await accepted() or key in refused(made) and tx["id"] not in covered(made, "accepted"):
        return None
    return f"{VERSION}:{key}"


async def remember(tx: dict[str, Any], found: str | None) -> None:
    """Отметка ставится последней: до неё операция остаётся и в очереди, и в прежнем предложении.

    Без журнала предложений решения нет, отметка появится, когда он снова доступен.
    """
    if not await has_table("financier_suggestions"):
        return
    subject = f"{PREFIX}{tx['id']}"
    if key_of(tx) or was_offered(await suggestions.seen(subject)):
        await suggestions.remember(subject, f"{VERSION}:{OFFER if found else OTHER}", "done")


def was_offered(memory: dict[str, Any] | None) -> bool:
    return memory is not None and memory["fingerprint"].endswith(OFFER)


async def recognised(refs: set[str], only: list[int] | None = None) -> list[dict[str, Any]] | None:
    """Операции личного контура, которые банк назвал сам, с ключом группы и отметкой. None: прочитать их сейчас нельзя.

    Операция с отметкой о предложении входит сюда и тогда, когда нынешние фразы её не узнают: её ключ None. `only` — прочитать лишь эти.
    """
    if not refs or not all([await has_table(name) for name in ("fin_transactions", "financier_seen")]):
        return None
    stmt = text(
        "SELECT t.id, t.account_id, t.day, t.amount, t.currency, t.counterparty_raw, t.description, t.op_type, s.outcome, b.fingerprint AS mark"
        " FROM fin_transactions t JOIN fin_accounts a ON a.id = t.account_id"
        " LEFT JOIN financier_seen s ON s.subject = 'tx:' || CAST(t.id AS TEXT)"
        " LEFT JOIN financier_seen b ON b.subject = 'bank:' || CAST(t.id AS TEXT)"
        f" WHERE a.provider_ref IN :refs AND t.op_type IN :kinds{'' if only is None else ' AND t.id IN :only'} ORDER BY t.id"
    ).columns(amount=Numeric(38, 8)).bindparams(*(
        bindparam(name, expanding=True) for name in ("refs", "kinds", *(() if only is None else ("only",)))))
    async with st._use() as s:
        found = rows(await s.execute(stmt, {"refs": sorted(refs), "kinds": list(POSTINGS),
                                            **({} if only is None else {"only": only})}))
    keyed = [{**tx, "key": key_of(tx), "mark": tx["mark"] or ""} for tx in found]
    return [tx for tx in keyed if tx["key"] or tx["mark"].endswith(OFFER)]


async def waiting(operations: list[dict[str, Any]], refs: set[str]) -> list[int] | Unavailable:
    """Какие из операций пора разобрать снова, для частичного обхода (`transfer_scan.advance`)."""
    only = [tx["id"] for tx in operations]
    return Unavailable("F1") if await recognised(refs, only) is None else await unreviewed(refs, only)


async def unreviewed(refs: set[str], only: list[int] | None = None) -> list[int]:
    """Разобранные операции, которым нужен один новый проход.

    Слой их ещё не видел, фразы с тех пор изменились, или предложение больше не действует: фраза не узнаётся либо владелец
    отказал. Операции принятых предложений не возвращаются. Без `only` сверяется весь журнал: это для отчёта.
    """
    found, made = await recognised(refs, only) or [], await proposals()
    no, yes = refused(made) | {None}, covered(made, "accepted")

    def waits(tx: dict[str, Any]) -> bool:
        if tx["key"] in no and tx["mark"].endswith(OFFER):
            return True
        return tx["key"] is not None and not tx["mark"].startswith(f"{VERSION}:")
    return [tx["id"] for tx in found if tx["outcome"] == "done" and tx["id"] not in yes and waits(tx)]


async def askable(found: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Операции, о которых есть смысл спрашивать: их нет в принятом предложении и в открытом, которое ещё действует."""
    made = await proposals()
    gone, yes, now = refused(made) | {None}, covered(made, "accepted"), covered(made, "open")
    return [tx for tx in found if tx["id"] not in yes and (tx["id"] not in now or key_of(tx) in gone)]
