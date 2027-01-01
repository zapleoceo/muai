"""Адаптеры к F7 (обязательства и план: 101, #311) и F5 (правила объяснений: #312; правила владельца: #322, 106)."""
from __future__ import annotations

from collections.abc import Collection
from datetime import UTC, date
from decimal import Decimal
from typing import Any

from sqlalchemy import bindparam, text
from vera_shared.db.engine import get_session
from vera_shared.finance import (
    explain_owner_rules,
    explain_pass,
    explain_rules,
    explain_view,
    explain_write,
    plan_repo,
)
from vera_shared.finance import obligations as obligations_repo

# --- F7: обязательства и план (101, #311) -----------------------------------------------------

async def obligations(refs: set[str]) -> list[dict[str, Any]]:
    return [*await obligations_repo.list_obligations(refs, "i_owe"),
            *await obligations_repo.list_obligations(refs, "owed_to_me")]


async def evidence_obligations(refs: set[str], event_id: int, query: str) -> list[dict[str, Any]]:
    """At most two existing owner records: an exact event link, or a literal title candidate."""
    if not query and not event_id:
        return []
    # Source links also find a paid/closed obligation; a title match does not prove linkage.
    stmt = text("SELECT o.id, o.direction, o.kind, o.title, o.currency, o.total_amount, o.remaining_amount,"
                " o.status, o.terms, CASE WHEN EXISTS (SELECT 1 FROM fin_obligation_sources x"
                " WHERE x.obligation_id=o.id AND x.event_id=:event) THEN 1 ELSE 0 END AS linked"
                " FROM fin_obligations o WHERE o.scope_ref IN :refs AND o.source='owner' AND ("
                " EXISTS (SELECT 1 FROM fin_obligation_sources x WHERE x.obligation_id=o.id AND x.event_id=:event)"
                " OR (:query <> '' AND lower(o.title) LIKE :pattern ESCAPE '!'))"
                " ORDER BY linked DESC, o.id LIMIT 2").bindparams(bindparam("refs", expanding=True))
    literal = query.lower().replace('!', '!!').replace('%', '!%').replace('_', '!_')
    async with get_session() as db:
        found = await db.execute(stmt, {"event": event_id, "refs": obligations_repo.allowed_scope(refs),
                                        "query": query, "pattern": f"%{literal}%"})
        return [dict(row) for row in found.mappings()]


async def open_plan(refs: set[str], start: date, end: date) -> list[dict[str, Any]]:
    return await obligations_repo.plan_feed(refs, start, end)


async def rebuild_plan(obligation_id: int, today: date) -> dict[str, int]:
    return await plan_repo.rebuild_plan(obligation_id, today)


# --- F5: правила объяснений (#312) и правила владельца (шаг 2, #322, миграция 106) ---------------

async def owner_rules() -> list[Any]:
    return await explain_owner_rules.rules()


async def apply_rule(tx_id: int, refs: set[str]) -> bool:
    """Правило из ответа владельца записывается само (FIN-07, миграция 139): без вопроса и предложения, с журналом
    и отменой, при любом значении `FINANCE_EXPLAIN`: владелец уже ответил. False — записи нет: хранилище без 139,
    прежнее правило без отметки «и для следующих» или отказ владельца."""
    return await explain_pass.apply_rules_to(tx_id, refs)


async def code_ready(tx_ids: list[int], refusal: str | None) -> bool:
    """Может ли код объяснить операции сам (FIN-14): `FINANCE_EXPLAIN=on`, накатана 139, операции позже неё,
    владелец не решал иначе."""
    return explain_view.enabled() and await explain_write.code_ready(tx_ids, refusal)


async def undone_rules(tx_ids: list[int] | None = None) -> set[tuple[int, str]]:
    """Операции и правила, запись которых снята отменой, отзывом или сужением: это правило их больше не объясняет."""
    return await explain_write.undone(tx_ids)


async def revoked_rules() -> list[Any]:
    """Отозванные владельцем правила (миграция 128)."""
    return await explain_owner_rules.revoked()


def as_tx(tx: dict[str, Any]) -> explain_rules.Tx:
    at = tx["at"] if tx["at"].tzinfo else tx["at"].replace(tzinfo=UTC)
    return explain_rules.Tx(tx["id"], tx["account_id"], at, Decimal(str(tx["amount"])), tx.get("currency"),
                            tx.get("counterparty_raw"), tx.get("description"), tx.get("op_type"))


def by_rules(tx: dict[str, Any], rules: list[Any], revoked: list[Any] = (),
             withdrawn: Collection[int] = ()) -> Any:
    """Применить правила владельца к операции кодом F5 (подстрока, направление, валюта, отозванные правила)."""
    return explain_rules.explain(as_tx(tx), [], rules, revoked=revoked, withdrawn=withdrawn)


async def rule_explanation(tx: dict[str, Any]) -> dict[str, Any] | None:
    """Объяснение по коду F5: ответ владельца, правило владельца, затем подтверждённый перевод. Ничего не пишет."""
    known = await explain_view.owner_answer(tx["id"]) or await explain_view.explanation_of(tx["id"])
    if known and known["status"] == "explained":
        return dict(known)
    rules = await owner_rules()
    undone = await undone_rules([tx["id"]])
    found = by_rules(tx, rules, await revoked_rules(), {tx_id for tx_id, _ in undone})
    if found is None or (tx["id"], found.rule) in undone:
        return None
    out = {"explanation": found.explanation, "explained_by": found.explained_by, "rule": found.rule}
    rule = next((r for r in rules if f"owner_rule:{r.id}" == found.rule), None)
    if getattr(rule, "source_ref", None):  # правило из ответа владельца: откуда оно и какой версии
        out.update(rule_id=rule.id, version=rule.version, source_ref=rule.source_ref, answered_at=rule.answered_at)
    return out
