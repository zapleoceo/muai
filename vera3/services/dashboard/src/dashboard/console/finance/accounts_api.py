"""Ответ владельца на вопрос «это ваш счёт?». Ответ пополняет список счетов: следующие письма о нём не спрашивают."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from dashboard.console import actions
from dashboard.console.finance import ledger, own_accounts
from dashboard.console.studio_team import state as st

router = APIRouter(prefix="/accounts")


class Answer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1, max_length=128)
    rev: int = Field(ge=1)
    mine: bool


@router.post("/answer", dependencies=[Depends(actions.require_same_origin)])
async def answer_account(answer: Answer) -> dict:
    """Записывает владельца во все записи журнала с этим счётом."""
    owner = own_accounts.SELF if answer.mine else own_accounts.OTHER
    async with st.atomic():
        book = await st.rows(ledger.STORE)
        asked = next((row for row in book if row["id"] == answer.id), None)
        if not asked or asked["rev"] != answer.rev or asked["archived"] or not own_accounts.unclear(asked):
            raise HTTPException(409, "Запись изменилась. Обновите страницу")
        same = [row for row in book if row.get("kind") and own_accounts.same(row, asked) and own_accounts.unclear(row)]
        for row in same:
            body = {k: v for k, v in row.items() if k != "id"}
            await st.edit(ledger.STORE, row["id"], row["rev"], {**body, "payer": owner, "account_owner": owner})
    return {"saved": len(same)}
