"""Очередь «На разбор» и числа в меню Финансов."""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query

from dashboard.console.finance import bybit_setup, review_queue

router = APIRouter(prefix="/queue", dependencies=[Depends(bybit_setup.settings)])
Month = Annotated[str, Query(pattern=r"^(?:[0-9]{4}-[0-9]{2})?$")]


@router.get("")
async def get_queue(month: Month = "") -> dict:
    return await review_queue.read(month)


@router.get("/counts")
async def get_counts(month: Month = "") -> dict:
    return await review_queue.counts(month)
