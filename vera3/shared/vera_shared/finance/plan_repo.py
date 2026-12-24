"""Пересчёт плана платежей обязательства по его правилу (plan_rules) — одна транзакция под блокировкой строки."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.finance import plan_rules
from vera_shared.finance.obligations import in_session
from vera_shared.finance.plan_rules import Existing, Merge, Slot
from vera_shared.timeutil import utc_naive_now

_ITEMS = ("SELECT id, slot, due_on, due_text, due_latest, amount, amount_is_estimate, status, generated_by"
          " FROM fin_plan_items WHERE obligation_id = :id")


def _existing(row: Any) -> Existing:
    slot = Slot(row.slot, row.due_on, row.due_text, row.due_latest, row.amount, row.amount_is_estimate)
    return Existing(row.id, slot, row.status, row.generated_by)


def _held(item: Existing) -> bool:
    return item.generated_by != plan_rules.REBUILT_BY or item.status in plan_rules.SETTLED


def _left(remaining: Decimal | None, existing: list[Existing]) -> Decimal | None:
    if remaining is None:
        return None
    reserved = sum((i.slot.amount or Decimal(0) for i in existing if _held(i) and i.status in plan_rules.OPEN),
                   Decimal(0))
    return remaining - reserved


async def _apply(s: AsyncSession, ob: Any, change: Merge) -> None:
    now = utc_naive_now()
    for slot, status in change.insert:
        await s.execute(text(
            "INSERT INTO fin_plan_items (obligation_id, slot, direction, due_on, due_text, due_latest, amount,"
            " amount_is_estimate, currency, status, generated_by, generated_at, updated_at)"
            " VALUES (:id, :slot, :direction, :due_on, :due_text, :due_latest, :amount, :estimate, :currency,"
            " :status, 'rule', :now, :now) ON CONFLICT (obligation_id, slot) DO NOTHING"),
            {"id": ob.id, "direction": ob.direction, "currency": ob.currency, "now": now, "status": status,
             **_fields(slot)})
    for item_id, slot, status in change.update:
        # Условие повторено в UPDATE: правка владельца, пришедшая между чтением и записью, не затирается.
        await s.execute(text(
            "UPDATE fin_plan_items SET due_on = :due_on, due_text = :due_text, due_latest = :due_latest,"
            " amount = :amount, amount_is_estimate = :estimate, status = :status, generated_at = :now,"
            " updated_at = :now WHERE id = :item AND generated_by = 'rule'"
            " AND status IN ('planned', 'due', 'overdue', 'cancelled')"),
            {"item": item_id, "status": status, "now": now, **_fields(slot, with_slot=False)})
    if change.cancel:
        await s.execute(text(
            "UPDATE fin_plan_items SET status = 'cancelled', updated_at = :now WHERE id IN :ids"
            " AND generated_by = 'rule' AND status IN ('planned', 'due', 'overdue')"
        ).bindparams(bindparam("ids", expanding=True)), {"ids": change.cancel, "now": now})


def _fields(slot: Slot, with_slot: bool = True) -> dict[str, Any]:
    fields = {"due_on": slot.due_on, "due_text": slot.due_text, "due_latest": slot.due_latest,
              "amount": slot.amount, "estimate": slot.amount_is_estimate}
    return {"slot": slot.slot, **fields} if with_slot else fields


async def rebuild_plan(obligation_id: int, today: date, *, session: AsyncSession | None = None) -> dict[str, int]:
    """Привести план к правилу. Повторный вызов в тот же день ничего не меняет.

    С `session` пересчёт идёт в транзакции вызывающего (создание обязательства — одной транзакцией)."""
    async with in_session(session) as s:
        ob = (await s.execute(text(
            "SELECT id, direction, currency, status, schedule, remaining_amount FROM fin_obligations"
            " WHERE id = :id FOR UPDATE"), {"id": obligation_id})).first()
        if ob is None:
            raise LookupError(f"обязательство {obligation_id} не найдено")
        existing = [_existing(r) for r in (await s.execute(text(_ITEMS), {"id": obligation_id})).all()]
        held = frozenset(i.slot.slot for i in existing if _held(i))
        schedule = json.loads(ob.schedule) if isinstance(ob.schedule, str) else ob.schedule
        want = (plan_rules.desired(schedule, _left(ob.remaining_amount, existing), today, skip=held)
                if ob.status == "active" else [])
        change = plan_rules.merge(existing, want, today)
        if not change.empty:
            await _apply(s, ob, change)
    return {"inserted": len(change.insert), "updated": len(change.update), "cancelled": len(change.cancel)}
