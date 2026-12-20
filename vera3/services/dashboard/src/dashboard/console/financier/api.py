"""Финансист в пульте: карточка для экрана «Агенты», открытые предложения и отказ владельца."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Path
from vera_shared.timeutil import utc_naive_now

from dashboard.console import actions
from dashboard.console.financier import suggestions
from dashboard.console.financier.card import FinancierCard, financier_card
from dashboard.console.financier.deps import Unavailable

router = APIRouter()


@router.get("/financier")
async def get_financier() -> FinancierCard:
    return await financier_card(utc_naive_now())


@router.get("/financier/suggestions")
async def get_suggestions() -> dict:
    found = await suggestions.open_list()
    return found.as_dict() if isinstance(found, Unavailable) else {"items": found}


@router.post("/financier/suggestions/{suggestion_id}/reject", dependencies=[Depends(actions.require_same_origin)])
async def reject_suggestion(suggestion_id: int = Path(ge=1)) -> dict:
    result = await suggestions.reject(suggestion_id)
    if isinstance(result, Unavailable):
        raise HTTPException(503, "Отклонение предложений будет доступно после обновления хранилища")
    if not result:
        raise HTTPException(404, "нет открытого предложения")
    return {"ok": True}
