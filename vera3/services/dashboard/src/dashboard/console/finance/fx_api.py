"""GET /console/api/finance/fx — курс на дату с источником либо явный пропуск."""
from __future__ import annotations

from datetime import date
from typing import Annotated

from fastapi import APIRouter, Query

from dashboard.console.finance import fx_repo, fx_service

router = APIRouter()
Code = Annotated[str, Query(pattern=r"^[A-Za-z0-9]{2,16}$")]


@router.get("/fx")
async def get_rate(day: date, base: Code, quote: Code, source: Annotated[str | None, Query(pattern=r"^[a-z-]{3,24}$")] = None) -> dict:
    return await fx_repo.lookup(day, base, quote, source)


@router.get("/fx/coverage")
async def get_coverage() -> dict:
    return await fx_service.coverage()
