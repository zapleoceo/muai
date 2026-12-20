"""Правка владельца на самом обязательстве (F7, миграция 111): поля помечаются в owner_fields.

Повторный перенос (ON CONFLICT DO NOTHING) и пересчёт плана их не перезаписывают; остаток после
правки владельца закрытие платежа считает от его значения (obligations._REMAINING).
"""

from __future__ import annotations

import json
from datetime import date
from typing import Any

from sqlalchemy import bindparam, text

from vera_shared.db.engine import get_session
from vera_shared.finance import plan_repo, plan_rules
from vera_shared.finance.obligations import allowed_scope
from vera_shared.timeutil import utc_naive_now

OBLIGATION_FIELDS = ("title", "terms", "kind", "status", "total_amount", "remaining_amount", "schedule")
# Поля, от которых зависит план: после их правки план пересчитывается (правки плана владельца целы).
PLAN_INPUTS = ("status", "total_amount", "remaining_amount", "schedule")
STATUSES = ("active", "paused", "closed")


class ObligationEditsUnavailable(RuntimeError):
    """Схема пока не хранит отметки о правках обязательств."""


def _check(changes: dict[str, Any], today: date) -> None:
    unknown = set(changes) - set(OBLIGATION_FIELDS)
    if unknown or not changes:
        raise ValueError(f"правка обязательства: недопустимые поля {sorted(unknown)}")
    if "status" in changes and changes["status"] not in STATUSES:
        raise ValueError("правка обязательства: неизвестный статус")
    if changes.get("schedule") is not None:
        plan_rules.desired(changes["schedule"], None, today)


async def edit_obligation(obligation_id: int, changes: dict[str, Any], refs: set[str], today: date) -> bool:
    """Записать правку владельца и пересчитать план. False — нет такого обязательства в контуре."""
    _check(changes, today)
    now = utc_naive_now()
    stmt = text(
        "SELECT o.id, jsonb_exists(to_jsonb(o), 'owner_fields') AS can_edit,"
        " (SELECT coalesce(sum(p.paid_amount), 0) FROM fin_plan_items p WHERE p.obligation_id = o.id"
        " AND p.status IN ('paid', 'partly_paid')) AS paid FROM fin_obligations o"
        " WHERE o.id = :id AND o.scope_ref IN :allowed FOR UPDATE OF o"
    ).bindparams(bindparam("allowed", expanding=True))
    async with get_session() as s:
        row = (await s.execute(stmt, {"id": obligation_id, "allowed": allowed_scope(refs)})).first()
        if row is None:
            return False
        if not row.can_edit:
            raise ObligationEditsUnavailable
        marks: dict[str, Any] = {name: {"at": now.isoformat()} for name in changes}
        if "remaining_amount" in changes:
            marks["remaining_amount"].update(value=str(changes["remaining_amount"]), paid=str(row.paid))
        values = {**changes}
        if "schedule" in values:
            values["schedule"] = None if values["schedule"] is None else json.dumps(values["schedule"], default=str)
        assignments = ", ".join(
            f"{name} = CAST(:{name} AS jsonb)" if name == "schedule" else f"{name} = :{name}" for name in values)
        await s.execute(text(
            f"UPDATE fin_obligations SET {assignments}, owner_fields = owner_fields || CAST(:marks AS jsonb),"
            " updated_at = :now WHERE id = :id"),
            {**values, "marks": json.dumps(marks), "now": now, "id": obligation_id})
    if set(changes) & set(PLAN_INPUTS):
        await plan_repo.rebuild_plan(obligation_id, today)
    return True
