"""Чтение журнала операций для очереди: общие части запроса, операции под правилами владельца и выборки журнала.

Повод для разбора из этих частей собирает `backlog_queue`, группы читает `backlog_groups`.
"""
from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from sqlalchemy import BigInteger, DateTime, Numeric, bindparam, text
from vera_shared.db.engine import get_session
from vera_shared.finance.explain_rules import RuleIndex
from vera_shared.finance.explain_view import OWNER_ANSWER
from vera_shared.inbox.finance_source import POSTINGS

from dashboard.console.financier import deps_plan
from dashboard.console.financier.deps import rows

FROM = ("FROM fin_transactions t JOIN fin_accounts a ON a.id = t.account_id"
        " LEFT JOIN financier_seen s ON s.subject = 'tx:' || CAST(t.id AS TEXT)"
        " WHERE a.provider_ref IN :refs AND t.op_type IN :kinds")
# Номера операций подставляются прямо в запрос: их число не ограничено числом параметров драйвера.
_LISTS = {"refs": {}, "kinds": {}, "ruled": {"type_": BigInteger(), "literal_execute": True},
          "renewed": {"type_": BigInteger(), "literal_execute": True}}
_LISTS["banked"] = _LISTS["paired"] = _LISTS["asked"] = _LISTS["only"] = _LISTS["ruled"]
ONLY = " AND t.id IN :only"


async def ruled_ids(refs: set[str], only: Iterable[int] | None = None) -> dict[str, list[int]]:
    """Операции под живыми правилами владельца: `ruled` — все, `renewed` — где правило новее разбора
    или где отозванное правило подходило к операции, разобранной до отзыва. После разбора повод гаснет сам:
    каждая операция возвращается один раз, сколько бы ей ни было дней.

    Правила применяет код F5, как и при самом разборе: своей копии условий у очереди нет.
    """
    found: dict[str, list[int]] = {"ruled": [], "renewed": []}
    rules, gone = await deps_plan.owner_rules(), await deps_plan.revoked_rules()
    if not (rules or gone) or not refs:
        return found
    undone = await deps_plan.undone_rules()
    withdrawn = {tx_id for tx_id, _ in undone}
    async with get_session() as s:
        created = dict((await s.execute(text("SELECT id, created_at FROM fin_explain_rules WHERE NOT archived")
                                        .columns(created_at=DateTime()))).all())
        stmt, params = bind_lists(
            "SELECT t.id, t.account_id, t.at, t.amount, t.currency, t.counterparty_raw, t.description, t.op_type,"
            f" s.updated_at AS seen_at {FROM}{'' if only is None else ONLY}",
            {"refs": sorted(refs), "kinds": list(POSTINGS), "only": sorted(only or ())})
        operations = rows(await s.execute(stmt.columns(
            at=DateTime(timezone=True), amount=Numeric(38, 8), seen_at=DateTime()), params))
    known, revoked = RuleIndex(rules), RuleIndex(gone)
    for tx in operations:
        near, near_gone = known.near(tx["counterparty_raw"]), revoked.near(tx["counterparty_raw"])
        fits = [r for r in near if deps_plan.by_rules(tx, [r])]
        if fits:
            # Подходящие правила с разными ответами операцию не объясняют, отменённое владельцем тоже.
            chosen = deps_plan.by_rules(tx, near, near_gone, withdrawn)
            if chosen and (tx["id"], chosen.rule) not in undone:
                found["ruled"].append(tx["id"])
            if tx["seen_at"] and any(created.get(r.id) and created[r.id] > tx["seen_at"] for r in fits):
                found["renewed"].append(tx["id"])
                continue
        if tx["seen_at"] and any(r.revoked_at > tx["seen_at"] and deps_plan.by_rules(tx, [r])
                                 for r in near_gone):
            found["renewed"].append(tx["id"])
    return found


def known_column() -> str:
    """Операция объяснена: ответом владельца, записью F5 или живым правилом (при FINANCE_EXPLAIN=off записей F5 нет)."""
    return (f"CASE WHEN ({OWNER_ANSWER}) OR t.id IN :ruled"
            " OR EXISTS (SELECT 1 FROM fin_explanations y WHERE y.tx_id = t.id) THEN 1 ELSE 0 END AS known")


def bind_lists(sql: str, params: dict[str, Any]) -> Any:
    used = {k: v for k, v in params.items() if f":{k}" in sql}
    return text(sql).bindparams(*(bindparam(k, expanding=True, **_LISTS[k]) for k in used if k in _LISTS)), used


async def without_rules(refs: set[str]) -> tuple[set[int], set[int]]:
    """Все операции и те из них, на которые нет ни ответа владельца, ни записи F5. Правила нужны только последним."""
    async with get_session() as s:
        stmt, params = bind_lists(f"SELECT t.id, {known_column()} {FROM}",
                                  {"refs": sorted(refs), "kinds": list(POSTINGS), "ruled": []})
        found = (await s.execute(stmt, params)).all()
    return {ident for ident, _ in found}, {ident for ident, known in found if not known}


async def unexplained(refs: set[str]) -> set[int]:
    """Операции, которые не объяснил ни владелец, ни его правило, ни F5."""
    _, left = await without_rules(refs)
    return left - set((await ruled_ids(refs, left))["ruled"])


async def unnamed(refs: set[str], *, after: int = 0, limit: int) -> list[int]:
    """Номера операций без контрагента после `after`."""
    if not refs:
        return []
    stmt, params = bind_lists(f"SELECT t.id {FROM} AND coalesce(trim(t.counterparty_raw), '') = '' AND t.id > :after ORDER BY t.id LIMIT :limit",
                              {"refs": sorted(refs), "kinds": list(POSTINGS), "after": after, "limit": limit})
    async with get_session() as s:
        return list((await s.execute(stmt, params)).scalars())


async def operations(refs: set[str], *, named: bool | None = None,
                     only: Iterable[int] | None = None) -> list[dict[str, Any]]:
    """Операции с контрагентом (`named`), без него или все, с ответом владельца, если он есть. `only` — лишь эти."""
    only = None if only is None else sorted(only)
    if not refs or only == []:
        return []
    ruled = await ruled_ids(refs, only)
    party = "" if named is None else f" AND coalesce(trim(t.counterparty_raw), '') {'<>' if named else '='} ''"
    async with get_session() as s:
        stmt, params = bind_lists(
            "SELECT t.id, t.account_id, t.at, t.day, t.amount, t.currency, t.counterparty_raw, t.description, t.op_type, t.explained_at,"
            " s.outcome,"
            f" CASE WHEN {OWNER_ANSWER} THEN t.explanation END AS explanation, {known_column()} {FROM}"
            f"{party}{'' if only is None else ONLY} ORDER BY t.id",
            {"refs": sorted(refs), "kinds": list(POSTINGS), "only": only or [], **ruled})
        return rows(await s.execute(stmt.columns(
            at=DateTime(timezone=True), amount=Numeric(38, 8), explained_at=DateTime()), params))
