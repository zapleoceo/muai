"""API экрана «Я должен» / «Мне должны» и ленты платежей (F7). Только личный контур; правки — владельца."""
from __future__ import annotations

import json
from datetime import date, timedelta
from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from pydantic import BaseModel, ConfigDict, Field, model_validator
from vera_shared.finance import obligations, obligations_owner

from dashboard.console import actions
from dashboard.console.finance import ledger, scope

router = APIRouter(prefix="/obligations")
Ident = Annotated[int, Path(ge=1, le=2**62)]
Money = Annotated[Decimal, Field(ge=0, max_digits=30, decimal_places=8)]
MONEY_FIELDS = ("total_amount", "remaining_amount", "amount", "next_amount")


class ObligationEdit(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    title: str | None = Field(default=None, min_length=1, max_length=160)
    terms: str | None = Field(default=None, max_length=2000)
    kind: Literal["debt", "subscription", "salary", "project", "bill", "compensation", "other"] | None = None
    status: Literal["active", "paused", "closed"] | None = None
    total_amount: Money | None = None
    remaining_amount: Money | None = None
    schedule: dict[str, Any] | None = None


class PlanEdit(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    due_on: date | None = None
    due_text: str | None = Field(default=None, min_length=1, max_length=120)
    due_latest: date | None = None
    amount: Money | None = None
    amount_is_estimate: bool | None = None
    status: Literal["planned", "cancelled"] | None = None

    @model_validator(mode="after")
    def one_due(self) -> PlanEdit:
        if self.due_on and (self.due_text or self.due_latest):
            raise ValueError("Укажите либо дату, либо крайний срок")
        if bool(self.due_text) != bool(self.due_latest):
            raise ValueError("Для плавающего срока нужны текст и крайняя дата")
        return self

    def changes(self) -> dict[str, Any]:
        data = self.model_dump(exclude_unset=True)
        # Срок — одно из двух (ограничение таблицы): новая дата снимает плавающий срок, и наоборот.
        if data.get("due_on"):
            data.update(due_text=None, due_latest=None)
        elif data.get("due_text"):
            data["due_on"] = None
        return data


def _out(row: dict[str, Any]) -> dict[str, Any]:
    data = dict(row)
    for name in MONEY_FIELDS:
        if isinstance(data.get(name), Decimal):
            data[name] = format(data[name].normalize(), "f")
    if isinstance(data.get("schedule"), str):
        data["schedule"] = json.loads(data["schedule"])
    return data


@router.get("")
async def get_obligations(direction: Literal["i_owe", "owed_to_me"]) -> dict:
    rows = await obligations.list_obligations(await scope.confirmed_refs(), direction)
    return {"direction": direction, "items": [_out(r) for r in rows]}


@router.get("/feed")
async def get_feed(days: Annotated[int, Query(ge=1, le=366)] = 90) -> dict:
    today = ledger.today()
    rows = await obligations.plan_feed(await scope.confirmed_refs(), today - timedelta(days=366), today + timedelta(days=days))
    return {"today": today.isoformat(), "items": [_out(r) for r in rows]}


@router.post("/{obligation_id}/edit", dependencies=[Depends(actions.require_same_origin)])
async def edit_obligation(obligation_id: Ident, change: ObligationEdit) -> dict:
    changes = change.model_dump(exclude_unset=True)
    if not changes:
        raise HTTPException(422, "Нечего менять")
    try:
        found = await obligations_owner.edit_obligation(obligation_id, changes, await scope.confirmed_refs(),
                                                        ledger.today())
    except obligations_owner.ObligationEditsUnavailable as exc:
        raise HTTPException(503, "Правка обязательств будет доступна после обновления хранилища") from exc
    except (ValueError, KeyError, TypeError) as exc:
        raise HTTPException(422, "Правка не принята: проверьте правило платежей") from exc
    if not found:
        raise HTTPException(404, "Обязательство не найдено")
    return {"ok": True}


@router.post("/plan/{item_id}/edit", dependencies=[Depends(actions.require_same_origin)])
async def edit_plan_item(item_id: Ident, change: PlanEdit) -> dict:
    changes = change.changes()
    if not changes:
        raise HTTPException(422, "Нечего менять")
    if not await obligations.edit_plan_item(item_id, changes, await scope.confirmed_refs()):
        raise HTTPException(404, "Платёж не найден")
    return {"ok": True}
