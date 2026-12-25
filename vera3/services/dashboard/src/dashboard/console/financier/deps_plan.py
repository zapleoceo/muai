"""Адаптеры к F7 (обязательства и план: 101, #311) и F5 (правила объяснений: #312; правила владельца: #322, 106)."""
from __future__ import annotations

from collections.abc import Collection
from datetime import UTC, date
from decimal import Decimal
from types import ModuleType
from typing import Any

from dashboard.console.financier.deps import Unavailable, has_table, module

# --- F7: обязательства и план (101, #311) -----------------------------------------------------

async def _f7() -> tuple[ModuleType, ModuleType] | None:
    obligations = module("vera_shared.finance.obligations")
    plan_repo = module("vera_shared.finance.plan_repo")
    if obligations is None or plan_repo is None or not await has_table("fin_plan_items"):
        return None
    return obligations, plan_repo


async def obligations(refs: set[str]) -> list[dict[str, Any]] | Unavailable:
    f7 = await _f7()
    if f7 is None:
        return Unavailable("F7")
    return [*await f7[0].list_obligations(refs, "i_owe"), *await f7[0].list_obligations(refs, "owed_to_me")]


async def open_plan(refs: set[str], start: date, end: date) -> list[dict[str, Any]] | Unavailable:
    f7 = await _f7()
    if f7 is None:
        return Unavailable("F7")
    return await f7[0].plan_feed(refs, start, end)


async def rebuild_plan(obligation_id: int, today: date) -> dict[str, int] | Unavailable:
    f7 = await _f7()
    if f7 is None:
        return Unavailable("F7")
    return await f7[1].rebuild_plan(obligation_id, today)


# --- F5: правила объяснений (#312) и правила владельца (шаг 2, #322, миграция 106) ---------------

async def owner_rules() -> list[Any]:
    repo = module("vera_shared.finance.explain_repo")
    if repo is None or not await has_table("fin_explain_rules"):
        return []
    return await repo.rules()


async def apply_rule(tx_id: int, refs: set[str]) -> bool:
    """Правило из ответа владельца записывается само (FIN-07, миграция 139): без вопроса и предложения, с журналом
    и отменой. False — записи нет, остаётся предложение: `FINANCE_EXPLAIN=off`, хранилище без 139, операция раньше
    ответа, прежнее правило без отметки «и для следующих» или отказ владельца."""
    repo = module("vera_shared.finance.explain_repo")
    if repo is None or not repo.enabled() or not await has_table("fin_explanations"):
        return False
    return bool(await repo.apply_rules_to(tx_id, refs))


async def code_ready(tx_ids: list[int], refusal: str | None) -> bool:
    """Может ли код объяснить операции сам (FIN-14): `FINANCE_EXPLAIN=on`, накатана 139, операции позже неё,
    владелец не решал иначе."""
    repo = module("vera_shared.finance.explain_repo")
    return repo is not None and repo.enabled() and await repo.code_ready(tx_ids, refusal)


async def undone_rules(tx_ids: list[int] | None = None) -> set[tuple[int, str]]:
    """Операции и правила, запись которых снята отменой, отзывом или сужением: это правило их больше не объясняет."""
    repo = module("vera_shared.finance.explain_repo")
    if repo is None or not hasattr(repo, "undone") or not await has_table("fin_explain_rules"):
        return set()
    return await repo.undone(tx_ids)


async def revoked_rules() -> list[Any]:
    """Отозванные владельцем правила (миграция 128). Без неё и без шага 2 F5 — пусто."""
    repo = module("vera_shared.finance.explain_repo")
    if repo is None or not hasattr(repo, "revoked") or not await has_table("fin_explain_rules"):
        return []
    return await repo.revoked()


def as_tx(rules_mod: ModuleType, tx: dict[str, Any]) -> Any:
    at = tx["at"] if tx["at"].tzinfo else tx["at"].replace(tzinfo=UTC)
    return rules_mod.Tx(tx["id"], tx["account_id"], at, Decimal(str(tx["amount"])), tx.get("currency"),
                        tx.get("counterparty_raw"), tx.get("description"), tx.get("op_type"))


def by_rules(rules_mod: ModuleType, tx: dict[str, Any], rules: list[Any], revoked: list[Any] = (),
             withdrawn: Collection[int] = ()) -> Any:
    """Применить правила владельца к операции кодом F5 (подстрока, направление, валюта, отозванные правила)."""
    return rules_mod.explain(as_tx(rules_mod, tx), [], rules, revoked=revoked, withdrawn=withdrawn)


async def rule_explanation(tx: dict[str, Any]) -> dict[str, Any] | None | Unavailable:
    """Объяснение по коду F5: ответ владельца, правило владельца, затем подтверждённый перевод. Ничего не пишет."""
    rules_mod = module("vera_shared.finance.explain_rules")
    if rules_mod is None:
        return Unavailable("F5")
    repo = module("vera_shared.finance.explain_repo")
    if repo is not None and await has_table("fin_explanations"):
        known = await repo.owner_answer(tx["id"]) or await repo.explanation_of(tx["id"])
        if known and known["status"] == "explained":
            return dict(known)
    rules = await owner_rules()
    undone = await undone_rules([tx["id"]])
    found = by_rules(rules_mod, tx, rules, await revoked_rules(), {tx_id for tx_id, _ in undone})
    if found is None or (tx["id"], found.rule) in undone:
        return None
    out = {"explanation": found.explanation, "explained_by": found.explained_by, "rule": found.rule}
    rule = next((r for r in rules if f"owner_rule:{r.id}" == found.rule), None)
    if getattr(rule, "source_ref", None):  # правило из ответа владельца: откуда оно и какой версии
        out.update(rule_id=rule.id, version=rule.version, source_ref=rule.source_ref, answered_at=rule.answered_at)
    return out
