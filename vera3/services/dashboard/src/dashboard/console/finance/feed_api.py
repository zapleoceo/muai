"""Лента транзакций и разбор неизвестных (F6). За флагом FINANCE_FEED, по умолчанию выключено."""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from pydantic import BaseModel, Field
from vera_shared.finance import feed

from dashboard.console import actions
from dashboard.console.finance import bybit_setup, review_queue, scope

router = APIRouter(prefix="/feed")


def _on() -> None:
    if not feed.shown():
        raise HTTPException(404, "Лента транзакций выключена")


class Classify(BaseModel):
    explanation: str = Field(min_length=1, max_length=feed.MAX_EXPLANATION)
    future: bool = True  # ответ запоминается правилом для таких же операций; false — только об этой


@router.get("/state")
async def state() -> dict:
    if not feed.shown():
        return {"enabled": False}
    async with bybit_setup.active(optional=True):
        return {"enabled": True, "review": (await review_queue.read())["count"], "presets": list(feed.PRESETS)}


@router.get("", dependencies=[Depends(_on)])
async def get_feed(account: Annotated[int, Query(ge=0)] = 0, sign: Annotated[str, Query(pattern="^(in|out)?$")] = "",
                   status: Annotated[str, Query(pattern="^(explained|unknown|pending)?$")] = "",
                   before: Annotated[str, Query(max_length=64)] = "",
                   limit: Annotated[int, Query(ge=1, le=feed.MAX_LIMIT)] = 50) -> dict:
    refs = await scope.confirmed_refs()
    data = await feed.page(refs, account_id=account or None, sign=sign, status=status, before=before, limit=limit)
    async with bybit_setup.active(optional=True):
        return {**data, "accounts": await feed.accounts(refs), "review": (await review_queue.read())["count"]}


@router.post("/{tx_id}/classify", dependencies=[Depends(_on), Depends(actions.require_same_origin)])
async def classify(tx_id: Annotated[int, Path(ge=1)], body: Classify) -> dict:
    try:
        rule = await feed.classify(await scope.confirmed_refs(), tx_id, body.explanation, future=body.future)
    except feed.NotFound:
        raise HTTPException(404, "Операция не найдена") from None
    except feed.AlreadyDecided:
        raise HTTPException(409, "Операция уже разобрана. Обновите список") from None
    except ValueError as err:
        raise HTTPException(422, str(err)) from None
    return {"updated": [tx_id], "rule": rule}
