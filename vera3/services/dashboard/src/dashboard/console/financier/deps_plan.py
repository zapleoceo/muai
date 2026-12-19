"""Адаптеры к F7 (обязательства и план, 101) и F5 (объяснения операций, 106)."""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from types import ModuleType
from typing import Any

from sqlalchemy import text
from vera_shared.db.engine import get_session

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


async def mark_paid(item_id: int, tx_id: int, paid: Decimal) -> bool | Unavailable:
    f7 = await _f7()
    if f7 is None:
        return Unavailable("F7")
    return await f7[0].mark_paid(item_id, tx_id, paid)


async def upsert_obligation(fields: dict[str, Any], refs: set[str],
                            event_id: int | None = None, excerpt: str = "") -> dict[str, Any] | Unavailable:
    """Завести обязательство (повтор с тем же origin_ref ничего не меняет) и записать основание."""
    f7 = await _f7()
    if f7 is None:
        return Unavailable("F7")
    ob = f7[0]
    draft = ob.ObligationDraft(**{"scope_ref": ob.MANUAL_SELF, "source": "agent", **fields})
    done = await ob.upsert_obligation(draft, refs)
    if done is None:
        return {"ok": False, "reason": "вне личного контура"}
    ident, created = done
    if event_id is not None:
        await ob.add_source(ident, event_id, excerpt)
    return {"ok": True, "id": ident, "created": created}


async def mark_overdue(today: date) -> int | Unavailable:
    """Просрочка — только у строк правила; правку владельца ночной пересчёт не трогает (F7)."""
    if await _f7() is None:
        return Unavailable("F7")
    async with get_session() as s:
        result = await s.execute(text(
            "UPDATE fin_plan_items SET status = 'overdue' WHERE status IN ('planned', 'due')"
            " AND generated_by = 'rule' AND due_on IS NOT NULL AND due_on < :today"), {"today": today})
    return result.rowcount or 0




# --- F5: объяснения операций (106, #312) ------------------------------------------------------

async def _f5() -> ModuleType | None:
    repo = module("vera_shared.finance.explain_repo")
    if repo is None or not await has_table("fin_explanations"):
        return None
    return repo


async def run_rules(refs: set[str]) -> int | Unavailable:
    repo = await _f5()
    return Unavailable("F5") if repo is None else await repo.run_rules(refs)


async def explanation_of(tx_id: int) -> dict[str, Any] | None | Unavailable:
    repo = await _f5()
    return Unavailable("F5") if repo is None else await repo.explanation_of(tx_id)


async def save_explanation(tx_id: int, status: str, explanation: str, confidence: float | None,
                           rule: str | None = None) -> bool | Unavailable:
    """Первое объяснение остаётся (как в F5): повтор ничего не меняет."""
    if await _f5() is None:
        return Unavailable("F5")
    async with get_session() as s:
        result = await s.execute(text(
            "INSERT INTO fin_explanations (tx_id, status, explanation, explained_by, rule, confidence)"
            " VALUES (:tx, :status, :explanation, 'agent', :rule, :confidence) ON CONFLICT (tx_id) DO NOTHING"),
            {"tx": tx_id, "status": status, "explanation": explanation[:2000], "rule": rule,
             "confidence": confidence})
    return bool(result.rowcount)
