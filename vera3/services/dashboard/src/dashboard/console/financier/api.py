"""Финансист в пульте: карточка для экрана «Агенты», открытые предложения и отказ владельца."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Path
from pydantic import BaseModel, Field
from vera_shared.finance import explain_repo
from vera_shared.timeutil import utc_naive_now

from dashboard.console import actions
from dashboard.console.financier import open_questions, suggestions
from dashboard.console.financier.card import FinancierCard, financier_card
from dashboard.console.financier.deps import Unavailable, has_table

router = APIRouter()


class Refusal(BaseModel):
    """`seen` из ответа со списком: отказ относится только к прочитанному содержанию."""
    seen: str = Field(min_length=1, max_length=64)


@router.get("/financier")
async def get_financier() -> FinancierCard:
    return await financier_card(utc_naive_now())


@router.get("/financier/suggestions")
async def get_suggestions() -> dict:
    found = await open_questions.scoped_suggestions()
    return found.as_dict() if isinstance(found, Unavailable) else {"items": found}


@router.get("/financier/questions")
async def get_questions() -> dict:
    """Что Финансист спрашивает и предлагает: полный текст и каждая названная операция."""
    found = await open_questions.open_questions()
    if isinstance(found, Unavailable):
        return {"items": [], "has_more": False, "available": False}
    return {**found, "available": True}


@router.post("/financier/suggestions/{suggestion_id}/reject", dependencies=[Depends(actions.require_same_origin)])
async def reject_suggestion(body: Refusal, suggestion_id: int = Path(ge=1)) -> dict:
    try:
        result = await open_questions.refuse(suggestion_id, body.seen)
    except open_questions.NamesHidden:
        raise HTTPException(409, "Предложение касается и операций вне личных счетов, здесь его закрыть нельзя") from None
    except suggestions.Changed:
        raise HTTPException(409, "Вопрос изменился, пока вы его читали. Прочитайте новый и решите ещё раз") from None
    if isinstance(result, Unavailable):
        raise HTTPException(503, "Отклонение предложений будет доступно после обновления хранилища")
    if not result:
        raise HTTPException(404, "нет открытого предложения")
    return {"ok": True}


async def _rules_storage() -> None:
    if not await has_table("fin_explain_rules") or not await explain_repo.learning_ready():
        raise HTTPException(503, "Правила из ответов будут доступны после обновления хранилища")


@router.get("/financier/rules")
async def get_rules() -> dict:
    """Правила из ответов владельца: действующие, заменённые более поздним ответом и отозванные."""
    await _rules_storage()
    return {"items": await explain_repo.rule_history()}


@router.post("/financier/rules/{rule_id}/revoke", dependencies=[Depends(actions.require_same_origin)])
async def revoke_rule(rule_id: int = Path(ge=1)) -> dict:
    """Отзыв владельца: новые операции по правилу не объясняются, подходившие один раз возвращаются в разбор."""
    await _rules_storage()
    if not await explain_repo.revoke_rule(rule_id):
        raise HTTPException(404, "нет действующего правила")
    return {"ok": True}
