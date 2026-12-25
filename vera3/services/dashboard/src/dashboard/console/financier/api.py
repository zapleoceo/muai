"""Финансист в пульте: карточка для экрана «Агенты», открытые предложения и отказ владельца."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Path
from pydantic import BaseModel, Field
from vera_shared.finance import auto_journal, explain_repo
from vera_shared.timeutil import utc_naive_now

from dashboard.console import actions
from dashboard.console.finance import scope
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


class Narrowing(BaseModel):
    """`narrowed` — правило только для счёта из ответа; false — для любого своего счёта."""
    narrowed: bool


@router.post("/financier/rules/{rule_id}/narrow", dependencies=[Depends(actions.require_same_origin)])
async def narrow_rule(body: Narrowing, rule_id: int = Path(ge=1)) -> dict:
    """Решение владельца о счетах правила. По умолчанию правило из ответа действует на любой свой счёт."""
    await _rules_storage()
    if not await explain_repo.narrow_rule(rule_id, body.narrowed):
        raise HTTPException(404, "нет действующего правила из ответа")
    return {"ok": True}


@router.get("/financier/auto")
async def get_auto_journal() -> dict:
    """Что код записал сам по правилам владельца, что владелец отменил и что снято отзывом правила."""
    return {"items": await auto_journal.entries(await scope.confirmed_refs())}


@router.post("/financier/auto/{tx_id}/undo", dependencies=[Depends(actions.require_same_origin)])
async def undo_auto(tx_id: int = Path(ge=1)) -> dict:
    """Отмена владельца: объяснение, записанное кодом, снимается, по этой операции правило больше не применяется."""
    undone = await auto_journal.undo(tx_id)
    if undone is None:
        raise HTTPException(404, "нет объяснения, записанного кодом")
    return {"ok": True, **undone}
