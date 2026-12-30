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
    mine: bool | None


async def _undo(book: list[dict], asked: dict) -> dict:
    group = asked.get("owner_answer")
    if not group:
        raise HTTPException(409, "Ответ уже изменён")
    same = [row for row in book if row.get("owner_answer") == group and not row.get("archived") and not row.get("reopened")]
    for row in same:
        body = {k: v for k, v in row.items() if k not in ("id", "owner_answer", "owner_before")}
        await st.edit(ledger.STORE, row["id"], row["rev"], {**body, **row["owner_before"]})
    return {"saved": len(same)}


@router.post("/answer", dependencies=[Depends(actions.require_same_origin)])
async def answer_account(answer: Answer) -> dict:
    """Записывает владельца во все записи журнала с этим счётом."""
    owner = own_accounts.SELF if answer.mine else own_accounts.OTHER
    async with st.atomic():
        book = await st.rows(ledger.STORE)
        asked = next((row for row in book if row["id"] == answer.id), None)
        if not asked or asked["rev"] != answer.rev or asked.get("archived") or asked.get("reopened"):
            raise HTTPException(409, "Запись изменилась. Обновите страницу")
        if answer.mine is None:
            return await _undo(book, asked)
        if not own_accounts.answerable(asked):
            raise HTTPException(409, "Ответ уже записан")
        same = [row for row in book if own_accounts.answerable(row) and own_accounts.same(row, asked)]
        for row in same:
            body = {k: v for k, v in row.items() if k != "id"}
            before = {k: row.get(k, own_accounts.UNKNOWN) for k in ("payer", "account_owner")}
            await st.edit(ledger.STORE, row["id"], row["rev"], {**body, "payer": owner, "account_owner": owner,
                                                                "owner_answer": f"{answer.id}:{answer.rev}", "owner_before": before})
    return {"saved": len(same)}
