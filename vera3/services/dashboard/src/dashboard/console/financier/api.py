"""Финансист в пульте: карточка для экрана «Агенты», текущий вопрос владельцу, его отказы и правила из ответов."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from pydantic import BaseModel, Field
from vera_shared.finance import auto_journal, explain_owner_rules
from vera_shared.timeutil import utc_naive_now

from dashboard.console import actions
from dashboard.console.finance import scope
from dashboard.console.financier import owner_queue, review_handoff, suggestions
from dashboard.console.financier.card import FinancierCard, financier_card

router = APIRouter()
OUTSIDE = "Здесь названа операция вне личных счетов, решить о ней нельзя"


class Refusal(BaseModel):
    """`seen` из вопроса: отказ относится только к прочитанной догадке."""
    seen: str = Field(min_length=1, max_length=64)


class Skipped(BaseModel):
    """Операции вопроса, о которых владелец отвечать не будет."""
    tx_ids: list[int] = Field(min_length=1, max_length=500)


@router.get("/financier")
async def get_financier() -> FinancierCard:
    return await financier_card(utc_naive_now())


@router.get("/financier/question")
async def get_question() -> dict:
    """Один текущий вопрос Финансиста и сколько вопросов за ним. Следующий виден после ответа."""
    return await owner_queue.current()


@router.post("/financier/question/skip", dependencies=[Depends(actions.require_same_origin)])
async def skip_question(body: Skipped) -> dict:
    try:
        await owner_queue.skip(body.tx_ids)
    except owner_queue.NotOwn:
        raise HTTPException(409, OUTSIDE) from None
    return {"ok": True}


@router.post("/financier/suggestions/{suggestion_id}/reject", dependencies=[Depends(actions.require_same_origin)])
async def reject_suggestion(body: Refusal, suggestion_id: int = Path(ge=1)) -> dict:
    """«Нет, это другое»: догадка Финансиста отклонена, об операциях он спросит без неё."""
    try:
        result = await owner_queue.decline(suggestion_id, body.seen)
    except owner_queue.NotOwn:
        raise HTTPException(409, OUTSIDE) from None
    except suggestions.Changed:
        raise HTTPException(409, "Вопрос изменился, пока вы его читали. Прочитайте новый и решите ещё раз") from None
    if not result:
        raise HTTPException(404, "нет открытого предложения")
    return {"ok": True}


@router.get("/financier/rules")
async def get_rules() -> dict:
    """Правила из ответов владельца: действующие, заменённые более поздним ответом и отозванные."""
    return {"items": await explain_owner_rules.rule_history()}


@router.post("/financier/rules/{rule_id}/revoke", dependencies=[Depends(actions.require_same_origin)])
async def revoke_rule(rule_id: int = Path(ge=1)) -> dict:
    """Отзыв владельца: новые операции по правилу не объясняются, подходившие один раз возвращаются в разбор."""
    if not await explain_owner_rules.revoke_rule(rule_id):
        raise HTTPException(404, "нет действующего правила")
    return {"ok": True}


class Narrowing(BaseModel):
    """`narrowed` — правило только для счёта из ответа; false — для любого своего счёта."""
    narrowed: bool


@router.post("/financier/rules/{rule_id}/narrow", dependencies=[Depends(actions.require_same_origin)])
async def narrow_rule(body: Narrowing, rule_id: int = Path(ge=1)) -> dict:
    """Решение владельца о счетах правила. По умолчанию правило из ответа действует на любой свой счёт."""
    if not await explain_owner_rules.narrow_rule(rule_id, body.narrowed):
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


@router.get("/financier/evidence-reviews")
async def get_evidence_reviews(after: str = Query("", max_length=19), limit: int = Query(50, ge=1, le=100)) -> dict:
    """Private DOT/Duet handoff: only identifiers, source snapshot and typed candidate provenance."""
    return await review_handoff.queue(after, limit)


@router.get("/financier/evidence-reviews/{event_id}")
async def evidence_review(event_id: int = Path(ge=1, lt=2**63)) -> dict:
    """Current source-bound reviewer request or consumed result for this exact input."""
    return await review_handoff.detail(event_id)


@router.post("/financier/evidence-reviews/{event_id}", dependencies=[Depends(actions.require_same_origin)])
async def review_evidence(body: review_handoff.Review, event_id: int = Path(ge=1, lt=2**63)) -> dict:
    """Typed reviewer receipt; the next natural Finance pass rechecks canonical proof."""
    return await review_handoff.submit(event_id, body)
